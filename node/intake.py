"""What a node receives, checked and stored, and the REMS side of it (SPEC.md, section 6.8).

`receive_*` take documents in the shapes of biochef-coordinator#9 and store them
in the caller's transaction. Nothing here does HTTP inside a transaction:
`Intake.advance`, run from the worker's tick, reads what is due, calls LS Login's
keys and REMS outside, then writes what it learned.

Inputs follow a provisional convention, matched by name in node/request_path.py:
anything it cannot match is refused. Mapping datasets to workflow inputs in the
payload is a coordinator follow-up.
"""

import hashlib
import json
import logging
import os
from datetime import timedelta

import audit
from node import age, identity, rems as rems_client
from node.decisions import canonical
from node.verify import es256_valid, parse_time
from store import db, repo
from store.models import StudyEnd

logger = logging.getLogger(__name__)

EVENT_APPLIED = "node.rems.applied"
EVENT_ENDED_EARLY = "node.study.ended_early"

REMS_POLL_SECONDS = 60
"""How often a filed application's state is read again: the tick runs every few seconds."""


class IntakeError(Exception):
    """A document this node does not store. Says why, never what it carried."""


def _object(raw, what):
    try:
        document = json.loads(raw)
    except ValueError:
        raise IntakeError(f"the {what} is not JSON") from None
    if not isinstance(document, dict):
        raise IntakeError(f"the {what} is not an object")
    return document


def _unsigned(document):
    return {key: value for key, value in document.items() if key != "signature"}


def _digest(document):
    return "sha256:" + hashlib.sha256(canonical(document)).hexdigest()


def study_digest(document):
    """A study version's digest: of its RFC 8785 form, without its signature."""
    return _digest(_unsigned(document))


def workflow_digest(document):
    return _digest(document)


MAX_ID_CHARS = 64
MAX_NODES = 64
MAX_LICENSES = 32
"""The coordinator's limits on an acceptance (biochef-coordinator models): a node
refuses one above them as the coordinator would."""


def _within_limits(document):
    member = document.get("member")
    if not isinstance(member, str) or not 0 < len(member) <= MAX_ID_CHARS:
        raise IntakeError("the acceptance's member is missing or too long")
    for field in ("licenses", "sealed_tokens"):
        per_node = document.get(field)
        if per_node is None:
            continue
        if not isinstance(per_node, dict) or len(per_node) > MAX_NODES:
            raise IntakeError(f"the acceptance's {field} name more than {MAX_NODES} nodes")
        if any(not isinstance(node, str) or len(node) > MAX_ID_CHARS for node in per_node):
            raise IntakeError(f"the acceptance's {field} name a node too long")
    for listed in (document.get("licenses") or {}).values():
        if not isinstance(listed, list) or len(listed) > MAX_LICENSES:
            raise IntakeError(f"the acceptance names more than {MAX_LICENSES} licenses "
                              "for a node")


def _time(text, what):
    try:
        return parse_time(text)
    except (TypeError, ValueError, AttributeError):
        raise IntakeError(f"{what} is not a time with its zone") from None


RESULTS_TO = "submitter"
"""The only result_recipients a node takes until `all_members` is settled: each
result is sealed to the member who asked for it, whatever the study says."""


def receive_study(session, raw, *, node, keys, now=None):
    """A study version, if its proposer signed it and it names this node's key."""
    document = _object(raw, "study version")
    digest = _digest(_unsigned(document))
    members = document.get("members")
    if not isinstance(members, list) or not members:
        raise IntakeError("the study version lists no members")
    if document.get("result_recipients", RESULTS_TO) != RESULTS_TO:
        raise IntakeError("result_recipients other than submitter is not supported yet: "
                          "each result goes to the member who asked for it")
    runners = {entry.get("member"): entry for entry in members
               if isinstance(entry, dict) and "signing_key" in entry}
    proposer = runners.get(document.get("proposer"))
    if proposer is None:
        raise IntakeError("the proposer is not a member who runs jobs")
    if not es256_valid(proposer.get("signing_key"), document.get("signature"),
                       _unsigned(document)):
        raise IntakeError("the proposer's signature does not verify")
    here = next((entry for entry in document.get("nodes") or []
                 if isinstance(entry, dict) and entry.get("node") == node), None)
    if here is None:
        raise IntakeError(f"the study version does not name {node}")
    if here.get("encryption_key") != age.fingerprint(age.recipient(keys)):
        raise IntakeError("the study version names another encryption key for this node")
    ends_at = _time(document.get("ends_at"), "ends_at")
    try:
        row = repo.add_study_version(
            session, study_id=document["study_id"], version=document["version"],
            digest=digest, raw=raw, goal=document["goal"], proposer=document["proposer"],
            members=[{"member": entry["member"], "runs_jobs": entry["member"] in runners}
                     for entry in members],
            nodes=document["nodes"], datasets=list(here.get("datasets") or []),
            output_rules=document["output_rules"],
            previous_digest=document.get("previous_digest"), ends_at=ends_at, now=now)
    except (KeyError, TypeError):
        raise IntakeError("the study version is missing a field") from None
    if not repo.member_keys(session, row.id):
        for entry in runners.values():
            repo.add_member_key(session, study_version_id=row.id, member=entry["member"],
                                ls_aai_id=entry["ls_aai_id"], signing_key=entry["signing_key"],
                                result_key=entry["result_key"],
                                binding_token=entry["binding_token"])
    return row


