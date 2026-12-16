"""A request's life on this node: received, checked, recorded (section 6.3)."""

import base64
import binascii
import json
import os
import re
from urllib.parse import unquote

import audit
import passports
from node import datasets, decisions, verify as checks
from store import repo
from node.verify import Outcome
from store.states import Action, RefusalCode, SubjectType, Verdict

AGENT_USER = "agent"
"""Who a refusal is recorded under: the checks made it, not a person."""

TOKEN_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
"""A request's token_digest: the SHA-256 of the sealed token's ciphertext bytes."""

MAX_REQUEST_ID_CHARS = 128
REQUEST_ID = re.compile(rf"\A[A-Za-z0-9_-]{{1,{MAX_REQUEST_ID_CHARS}}}\Z")
"""A request_id: a primary key here, in audit lines, logs, outbox file names and the
coordinator's paths: only characters safe in all of them, and no longer than a task_id."""

SEALED_ENC = "age-x25519"
MAX_SEALED_TOKEN_CHARS = 16_384
"""The coordinator's limit on a sealed token's base64 ciphertext (biochef-coordinator)."""

EVENT_CHECKED = "node.request.checked"
EVENT_HELD = "node.request.held"
EVENT_RUN_NOT_STARTED = "node.request.run_not_started"


class RequestError(Exception):
    """A document that is not a request at all."""


class VisaCheck:
    """Whether a member's visas allow the named datasets (check 10).

    Every request is checked, so a node cannot run without saying which visa it
    requires, whom it trusts to issue one and how old one may be. A dataset needs
    a visa of the required type, from a trusted issuer, whose value is exactly the
    visa value of the dataset's binding, that belongs to the member and is no
    older than the limit. A binding with no visa value matches no visa.

    A visa belongs to the member when its subject is the member's LS AAI id, or
    when a LinkedIdentities visa of the member, from a trusted issuer and itself
    within the limit, names the visa's subject and issuer. Without this, any
    valid visa for the dataset would pass: a visa is a statement about a person,
    and one issued to somebody else proves nothing about this one.

    The age counts from the visa's `asserted` time. A visa that does not say when
    it was asserted cannot be shown to be within the limit, so it does not count,
    and neither does one asserted more than `passports.LEEWAY_SECONDS` ahead of now.
    """

    LINKED = "LinkedIdentities"

    def __init__(self, required_type, trusted_issuers, max_age, keyset_for=None):
        if not required_type:
            raise ValueError("BIOCHEF_PASSPORT_REQUIRE_VISA is not set: every "
                             "request is checked for a visa of that type")
        if not trusted_issuers:
            raise ValueError("BIOCHEF_PASSPORT_VISA_ISSUERS is empty: no visa "
                             "could ever count")
        if (not isinstance(max_age, int) or isinstance(max_age, bool)
                or max_age <= 0):
            raise ValueError("BIOCHEF_PASSPORT_VISA_MAX_AGE must be a positive "
                             "number of seconds")
        self.required_type = required_type
        self.trusted_issuers = frozenset(trusted_issuers)
        self.max_age = max_age
        self.keyset_for = keyset_for or self._keyset
        self._keysets = {}

    @classmethod
    def from_settings(cls):
        issuers = os.getenv("BIOCHEF_PASSPORT_VISA_ISSUERS") or ""
        max_age = (os.getenv("BIOCHEF_PASSPORT_VISA_MAX_AGE") or "").strip()
        try:
            seconds = int(max_age)
        except ValueError:
            raise ValueError("BIOCHEF_PASSPORT_VISA_MAX_AGE must be a positive "
                             "number of seconds; there is no default, because "
                             "it is the data access committee's to set") from None
        passports.configured_jwks()  # a malformed BIOCHEF_PASSPORT_VISA_JWKS fails here
        return cls((os.getenv("BIOCHEF_PASSPORT_REQUIRE_VISA") or "").strip() or None,
                   [item.strip() for item in issuers.split(",") if item.strip()],
                   seconds)

    def _keyset(self, issuer):
        if issuer not in self._keysets:
            self._keysets[issuer] = passports.KeySet(passports.jwks_url_for(issuer))
        return self._keysets[issuer]

    def _fresh(self, visa, now):
        asserted = visa.get("asserted")
        if not isinstance(asserted, int) or isinstance(asserted, bool):
            return False
        age = now.timestamp() - asserted
        # A visa asserted in the future has a negative age, so a trusted issuer
        # with a wrong clock would sidestep the maximum age entirely. The same
        # skew passports.py allows on exp/nbf/iat is allowed here, and no more.
        return -passports.LEEWAY_SECONDS <= age <= self.max_age

    def _linked(self, visas, ls_aai_id):
        """The (subject, issuer) pairs the member's LinkedIdentities visas name."""
        pairs = set()
        for visa in visas:
            if visa.get("type") != self.LINKED or visa.get("sub") != ls_aai_id:
                continue
            value = visa.get("value")
            if not isinstance(value, str):
                continue
            for entry in value.split(";"):
                subject, _, issuer = entry.partition(",")
                if subject and issuer:
                    pairs.add((unquote(subject), unquote(issuer)))
        return pairs

    def allow(self, tokens, ls_aai_id, values, now):
        """`values`: the visa value of each dataset, None for one that has none."""
        if not isinstance(tokens, list) or ls_aai_id is None or None in values:
            return False
        accepted, _ = passports.verify_visas(
            [token for token in tokens if isinstance(token, str)],
            trusted_issuers=self.trusted_issuers, keyset_for=self.keyset_for)
        fresh = [visa for visa in accepted if self._fresh(visa, now)]
        linked = self._linked(fresh, ls_aai_id)
        own = [visa for visa in fresh
               if visa.get("sub") == ls_aai_id
               or (visa.get("sub"), visa.get("iss")) in linked]
        return all(passports.satisfies(own, self.required_type, value)
                   for value in values)


