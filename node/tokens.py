"""Members' LS Login tokens at this node (SPEC.md, section 6.8).

A member who runs jobs seals one refresh token to this node, and the acceptance
they sign names its SHA-256. The vault checks that hash, opens the token, renews
it once and requires its `sub` to be the member's LS AAI id. From then on it
keeps only the latest refresh token, encrypted with age to the node's own key.

LS Login rotates the token on every renewal, so a lost race kills it. Renewals
are single-flight: one lock per token in this process (only the API process
renews), and a `claimed_at` mark in the database so that a renewal cut short by
a crash shows up later. Access tokens stay in memory.

Once LS Login has answered a renewal, the token renewed may be spent, so the
rotated one is stored before anything about it is checked. If the check cannot be
done now (LS Login's keys or UserInfo unreachable), the stored token is renewed
again on the next try; if it fails (an ID token that does not verify, another
`sub`), the rotated token is revoked and the member's token is rejected.

A token LS Login refuses was revoked, or a copy was renewed somewhere else. It
is marked rejected, audited, and the member's requests fail check 10 until they
send a new acceptance.

Tokens are given back to LS Login (revoked) at the study's `ends_at`, when a newer
token of the same member replaces them, and when their version can no longer run
here: refused, withdrawn or superseded by a decision that has left the node.

The first renewal's ID token also verifies the member when its nonce binds their
keys, which outlives the binding token's hour (_identity_from). This was seen on
the mock LS Login only: OpenID Connect says a refreshed ID token SHOULD NOT carry
a nonce, so it stays open until it is tested against the real one. Where the nonce
is missing nothing is verified this way, and the approval still waits for every
member who runs jobs to be verified.
"""

import hashlib
import os
import threading
import time
from datetime import timedelta

import audit
from node import age, identity, lslogin
from store import db, repo
from store.states import TokenState

EVENT_ACTIVE = "node.token.active"
EVENT_REJECTED = "node.token.rejected"
EVENT_REVOKED = "node.token.revoked"

RENEW_EVERY = 25 * 24 * 3600
"""Below LS Login's 31 days, with margin for an outage."""

CLAIM_SECONDS = 120
"""A claim older than this belongs to a renewal that never finished."""

ACCESS_MARGIN = 60
"""By default an access token is reused until this many seconds before it expires."""


class NoToken(Exception):
    """The member has no usable token here: their requests fail check 10."""


def sealed_hash(sealed):
    return "sha256:" + hashlib.sha256(sealed).hexdigest()


def _renew_every():
    raw = (os.getenv("BIOCHEF_TOKEN_RENEW_EVERY") or "").strip()
    if not raw:
        return RENEW_EVERY
    try:
        seconds = int(raw)
    except ValueError:
        seconds = 0
    if not 0 < seconds < 31 * 24 * 3600:
        raise ValueError("BIOCHEF_TOKEN_RENEW_EVERY must be seconds, below LS Login's 31 days")
    return seconds


def _identity_from(session, row, claims):
    """Verify the member from their first renewal's ID token, if it binds their keys.

    A binding token lasts about an hour, so a study that reaches a node later fails
    its check (SPEC 7.3.5). The editor gets each sealed token with the same nonce,
    the hash of the member's keys, and LS Login keeps that nonce on renewal. So a
    fresh ID token whose nonce is that hash ties these keys to this person, with
    `sub` already checked. One with another nonce leaves identity to the binding
    token. Returns whether it verified the member.
    """
    key = next((k for k in repo.member_keys(session, row.study_version_id)
                if k.member == row.member), None)
    if key is None or key.identity_verified or not claims:
        return False
    try:
        identity.check_nonce(claims, key)
    except identity.IdentityError:
        return False
    repo.mark_identity_verified(session, row.study_version_id, row.member, claims)
    return True


