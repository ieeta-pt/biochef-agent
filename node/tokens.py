"""The node's own LS Login tokens, one per member and study version (SPEC.md, 6.8).

Only a node in `own` mode has a vault (BIOCHEF_MEMBER_TOKEN, node/member_token.py).
No refresh token comes to the node from anyone. On a member's first request for a
study version, the node exchanges the access token sealed into that request
(RFC 8693) for a refresh token of its own confidential LS Login client, and keeps
that, encrypted with age to the node's own key. It is useless without the
client's secret.

LS Login rotates the token on every renewal, so a lost race kills it. Renewals
are single-flight: one lock per token in this process (only the API process
renews), and a `claimed_at` mark in the database so that a renewal cut short by
a crash shows up later. Access tokens stay in memory.

Once LS Login has answered an exchange or a renewal, the refresh token it handed
back is the one to keep, so it is stored before anything about it is checked. If
the check cannot be done now (LS Login's keys or UserInfo unreachable), the token
stays `new` and is renewed and checked on the next try; if it fails (an ID token
that does not verify, another `sub`), it is revoked and the token is rejected.

A token LS Login refuses was revoked, or a copy was renewed somewhere else. It is
marked rejected and audited, and the member's next request is exchanged again: a
member never has to send anything else for it.

Tokens are given back to LS Login (revoked) at the study's `ends_at`, or at an
earlier end signed by whoever proposed the study, when a newer token of the same
member replaces them, and when their version can no longer run here: refused,
withdrawn or superseded by a decision that has left the node.
"""

import os
import threading
import time
from datetime import timedelta

import audit
from node import age, lslogin, member_token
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


def _earlier(first, second):
    return first if second is None or first <= second else second