def _fields(raw):
    try:
        job = json.loads(raw)["job_request"]
        fields = {
            "request_id": job["request_id"], "study_id": job["study_id"],
            "study_version": job["study_version"], "study_digest": job["study_digest"],
            "workflow_digest": job["workflow_digest"], "member": job["member"],
            "node": job["node"], "datasets": job["datasets"],
            "not_after": checks.parse_time(job["not_after"]),
            "payload_digest": job["payload_digest"],
            # Signed by the member: which sealed token is theirs (SPEC 6.8). None on
            # a request for a node that takes no token.
            "token_digest": job.get("token_digest")}
    except (ValueError, KeyError, TypeError, AttributeError) as failure:
        raise RequestError(f"not a signed request: {type(failure).__name__}") from None
    request_id = fields["request_id"]
    if not (isinstance(request_id, str) and REQUEST_ID.fullmatch(request_id)):
        raise RequestError("not a signed request: the request_id is not 1 to "
                           f"{MAX_REQUEST_ID_CHARS} ASCII letters, digits, _ or -")
    digest = fields["token_digest"]
    if digest is not None and not (isinstance(digest, str) and TOKEN_DIGEST.fullmatch(digest)):
        raise RequestError("not a signed request: token_digest is not a sha256 digest")
    return fields


def split(document):
    """(raw, sealed) of a request as the coordinator relays it.

    `raw` is the signed request ({job_request, signature, payload}) as RFC 8785
    bytes, the form its signature covers; `sealed` is the age ciphertext of the
    member's access token beside it, for this node only, or None. The sealed token
    is not signed: the request's token_digest names it, and check 10 compares them.
    """
    if not isinstance(document, dict):
        raise RequestError("not a signed request: not an object")
    beside = document.get("sealed_token")
    signed = {key: value for key, value in document.items() if key != "sealed_token"}
    try:
        raw = decisions.canonical(signed)
    except decisions.DecisionError:
        raise RequestError("not a signed request: not canonical JSON") from None
    if beside is None:
        return raw, None
    if not isinstance(beside, dict) or beside.get("enc") != SEALED_ENC:
        raise RequestError(f"the sealed token is not {SEALED_ENC}")
    text = beside.get("ciphertext")
    if not isinstance(text, str) or not text or len(text) > MAX_SEALED_TOKEN_CHARS:
        raise RequestError("the sealed token's ciphertext is missing or too long")
    try:
        return raw, base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise RequestError("the sealed token is not base64") from None


def receive(session, raw, now=None, *, sealed_token=None):
    """Keep a signed request as received, before any check, with its sealed token."""
    return repo.add_request(session, **_fields(raw), raw=raw, sealed_token=sealed_token,
                            now=now)


