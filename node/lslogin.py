"""LS Login as a node uses it: read the Passport with a member's token, and keep one of its own.

A member's access token comes with each job request, sealed to this node
(biochef-infra docs/identity.md, Visas). In every mode but `none` the node reads
the member's Passport with it from UserInfo, which also says whose it is (`member`).
A token UserInfo refuses (401 or 403) is rejected, not an outage.

In `own` mode the node is an LS Login client of its own, with a client ID and a
secret read from a file. It exchanges a member's access token for a refresh token
of its own client (OAuth 2.0 Token Exchange, RFC 8693) and renews it as that
client. LS Login rotates the token on every renewal and the old one stops working,
which is how a copy used elsewhere shows up.

A renewal is two steps. `rotate` asks the token endpoint, and from its 200 on the
token passed in may be spent: the caller keeps the rotated one before anything
else can fail. `identify` then says whose it is, from the ID token or UserInfo.
When that cannot be told now (LS Login's keys or UserInfo unreachable, no access
token) it is Unavailable, and the kept token is still good for the next try. An
exchange is the same two steps, with `exchange` in place of `rotate`.

Tokens and the secret never go into a log or an error: LS Login's
error_description echoes the token it refused, so only the error code is kept.
"""

import base64
import json
import os
import re
import stat
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

import jwt

import passports
from node import identity

TIMEOUT = 10
_CODE = re.compile(r"[a-z_]{1,40}")

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:access_token"
REFRESH_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:refresh_token"

# The scope a member's token needs on a node, by mode. A node publishes it in its
# document so the editor asks for it. `own` adds offline_access: LS Login does not
# add it in an exchange, so the member's token must carry it already.
REQUEST_SCOPE = "openid ga4gh_passport_v1"
OWN_SCOPE = "openid offline_access ga4gh_passport_v1"


class TokenRejected(Exception):
    """LS Login refused the token: revoked, expired, or renewed elsewhere."""


class Unavailable(Exception):
    """LS Login could not be reached or answered oddly. Try again later."""


class ClientRejected(Unavailable):
    """LS Login refused the node's own client, not the member's token.

    A configuration problem: the client id or its secret is wrong, or the client
    may not use the grant. What waits on it still waits, as for an outage, and
    the Node screen says so (Client.client_answer).
    """


CLIENT_ACCEPTED = "accepted"
"""Client.client_answer once the token endpoint took the node's client."""


@dataclass(frozen=True)
class Grant:
    """What an exchange or a renewal returns. The tokens stay out of repr.

    `claims` are the ID token's, verified (issuer, the node's client as audience,
    signature, expiry), or None when LS Login sent no ID token and `sub` came from
    UserInfo.
    """

    sub: str
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_in: int | None = None
    claims: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Rotation:
    """What the token endpoint returned, before anything about it is checked.

    `refresh_token` replaces the one renewed (or is that one, when LS Login did not
    rotate it). The tokens stay out of repr.
    """

    refresh_token: str = field(repr=False)
    access_token: str | None = field(default=None, repr=False)
    id_token: str | None = field(default=None, repr=False)
    expires_in: int | None = None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _basic(client_id, secret):
    """HTTP Basic for a client (RFC 6749 2.3.1): each part form-encoded first."""
    pair = f"{urllib.parse.quote_plus(client_id)}:{urllib.parse.quote_plus(secret)}"
    return "Basic " + base64.b64encode(pair.encode()).decode()


def _post(url, form, authorization=None):
    """POST a form; (status, JSON object or {})."""
    headers = {"Content-Type": "application/x-www-form-urlencoded",
               "Accept": "application/json"}
    if authorization:
        headers["Authorization"] = authorization
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(form).encode(), headers=headers)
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


def read_secret(path):
    """The node client's secret, from a file only its owner can read. Never the env."""
    if not path:
        raise ValueError("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE is required with "
                         "BIOCHEF_LS_LOGIN_CLIENT_ID")
    if os.stat(path).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError(f"{path} must be readable by its owner only")
    with open(path) as handle:
        secret = handle.read().strip()
    if not secret:
        raise ValueError(f"{path} is empty")
    return secret


