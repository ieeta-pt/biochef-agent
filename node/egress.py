"""How a finished run's results leave, or do not (section 6.5).

    output rules, then the airlock or a person, then encrypt and sign, then post

Files held back by the output rules never leave, in either mode, and that is
decided once, here, before anyone reviews anything. A release covers the passing
files only.

The Policy Engine, the TRE's airlock and the coordinator's result endpoint are not
there yet, so all three are protocols with fakes for development and tests. With
none of them a run waits rather than leaves: a missing piece stops egress, and
nothing skips a stage to keep things moving.

A result with no file that passes the rules is withheld when it is judged: there is
nothing to review, so nobody is asked.

A withheld result still gets an answer. The signed notice is made when the result
is withheld, and kept as a message waiting to be sent: what goes out is what was
decided then.

Messages are sent outside any transaction, and retried on the next tick while the
coordinator cannot be reached. A released result's ciphertext is kept only until
it is sent. Losing an attempt is not losing the result: when the coordinator lets
go of the attempt a released result was sealed for (a lease it no longer holds,
a 404 on the post), that message is given up and its ciphertext dropped, the run
stays `released`, and the result is sealed again for the next attempt of the same
request. Only a cancel, a refusal for good (409, 422), or no new attempt within
the retention time ends the result `undelivered`, and the audit trail and the Run
screen say why. A withheld notice whose attempt is let go is given up with it.
"""

import base64
import hashlib
import io
import json
import logging
import tarfile
from typing import Protocol

import audit
from node import decisions, membership
from node.policy import UNVERIFIED_HERE
from store import db, repo
from store.errors import AlreadyPosted, Conflict
from store.states import Action, EgressState, MessageKind, SubjectType
from workspace import UnsafeName

logger = logging.getLogger(__name__)

AIRLOCK = "airlock"
MANUAL = "manual"

PASS = "pass"
HELD_BACK = "held_back"
PENDING = "pending"
RELEASED = "released"
WITHHELD = "withheld"

OUTPUT_RULES = "output_rules"
MANAGER = "manager"
KEYS_NOT_LISTED = "keys_not_listed"
UNREADABLE = "unreadable"
WITHHELD_BECAUSE = (OUTPUT_RULES, MANAGER, AIRLOCK, KEYS_NOT_LISTED, UNREADABLE)
"""Why a result was withheld, as the notice's `withheld_because` says it
(biochef-coordinator WithheldBecause). A code, never what anyone wrote."""

EVENT_NOTICE = "node.egress.notice"
EVENT_SENT = "node.egress.sent"
EVENT_NOT_SENT = "node.egress.not_sent"
EVENT_NOT_SEALED = "node.egress.not_sealed"
EVENT_NOT_DELIVERED = "node.egress.not_delivered"
EVENT_HELD = "node.egress.held_for_attempt"

CANCELED = "canceled"
"""The reason a task is lost when the coordinator cancels it: the one loss that
ends a released result rather than holding it for the next attempt."""

FINAL_STATUSES = (404, 409, 422)
"""What the coordinator answers that no retry changes: the task is not the node's
(or no longer), different bytes were uploaded, or the message is not valid."""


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


def start(session, run_id, policy, airlock, *, mode, now=None, keep_seconds=None,
          keys=None, node=None):
    """Judge a finished run's files, and send it to whoever reviews it next.

    When no file passes, the result is withheld now, in either mode, with the notice
    that `keys` and `node` sign. A workflow with no output block lists no file, and
    ends the same way.
    """
    now = now or repo.utcnow()
    run = repo.get_run(session, run_id)
    request = repo.get_request(session, run.request_id)
    version = repo.study_version_named(session, request.study_id, request.study_version)
    repo.set_egress_state(session, run_id, EgressState.RULES_PENDING, now)
    verdicts = {row.file: row for row in policy.check(run, version.output_rules)}
    judged = []
    for entry in run.egress_files:
        if entry.get("verdict") == HELD_BACK:
            # Held when the files were listed, because it could not be read.
            # Nothing the rules say lets it out.
            judged.append({**entry, "unverified": []})
            continue
        verdict = verdicts.get(entry["file"])
        # A file the engine said nothing about stays: only a pass lets one out.
        judged.append({**entry,
                       "verdict": verdict.verdict if verdict else HELD_BACK,
                       "reason": verdict.reason if verdict else
                       "the output rules did not cover this file",
                       "unverified": list(verdict.unverified) if verdict else []})
    repo.save_run(session, run_id, state=run.state, egress_files=judged)
    if not passing(run):
        if keys is None:
            raise ValueError("a result with no passing file is withheld at once, and "
                             "its notice needs the node's keys")
        repo.set_egress_state(session, run_id, EgressState.WITHHELD, now,
                              retain_seconds=keep_seconds)
        keep_withheld_notice(session, keys, run_id, OUTPUT_RULES, node=node, now=now)
        return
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