def deliver(session, keys, raw, *, node, visas, sealed_token=None, now=None):
    """Everything one delivery from the coordinator gets. Returns the Result.

    A new request_id is received and checked. One already here is a repeat: its
    stored verdict stays as it is, and the delivery gets what check 7 says.
    """
    now = now or repo.utcnow()
    fields = _fields(raw)
    seen = repo.find_request(session, fields["request_id"])
    if repo.site_list_expired(session, now):
        # The node trusts its site list no longer (7.4). A new request is kept,
        # unchecked, and is checked on the first delivery after a current list.
        decisions.require_a_trail()
        if seen is None:
            receive(session, raw, now=now, sealed_token=sealed_token)
        audit.record(EVENT_HELD, request_id=fields["request_id"],
                     study_id=fields["study_id"],
                     study_version=fields["study_version"],
                     member=fields["member"], reason="site list expired")
        return checks.Result(Outcome.HELD)
    if seen is None:
        receive(session, raw, now=now, sealed_token=sealed_token)
        return check(session, keys, fields["request_id"], node=node, visas=visas,
                     now=now)
    if seen.verdict is None:
        # Received and never checked, as when the process stopped in between.
        check(session, keys, seen.request_id, node=node, visas=visas, now=now)
    return repeat(session, keys, raw, node=node, visas=visas, now=now)


def repeat(session, keys, raw, *, node, visas, now=None):
    """A delivery of a request_id already checked here.

    Only the same signed request counts as a repeat. Anything else under the id is
    not stored: a replay is refused with a signed decision, since the member did
    sign it, and a delivery that fails an earlier check is only audited.
    """
    now = now or repo.utcnow()
    decisions.require_a_trail()
    delivery = repo.request_as_delivered(**_fields(raw), raw=raw, now=now)
    result = checks.verify(delivery, session, keys, now, node=node, visas=visas)
    code = result.failed_check.value if result.failed_check else None
    if result.repeat_of is not None:
        repo.note_repeat(session, delivery.request_id, now)
    audit.record(EVENT_CHECKED, request_id=delivery.request_id,
                 study_id=delivery.study_id, study_version=delivery.study_version,
                 member=delivery.member, verdict=result.outcome.value,
                 failed_check=code, repeat=True,
                 repeat_of=result.repeat_of)
    if result.failed_check is RefusalCode.REPLAY:
        decisions.decide(session, keys, node=node, subject_type=SubjectType.REQUEST,
                         subject_id=delivery.request_id, action=Action.REFUSE,
                         user=AGENT_USER, at=now, reason=code)
    return result


def _bindings(session, request):
    """{dataset: hash of the binding stored now, or None}, for each dataset named.

    The hash is the one the binding's decisions sign, so a checked request can be
    matched to the binding it was checked against even after that binding moved.
    """
    named = request.datasets if isinstance(request.datasets, list) else []
    hashes = {}
    for dataset in named:
        if not isinstance(dataset, str):
            continue
        row = repo.dataset_binding(session, dataset)
        hashes[dataset] = (None if row is None
                           else datasets.binding_hash(row.location, row.visa_value,
                                                      row.type))
    return hashes


def check(session, keys, request_id, *, node, visas, inputs=None, now=None):
    """Check a request and record the verdict, once. Returns the Result, or None.

    An accepted payload comes back to the caller and is stored nowhere, because it
    holds the member's visas and the run's parameters.
    """
    now = now or repo.utcnow()
    decisions.require_a_trail()
    request = repo.get_request(session, request_id)
    if request.verdict is not None:
        return None
    result = checks.verify(request, session, keys, now, node=node, visas=visas,
                           inputs=inputs)
    bindings = _bindings(session, request)
    code = result.failed_check.value if result.failed_check else None
    repo.set_verdict(session, request_id, Verdict(result.outcome.value),
                     failed_check=code, run_id=result.run_id)
    audit.record(EVENT_CHECKED, request_id=request_id, study_id=request.study_id,
                 study_version=request.study_version, member=request.member,
                 verdict=result.outcome.value, failed_check=code, bindings=bindings)
    if result.outcome is Outcome.REFUSED:
        decisions.decide(session, keys, node=node, subject_type=SubjectType.REQUEST,
                         subject_id=request_id, action=Action.REFUSE,
                         user=AGENT_USER, at=now, reason=code)
    return result
