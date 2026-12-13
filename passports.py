"""GA4GH Passports and visas: validating them, and refusing to guess (#22, F3).

auth.py says a provider's job is narrow -- given a request, either it names a
caller or it refuses -- and that returning roles nobody consults would be worse
than the gap. This keeps to that. A visa here is a condition of being let in at
all, not an authorisation model: if the deployment requires one and the caller
does not have it, the caller is not authenticated. What a named caller may then
do is still undecided, and still deliberately so.

## The mistake this is written around

A passport is an access token carrying a `ga4gh_passport_v1` claim, and that
claim is a list of **visas, each of which is itself a signed JWT** -- frequently
signed by somebody other than whoever issued the access token. That is the whole
point of the design: a broker authenticates you, and a data controller
independently asserts what you may see.

Which means verifying the access token tells you **nothing** about its visas. A
valid token from a broker you trust can carry a visa minted by anyone at all,
including the caller. Every visa is therefore verified on its own, against its
own issuer's keys, and only from issuers the deployment named in advance.

Without that allowlist the feature is worse than absent: anybody can stand up an
issuer, mint themselves a ControlledAccessGrants visa for any dataset, and be
let in by a system that believes it is checking credentials.

## The other mistake

`algorithms` is always passed explicitly. A JWT names its own algorithm in a
header the attacker controls, so a verifier that trusts that header can be told
`none`, or told to treat an RSA *public* key as an HMAC secret -- which is
public, which means anyone can sign. Nothing here ever lets a token choose.
"""

import json
import os
import threading
import time
import urllib.parse
import urllib.request

import jwt
from jwt import PyJWKSet

# Asymmetric only, and named rather than defaulted. Every algorithm here
# verifies with a key that is safe to publish; an HMAC family in this list would
# mean the verification key is also a signing key.
ALGORITHMS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256",
              "PS384", "PS512")

# Which kind of key verifies each family of algorithm above.
_KEY_TYPE_OF = {"RS": "RSA", "PS": "RSA", "ES": "EC"}

VISA_CLAIM = "ga4gh_visa_v1"
PASSPORT_CLAIM = "ga4gh_passport_v1"

# Clock skew tolerated on exp/nbf/iat. Small: this is the amount by which an
# expired credential is still accepted, and a generous value here is a quiet
# extension of every token's lifetime.
LEEWAY_SECONDS = 30

# How long a fetched key set is reused, and how often an unknown `kid` may force
# a refetch. The second is the one that matters: without it, a stream of tokens
# carrying invented kids turns every request into an outbound fetch, and the
# identity provider absorbs a denial of service aimed at this service.
CACHE_SECONDS = 300
REFETCH_INTERVAL_SECONDS = 30

# How many visas a passport may carry before it is refused outright. Every visa
# from a trusted issuer costs a signature verification, and nothing else bounds
# how many a caller can send -- two thousand cost about a quarter of a second of
# CPU, which an authenticated caller could repeat.
#
# Refused rather than truncated. Silently examining the first N would mean a
# legitimate passport whose relevant visa sits past the cut is denied for a
# reason nobody can see, and a wrong answer that looks like a right one is worse
# than an error. The number is generous because a researcher may hold one visa
# per dataset.
MAX_VISAS = 128


class PassportError(Exception):
    """A passport or visa could not be accepted."""