def receive_acceptance(session, raw, *, now=None):
    """A member's signed acceptance. None if an older one than held.

    It carries no token (SPEC 6.8): a node that needs the member's token gets it
    with each of their job requests.
    """
    document = _object(raw, "acceptance")
    _within_limits(document)
    version = repo.study_version_named(session, document.get("study_id"),
                                       document.get("version"))
    if version is None or version.digest != document.get("digest"):
        raise IntakeError("the acceptance is not of a study version held here")
    key = next((row for row in repo.member_keys(session, version.id)
                if row.member == document.get("member")), None)
    if key is None:
        raise IntakeError("the acceptance is not by a member who runs jobs")
    if not es256_valid(key.signing_key, document.get("signature"), _unsigned(document)):
        raise IntakeError("the member's signature on the acceptance does not verify")
    return repo.put_acceptance(session, study_version_id=version.id, member=key.member,
                               at=_time(document.get("at"), "at"), raw=raw, now=now)


STUDY_END = "biochef.study-end.v1"


def _signer(session, study_id, number):
    """The version whose proposer key signs an end: the approved one, else the newest
    held that the end reaches."""
    approved = repo.approved_version(session, study_id)
    if approved is not None:
        return approved
    return next((row for row in repo.study_versions(session, study_id)
                 if row.version <= number), None)


def receive_end(session, raw, *, now=None):
    """An end signed by whoever proposed the study. None if it changes nothing.

    It ends the version it names and every older one, from its `ends_at`: a newer
    version brings its own date, and approving it opens the study again.
    """
    document = _object(raw, "study end")
    study_id, number = document.get("study_id"), document.get("version")
    if document.get("schema") != STUDY_END:
        raise IntakeError("the study end is not a biochef.study-end.v1")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise IntakeError("the study end names no version")
    ends_at = _time(document.get("ends_at"), "ends_at")
    at = _time(document.get("at"), "at")
    version = _signer(session, study_id, number)
    if version is None:
        raise IntakeError("the study end is of a study this node does not hold")
    key = next((row for row in repo.member_keys(session, version.id)
                if row.member == version.proposer), None)
    if key is None or not es256_valid(key.signing_key, document.get("signature"),
                                      _unsigned(document)):
        raise IntakeError("the proposer's signature on the study end does not verify")
    named = repo.study_version_named(session, study_id, number)
    if named is not None and named.ends_at is not None and ends_at > named.ends_at:
        raise IntakeError("the study end is later than the version it names")
    held = session.get(StudyEnd, (study_id, number))
    if held is not None and held.ends_at < ends_at:
        raise IntakeError("a later end than the one held for this version is ignored")
    row = repo.put_study_end(session, study_id=study_id, version=number, ends_at=ends_at,
                             at=at, raw=raw, now=now)
    if row is not None:
        audit.record(EVENT_ENDED_EARLY, study_id=study_id, version=number,
                     ends_at=document["ends_at"])
    return row


def receive_workflow(session, raw, *, study_id, version, now=None):
    """A workflow added to a study version, by its digest."""
    workflow = _object(raw, "workflow")
    held = repo.study_version_named(session, study_id, version)
    if held is None:
        raise IntakeError("the workflow is for a study version not held here")
    steps = []
    for entry in workflow.get("nodes") or []:
        data = entry.get("data") if isinstance(entry, dict) else None
        if isinstance(data, dict) and isinstance(data.get("repo"), str):
            digest = data["repo"].partition("@")[2]
            steps.append({"id": entry.get("id"), "repo": data["repo"], "digest": digest,
                          "paramValues": data.get("paramValues") or {}})
    return repo.add_workflow_version(session, study_version_id=held.id,
                                     digest=_digest(workflow), raw=raw, steps=steps, now=now)


