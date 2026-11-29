"""Members' LS Login tokens at this node (SPEC.md, section 6.8).

A member who runs jobs seals one refresh token to this node, and the acceptance
they sign names its SHA-256. The vault checks that hash, opens the token, renews
it once and requires its `sub` to be the member's LS AAI id. From then on it
keeps only the latest refresh token, encrypted with age to the node's own key.

LS Login rotates the token on every renewal, so a lost race kills it. Renewals
are single-flight: one lock per token in this process (only the API process
renews), and a `claimed_at` mark in the database so that a renewal cut short by
a crash shows up later. Access tokens stay in memory.

A token LS Login refuses was revoked, or a copy was renewed somewhere else. It
is marked rejected, audited, and the member's requests fail check 10 until they
send a new acceptance.
"""

import hashlib
import os
import threading
import time
from datetime import timedelta

import audit
from node import age, lslogin
from store import db, repo
from store.states import TokenState

RENEW_EVERY = 25 * 24 * 3600
"""Below LS Login's 31 days, with margin for an outage."""

CLAIM_SECONDS = 120
"""A claim older than this belongs to a renewal that never finished."""

ACCESS_MARGIN = 60
"""An access token is reused until this many seconds before it expires."""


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


def _open(keys, state, stored, expected):
    """The refresh token as text. A sealed one is checked against its hash first."""
    if stored is None or (state == TokenState.NEW.value and sealed_hash(stored) != expected):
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

    def access_for(self, study_version_id, member, now=None):
        """A fresh access token for the member. NoToken, or lslogin.Unavailable to retry."""
        with db.reading(self.bind) as session:
            row = repo.current_token(session, study_version_id, member)
        if row is None:
            raise NoToken(f"{member} has no token for this study version")
        return self._renew(row.id, now or repo.utcnow())

    def _lock(self, token_id):
        with self._guard:
            return self._locks.setdefault(token_id, threading.Lock())

    def _renew(self, token_id, now):
        with self._lock(token_id):
            cached = self._access.get(token_id)
            if cached and cached[1] > time.monotonic():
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
            try:
                refresh_token = _open(self.keys, state, stored, expected)
            except NoToken:
                self._reject(token_id, member, "cannot_open", now)
                raise
            try:
                grant = self.client.refresh(refresh_token)
            except lslogin.TokenRejected as refused:
                code = "renewal_interrupted" if interrupted else str(refused)
                self._reject(token_id, member, code, now)
                raise NoToken(f"LS Login refused {member}'s token") from None
            except lslogin.Unavailable:
                self._unclaim(token_id)
                raise
            if grant.sub != ls_aai_id:
                try:
                    self.client.revoke(grant.refresh_token)
                except lslogin.Unavailable:
                    pass
                self._reject(token_id, member, "wrong_member", now)
                raise NoToken(f"{member}'s token belongs to someone else")
            with db.writing(self.bind) as session:
                row = repo.get_member_token(session, token_id)
                row.token = age.encrypt(age.recipient(self.keys), grant.refresh_token.encode())
                first = row.state == TokenState.NEW.value
                row.state = TokenState.ACTIVE.value
                row.renewed_at, row.claimed_at, row.error = now, None, None
            if first:
                audit.record("member_token_active", study_version_id=row.study_version_id,
                             member=member)
            lifetime = (grant.expires_in or 300) - ACCESS_MARGIN
            self._access[token_id] = (grant.access_token, time.monotonic() + max(lifetime, 0))
            return grant.access_token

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
        audit.record("member_token_rejected", study_version_id=version, member=member,
                     error=code)

    def _revoke(self, token_id, now, reason):
        with self._lock(token_id):
            with db.reading(self.bind) as session:
                row = repo.get_member_token(session, token_id)
                state, stored, expected = row.state, row.token, row.sealed_hash
            if state not in repo.LIVE_TOKENS:
                return
            try:
                self.client.revoke(_open(self.keys, state, stored, expected))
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
        audit.record("member_token_revoked", study_version_id=version, member=member,
                     reason=reason)

    def sweep(self, now=None):
        """From the worker's tick: open new tokens, renew old ones, revoke ended ones."""
        now = now or repo.utcnow()
        with db.reading(self.bind) as session:
            rows = [(r.id, r.study_version_id, r.member, r.state, r.ends_at, r.renewed_at)
                    for r in repo.live_tokens(session)]
        newest = {}
        for token_id, version, member, *_ in rows:
            newest[(version, member)] = token_id
        for token_id, version, member, state, ends_at, renewed_at in rows:
            try:
                if now >= ends_at:
                    self._revoke(token_id, now, "ends_at")
                elif newest[(version, member)] != token_id:
                    self._revoke(token_id, now, "replaced")
                elif (state == TokenState.NEW.value or renewed_at is None
                      or now - renewed_at >= timedelta(seconds=self.renew_every)):
                    self._renew(token_id, now)
            except (lslogin.Unavailable, NoToken):
                continue    # retried on the next tick; a rejection is already recorded