class KeySet:
    """Somebody's public keys, fetched once and reused.

    Thread-safe because the provider is called from whatever request thread
    happens to arrive, and two of them missing the cache at the same moment must
    not become two fetches and a torn dictionary.
    """

    def __init__(self, url, fetch=None, cache_seconds=CACHE_SECONDS,
                 refetch_interval=REFETCH_INTERVAL_SECONDS):
        self.url = url
        self._fetch = fetch or _fetch_json
        self._cache_seconds = cache_seconds
        self._refetch_interval = refetch_interval
        self._lock = threading.Lock()
        self._keys = None
        self._fetched_at = 0.0
        self._last_attempt = None
        self._last_error = None

    def _load(self):
        document = self._fetch(self.url)
        try:
            key_set = PyJWKSet.from_dict(document)
        except Exception as exc:
            raise PassportError(f"{self.url} is not a usable JWKS: {exc}") from exc
        return {key.key_id: key for key in key_set.keys if key.key_id}

    def key_for(self, kid):
        """The key with this id, fetching if it is not already held.

        An unknown kid is a legitimate event -- issuers rotate -- and also
        exactly what a forged token looks like. Both are handled the same way and
        at most once every refetch interval, so rotation is picked up without a
        forged kid being a free outbound request.
        """
        if not kid:
            raise PassportError("the token names no key id, so no key can be chosen")

        now = time.monotonic()
        with self._lock:
            fresh = self._keys is not None and (now - self._fetched_at) < self._cache_seconds
            if fresh and kid in self._keys:
                return self._keys[kid]

            if not fresh or kid not in (self._keys or {}):
                if self._last_attempt is not None and (now - self._last_attempt) < self._refetch_interval:
                    if kid in (self._keys or {}):
                        return self._keys[kid]
                    if self._last_error is not None:
                        # The keys could not be fetched last time, and are not asked
                        # for again yet. That is still an outage, not a bad token, so
                        # the failure says what the fetch said, as it did then.
                        failed = self._last_error
                        raise PassportError(
                            f"no key {kid!r}: the last fetch of {self.url} failed, "
                            f"and it is not tried again yet"
                        ) from (failed.__cause__ if isinstance(failed, PassportError)
                                else failed)
                    raise PassportError(
                        f"no key {kid!r} at {self.url}, and it was checked "
                        f"recently enough that this is not being asked again"
                    )
                self._last_attempt = now
                try:
                    self._keys = self._load()
                except Exception as failure:
                    self._last_error = failure
                    raise
                self._last_error = None
                self._fetched_at = time.monotonic()

            try:
                return self._keys[kid]
            except KeyError:
                raise PassportError(f"no key {kid!r} at {self.url}") from None


def _fetch_json(url):
    if not url.startswith("https://"):
        # Keys fetched over plain HTTP can be replaced in transit, and a key
        # that can be replaced is not a key.
        raise PassportError(f"refusing to fetch keys over an insecure URL: {url}")
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read())


def discover(issuer, fetch=None):
    """An issuer's OIDC discovery document, checked to be one."""
    fetch = fetch or _fetch_json
    base = issuer.rstrip("/")
    document = fetch(f"{base}/.well-known/openid-configuration")
    # Checked rather than assumed to be an object. A captive portal or a proxy
    # answering with a JSON string reached .get on a str and raised
    # AttributeError, which nothing catches on the way out, so it arrived as a
    # 500 rather than as a refusal.
    if not isinstance(document, dict):
        raise PassportError(
            f"{issuer} answered its discovery request with "
            f"{type(document).__name__}, not an object"
        )
    return document


# The port each scheme implies, so a broker that writes it in one place and
# omits it in the other is not refused for saying the same thing twice over.
DEFAULT_PORTS = {"https": 443, "http": 80}


def _host_of(url):
    """Host and port, with a redundant default port removed.

    Comparing netloc directly made https://b.test:443/oidc and
    https://b.test/oidc/jwk look like different hosts, which is a conformant
    broker refused over punctuation.
    """
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    port = parsed.port
    if port is None or port == DEFAULT_PORTS.get(parsed.scheme.lower()):
        return host
    return f"{host}:{port}"


def _same_host_as(issuer, url, what):
    """Refuse an endpoint the issuer's own document points elsewhere.

    Both endpoints are taken from a document and then trusted completely, and
    neither was checked. A jwks_uri on another host is the worse of the two:
    keys fetched from there validate tokens, so anything able to influence that
    document -- a misconfiguration, a stale copy, a compromised broker -- turns
    into a full authentication bypass. A userinfo_endpoint on another host sends
    every caller's access token to whoever is listening.

    Same host as the issuer is what a conformant broker publishes; LS AAI serves
    both from login.aai.lifescience-ri.eu. A deployment that genuinely splits
    them sets BIOCHEF_PASSPORT_JWKS_URL or BIOCHEF_PASSPORT_USERINFO_URL and
    says so out loud.
    """
    issuer_host = _host_of(issuer)
    url_host = _host_of(url)
    if not url_host or url_host != issuer_host:
        raise PassportError(
            f"{issuer} publishes a {what} at {url_host or 'no host'}, which is "
            f"not its own host. Set the endpoint explicitly if that is intended."
        )
    return url