def keep_withheld_notice(session, keys, run_id, because, *, node, now=None):
    """The signed answer for a result that does not leave, kept until it is sent.
    `because` is one of WITHHELD_BECAUSE, and the signature covers it."""
    decisions.require_a_trail()
    now = now or repo.utcnow()
    run = repo.get_run(session, run_id)
    request = repo.get_request(session, run.request_id)
    document = partial(keys, request, _recipient_key(session, request), WITHHELD,
                       node=node, task=_task(session, request), because=because)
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
            keep_withheld_notice(session, keys, run.run_id, AIRLOCK, node=node, now=now)


def _decide(session, keys, node, run_id, action, user, now, reason=None,
            subject_hash=None):
    return decisions.decide(session, keys, node=node, subject_type=SubjectType.EGRESS,
                            subject_id=run_id, action=action, user=user, at=now,
                            reason=reason, subject_hash=subject_hash)


def files_hash(entries):
    """What a release lets out: the passing files by name and sha256.

    In a fixed order, so the same files give the same hash however they were
    listed, and in the canonical form every other decision hashes.
    """
    files = sorted(({"file": entry["file"], "sha256": entry["sha256"]}
                    for entry in entries), key=lambda entry: entry["file"])
    return "sha256:" + hashlib.sha256(decisions.canonical({"files": files})).hexdigest()


def release(session, keys, *, node, run_id, user, now=None, confirm_unverified=False):
    """A person lets the passing files go. Manual mode only, and signed.

    Rules nobody checked need the person to say so, and the signed decision
    names them, so the release is on the record as one made without them.
    """
    decisions.check(subject_type=SubjectType.EGRESS, action=Action.RELEASE,
                    user=user)
    now = now or repo.utcnow()
    run = repo.get_run(session, run_id)
    open_rules = unverified(run)
    if open_rules and not confirm_unverified:
        raise Conflict(f"{' and '.join(open_rules)} have not been verified. Confirm "
                       f"that you checked them before releasing.")
    files = passing(run)
    if not files and run.egress_state in (EgressState.AWAITING_REVIEW.value,
                                          EgressState.AWAITING_AIRLOCK.value):
        # A release of nothing would sign an empty bundle as released.
        raise Conflict("No file passed the output rules, so there is nothing to "
                       "release. Withhold the result instead.")
    unhashed = [entry["file"] for entry in files if not entry.get("sha256")]
    if unhashed:
        # A release signs what it lets out. These were listed without a
        # digest, so there is nothing to sign them by.
        raise Conflict(f"{', '.join(unhashed)} {'has' if len(unhashed) == 1 else 'have'}"
                       f" no recorded sha256, so this release cannot say what it lets "
                       f"out. Withhold the result instead.")
    repo.set_egress_state(session, run_id, EgressState.RELEASED, now)
    reason = (f"released with rules not verified: {', '.join(open_rules)}"
              if open_rules else None)
    return _decide(session, keys, node, run_id, Action.RELEASE, user, now, reason,
                   subject_hash=files_hash(files))


def withhold(session, keys, *, node, run_id, user, keep_seconds, now=None):
    decisions.check(subject_type=SubjectType.EGRESS, action=Action.WITHHOLD,
                    user=user)
    now = now or repo.utcnow()
    repo.set_egress_state(session, run_id, EgressState.WITHHELD, now,
                          retain_seconds=keep_seconds)
    decision = _decide(session, keys, node, run_id, Action.WITHHOLD, user, now)
    keep_withheld_notice(session, keys, run_id, MANAGER, node=node, now=now)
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
            encrypt=None, task=None, because=None):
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
            "recipient_keys": ["sha256:" + hashlib.sha256(recipient_key.encode()).hexdigest()]}
        | ({"withheld_because": because} if decision == WITHHELD else {}),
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