class Client:
    """One LS Login issuer. With a client ID and secret, the node's own client too.

    Reading a member's Passport needs neither. Exchanging, renewing and revoking a
    token of the node's own (`own` mode) need both.
    """

    def __init__(self, issuer, client_id=None, client_secret=None, *, post=None,
                 discovery_fetch=None, verifier=None, userinfo_fetch=None):
        if not issuer:
            raise ValueError("BIOCHEF_LS_LOGIN_ISSUER is required")
        if not issuer.startswith("https://"):
            raise ValueError(f"LS Login must be https: {issuer}")
        if bool(client_id) != bool(client_secret):
            raise ValueError("the node's LS Login client needs both "
                             "BIOCHEF_LS_LOGIN_CLIENT_ID and "
                             "BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE")
        self.issuer = issuer
        self.client_id = client_id or None
        self._secret = client_secret or None
        # None until the token endpoint answers the node's client; then
        # CLIENT_ACCEPTED, or the code of its refusal (ClientRejected).
        self.client_answer = None
        self._post = post or _post
        self._discovery_fetch = discovery_fetch
        self._userinfo_fetch = userinfo_fetch
        self._verifier = verifier or (identity.Verifier(issuer, client_id)
                                      if client_id else None)
        self._endpoints = None

    def __repr__(self):
        return f"lslogin.Client({self.issuer!r}, client_id={self.client_id!r})"

    @property
    def confidential(self):
        """Whether the node has a client of its own, for `own` mode."""
        return self.client_id is not None

    @classmethod
    def from_settings(cls):
        """The issuer always; the node's own client when BIOCHEF_LS_LOGIN_CLIENT_ID is set."""
        client_id = (os.getenv("BIOCHEF_LS_LOGIN_CLIENT_ID") or "").strip()
        secret_file = (os.getenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE") or "").strip()
        if secret_file and not client_id:
            raise ValueError("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE needs "
                             "BIOCHEF_LS_LOGIN_CLIENT_ID")
        return cls((os.getenv("BIOCHEF_LS_LOGIN_ISSUER") or "").strip(),
                   client_id or None, read_secret(secret_file) if client_id else None)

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
        """POST to one of LS Login's endpoints as the node's own client."""
        if not self.confidential:
            raise ValueError("this needs the node's own LS Login client "
                             "(BIOCHEF_LS_LOGIN_CLIENT_ID and its secret file)")
        url = self._endpoint(name)
        try:
            return self._post(url, form, _basic(self.client_id, self._secret))
        except OSError as failure:
            raise Unavailable(f"LS Login {name}: {type(failure).__name__}") from None

    def _token(self, form):
        """(status, body) from the token endpoint, a refusal of the token raised."""
        status, body = self._call("token_endpoint", form)
        if status in (400, 401) and _code(body) in ("invalid_client", "unauthorized_client"):
            self.client_answer = _code(body)
            raise ClientRejected(_code(body))
        if status in (400, 401) and _code(body) in ("invalid_grant", "invalid_token"):
            self.client_answer = CLIENT_ACCEPTED
            raise TokenRejected(_code(body))
        if status != 200:
            raise Unavailable(f"LS Login token endpoint: {status} {_code(body)}")
        self.client_answer = CLIENT_ACCEPTED
        return body

    def rotate(self, refresh_token):
        """Renew once at the token endpoint. Keep the result's refresh token first.

        TokenRejected or Unavailable when LS Login refused or did not answer: then
        nothing was rotated. After a 200 this does not raise, so the caller always
        gets the rotated token to keep.
        """
        body = self._token({"grant_type": "refresh_token",
                            "refresh_token": refresh_token})
        rotated = body.get("refresh_token")
        if not isinstance(rotated, str) or not rotated:
            rotated = refresh_token  # no rotation: the old one stays valid
        return _rotation(body, rotated)

    def exchange(self, access_token):
        """A member's access token for a refresh token of the node's own client (RFC 8693).

        TokenRejected when LS Login refused the member's token, or answered without a
        refresh token: then there is nothing to keep. Keep the result's refresh
        token before `identify`, as after `rotate`.
        """
        body = self._token({"grant_type": TOKEN_EXCHANGE,
                            "subject_token": access_token,
                            "subject_token_type": ACCESS_TOKEN_TYPE,
                            "requested_token_type": REFRESH_TOKEN_TYPE,
                            "scope": OWN_SCOPE})
        refresh = body.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise TokenRejected("no_refresh_token")
        return _rotation(body, refresh)

    def identify(self, rotation):
        """Whose the renewed token is, as a Grant.

        Unavailable when that cannot be told now: no access token, UserInfo down,
        or LS Login's keys unreachable. TokenRejected when the ID token fails its
        checks.
        """
        if not rotation.access_token:
            raise Unavailable("LS Login returned no access token")
        sub, claims = self._who(rotation.id_token, rotation.access_token)
        return Grant(sub=sub, access_token=rotation.access_token,
                     refresh_token=rotation.refresh_token,
                     expires_in=rotation.expires_in, claims=claims)

    def refresh(self, refresh_token):
        """rotate and identify in one, for a caller that keeps nothing in between."""
        return self.identify(self.rotate(refresh_token))

    def member(self, access_token):
        """(sub, visas as JWTs, not yet verified) for a member's token, from UserInfo.

        TokenRejected when UserInfo refuses the token; Unavailable when it cannot be
        asked now.
        """
        document = self._userinfo(access_token)
        sub = document.get("sub")
        if not isinstance(sub, str) or not sub:
            raise Unavailable("LS Login's UserInfo names no sub")
        try:
            return sub, passports.raw_visas(document)
        except passports.PassportError as failure:
            raise Unavailable(f"LS Login's Passport: {failure}") from None

    def _who(self, id_token, access_token):
        """(sub, verified claims): from the ID token, or UserInfo's sub without one."""
        if id_token is None:
            document = self._userinfo(access_token)
            sub = document.get("sub")
            if not isinstance(sub, str) or not sub:
                raise Unavailable("LS Login's UserInfo names no sub")
            return sub, None
        claims = self._verified(id_token)
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise TokenRejected("id_token_invalid")
        return sub, claims

    def _verified(self, id_token):
        """The ID token's claims. Keys LS Login could not serve are an outage, not a
        bad token: the same split as node/identity.py's NO_KEYS."""
        try:
            keyset = self._verifier.keyset
        except identity.IdentityError:
            raise Unavailable("LS Login's keys could not be found") from None
        try:
            return passports.verify(id_token, keyset, issuer=self.issuer,
                                    audience=self.client_id)
        except passports.PassportError as failure:
            cause = failure.__cause__
            if isinstance(cause, (OSError, ValueError)) and not isinstance(
                    cause, jwt.PyJWTError):
                raise Unavailable(f"LS Login's keys: {type(cause).__name__}") from None
            raise TokenRejected("id_token_invalid") from None

    def _userinfo(self, access_token):
        url = self._endpoint("userinfo_endpoint")
        fetch = self._userinfo_fetch or passports._fetch_authorised_json
        try:
            document = fetch(url, access_token)
        except urllib.error.HTTPError as failure:
            if failure.code in (401, 403):
                raise TokenRejected("invalid_token") from None
            raise Unavailable(f"LS Login UserInfo: {failure.code}") from None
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
        return self.member(access_token)[1]


def _rotation(body, refresh_token):
    access, id_token, expires_in = (body.get("access_token"), body.get("id_token"),
                                    body.get("expires_in"))
    return Rotation(refresh_token=refresh_token,
                    access_token=access if isinstance(access, str) and access else None,
                    id_token=id_token if isinstance(id_token, str) else None,
                    expires_in=expires_in if isinstance(expires_in, int) else None)