def userinfo_url_for(issuer, fetch=None):
    """Where an issuer's UserInfo endpoint is.

    This is where a Passport actually lives. The AAI profile is explicit that
    "access tokens MUST NOT contain GA4GH Claims directly", so a downstream
    service holding a passport-scoped access token calls back to the broker to
    exchange it for the visas. Reading them out of the token, which is what this
    did first, finds nothing at a conformant broker.
    """
    url = discover(issuer, fetch).get("userinfo_endpoint")
    if not url or not isinstance(url, str):
        raise PassportError(f"{issuer} publishes no usable userinfo_endpoint")
    return _same_host_as(issuer, url, "userinfo_endpoint")


def fetch_passport(userinfo_url, access_token, fetch=None):
    """The visas a broker will hand over for this access token.

    Not cached. A passport is a statement about what the holder may see right
    now, and the whole point of the visa having its own expiry is that it can
    stop being true between one request and the next.
    """
    fetch = fetch or _fetch_authorised_json
    document = fetch(userinfo_url, access_token)
    if not isinstance(document, dict):
        raise PassportError(
            f"{userinfo_url} answered with {type(document).__name__}, "
            f"not an object"
        )
    return raw_visas(document)


class _UserInfoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Keep bearer credentials at their configured origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (urllib.parse.urlparse(req.full_url).scheme != urllib.parse.urlparse(newurl).scheme
                or _host_of(req.full_url) != _host_of(newurl)):
            raise PassportError("refusing to redirect a token to another origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_authorised_json(url, access_token):
    if not url.startswith("https://"):
        raise PassportError(f"refusing to send a token over an insecure URL: {url}")
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {access_token}",
                      "Accept": "application/json"})
    opener = urllib.request.build_opener(_UserInfoRedirectHandler())
    with opener.open(request, timeout=10) as response:
        return json.loads(response.read())


def configured_jwks():
    """BIOCHEF_PASSPORT_VISA_JWKS: `issuer=url,...`, keys for issuers without discovery.

    REMS signs visas but publishes no discovery document, only its keys at
    /api/jwk. The issuer must match a visa's `iss` exactly. A visa's own `jku`
    header is never used: anyone can point it at keys they hold.
    """
    mapping = {}
    for entry in (os.getenv("BIOCHEF_PASSPORT_VISA_JWKS") or "").split(","):
        if not entry.strip():
            continue
        issuer, sep, url = (part.strip() for part in entry.partition("="))
        if not sep or not issuer or not url.startswith("https://"):
            raise ValueError("BIOCHEF_PASSPORT_VISA_JWKS entries are issuer=https://url, "
                             f"not {entry.strip()!r}")
        mapping[issuer] = url
    return mapping


def jwks_url_for(issuer, fetch=None):
    """Where an issuer's keys are: BIOCHEF_PASSPORT_VISA_JWKS, else its discovery document.

    Read from the issuer's own discovery document rather than assembled by
    convention, because the conventional path is right for most providers and
    silently wrong for the rest -- and "silently wrong" here means refusing every
    valid token.
    """
    configured = configured_jwks().get(issuer)
    if configured:
        return configured
    url = discover(issuer, fetch).get("jwks_uri")
    if not url or not isinstance(url, str):
        raise PassportError(f"{issuer} publishes no usable jwks_uri")
    return _same_host_as(issuer, url, "jwks_uri")