class Intake:
    """The tick's part: identity checks, then REMS applications and their state."""

    def __init__(self, bind, *, verifier=None, rems=None):
        self.bind = bind
        self.verifier = verifier
        self.rems = rems

    @classmethod
    def from_settings(cls, bind):
        """Identity checks with an LS Login issuer set, REMS with BIOCHEF_REMS_URL."""
        issuer = (os.getenv("BIOCHEF_LS_LOGIN_ISSUER") or "").strip()
        verifier = identity.Verifier.from_settings() if issuer else None
        return cls(bind, verifier=verifier, rems=rems_client.Client.from_settings())

    def advance(self, now=None):
        now = now or repo.utcnow()
        if self.verifier is not None:
            self._identities()
        if self.rems is not None:
            self._applications(now)

    def _identities(self):
        with db.reading(self.bind) as session:
            pending = repo.unchecked_member_keys(session)
        results = []
        for key in pending:
            try:
                results.append((key, identity.check_token(key, self.verifier), None))
            except identity.IdentityError as refused:
                if str(refused) == identity.NO_KEYS:
                    continue    # LS Login unreachable: tried again on the next tick
                results.append((key, None, str(refused)))
            except Exception:                                # noqa: BLE001
                # Not a refusal: this member stays unchecked, the others are written.
                logger.exception("the identity check of %s in study version %s failed",
                                 key.member, key.study_version_id)
        with db.writing(self.bind) as session:
            for key, claims, error in results:
                if claims is not None:
                    repo.mark_identity_verified(session, key.study_version_id, key.member,
                                                claims)
                else:
                    repo.mark_identity_failed(session, key.study_version_id, key.member,
                                              error)

    def _applications(self, now):
        with db.reading(self.bind) as session:
            due = []
            for row in repo.acceptances_for_rems(session):
                # Read again at most once a minute, and so is a failed attempt to file.
                if (row.rems_checked_at is not None
                        and now - row.rems_checked_at < timedelta(seconds=REMS_POLL_SECONDS)):
                    continue
                version = repo.get_study_version(session, row.study_version_id)
                key = next(k for k in repo.member_keys(session, version.id)
                           if k.member == row.member)
                values = [getattr(repo.dataset_binding(session, d), "visa_value", None)
                          for d in version.datasets]
                older = (repo.open_applications_before(session, version, row.member)
                         if row.rems_application_id is None else [])
                due.append((row.study_version_id, row.member, row.rems_application_id,
                            key, version, values, older))
        for version_id, member, app_id, key, version, values, older in due:
            try:
                if app_id is None:
                    # Filed only for a member whose identity checked out, and for
                    # datasets bound here with a visa value (the REMS resid). No
                    # token is needed: the node's REMS key applies in their name.
                    if not key.identity_verified or None in values:
                        continue
                    self.rems.ensure_user(key.ls_aai_id, key.display_name, None)
                    app_id = self.rems.apply(key.ls_aai_id, values, version.digest,
                                             dac_note(version, older), dac_view(version))
                    # Kept at once, so a failed read of its state below does not file
                    # or audit it again.
                    with db.writing(self.bind) as session:
                        repo.acceptance_of(session, version_id, member).rems_application_id = app_id
                    audit.record(EVENT_APPLIED, study_version_id=version_id, member=member,
                                 application_id=app_id)
                state = self.rems.state(key.ls_aai_id, app_id)
            except (rems_client.RemsError, rems_client.Unavailable):
                # Shown as not filed yet, or with its last known state; tried again later.
                with db.writing(self.bind) as session:
                    repo.acceptance_of(session, version_id, member).rems_checked_at = now
                continue
            with db.writing(self.bind) as session:
                row = repo.acceptance_of(session, version_id, member)
                row.rems_application_id, row.rems_state, row.rems_checked_at = (
                    app_id, state, now)


def dac_note(version, older):
    """The application's text after the study digest: what the DAC reads in REMS.

    The node never closes an application. The DAC closes the member's older ones
    when it approves this version, and ends the entitlement at the study's
    `ends_at` (SPEC.md, 6.8.3). `older` is what `repo.open_applications_before`
    found when the application was filed.
    """
    lines = [f"{version.study_id} v{version.version}: {version.goal[:200]}"]
    if version.ends_at is not None:
        lines.append(f"The study ends {version.ends_at:%Y-%m-%dT%H:%M:%SZ}: "
                     "set the entitlement's end to it when approving.")
    if older:
        listed = ", ".join(f"{app_id} (v{number}, {(state or 'state not read').rsplit('/')[-1]})"
                           for number, app_id, state in older)
        lines.append(f"Still open for this member: {listed}. "
                     "Close them when approving this one.")
    return "\n".join(lines)


def dac_view(version):
    """What the DAC reads in REMS: the study without members' tokens or keys.

    The binding tokens are credentials and the keys mean nothing to a person; the
    digest in the application's text field names the signed version they came from.
    """
    document = json.loads(version.raw)
    view = {"study_id": document.get("study_id"), "version": document.get("version"),
            "digest": version.digest, "goal": document.get("goal"),
            "proposer": document.get("proposer"),
            "members": [{"member": entry.get("member"), "ls_aai_id": entry.get("ls_aai_id"),
                         "runs_jobs": "signing_key" in entry}
                        for entry in document.get("members") or []],
            "nodes": [{"node": entry.get("node"), "datasets": entry.get("datasets")}
                      for entry in document.get("nodes") or []],
            "output_rules": document.get("output_rules"),
            "result_recipients": document.get("result_recipients"),
            "ends_at": document.get("ends_at")}
    return json.dumps(view, indent=2, sort_keys=True).encode()

