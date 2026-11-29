"""LS Login as a node uses it: renew a member's refresh token, revoke it, read the Passport.

The member got the token as the editor's public client (PKCE, offline_access) and
sealed it to this node, so the node renews it with the editor's client id and no
secret. LS Login rotates the token on every renewal and the old one stops working,
which is how a copy used elsewhere shows up (biochef-infra docs/identity.md, Visas).

Tokens never go into a log or an error: LS Login's error_description echoes the
token it refused, so only the error code is kept.
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

import passports
from node import identity

TIMEOUT = 10
_CODE = re.compile(r"[a-z_]{1,40}")


class TokenRejected(Exception):
    """LS Login refused the token: revoked, expired, or renewed elsewhere."""


class Unavailable(Exception):
    """LS Login could not be reached or answered oddly. Try again later."""


@dataclass(frozen=True)
class Grant:
    """What a renewal returns. The tokens stay out of repr.

    `claims` are the ID token's, verified (issuer, audience, signature, expiry), or
    None when LS Login sent no ID token and `sub` came from UserInfo. Its nonce is the
    one of the login that got the token, so it can bind the member's keys.
    """

    sub: str
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_in: int | None = None
    claims: dict | None = field(default=None, repr=False)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _post(url, form):
    """POST a form; (status, JSON object or {})."""
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"})
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    try:
        body = json.loads(raw) if raw.strip() else {}
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def _code(body):
    """The OAuth error code, and nothing else from the body."""
    code = body.get("error")
    return code if isinstance(code, str) and _CODE.fullmatch(code) else "unknown"


class Client:
    """One LS Login issuer, with the editor's client id."""

    def __init__(self, issuer, client_id, *, post=None, discovery_fetch=None,
                 verifier=None, userinfo_fetch=None):
        if not issuer or not client_id:
            raise ValueError("BIOCHEF_LS_LOGIN_ISSUER and BIOCHEF_EDITOR_CLIENT_ID "
                             "are both required")
        if not issuer.startswith("https://"):
            raise ValueError(f"LS Login must be https: {issuer}")
        self.issuer = issuer
        self.client_id = client_id
        self._post = post or _post
        self._discovery_fetch = discovery_fetch
        self._userinfo_fetch = userinfo_fetch
        self._verifier = verifier or identity.Verifier(issuer, client_id)
        self._endpoints = None

    @classmethod
    def from_settings(cls):
        return cls((os.getenv("BIOCHEF_LS_LOGIN_ISSUER") or "").strip(),
                   (os.getenv("BIOCHEF_EDITOR_CLIENT_ID") or "").strip())

    def _endpoint(self, name):
        if self._endpoints is None:
            try:
                document = passports.discover(self.issuer, self._discovery_fetch)
            except (passports.PassportError, OSError, ValueError) as failure:
                raise Unavailable(f"LS Login discovery failed: {type(failure).__name__}") from None
            self._endpoints = document
        url = self._endpoints.get(name)
        if not isinstance(url, str) or not url.startswith("https://"):
            raise Unavailable(f"LS Login publishes no usable {name}")
        try:
            return passports._same_host_as(self.issuer, url, name)
        except passports.PassportError:
            raise Unavailable(f"LS Login's {name} is not on its own host") from None

    def _call(self, name, form):
        url = self._endpoint(name)
        try:
            return self._post(url, form | {"client_id": self.client_id})
        except OSError as failure:
            raise Unavailable(f"LS Login {name}: {type(failure).__name__}") from None

    def refresh(self, refresh_token):
        """Renew once. The returned refresh token replaces the one passed in."""
        status, body = self._call("token_endpoint", {
            "grant_type": "refresh_token", "refresh_token": refresh_token})
        if status in (400, 401) and _code(body) in ("invalid_grant", "invalid_token"):
            raise TokenRejected(_code(body))
        if status != 200:
            raise Unavailable(f"LS Login token endpoint: {status} {_code(body)}")
        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            raise Unavailable("LS Login returned no access token")
        rotated = body.get("refresh_token")
        if not isinstance(rotated, str) or not rotated:
            rotated = refresh_token  # no rotation: the old one stays valid
        expires_in = body.get("expires_in")
        sub, claims = self._who(body.get("id_token"), access)
        return Grant(sub=sub, access_token=access, refresh_token=rotated,
                     expires_in=expires_in if isinstance(expires_in, int) else None,
                     claims=claims)

    def _who(self, id_token, access_token):
        """(sub, verified claims): from the ID token, or UserInfo's sub without one."""
        if not isinstance(id_token, str):
            document = self._userinfo(access_token)
            sub = document.get("sub")
            if not isinstance(sub, str) or not sub:
                raise Unavailable("LS Login's UserInfo names no sub")
            return sub, None
        try:
            claims = passports.verify(id_token, self._verifier.keyset,
                                      issuer=self.issuer, audience=self.client_id)
        except (passports.PassportError, identity.IdentityError):
            # The rotation has happened, so this token is spent: refuse it loudly.
            raise TokenRejected("id_token_invalid") from None
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise TokenRejected("id_token_invalid")
        return sub, claims

    def _userinfo(self, access_token):
        url = self._endpoint("userinfo_endpoint")
        fetch = self._userinfo_fetch or passports._fetch_authorised_json
        try:
            document = fetch(url, access_token)
        except (passports.PassportError, OSError, ValueError) as failure:
            raise Unavailable(f"LS Login UserInfo: {type(failure).__name__}") from None
        if not isinstance(document, dict):
            raise Unavailable("LS Login's UserInfo is not an object")
        return document

    def revoke(self, refresh_token):
        """Revoke the token at LS Login (RFC 7009). An unknown token is not an error."""
        status, body = self._call("revocation_endpoint", {
            "token": refresh_token, "token_type_hint": "refresh_token"})
        if status != 200:
            raise Unavailable(f"LS Login revocation endpoint: {status} {_code(body)}")

    def passport(self, access_token):
        """The member's visas as JWTs, fresh from UserInfo. Not yet verified."""
        try:
            return passports.raw_visas(self._userinfo(access_token))
        except passports.PassportError as failure:
            raise Unavailable(f"LS Login's Passport: {failure}") from None