def seal_released(session, keys, workspace_of, *, node, keep_seconds, now=None):
    """Stage 3, in the caller's transaction: check, encrypt for the submitter, sign, keep.

    Each run on its own: one that fails is logged and tried again next time,
    and neither stops the others nor undoes what was recorded for them. A result
    whose newest attempt the coordinator let go waits for the next attempt, up to
    the retention time, and is sealed for it.
    """
    now = now or repo.utcnow()
    for run in repo.runs_in_egress_state(session, EgressState.RELEASED):
        if repo.message_of(session, run.run_id, MessageKind.RELEASED_RESULT) is not None:
            continue
        latest = repo.task_for_request(session, run.request_id)
        # A canceled attempt is sealed for as before, and send_messages gives it up.
        if (latest is not None and latest.lost_at is not None
                and latest.lost_reason != CANCELED):
            if (now - latest.lost_at).total_seconds() > keep_seconds:
                _not_delivered(session, run, "no_attempt_in_time", now, keep_seconds)
            continue
        ws = workspace_of(run.run_id)
        if ws is None:
            continue
        try:
            with session.begin_nested():
                _seal(session, keys, ws, run, node=node, now=now,
                      keep_seconds=keep_seconds)
        except Exception:                            # noqa: BLE001
            logger.exception("could not seal the result of run %s", run.run_id)


def _not_delivered(session, run, reason, now, keep_seconds):
    """A released result that no attempt will carry: it ends undelivered, once."""
    repo.set_egress_state(session, run.run_id, EgressState.UNDELIVERED, now,
                          retain_seconds=keep_seconds)
    logger.error("the released_result of run %s is given up: %s", run.run_id, reason)
    audit.record(EVENT_NOT_DELIVERED, run_id=run.run_id, request_id=run.request_id,
                 kind=MessageKind.RELEASED_RESULT.value, reason=reason)


def _withhold(session, keys, run, because, *, node, now, keep_seconds):
    """A released result that does not leave: withheld, with the notice kept."""
    repo.set_egress_state(session, run.run_id, EgressState.WITHHELD, now,
                          retain_seconds=keep_seconds)
    keep_withheld_notice(session, keys, run.run_id, because, node=node, now=now)


def _seal(session, keys, ws, run, *, node, now, keep_seconds):
    request = repo.get_request(session, run.request_id)
    # Nothing is sealed to a key the study no longer lists. Checked at every
    # sealing, so a result kept for the next attempt is checked again.
    if not membership.keys_still_listed(session, request):
        _withhold(session, keys, run, KEYS_NOT_LISTED, node=node, now=now,
                  keep_seconds=keep_seconds)
        audit.record(EVENT_NOT_SEALED, run_id=run.run_id, request_id=request.request_id,
                     reason="the member's keys are no longer in the study")
        return
    contents, problem = {}, None
    for entry in passing(run):
        name = entry["file"]
        if not entry.get("sha256"):
            problem = f"{name} has no recorded sha256 to check it against"
            break
        try:
            with ws.open_read(name, regular_only=True) as handle:
                data = handle.read()
        except (OSError, UnsafeName):
            problem = f"{name} could no longer be read as a regular file"
            break
        if hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            problem = f"{name} is not the file that was released"
            break
        contents[name] = data
    if problem is not None:
        # What was released is not what is there. Nothing leaves, and the
        # requester is told the result was withheld.
        _withhold(session, keys, run, UNREADABLE, node=node, now=now,
                  keep_seconds=keep_seconds)
        audit.record(EVENT_NOT_SENT, run_id=run.run_id, request_id=request.request_id,
                     reason=problem)
        return
    document = partial(keys, request, _recipient_key(session, request), RELEASED,
                       node=node, names=list(contents), read=contents.__getitem__,
                       encrypt=_encrypt, task=_task(session, request))
    # The ciphertext is kept beside the signed document, and only until it is sent.
    ciphertext = base64.b64decode(document.pop("ciphertext"))
    repo.add_message(session, run.run_id, MessageKind.RELEASED_RESULT,
                     decisions.canonical(document), now, ciphertext=ciphertext)