def _open(keys, state, stored, expected, renewed_at):
    """The refresh token as text. The token as received is checked against its hash.

    A new token that was renewed once already holds the rotated token, encrypted
    here, while its member is not checked yet: it has no hash to match.
    """
    as_received = state == TokenState.NEW.value and renewed_at is None
    if stored is None or (as_received and sealed_hash(stored) != expected):
        raise NoToken("the stored token does not match its hash")
    try:
        return age.decrypt(keys, stored).decode()
    except Exception:
        raise NoToken("the token does not open with this node's key") from None


class Vault:
    def __init__(self, bind, keys, client, *, renew_every=RENEW_EVERY):
        self.bind = bind
        self.keys = keys
        self.client = client
        self.renew_every = renew_every
        self._guard = threading.Lock()
        self._locks = {}
        self._access = {}

    @classmethod
    def from_settings(cls, bind, keys):
        """None when no LS Login issuer is set: the node then holds no tokens."""
        if not (os.getenv("BIOCHEF_LS_LOGIN_ISSUER") or "").strip():
            return None
        return cls(bind, keys, lslogin.Client.from_settings(), renew_every=_renew_every())

    def store_sealed(self, session, *, study_version_id, member, ls_aai_id, sealed,
                     expected_hash, ends_at, now=None):
        """Keep a sealed token whose hash the member's acceptance names."""
        if sealed_hash(sealed) != expected_hash:
            raise ValueError("the sealed token is not the one the acceptance names")
        return repo.add_member_token(
            session, study_version_id=study_version_id, member=member, ls_aai_id=ls_aai_id,
            sealed_hash=expected_hash, sealed=sealed, ends_at=ends_at, now=now)

    def access_for(self, study_version_id, member, now=None, *, valid_for=ACCESS_MARGIN):
        """An access token for the member with at least `valid_for` seconds left.

        One held in memory is reused while it has that long; otherwise the refresh
        token is renewed. NoToken, or lslogin.Unavailable to retry.
        """
        with db.reading(self.bind) as session:
            row = repo.current_token(session, study_version_id, member)
        if row is None:
            raise NoToken(f"{member} has no token for this study version")
        return self._renew(row.id, now or repo.utcnow(), valid_for=valid_for)

    def _lock(self, token_id):
        with self._guard:
            return self._locks.setdefault(token_id, threading.Lock())

    def _renew(self, token_id, now, valid_for=ACCESS_MARGIN):
        with self._lock(token_id):
            cached = self._access.get(token_id)
            if cached and cached[1] - time.monotonic() >= valid_for:
                return cached[0]
            with db.writing(self.bind) as session:
                row = repo.get_member_token(session, token_id)
                if row.state not in repo.LIVE_TOKENS:
                    raise NoToken(f"{row.member}'s token is {row.state}")
                if row.claimed_at and now - row.claimed_at < timedelta(seconds=CLAIM_SECONDS):
                    raise lslogin.Unavailable("the token is being renewed")
                interrupted = row.claimed_at is not None
                row.claimed_at = now
                ls_aai_id, member = row.ls_aai_id, row.member
                state, stored, expected = row.state, row.token, row.sealed_hash
                renewed_at = row.renewed_at
            try:
                refresh_token = _open(self.keys, state, stored, expected, renewed_at)
            except NoToken:
                self._reject(token_id, member, "cannot_open", now)
                raise
            try:
                rotation = self.client.rotate(refresh_token)
            except lslogin.TokenRejected as refused:
                code = "renewal_interrupted" if interrupted else str(refused)
                self._reject(token_id, member, code, now)
                raise NoToken(f"LS Login refused {member}'s token") from None
            except lslogin.Unavailable:
                self._unclaim(token_id)
                raise
            # The token renewed may be spent from here on: keep the rotated one first.
            self._keep(token_id, rotation.refresh_token, now)
            try:
                grant = self.client.identify(rotation)
            except lslogin.TokenRejected as refused:
                self._give_back(rotation.refresh_token)
                self._reject(token_id, member, str(refused), now)
                raise NoToken(f"LS Login's answer for {member}'s token does not verify") from None
            # lslogin.Unavailable goes up as it is: the kept token is tried again.
            if grant.sub != ls_aai_id:
                self._give_back(grant.refresh_token)
                self._reject(token_id, member, "wrong_member", now)
                raise NoToken(f"{member}'s token belongs to someone else")
            with db.writing(self.bind) as session:
                row = repo.get_member_token(session, token_id)
                first = row.state == TokenState.NEW.value
                row.state = TokenState.ACTIVE.value
                row.error = None
                verified = first and _identity_from(session, row, grant.claims)
            if first:
                audit.record(EVENT_ACTIVE, study_version_id=row.study_version_id,
                             member=member, identity_from_token=verified)
            expires = time.monotonic() + (grant.expires_in or 300)
            self._access[token_id] = (grant.access_token, expires)
            return grant.access_token

    def _keep(self, token_id, refresh_token, now):
        """Store the rotated refresh token, encrypted to this node, and end the claim."""
        with db.writing(self.bind) as session:
            row = repo.get_member_token(session, token_id)
            row.token = age.encrypt(age.recipient(self.keys), refresh_token.encode())
            row.renewed_at, row.claimed_at = now, None

    def _give_back(self, refresh_token):
        """Revoke a token this node will not keep. An outage leaves it to expire."""
        try:
            self.client.revoke(refresh_token)
        except lslogin.Unavailable:
            pass

    def _unclaim(self, token_id):
        with db.writing(self.bind) as session:
            repo.get_member_token(session, token_id).claimed_at = None

    def _reject(self, token_id, member, code, now):
        self._access.pop(token_id, None)
        with db.writing(self.bind) as session:
            row = repo.get_member_token(session, token_id)
            row.state, row.token, row.claimed_at, row.error = (
                TokenState.REJECTED.value, None, None, code)
            version = row.study_version_id
        audit.record(EVENT_REJECTED, study_version_id=version, member=member,
                     error=code)

    def _revoke(self, token_id, now, reason):
        with self._lock(token_id):
            with db.reading(self.bind) as session:
                row = repo.get_member_token(session, token_id)
                state, stored, expected = row.state, row.token, row.sealed_hash
                renewed_at = row.renewed_at
            if state not in repo.LIVE_TOKENS:
                return
            try:
                self.client.revoke(_open(self.keys, state, stored, expected, renewed_at))
            except NoToken:
                pass    # nothing that opens is nothing LS Login could renew either
            self._access.pop(token_id, None)
            self._mark_revoked(token_id, reason)

    def _mark_revoked(self, token_id, reason):
        with db.writing(self.bind) as session:
            row = repo.get_member_token(session, token_id)
            row.state, row.token, row.claimed_at, row.error = (
                TokenState.REVOKED.value, None, None, reason)
            version, member = row.study_version_id, row.member
        audit.record(EVENT_REVOKED, study_version_id=version, member=member,
                     reason=reason)

    def sweep(self, now=None):
        """From the worker's tick: open new tokens, renew old ones, revoke ended ones.

        A version that can no longer run gives its tokens back, with the state that
        ended it as the reason: `superseded`, `withdrawn` or `refused`.
        """
        now = now or repo.utcnow()
        with db.reading(self.bind) as session:
            rows = [(r.id, r.study_version_id, r.member, r.state, r.ends_at, r.renewed_at)
                    for r in repo.live_tokens(session)]
            ended = repo.ended_for_good(session, {version for _, version, *_ in rows})
        newest = {}
        for token_id, version, member, *_ in rows:
            newest[(version, member)] = token_id
        for token_id, version, member, state, ends_at, renewed_at in rows:
            try:
                if now >= ends_at:
                    self._revoke(token_id, now, "ends_at")
                elif version in ended:
                    self._revoke(token_id, now, ended[version])
                elif newest[(version, member)] != token_id:
                    self._revoke(token_id, now, "replaced")
                elif (state == TokenState.NEW.value or renewed_at is None
                      or now - renewed_at >= timedelta(seconds=self.renew_every)):
                    self._renew(token_id, now)
            except (lslogin.Unavailable, NoToken):
                continue    # retried on the next tick; a rejection is already recorded
