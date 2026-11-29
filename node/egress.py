"""How a finished run's results leave, or do not (section 6.5).

    output rules, then the airlock or a person, then encrypt and sign, then post

Files held back by the output rules never leave, in either mode, and that is
decided once, here, before anyone reviews anything. A release covers the passing
files only.

The Policy Engine, the TRE's airlock and the coordinator's result endpoint are not
there yet, so all three are protocols with fakes for development and tests. With
none of them a run waits rather than leaves: a missing piece stops egress, and
nothing skips a stage to keep things moving.

A withheld result still gets an answer. The signed notice is made when the result
is withheld, by a person or by the airlock, and kept as a message waiting to be
sent: what goes out is what was decided then. Sending it is part 8.
"""

import base64
import hashlib
import io
import json
import logging
import tarfile
from typing import Protocol

import audit
from node import decisions
from node.policy import UNVERIFIED_HERE
from store import db, repo
from store.errors import AlreadyPosted, Conflict
from store.states import Action, EgressState, MessageKind, SubjectType

logger = logging.getLogger(__name__)

AIRLOCK = "airlock"
MANUAL = "manual"

PASS = "pass"
HELD_BACK = "held_back"
PENDING = "pending"
RELEASED = "released"
WITHHELD = "withheld"

EVENT_NOTICE = "node.egress.notice"


class Airlock(Protocol):
    def submit(self, files, unverified=()) -> str:
        """`unverified`: rules of the study nobody checked, for the reviewer."""

    def status(self, ticket) -> str:
        """`pending`, `released` or `withheld`."""


class FakeAirlock:
    """Holds everything until a test or a developer answers."""

    def __init__(self):
        self.submitted = {}
        self.unverified = {}
        self.answers = {}

    def submit(self, files, unverified=()):
        ticket = f"fake-{len(self.submitted) + 1}"
        self.submitted[ticket] = list(files)
        self.unverified[ticket] = list(unverified)
        return ticket

    def status(self, ticket):
        return self.answers.get(ticket, PENDING)


class Coordinator(Protocol):
    def post_result(self, partial) -> None:
        ...


class FakeCoordinator:
    def __init__(self):
        self.posted = []

    def post_result(self, partial):
        self.posted.append(partial)


def passing(row):
    return [entry for entry in row.egress_files if entry.get("verdict") == PASS]


def unverified(row):
    """The rules nobody checked on the files that would leave, in a fixed order."""
    found = {rule for entry in passing(row) for rule in entry.get("unverified", ())}
    return [rule for rule in UNVERIFIED_HERE if rule in found]


def _retain_until(session, run_id, state, now, keep_seconds):
    repo.set_egress_state(session, run_id, state, now, retain_seconds=keep_seconds)


def start(session, run_id, policy, airlock, *, mode, now=None, keep_seconds=None):
    """Judge a finished run's files, and send it to whoever reviews it next."""
    now = now or repo.utcnow()
    run = repo.get_run(session, run_id)
    request = repo.get_request(session, run.request_id)
    version = repo.study_version_named(session, request.study_id, request.study_version)
    repo.set_egress_state(session, run_id, EgressState.RULES_PENDING, now)
    verdicts = {row.file: row for row in policy.check(run, version.output_rules)}
    judged = []
    for entry in run.egress_files:
        verdict = verdicts.get(entry["file"])
        # A file the engine said nothing about stays: only a pass lets one out.
        judged.append({**entry,
                       "verdict": verdict.verdict if verdict else HELD_BACK,
                       "reason": verdict.reason if verdict else
                       "the output rules did not cover this file",
                       "unverified": list(verdict.unverified) if verdict else []})
    repo.save_run(session, run_id, state=run.state, egress_files=judged)
    if mode == AIRLOCK:
        ticket = airlock.submit([entry["file"] for entry in passing(run)],
                                unverified=unverified(run))
        repo.save_run(session, run_id, state=run.state, airlock_ticket=ticket,
                      airlock_at=now)
        repo.set_egress_state(session, run_id, EgressState.AWAITING_AIRLOCK, now)
    else:
        repo.set_egress_state(session, run_id, EgressState.AWAITING_REVIEW, now)