class NoToken(Exception):
    """The node has no usable token of its own for the member: exchange a new one."""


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
    def from_settings(cls, bind, keys, mode):
        """The vault of a node in `own`; None in any other mode, which keeps no tokens."""
        if mode != member_token.OWN:
            return None
        client = lslogin.Client.from_settings()
        if not client.confidential:
            raise ValueError("BIOCHEF_MEMBER_TOKEN=own needs BIOCHEF_LS_LOGIN_CLIENT_ID "
                             "and BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE")
        return cls(bind, keys, client, renew_every=_renew_every())

    def _lock(self, key):
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())

    def access_for(self, study_version_id, member, now=None, *, valid_for=ACCESS_MARGIN):
        """An access token for the member with at least `valid_for` seconds left.

        One held in memory is reused while it has that long; otherwise the node's
        refresh token is renewed. NoToken when there is none to renew (then exchange
        the request's token), or lslogin.Unavailable to retry.
        """
        with db.reading(self.bind) as session:
            row = repo.current_token(session, study_version_id, member)
        if row is None:
            raise NoToken(f"the node holds no token for {member} in this study version")
        return self._renew(row.id, now or repo.utcnow(), valid_for=valid_for)

    def exchange_for(self, study_version_id, member, *, ls_aai_id, request_id, access_token,
                     ends_at, now=None):
        """Exchange the access token of `request_id` for a token of the node's own.

        A token another request got meanwhile is used instead. NoToken when LS Login
        refuses this request's token, or it was exchanged already, or it is someone
        else's; lslogin.Unavailable to retry while the request's token lasts.
        """
        now = now or repo.utcnow()
        with self._lock(("member", study_version_id, member)):
            with db.reading(self.bind) as session:
                live = repo.current_token(session, study_version_id, member)
                spent = repo.token_from_request(session, study_version_id, member,
                                                request_id)
            if live is not None:
                return self._renew(live.id, now)
            if spent is not None:
                raise NoToken(f"the token of {request_id} was exchanged already")
            try:
                got = self.client.exchange(access_token)
            except lslogin.TokenRejected as refused:
                raise NoToken(f"LS Login refused the token of {request_id} "
                              f"({refused})") from None
            try:
                with db.writing(self.bind) as session:
                    token_id = repo.add_member_token(
                        session, study_version_id=study_version_id, member=member,
                        ls_aai_id=ls_aai_id, request_id=request_id, token=self._seal(got),
                        ends_at=ends_at, now=now).id
            except Exception:
                self._give_back(got.refresh_token)     # not kept: not left valid either
                raise
            with self._lock(token_id):
                return self._check(token_id, got, ls_aai_id, member, now)

    def _seal(self, rotation):
        return age.encrypt(age.recipient(self.keys), rotation.refresh_token.encode())

    def _renew(self, token_id, now, valid_for=ACCESS_MARGIN):
        with self._lock(token_id):
            cached = self._access.get(token_id)
            if cached and cached[1] - time.monotonic() >= valid_for:
                return cached[0]
            with db.writing(self.bind) as session:
                row = repo.get_member_token(session, token_id)
                if row.state not in repo.LIVE_TOKENS:
                    raise NoToken(f"the node's token for {row.member} is {row.state}")
                if row.claimed_at and now - row.claimed_at < timedelta(seconds=CLAIM_SECONDS):
                    raise lslogin.Unavailable("the token is being renewed")
                interrupted = row.claimed_at is not None
                row.claimed_at = now
                ls_aai_id, member, stored = row.ls_aai_id, row.member, row.token
            try:
                refresh_token = age.decrypt(self.keys, stored).decode()
            except Exception:
                self._reject(token_id, member, "cannot_open", now)
                raise NoToken("the token does not open with this node's key") from None
            try:
                rotation = self.client.rotate(refresh_token)
            except lslogin.TokenRejected as refused:
                code = "renewal_interrupted" if interrupted else str(refused)
                self._reject(token_id, member, code, now)
                raise NoToken(f"LS Login refused the node's token for {member}") from None
            except lslogin.Unavailable:
                self._unclaim(token_id)
                raise
            # The token renewed may be spent from here on: keep the rotated one first.
            self._keep(token_id, rotation, now)
            return self._check(token_id, rotation, ls_aai_id, member, now)

    def _check(self, token_id, rotation, ls_aai_id, member, now):
        """Whose the kept token is. Under the token's lock; returns its access token."""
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
            raise NoToken(f"the token for {member} belongs to someone else")
        with db.writing(self.bind) as session:
            row = repo.get_member_token(session, token_id)
            first = row.state == TokenState.NEW.value
            row.state = TokenState.ACTIVE.value
            row.error = None
            version, request_id = row.study_version_id, row.request_id
        if first:
            audit.record(EVENT_ACTIVE, study_version_id=version, member=member,
                         request_id=request_id)
        expires = time.monotonic() + (grant.expires_in or 300)
        self._access[token_id] = (grant.access_token, expires)
        return grant.access_token

    def _keep(self, token_id, rotation, now):
        """Store the rotated refresh token, encrypted to this node, and end the claim."""
        with db.writing(self.bind) as session:
            row = repo.get_member_token(session, token_id)
            row.token = self._seal(rotation)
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
                state, stored = row.state, row.token
            if state not in repo.LIVE_TOKENS:
                return
            try:
                refresh_token = age.decrypt(self.keys, stored).decode()
            except Exception:
                refresh_token = None    # what does not open, LS Login could not renew either
            if refresh_token is not None:
                self.client.revoke(refresh_token)   # Unavailable: tried on the next tick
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
        """From the worker's tick: check new tokens, renew old ones, revoke ended ones.

        A version that can no longer run gives its tokens back, with the state that
        ended it as the reason: `superseded`, `withdrawn` or `refused`.
        """
        now = now or repo.utcnow()
        with db.reading(self.bind) as session:
            rows = [(r.id, r.study_version_id, r.member, r.state,
                     _earlier(r.ends_at, repo.study_ends_at(
                         session, repo.get_study_version(session, r.study_version_id))),
                     r.renewed_at)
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
                elif (state == TokenState.NEW.value
                      or now - renewed_at >= timedelta(seconds=self.renew_every)):
                    self._renew(token_id, now)
            except (lslogin.Unavailable, NoToken):
                continue    # retried on the next tick; a rejection is already recorded
