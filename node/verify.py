"""The eleven checks of a request, in the order of section 6.3.

`verify` reads and decides, and changes nothing: recording the result is
node/requests.py. The first failure stops the rest, so what it returns says how
far a request got.

The agent API of the coordinator does not exist yet. These follow the models in
ieeta-pt/biochef-coordinator#6, which fix the fields but not three details, and
each is an assumption here until the API settles it:

- the member signs the RFC 8785 form of `job_request`, and `sig` is the raw r and
  s in base64url;
- `payload_digest` is over the decrypted bytes;
- the payload is JSON with `visas`, a list of JWTs, and `workflow`, whose digest
  is over its RFC 8785 form.

Check 7 is about the request_id, which the member signs. The same request_id
delivered again joins the run when the first was accepted and gets the same
refusal when it was refused, whatever has changed since: a refused request is
sent again under a new request_id. A new request_id is a new request, even with
the same payload. The same request_id on a different signed request is a replay.
Check 6 comes first, so `not_after` is how long a request_id is held to this.

Check 1 has a second half. The approved version decides what runs, but who may
sign is decided by the newest version the node holds that its approved proposer
key signed (node/membership.py), whatever its state. A request of a member whose
signing key or result key that version no longer lists is refused as
`key_not_listed`.

Check 3 has a second half too. A request under an approved version whose
`ends_at` has passed is refused as `study_ended`, whenever it arrived. A run
already accepted is not touched: it finishes, and its result leaves when the
node's manager releases it. In `own`, a run still fetching files from the
archive at that moment fails, because the member's token is given back at
`ends_at` (node/tokens.py).
"""

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

import pyrage
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from node import age, decisions, membership
from store import repo
from store.states import RefusalCode, Verdict, VersionState


class Outcome(str, Enum):
    """What a delivery gets. Only a new request's verdict is stored."""
    ACCEPTED = Verdict.ACCEPTED.value
    REFUSED = Verdict.REFUSED.value
    JOINED = "joined"
    HELD = "held"
    """Received and left unchecked: the site list has expired (7.4)."""


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    failed_check: Optional[RefusalCode] = None
    repeat_of: Optional[str] = None
    """Set when this is the same request again, joined or refused as before."""
    run_id: Optional[str] = None
    payload: Any = None
    """Only on acceptance, in memory, for starting the run. Never stored."""


def _refused(code):
    return Result(Outcome.REFUSED, failed_check=code)


def _document(request):
    try:
        document = json.loads(request.raw)
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