def send_messages(bind, keys, coordinator, *, keep_seconds, now=None):
    """Stage 4, outside any transaction: post what waits, then mark it sent.

    A released result is `sent` only once the coordinator has it, and its
    retention clock starts then; the audit trail says what left, and signed by
    which key. A post that fails is tried again on the next tick, unless the
    task is gone or the coordinator refused it for good: then it is given up.
    A sealed result is checked against the study once more before it is posted,
    and one whose keys are no longer listed is withheld instead.
    """
    now = now or repo.utcnow()
    with db.reading(bind) as session:
        waiting = [(row.id, row.run_id, row.kind, row.document, row.ciphertext)
                   for row in repo.unsent_messages(session)]
    for message_id, run_id, kind, document, ciphertext in waiting:
        posted = json.loads(document)
        if ciphertext is not None:
            posted["ciphertext"] = base64.b64encode(ciphertext).decode()
        predicate = posted["statement"]["predicate"]
        with db.reading(bind) as session:
            task = repo.find_task(session, predicate["task_id"], predicate["attempt"])
            lost = None if task is None else task.lost_reason
        held = kind == MessageKind.RELEASED_RESULT.value
        if lost is not None:
            if held and lost != CANCELED:
                _hold_for_next_attempt(bind, message_id, run_id, kind, f"task_{lost}", now)
            else:
                _give_up(bind, message_id, run_id, kind, f"task_{lost}",
                         keep_seconds=keep_seconds, now=now)
            continue
        if held and _withheld_before_posting(bind, keys, message_id, run_id,
                                             node=posted["node"], now=now,
                                             keep_seconds=keep_seconds):
            continue
        try:
            coordinator.post_result(posted)
        except Exception as failure:                 # noqa: BLE001
            status = getattr(failure, "status", None)
            if status not in FINAL_STATUSES:
                logger.warning("result of run %s not sent yet: %s", run_id,
                               type(failure).__name__)
                continue
            if status == 404 and task is not None:
                with db.writing(bind) as session:
                    repo.mark_task_lost(session, task.task_id, task.attempt,
                                        "result_404", now)
                if held:
                    _hold_for_next_attempt(bind, message_id, run_id, kind, "result_404",
                                           now)
                    continue
            _give_up(bind, message_id, run_id, kind, f"result_{status}",
                     keep_seconds=keep_seconds, now=now)
            continue
        with db.writing(bind) as session:
            repo.mark_message_sent(session, message_id, now)
            if kind == MessageKind.RELEASED_RESULT.value:
                repo.set_egress_state(session, run_id, EgressState.SENT, now,
                                      retain_seconds=keep_seconds)
                run = repo.get_run(session, run_id)
                audit.record(EVENT_SENT, run_id=run_id, request_id=run.request_id,
                             files=[{"file": entry["file"], "sha256": entry["sha256"]}
                                    for entry in passing(run)],
                             signed_by=keys.signing_fingerprint)


def _withheld_before_posting(bind, keys, message_id, run_id, *, node, now, keep_seconds):
    """The check of sealing, once more before posting. A result whose keys the
    study no longer lists is not posted: its ciphertext is dropped and it is
    withheld with the notice, which goes on the next tick. True when it was."""
    with db.writing(bind) as session:
        run = repo.get_run(session, run_id)
        request = repo.get_request(session, run.request_id)
        if membership.keys_still_listed(session, request):
            return False
        request_id = request.request_id
        repo.abandon_message(session, message_id, "keys_not_listed", now)
        _withhold(session, keys, run, KEYS_NOT_LISTED, node=node, now=now,
                  keep_seconds=keep_seconds)
    logger.warning("the released_result of run %s is not posted: the member's keys "
                   "are no longer in the study", run_id)
    audit.record(EVENT_NOT_SEALED, run_id=run_id, request_id=request_id,
                 reason="the member's keys are no longer in the study")
    return True


def _hold_for_next_attempt(bind, message_id, run_id, kind, reason, now):
    """The attempt is gone, the result is not: this message is given up and its
    ciphertext dropped, the run stays released, and the next tick with a live
    attempt seals the result for it."""
    with db.writing(bind) as session:
        repo.abandon_message(session, message_id, reason, now)
        request_id = repo.get_run(session, run_id).request_id
    logger.warning("the %s of run %s waits for the next attempt: %s", kind, run_id, reason)
    audit.record(EVENT_HELD, run_id=run_id, request_id=request_id, kind=kind, reason=reason)


def _give_up(bind, message_id, run_id, kind, reason, *, keep_seconds, now):
    """Stop trying, and say so: a released result ends undelivered, and its
    workspace follows the retention setting from now."""
    with db.writing(bind) as session:
        repo.abandon_message(session, message_id, reason, now)
        if kind == MessageKind.RELEASED_RESULT.value:
            repo.set_egress_state(session, run_id, EgressState.UNDELIVERED, now,
                                  retain_seconds=keep_seconds)
        request_id = repo.get_run(session, run_id).request_id
    logger.error("the %s of run %s is given up: %s", kind, run_id, reason)
    audit.record(EVENT_NOT_DELIVERED, run_id=run_id, request_id=request_id, kind=kind,
                 reason=reason)