def _recipient_key(session, request):
    """The submitter's age key, from the study version the request named.

    `submitter` is the only value of `result_recipients` the store accepts, so
    a result is encrypted for the member who submitted the request and no one
    else.
    """
    version = repo.study_version_named(session, request.study_id, request.study_version)
    return next(row for row in repo.member_keys(session, version.id)
                if row.member == request.member).result_key


def keep_withheld_notice(session, keys, run_id, *, node, now=None):
    """The signed answer for a result that does not leave, kept until it is sent."""
    decisions.require_a_trail()
    now = now or repo.utcnow()
    run = repo.get_run(session, run_id)
    request = repo.get_request(session, run.request_id)
    document = partial(keys, request, _recipient_key(session, request), WITHHELD,
                       node=node, task=_task(session, request))
    row = repo.add_message(session, run_id, MessageKind.WITHHELD_RESULT,
                           decisions.canonical(document), now)
    audit.record(EVENT_NOTICE, run_id=run_id, request_id=request.request_id,
                 message_id=row.id, decision=WITHHELD, signed_by=keys.signing_fingerprint)
    return row


def poll_airlock(session, airlock, keys, *, node, keep_seconds, now=None):
    now = now or repo.utcnow()
    for run in repo.runs_in_egress_state(session, EgressState.AWAITING_AIRLOCK):
        answer = airlock.status(run.airlock_ticket)
        if answer == RELEASED:
            repo.set_egress_state(session, run.run_id, EgressState.RELEASED, now)
        elif answer == WITHHELD:
            repo.set_egress_state(session, run.run_id, EgressState.WITHHELD, now,
                                  retain_seconds=keep_seconds)
            keep_withheld_notice(session, keys, run.run_id, node=node, now=now)


def _decide(session, keys, node, run_id, action, user, now, reason=None):
    return decisions.decide(session, keys, node=node, subject_type=SubjectType.EGRESS,
                            subject_id=run_id, action=action, user=user, at=now,
                            reason=reason)


def release(session, keys, *, node, run_id, user, now=None, confirm_unverified=False):
    """A person lets the passing files go. Manual mode only, and signed.

    Rules nobody checked need the person to say so, and the signed decision
    names them, so the release is on the record as one made without them.
    """
    decisions.check(subject_type=SubjectType.EGRESS, action=Action.RELEASE,
                    user=user)
    now = now or repo.utcnow()
    open_rules = unverified(repo.get_run(session, run_id))
    if open_rules and not confirm_unverified:
        raise Conflict(f"{' and '.join(open_rules)} have not been verified. Confirm "
                       f"that you checked them before releasing.")
    repo.set_egress_state(session, run_id, EgressState.RELEASED, now)
    reason = (f"released with rules not verified: {', '.join(open_rules)}"
              if open_rules else None)
    return _decide(session, keys, node, run_id, Action.RELEASE, user, now, reason)


def withhold(session, keys, *, node, run_id, user, keep_seconds, now=None):
    decisions.check(subject_type=SubjectType.EGRESS, action=Action.WITHHOLD,
                    user=user)
    now = now or repo.utcnow()
    repo.set_egress_state(session, run_id, EgressState.WITHHELD, now,
                          retain_seconds=keep_seconds)
    decision = _decide(session, keys, node, run_id, Action.WITHHOLD, user, now)
    keep_withheld_notice(session, keys, run_id, node=node, now=now)
    return decision


def undo_review(session, decision, *, user):
    """Take back a release or a withholding that has not gone anywhere yet."""
    decisions.check_undo(user=user)
    run = repo.get_run(session, decision.subject_id)
    if repo.has_left(decision):
        raise Conflict("This decision has already been sent, so it cannot be undone.")
    expected = (EgressState.RELEASED.value if decision.action == Action.RELEASE.value
                else EgressState.WITHHELD.value)
    if run.egress_state != expected:
        raise Conflict("This decision cannot be undone: the run has moved on.")
    if decision.action == Action.WITHHOLD.value:
        try:
            repo.delete_unsent_message(session, run.run_id, MessageKind.WITHHELD_RESULT)
        except AlreadyPosted:
            raise Conflict("The requester has already been told the result was "
                           "withheld, so this cannot be undone.") from None
    repo.reopen_review(session, run.run_id)
    decisions.undo(session, decision.id, user=user)