def _b64url(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _public_key(jwk):
    x = int.from_bytes(_b64url(jwk["x"]), "big")
    y = int.from_bytes(_b64url(jwk["y"]), "big")
    return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()


def _signed_by_member(document, request, session):
    """Check 1. A version this node does not hold cannot vouch for anyone.

    Nor can keys nobody tied to the member yet: one whose binding token expired
    signs nothing here until they are verified.
    """
    version = repo.study_version_named(session, request.study_id,
                                       request.study_version)
    if version is None or document is None:
        return False
    key = next((row for row in repo.member_keys(session, version.id)
                if row.member == request.member), None)
    if key is None or not key.identity_verified or "job_request" not in document:
        return False
    return es256_valid(key.signing_key, document.get("signature"),
                       document["job_request"])


def _key_still_listed(request, session):
    """Check 1, second half. A request under the approved version, whose signature
    passed, is still refused when the version that decides who is in the study is
    a newer one that no longer lists the member with that key, or lists another
    result key for them: nothing is sealed to a key it dropped (node/egress.py),
    so the request would run for a result that cannot leave.

    A request naming any other version is left to check 3.
    """
    named = repo.study_version_named(session, request.study_id, request.study_version)
    if named is None or named.state != VersionState.APPROVED.value:
        return True
    deciding = membership.deciding_version(session, request.study_id)
    if deciding is None or deciding.id == named.id:
        return True
    key = next(row for row in repo.member_keys(session, named.id)
               if row.member == request.member)
    return membership.lists(session, deciding, request.member, key.signing_key,
                            key.result_key)


def es256_valid(jwk, signature, signed):
    """Whether `signature` ({alg: ES256, sig: r||s}) signs the RFC 8785 form of `signed`.

    The form coordinator#7 and #9 use for job requests, study versions and acceptances.
    """
    if not isinstance(signature, dict) or signature.get("alg") != "ES256":
        return False
    try:
        raw = _b64url(signature["sig"])
        if len(raw) != 64:
            return False
        der = encode_dss_signature(int.from_bytes(raw[:32], "big"),
                                   int.from_bytes(raw[32:], "big"))
        _public_key(jwk).verify(der, decisions.canonical(signed), ec.ECDSA(hashes.SHA256()))
    except (KeyError, TypeError, ValueError, binascii.Error, InvalidSignature,
            AttributeError, decisions.DecisionError):
        return False
    return True


def _study_approved(request, session):
    version = repo.study_version_named(session, request.study_id,
                                       request.study_version)
    return (version.state == VersionState.APPROVED.value
            and version.digest == request.study_digest)


def _study_not_ended(request, session, now):
    """Check 3, second half. An approved version whose `ends_at` has passed takes no
    more requests: from that moment the node refuses them, also one that arrived
    before and was not checked yet. A version with no `ends_at` never ends, unless
    whoever proposed the study signed an earlier end (node/intake.py).
    """
    version = repo.study_version_named(session, request.study_id,
                                       request.study_version)
    return not repo.study_ended(session, version, now)


def _workflow_approved(request, session):
    version = repo.study_version_named(session, request.study_id,
                                       request.study_version)
    return repo.approved_workflow(session, version.id,
                                  request.workflow_digest) is not None


def _datasets_in_study(request, session):
    """Check 5. A member of two studies holds visas for the datasets of both, so
    without this a request under one study could read the other's data under the
    first one's approval and output rules.

    The request must also name at least one dataset. A request to a node exists to
    use that node's data, and an empty list passed checks 5, 10 and 11 without a
    single visa being looked at.
    """
    version = repo.study_version_named(session, request.study_id,
                                       request.study_version)
    named = request.datasets
    return (isinstance(named, list) and len(named) > 0
            and isinstance(version.datasets, list)
            and all(dataset in version.datasets for dataset in named))


def _decrypted(document, request, keys):
    """Check 8: the payload as an object, or None."""
    try:
        payload = document["payload"]
        if payload["enc"] != "age-x25519":
            return None
        plain = age.decrypt(keys, base64.b64decode(payload["ciphertext"]))
    except (KeyError, TypeError, ValueError, binascii.Error, pyrage.DecryptError,
            pyrage.IdentityError):
        return None
    if "sha256:" + hashlib.sha256(plain).hexdigest() != request.payload_digest:
        return None
    try:
        decoded = json.loads(plain)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _workflow_digest(payload):
    """Check 9's recomputation. None when the workflow cannot be put in canonical form."""
    workflow = payload.get("workflow")
    if not isinstance(workflow, dict):
        return None
    try:
        return "sha256:" + hashlib.sha256(decisions.canonical(workflow)).hexdigest()
    except decisions.DecisionError:
        return None


def _member_id(request, session):
    version = repo.study_version_named(session, request.study_id,
                                       request.study_version)
    for row in repo.member_keys(session, version.id):
        if row.member == request.member:
            return row.ls_aai_id
    return None


def _signed_part(raw):
    try:
        return json.loads(raw)["job_request"]
    except (ValueError, KeyError, TypeError):
        return None


def _repeat(seen, document):
    """Check 7 for a request_id already here."""
    if seen.verdict is None:
        raise ValueError(f"{seen.request_id} has to be checked before its repeats")
    if _signed_part(seen.raw) != document.get("job_request"):
        return _refused(RefusalCode.REPLAY)
    if seen.verdict == Verdict.REFUSED.value:
        return Result(Outcome.REFUSED, failed_check=RefusalCode(seen.failed_check),
                      repeat_of=seen.request_id)
    return Result(Outcome.JOINED, repeat_of=seen.request_id, run_id=seen.run_id)


def _visa_values(request, session):
    """The visa value of each named dataset that is bound, None where it has none.

    An unbound dataset is left to check 11, which says what is wrong with it.
    """
    bindings = [repo.dataset_binding(session, dataset) for dataset in request.datasets]
    return [row.visa_value for row in bindings if row is not None]


def before_check_10(request, store, keys, now, *, node):
    """Checks 1 to 9 alone: (the refusal or the repeat, None), or (None, payload).

    Nothing here reaches out of the node, so a request that fails one of them
    never makes the node open the member's token, call LS Login or REMS, or
    exchange a token (node/request_path.py runs these first). `store` is a
    session, and is only read.
    """
    session = store
    document = _document(request)

    if not _signed_by_member(document, request, session):
        return _refused(RefusalCode.BAD_SIGNATURE), None
    if not _key_still_listed(request, session):
        return _refused(RefusalCode.KEY_NOT_LISTED), None
    if request.node != node:
        return _refused(RefusalCode.WRONG_NODE), None
    if not _study_approved(request, session):
        return _refused(RefusalCode.STUDY_NOT_APPROVED), None
    if not _study_not_ended(request, session, now):
        return _refused(RefusalCode.STUDY_ENDED), None
    if not _workflow_approved(request, session):
        return _refused(RefusalCode.WORKFLOW_NOT_APPROVED), None
    if not _datasets_in_study(request, session):
        return _refused(RefusalCode.DATASET_NOT_IN_STUDY), None
    if request.not_after <= now:
        return _refused(RefusalCode.EXPIRED), None

    seen = repo.find_request(session, request.request_id)
    if seen is not None and seen is not request:
        return _repeat(seen, document), None

    payload = _decrypted(document, request, keys)
    if payload is None:
        return _refused(RefusalCode.CANNOT_DECRYPT), None
    if _workflow_digest(payload) != request.workflow_digest:
        return _refused(RefusalCode.HASH_MISMATCH), None
    return None, payload


def verify(request, store, keys, now, *, node, visas, inputs=None):
    """The verdict on one request. `store` is a session, and is only read.

    `request` is the stored row of a new request, or the unstored delivery of one
    already here (repo.request_as_delivered), which check 7 tells apart.

    `inputs`, when given, is the rest of check 11: whether the bound datasets give
    the payload's workflow its inputs (node/request_path.py). Anything it cannot
    match is refused, never guessed.

    `visas` is check 10. When it does not allow the request, its `refusal`, if it
    has one, is the code; otherwise the code is visa_missing.
    """
    session = store
    early, payload = before_check_10(request, session, keys, now, node=node)
    if early is not None:
        return early
    if not visas.allow(payload.get("visas"), _member_id(request, session),
                       _visa_values(request, session), now):
        # Which of check 10's three refusals: what the caller found, or visa_missing.
        return _refused(getattr(visas, "refusal", None) or RefusalCode.VISA_MISSING)
    if any(repo.dataset_binding(session, dataset) is None
           for dataset in request.datasets):
        return _refused(RefusalCode.DATASET_NOT_BOUND)
    if inputs is not None and not inputs.match(payload.get("workflow")):
        return _refused(RefusalCode.DATASET_NOT_BOUND)
    return Result(Outcome.ACCEPTED, payload=payload)


def parse_time(text):
    moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("a time must say its zone")
    return moment.astimezone(timezone.utc)