def verify(token, keyset, *, issuer, audience=None):
    """One JWT, checked against one key set. Returns its claims.

    `audience` may be None, meaning the token is not required to name one. That
    is a real configuration for issuers that mint audience-less tokens and a bad
    default for everyone else, because without the check a token the same issuer
    minted for a DIFFERENT service can be replayed here. auth.py therefore makes
    it a required setting with `any` as the written-out opt-out -- an earlier
    version of this docstring claimed that and it was not true, which is exactly
    the sort of thing a comment can assert and a reader will believe.
    """
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise PassportError(f"not a usable token: {exc}") from exc

    try:
        key = keyset.key_for(header.get("kid"))
    except PassportError:
        raise
    except (OSError, ValueError) as exc:
        # What the key fetch legitimately throws: OSError for a reset
        # connection, a DNS failure or a timeout, ValueError for a proxy
        # answering HTML where JSON was expected. Those become a refusal rather
        # than escaping as a 500 -- it refuses either way, so this is about the
        # shape of the answer, but an outage at the identity provider should
        # read as "not authenticated" and not as this service having crashed.
        #
        # NOT `except Exception`, which is what this said first. A TypeError or
        # an AttributeError from our own code would have been turned into a
        # routine-looking 401, which is the most effective way to hide a bug
        # that exists.
        raise PassportError(f"the issuer's keys could not be fetched: {exc}") from exc
    # The header's algorithm has to be one this kind of key verifies. PyJWT
    # raises a TypeError otherwise, which is not a PyJWTError and would leave
    # here as a crash instead of a refusal.
    if _KEY_TYPE_OF.get(str(header.get("alg"))[:2]) != key.key_type:
        raise PassportError("token rejected: its algorithm does not fit its key")
    options = {"require": ["exp", "iss"], "verify_aud": audience is not None}
    try:
        return jwt.decode(
            token,
            key.key,
            # Never header.get("alg"). The header is the attacker's to write.
            algorithms=list(ALGORITHMS),
            issuer=issuer,
            audience=audience,
            leeway=LEEWAY_SECONDS,
            options=options,
        )
    except jwt.PyJWTError as exc:
        raise PassportError(f"token rejected: {exc}") from exc


def raw_visas(claims):
    """The visa JWTs a passport carries, unverified.

    Named `raw` because that is what they are at this point: strings out of a
    UserInfo response, signed by whoever, and worth exactly nothing until each
    has been verified on its own.
    """
    carried = claims.get(PASSPORT_CLAIM) or []
    if not isinstance(carried, list):
        raise PassportError(f"{PASSPORT_CLAIM} is not a list")
    if len(carried) > MAX_VISAS:
        raise PassportError(
            f"the passport carries {len(carried)} visas and the limit is "
            f"{MAX_VISAS}"
        )
    return [entry for entry in carried if isinstance(entry, str)]


def verify_visas(tokens, *, trusted_issuers, keyset_for):
    """Every visa that verifies against an issuer this deployment trusts.

    A visa from an untrusted issuer is dropped rather than refused: a passport
    legitimately carries visas for datasets this service knows nothing about,
    and refusing the whole request because one of them came from elsewhere would
    make a caller's unrelated affiliations break their access here.

    A visa that fails to VERIFY against an issuer we do trust is also dropped,
    not fatal, for the same reason -- but the two are different events and the
    caller of this function is told which is which.
    """
    accepted, rejected = [], []
    for token in tokens:
        try:
            issuer = (jwt.decode(token, options={"verify_signature": False})
                      .get("iss"))
        except jwt.PyJWTError as exc:
            rejected.append(("unreadable", str(exc)))
            continue

        if not isinstance(issuer, str):
            rejected.append(("malformed", "issuer must be a string"))
            continue

        if issuer not in trusted_issuers:
            # Not an error. This is the ordinary case for a passport carrying
            # visas that concern other institutions entirely.
            rejected.append(("untrusted-issuer", issuer))
            continue

        try:
            claims = verify(token, keyset_for(issuer), issuer=issuer)
        except PassportError as exc:
            rejected.append(("invalid", f"{issuer}: {exc}"))
            continue

        visa = claims.get(VISA_CLAIM)
        if not isinstance(visa, dict) or not visa.get("type"):
            rejected.append(("malformed", issuer))
            continue
        accepted.append({**visa, "iss": issuer, "sub": claims.get("sub")})
    return accepted, rejected


def satisfies(visas, required_type, required_value=None):
    """Whether the accepted visas include the one the deployment demands.

    The value is compared exactly. A prefix or substring match would let a visa
    for `https://example.org/datasets/1-public` satisfy a requirement for
    `https://example.org/datasets/1`, which is the kind of near-miss that is
    invisible in a log and obvious in an incident report.
    """
    if not required_type:
        return True
    for visa in visas:
        if visa.get("type") != required_type:
            continue
        if required_value is None or visa.get("value") == required_value:
            return True
    return False
