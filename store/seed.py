"""python -m store.seed --fixture mock: fill a database with invented data.

For development and for reproducing the mockups, never for a real node. It
refuses a database that already holds anything, so that a mistyped
BIOCHEF_DB_URL cannot mix invented approvals into a node's record.

Decisions are signed with a key generated on the spot and then thrown away, so
they have the shape of real ones and no node vouches for them. `seed()` does not
write to the audit trail: nobody decided anything. `python -m store.seed` does, after
it, if BIOCHEF_AUDIT_LOG is set (`write_audit`), so that the Node screen of a demo
has a trail to show; each event carries the time of what it records, and every
decision has its event, so the screen's audit check finds nothing to flag.

Display names come out of the fixture tokens, which nobody signed. Member ids stay opaque everywhere else.
"""

import argparse
import base64
import hashlib
import json
import sys
from datetime import timedelta

from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import func
from sqlmodel import select

import audit
from node import decisions
from node.keys import generate
from store import db, migrate, repo
from store.errors import StoreError
from store.fixtures import mock
from store.models import Decision, Request, RunSummary, Study
from store.states import (Action, BindingSource, EgressState, SubjectType,
                          Verdict)

SYSTEM_USER = "agent"


def _bytes(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


def _digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _b64(number):
    return base64.urlsafe_b64encode(number.to_bytes(32, "big")).rstrip(b"=").decode()


def _public_jwk():
    """A P-256 public key. The private half is discarded on the spot."""
    numbers = ec.generate_private_key(ec.SECP256R1()).public_key().public_numbers()
    return {"kty": "EC", "crv": "P-256", "x": _b64(numbers.x), "y": _b64(numbers.y)}


def _mock_digest(ends, seed):
    """A digest with the ends the mockups show, 4be1…90c3."""
    head, tail = ends
    middle = hashlib.sha256(seed.encode()).hexdigest()[:56]
    return f"sha256:{head}{middle}{tail}"


def _decide(session, keys, subject_type, subject_id, action, user, at, *,
            subject_hash=None, study_digest=None, reason=None, dac_confirmed=None):
    """Sign and store, leaving the audit trail alone: nobody decided anything."""
    document = decisions.build(
        node=mock.NODE, subject_type=subject_type, subject_id=subject_id,
        action=action, user=user, at=at, subject_hash=subject_hash,
        study_digest=study_digest, reason=reason, dac_confirmed=dac_confirmed)
    object_raw, signature = decisions.sign(document, keys)
    row = decisions.store(session, document, object_raw, signature)
    # History, as far as the mocks are concerned: it has left the node.
    repo.mark_posted(session, row.id, now=at)
    return row


def _fixture_token(name, ls_aai_id):
    """Shaped like an ID token, and signed by nobody."""
    claims = json.dumps({"sub": ls_aai_id, "name": name}).encode()
    payload = base64.urlsafe_b64encode(claims).rstrip(b"=").decode()
    return f"fixture.{payload}.unsigned"


def _token_claims(token):
    """What the verifier of section 7.3 will hand over, for a fixture token.

    The display name in a seeded database comes from here, so that it takes the
    same road as a real one: out of the token, and from nowhere else.
    """
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def _seed_studies(session, keys, now):
    versions = {}
    previous = {}
    # One signing key per member and study, the same in every version of it, as a
    # member keeps their keys until they replace them.
    signing = {}
    for (study, number, goal, proposer, names, dataset, nodes, rules, age,
         state) in mock.STUDY_VERSIONS:
        at = now - age
        members = [mock.MEMBERS[name] for name in names]
        entries = [{"member": member, "ls_aai_id": ls_aai_id}
                   for member, ls_aai_id in members]
        node_entries = [{"node": node, "datasets": [dataset]} for node in nodes]
        proposer_id = mock.MEMBERS[proposer][0]
        document = {"study_id": study, "version": number, "goal": goal,
                    "proposer": proposer_id, "members": entries,
                    "nodes": node_entries, "output_rules": rules,
                    "previous_digest": previous.get(study)}
        raw = _bytes(document)
        digest = _digest(raw)
        row = repo.add_study_version(
            session, study_id=study, version=number, digest=digest, raw=raw,
            goal=goal, proposer=proposer_id, members=entries, nodes=node_entries,
            datasets=[dataset], output_rules=rules,
            previous_digest=previous.get(study), now=at)
        previous[study] = digest
        versions[(study, number)] = row

        for name, (member, ls_aai_id) in zip(names, members):
            token = _fixture_token(name, ls_aai_id)
            repo.add_member_key(
                session, study_version_id=row.id, member=member,
                ls_aai_id=ls_aai_id,
                signing_key=signing.setdefault((study, member), _public_jwk()),
                result_key=f"age1fixture{member}", binding_token=token)
            session.flush()
            error = mock.UNVERIFIED.get((study, number, name))
            if error is None:
                repo.mark_identity_verified(session, row.id, member,
                                            _token_claims(token))
            else:
                repo.mark_identity_failed(session, row.id, member, error)
        session.flush()
        _apply_study_state(session, keys, row, state, at)
    return versions


def _apply_study_state(session, keys, row, state, at):
    subject = SubjectType.STUDY_VERSION
    decided = at + timedelta(hours=1)
    if state == "pending":
        return
    if state in ("approved", "superseded", "withdrawn"):
        replaced = repo.approve_study_version(session, row.id, now=decided)
        _decide(session, keys, subject, row.id, Action.APPROVE, "j.silva", decided,
                subject_hash=row.digest, dac_confirmed=True)
        if replaced is not None:
            _decide(session, keys, subject, replaced.id, Action.WITHDRAW, "j.silva",
                    decided, subject_hash=replaced.digest, reason="superseded")
    if state == "withdrawn":
        withdrawn = decided + timedelta(days=5)
        repo.withdraw_study_version(session, row.id, now=withdrawn)
        _decide(session, keys, subject, row.id, Action.WITHDRAW, "j.silva", withdrawn,
                subject_hash=row.digest)


def _seed_workflows(session, keys, versions, now):
    workflows = {}
    for (key, study, number, name, version, ends, values, state,
         age) in mock.WORKFLOWS:
        at = now - age
        digest = _mock_digest(ends, key)
        changes = mock.TOOL_CHANGES.get(key, {})
        shape = mock.COHORT_STEPS if name == "cohort-summary" else mock.GWAS_STEPS
        steps = [{"id": step, "repo": f"biochef/{tool}",
                  "digest": _mock_digest(changes.get(tool, mock.TOOL_DIGESTS[tool]),
                                         tool),
                  "signature": "sign/v1", "description": description,
                  "paramValues": dict(values if params is None else params)}
                 for step, tool, description, params in shape]
        document = {"nodes": [
            {"id": step["id"], "type": "workflowNode",
             "data": {"repo": f'{step["repo"]}@{step["digest"]}',
                      "paramValues": {name: {"enabled": True, "value": value}
                                      for name, value in step["paramValues"].items()}}}
            for step in steps], "edges": []}
        row = repo.add_workflow_version(
            session, study_version_id=versions[(study, number)].id, digest=digest,
            raw=_bytes(document), steps=steps, name=name, version=version, now=at)
        workflows[key] = row
        if state == "approved":
            decided = at + timedelta(hours=1)
            repo.approve_workflow_version(session, row.id, now=decided)
            _decide(session, keys, SubjectType.WORKFLOW_VERSION, row.id, Action.APPROVE,
                    "j.silva", decided, subject_hash=digest,
                    study_digest=versions[(study, number)].digest)
    return workflows


def _add_request(session, versions, workflows, now, *, request_id, study, number,
                 key, member, age):
    at = now - age
    member = mock.MEMBERS[member][0]
    version = versions[(study, number)]
    payload = _digest(request_id.encode())
    document = {"request_id": request_id, "study_id": study,
                "study_version": number, "study_digest": version.digest,
                "workflow_digest": workflows[key].digest, "member": member,
                "node": mock.NODE, "datasets": version.datasets,
                "not_after": (at + timedelta(days=1)).isoformat(),
                "payload_digest": payload}
    repo.add_request(
        session, request_id=request_id, study_id=study, study_version=number,
        study_digest=version.digest, workflow_digest=workflows[key].digest,
        member=member, node=mock.NODE, datasets=version.datasets,
        not_after=at + timedelta(days=1), payload_digest=payload,
        raw=_bytes(document), now=at)
    return at


def _seed_requests(session, keys, versions, workflows, now):
    pending_verdicts = []
    for (request_id, study, number, key, member, age, verdict, failed, repeats,
         run) in mock.REQUESTS:
        at = _add_request(
            session, versions, workflows, now, request_id=request_id, study=study,
            number=number, key=key, member=member, age=age)
        pending_verdicts.append((request_id, at, verdict, failed, repeats, run))

    pending_verdicts.extend(_older_requests(session, versions, workflows, now))

    for request_id, at, verdict, failed, repeats, run in pending_verdicts:
        repo.set_verdict(session, request_id, Verdict(verdict), failed_check=failed,
                         run_id=run)
        for _ in range(repeats):
            repo.note_repeat(session, request_id, at + mock.hours(1))
        if verdict == "refused":
            _decide(session, keys, SubjectType.REQUEST, request_id, Action.REFUSE,
                    SYSTEM_USER, at, reason=failed)


def _older_requests(session, versions, workflows, now):
    """Generated to reach the counts on mock 02. All older than the named ones."""
    defaults = {mock.CARDIO: (2, "gwas-maf01", "Rui Matos"),
                mock.SEPSIS: (1, "sepsis-cohort", "Marta Reis")}
    rows = []
    for study, wanted in mock.STUDY_REQUEST_COUNTS.items():
        number, key, member = defaults[study]
        named = sum(1 for row in mock.REQUESTS if row[1] == study)
        for index in range(wanted - named):
            request_id = f"req_{study[:2]}{index:02d}"
            age = mock.days(6 + index)
            at = _add_request(
                session, versions, workflows, now, request_id=request_id,
                study=study, number=number, key=key, member=member, age=age)
            rows.append((request_id, at, "accepted", None, 0,
                         f"run_{request_id[4:]}"))
    return rows


KEEP_SECONDS = 3600
"""Retention of the seeded runs, the default of BIOCHEF_KEEP_OUTPUTS."""


def _finish_egress(session, run_id, now, *stages):
    for stage in stages:
        repo.set_egress_state(session, run_id, stage, now,
                              retain_seconds=KEEP_SECONDS)


def _seed_runs(session, now):
    start = now - mock.hours(6)
    steps = []
    moment = start
    for name, minutes in mock.STEP_MINUTES.items():
        end = moment + timedelta(minutes=minutes)
        steps.append({"id": name, "state": "COMPLETE",
                      "started_at": moment.isoformat(), "ended_at": end.isoformat()})
        moment = end

    repo.save_run(session, "run_8f21", state="COMPLETE", request_id="req_8f21",
                  steps=steps, started_at=start, ended_at=moment, exit_code=0,
                  workspace_path="/var/lib/biochef/runs/run_8f21",
                  manifest_path="/var/lib/biochef/runs/run_8f21/run.json",
                  log_stdout="fixture log\n",
                  egress_files=list(mock.OUTPUT_FILES),
                  airlock_ticket="airlock-0001",
                  airlock_at=moment + timedelta(minutes=1))
    _finish_egress(session, "run_8f21", moment, EgressState.RULES_PENDING,
                   EgressState.AWAITING_AIRLOCK)

    repo.save_run(session, "run_8e90", state="RUNNING", request_id="req_8e90",
                  started_at=now - mock.hours(1),
                  steps=[{"id": "summarise", "state": "RUNNING",
                          "started_at": (now - mock.hours(1)).isoformat(),
                          "ended_at": None}],
                  log_stdout="fixture log\n")

    # The run of req_7c04 waits for the agent's own review, the state a node with
    # egress `manual` shows, as run_8f21 waits for the airlock of one with `airlock`.
    review_start = now - mock.hours(29)
    review_end = review_start + timedelta(minutes=sum(mock.STEP_MINUTES.values()))
    repo.save_run(session, "run_7c04", state="COMPLETE", request_id="req_7c04",
                  steps=[{"id": name, "state": "COMPLETE"} for name in mock.STEP_MINUTES],
                  started_at=review_start, ended_at=review_end, exit_code=0,
                  workspace_path="/var/lib/biochef/runs/run_7c04",
                  manifest_path="/var/lib/biochef/runs/run_7c04/run.json",
                  log_stdout="fixture log\n", egress_files=list(mock.OUTPUT_FILES))
    _finish_egress(session, "run_7c04", review_end, EgressState.RULES_PENDING,
                   EgressState.AWAITING_REVIEW)

    seeded_above = ("run_8f21", "run_8e90", "run_7c04")
    finished = [(row[0], row[9]) for row in mock.REQUESTS
                if row[9] and row[9] not in seeded_above]
    finished += [(f"req_{run[4:]}", run) for run in _generated_runs(session)]
    for request_id, run_id in finished:
        ended = now - mock.hours(19)
        repo.save_run(session, run_id, state="COMPLETE", request_id=request_id,
                      started_at=ended - mock.hours(1), ended_at=ended, exit_code=0)
        _finish_egress(session, run_id, ended, EgressState.RULES_PENDING,
                       EgressState.AWAITING_AIRLOCK, EgressState.RELEASED,
                       EgressState.SENT)


def _generated_runs(session):
    named = {row[0] for row in mock.REQUESTS}
    rows = []
    for study in mock.STUDY_REQUEST_COUNTS:
        rows += [row.run_id for row in
                 repo.requests_of_study(session, study, limit=100)
                 if row.request_id not in named]
    return rows


def _seed_bindings(session, keys, now):
    for dataset_id, source, location, by, visa_value in mock.BINDINGS:
        at = now - mock.days(2)
        repo.bind_dataset(session, dataset_id=dataset_id,
                          source=BindingSource(source), type="localpath",
                          location=location, visa_value=visa_value, bound_by=by,
                          now=at)
        if source == "page":
            _decide(session, keys, SubjectType.DATASET_BINDING, dataset_id, Action.BIND,
                    by, at)


def _seed_node(session, keys, now):
    nodes = [{"node": node} for node in mock.FEDERATION_NODES]
    expires_at = now + mock.days(30)
    raw = _bytes({"version": mock.FEDERATION_VERSION,
                  "expires_at": expires_at.isoformat(), "nodes": nodes})
    repo.store_federation_list(
        session, version=mock.FEDERATION_VERSION, raw=raw,
        signature=decisions.signature_of(raw, keys), nodes=nodes,
        expires_at=expires_at, now=now - mock.days(1))
    repo.record_poll(session, ok=True, now=now)


def seed(bind=None, now=None, keys=None):
    """Fill the database. Refuses one that is behind or already holds data.

    Returns the keys the decisions were signed with."""
    bind = bind or db.engine()
    keys = keys or generate()
    if not migrate.is_current(bind):
        raise StoreError("the schema is not current; run: python -m store migrate")
    now = now or repo.utcnow()
    with db.writing(bind) as session:
        if session.exec(select(func.count()).select_from(Study)).one():
            raise StoreError("this database already holds data; the seed only "
                             "fills an empty one")
        versions = _seed_studies(session, keys, now)
        workflows = _seed_workflows(session, keys, versions, now)
        _seed_requests(session, keys, versions, workflows, now)
        _seed_runs(session, now)
        _seed_bindings(session, keys, now)
        _seed_node(session, keys, now)
    return keys


def _stamp(moment):
    return moment.isoformat()


def write_audit(bind=None, keys=None):
    """Write the events that the seeded history would have left, oldest first.

    Returns how many, which is none when no trail is configured. The events are
    built from the rows, not invented beside them, so that each decision has the one
    event the audit check of the Node screen looks for.
    """
    if audit.path() is None:
        return 0
    bind = bind or db.engine()
    fingerprint = keys.signing_fingerprint if keys is not None else None
    named = {row[0] for row in mock.REQUESTS}
    found = []
    with db.reading(bind) as session:
        for row in session.exec(select(Decision)):
            found.append((row.at, decisions.EVENT_DECISION, {
                "decision_id": row.id, "node": mock.NODE,
                "subject_type": row.subject_type, "subject_id": row.subject_id,
                "subject_hash": row.subject_hash, "action": row.action,
                "user": row.user, "reason": row.reason, "signed": True,
                "signed_by": fingerprint}))
        for row in session.exec(select(Request)):
            if row.request_id not in named:
                continue
            found.append((row.received_at, "node.request.checked", {
                "request_id": row.request_id, "study_id": row.study_id,
                "study_version": row.study_version, "member": row.member,
                "verdict": row.verdict, "failed_check": row.failed_check}))
            if row.repeats:
                found.append((row.last_repeat_at, "node.request.checked", {
                    "request_id": row.request_id, "study_id": row.study_id,
                    "study_version": row.study_version, "member": row.member,
                    "verdict": "joined", "failed_check": None, "repeat": True,
                    "repeat_of": row.run_id}))
        for row in session.exec(select(RunSummary)):
            if row.run_id not in ("run_8f21", "run_8e90", "run_7c04"):
                continue
            found.append((row.started_at, "run.state", {
                "run_id": row.run_id, "state": "RUNNING"}))
            if row.ended_at is not None:
                found.append((row.ended_at, "run.state", {
                    "run_id": row.run_id, "state": row.state}))
    for moment, event, fields in sorted(found, key=lambda item: item[0]):
        audit.record(event, at=_stamp(moment), **fields)
    return len(found)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m store.seed")
    parser.add_argument("--fixture", required=True, choices=["mock"])
    parser.parse_args(argv)
    try:
        keys = seed()
        written = write_audit(keys=keys)
    except StoreError as refused:
        print(refused, file=sys.stderr)
        return 1
    if written:
        print(f"wrote {written} events to the audit trail")
    return 0


if __name__ == "__main__":
    sys.exit(main())
