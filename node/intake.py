"""What a node receives, checked and stored, and the REMS side of it (SPEC.md, section 6.8).

`receive_*` take documents in the shapes of biochef-coordinator#9 and store them
in the caller's transaction. Nothing here does HTTP inside a transaction:
`Intake.advance`, run from the worker's tick, reads what is due, calls LS Login's
keys and REMS outside, then writes what it learned.

Inputs follow a provisional convention, matched by name in node/request_path.py:
anything it cannot match is refused. Mapping datasets to workflow inputs in the
payload is a coordinator follow-up.
"""

import base64
import hashlib
import json
from datetime import timedelta

import audit
from node import age, identity, rems as rems_client
from node.decisions import canonical
from node.verify import es256_valid, parse_time
from store import db, repo


EVENT_APPLIED = "node.rems.applied"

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


def receive_acceptance(session, raw, sealed, *, node, vault, now=None):
    """A member's acceptance and this node's sealed token. None if an older one."""
    document = _object(raw, "acceptance")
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
    expected = (document.get("sealed_tokens") or {}).get(node)
    if not isinstance(expected, str):
        raise IntakeError(f"the acceptance names no token for {node}")
    if version.ends_at is None:
        raise IntakeError("the study version has no ends_at")
    row = repo.put_acceptance(session, study_version_id=version.id, member=key.member,
                              at=_time(document.get("at"), "at"), raw=raw,
                              sealed_hash=expected, now=now)
    if row is None:
        return None
    try:
        vault.store_sealed(session, study_version_id=version.id, member=key.member,
                           ls_aai_id=key.ls_aai_id, sealed=sealed, expected_hash=expected,
                           ends_at=version.ends_at, now=now)
    except ValueError as refused:
        raise IntakeError(str(refused)) from None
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

    def __init__(self, bind, *, verifier=None, rems=None, vault=None):
        self.bind = bind
        self.verifier = verifier
        self.rems = rems
        self.vault = vault

    @classmethod
    def from_settings(cls, bind, vault):
        verifier = identity.Verifier.from_settings() if vault is not None else None
        return cls(bind, verifier=verifier, rems=rems_client.Client.from_settings(),
                   vault=vault)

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
                token = repo.current_token(session, version.id, row.member)
                values = [getattr(repo.dataset_binding(session, d), "visa_value", None)
                          for d in version.datasets]
                older = (repo.open_applications_before(session, version, row.member)
                         if row.rems_application_id is None else [])
                due.append((row.study_version_id, row.member, row.rems_application_id,
                            key, version, token, values, older))
        for version_id, member, app_id, key, version, token, values, older in due:
            try:
                if app_id is None:
                    # Filed only for a member whose identity and token checked out,
                    # and for datasets bound here with a visa value (the REMS resid).
                    if (not key.identity_verified or token is None
                            or token.state != "active" or None in values):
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


def sealed_from_base64(text):
    """A SealedToken's ciphertext, as coordinator#9 carries it."""
    try:
        return base64.b64decode(text, validate=True)
    except (TypeError, ValueError):
        raise IntakeError("the sealed token is not base64") from None