def _bundle(names, read):
    """The passing files as one tar, with their digests for the statement."""
    buffer = io.BytesIO()
    subjects = []
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in names:
            data = read(name)
            subjects.append({"name": name,
                             "digest": {"sha256": hashlib.sha256(data).hexdigest()}})
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue(), subjects


def partial(keys, request, recipient_key, decision, *, node, names=(), read=None,
            encrypt=None, task=None):
    """A `Partial` of biochef-coordinator#7, its `Statement` signed with the node key.

    The decision is inside the predicate, so the signature covers it. A released
    statement names the SHA-256 and size of the age ciphertext in its binary form,
    which is what is uploaded. `task` is (task_id, attempt) when the coordinator
    delivered the request; a request delivered by file uses its own id.
    """
    subjects, ciphertext = [], None
    if decision == RELEASED:
        data, subjects = _bundle(names, read)
        ciphertext = encrypt(data, recipient_key)
    task_id, attempt = task or (request.request_id, 1)
    statement = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": subjects,
        "predicateType": "https://biochef.app/partial/v1",
        "predicate": {
            "request_id": request.request_id, "task_id": task_id, "attempt": attempt,
            "study_id": request.study_id, "study_version": request.study_version,
            "study_digest": request.study_digest,
            "workflow_digest": request.workflow_digest, "node": node,
            "decision": decision,
            "ciphertext_digest": (None if ciphertext is None
                                  else "sha256:" + hashlib.sha256(ciphertext).hexdigest()),
            "ciphertext_size": None if ciphertext is None else len(ciphertext),
            "recipient_keys": ["sha256:" + hashlib.sha256(recipient_key.encode()).hexdigest()]},
    }
    _, signature = decisions.sign(statement, keys)
    return {"node": node, "attempt": attempt, "statement": statement, "signature": signature,
            "ciphertext": None if ciphertext is None else base64.b64encode(ciphertext).decode()}


def _task(session, request):
    found = repo.task_for_request(session, request.request_id)
    return None if found is None else (found.task_id, found.attempt)


def _encrypt(data, recipient_key):
    import pyrage
    return pyrage.encrypt(data, [pyrage.x25519.Recipient.from_str(recipient_key)])


def seal_released(session, keys, workspace_of, *, node, now=None):
    """Stage 3, in the caller's transaction: encrypt for the submitter, sign, keep to send."""
    now = now or repo.utcnow()
    for run in repo.runs_in_egress_state(session, EgressState.RELEASED):
        if repo.message_of(session, run.run_id, MessageKind.RELEASED_RESULT) is not None:
            continue
        ws = workspace_of(run.run_id)
        if ws is None:
            continue
        request = repo.get_request(session, run.request_id)

        def read(name):
            with ws.open_read(name) as handle:
                return handle.read()

        names = [entry["file"] for entry in passing(run)]
        document = partial(keys, request, _recipient_key(session, request), RELEASED,
                           node=node, names=names, read=read, encrypt=_encrypt,
                           task=_task(session, request))
        repo.add_message(session, run.run_id, MessageKind.RELEASED_RESULT,
                         decisions.canonical(document), now)


def send_messages(bind, coordinator, *, keep_seconds, now=None):
    """Stage 4, outside any transaction: post what waits, then mark it sent.

    A released result is `sent` only once the coordinator has it, and its
    retention clock starts then. A failed post is tried again on the next tick.
    """
    now = now or repo.utcnow()
    with db.reading(bind) as session:
        waiting = [(row.id, row.run_id, row.kind, row.document)
                   for row in repo.unsent_messages(session)]
    for message_id, run_id, kind, document in waiting:
        try:
            coordinator.post_result(json.loads(document))
        except Exception as failure:                 # noqa: BLE001
            logger.warning("result of run %s not sent yet: %s", run_id,
                           type(failure).__name__)
            continue
        with db.writing(bind) as session:
            repo.mark_message_sent(session, message_id, now)
            if kind == MessageKind.RELEASED_RESULT.value:
                repo.set_egress_state(session, run_id, EgressState.SENT, now,
                                      retain_seconds=keep_seconds)

