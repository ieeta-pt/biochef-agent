"""Egress in both modes, with fakes (section 6.5)."""

import base64
import hashlib
import io
import json
import tarfile
from datetime import timedelta

import pyrage
import pytest
from sqlmodel import select

import audit
from node import age, decisions, egress, review as node_review
from node.keys import generate
from node.policy import FakePolicyEngine, LocalRules
from store import db, repo
from store.errors import AlreadyPosted, Conflict, IllegalTransition
from store.models import OutgoingMessage
from store.states import EgressState, MessageKind, SubjectType, Verdict
from tests.store_support import NOW, RULES, add_version, fresh_database

KEYS = generate()
NODE = "node-a"


def _sha256(name):
    """What the fake workspace below holds for `name`."""
    return hashlib.sha256(f"contents of {name}".encode()).hexdigest()


FILES = [{"file": "summary.tsv", "size": 10, "sha256": _sha256("summary.tsv"),
          "verdict": None, "reason": None},
         {"file": "log.txt", "size": 10, "sha256": _sha256("log.txt"),
          "verdict": None, "reason": None},
         {"file": "big.tsv", "size": 5000, "sha256": _sha256("big.tsv"),
          "verdict": None, "reason": None}]
RESULT = pyrage.x25519.Identity.generate()
KEEP = 3600


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    bind = fresh_database(tmp_path)[1]
    with db.writing(bind) as session:
        version = add_version(session, result_key=str(RESULT.to_public()))
        repo.add_request(session, request_id="req_1", study_id=version.study_id,
                         study_version=1, study_digest=version.digest,
                         workflow_digest="sha256:w", member="m-01", node=NODE,
                         datasets=[], not_after=NOW, payload_digest="sha256:p",
                         raw=b"{}", now=NOW)
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED, run_id="run_1")
        repo.save_run(session, "run_1", state="COMPLETE", request_id="req_1",
                      workspace_path="/tmp/x", egress_files=FILES)
    return bind


def start(engine, mode, airlock=None, policy=None):
    with db.writing(engine) as session:
        egress.start(session, "run_1", policy or FakePolicyEngine(), airlock, mode=mode,
                     now=NOW)


def run_of(engine):
    with db.reading(engine) as session:
        return repo.get_run(session, "run_1")


def verdicts(engine):
    return {row["file"]: row["verdict"] for row in run_of(engine).egress_files}


def test_the_rules_judge_every_file(engine):
    start(engine, egress.MANUAL)
    assert verdicts(engine) == {"summary.tsv": "pass", "log.txt": "held_back",
                                "big.tsv": "held_back"}


def test_a_file_the_engine_says_nothing_about_stays(engine):
    class Partial(FakePolicyEngine):
        def check(self, run, rules):
            return super().check(run, rules)[1:]
    with db.writing(engine) as session:
        egress.start(session, "run_1", Partial(), None, mode=egress.MANUAL, now=NOW)
    assert verdicts(engine)["summary.tsv"] == "held_back"


def test_manual_mode_waits_for_a_person(engine):
    start(engine, egress.MANUAL)
    assert run_of(engine).egress_state == "awaiting_review"


def test_airlock_mode_hands_over_passing_files_only(engine):
    airlock = egress.FakeAirlock()
    start(engine, egress.AIRLOCK, airlock)
    run = run_of(engine)
    assert run.egress_state == "awaiting_airlock"
    assert airlock.submitted[run.airlock_ticket] == ["summary.tsv"]
    assert run.airlock_at == NOW


def answered(engine, answer):
    airlock = egress.FakeAirlock()
    start(engine, egress.AIRLOCK, airlock)
    airlock.answers[run_of(engine).airlock_ticket] = answer
    with db.writing(engine) as session:
        egress.poll_airlock(session, airlock, KEYS, node=NODE, now=NOW,
                            keep_seconds=KEEP)
    return run_of(engine)


def test_the_airlock_can_say_nothing_yet(engine):
    assert answered(engine, "pending").egress_state == "awaiting_airlock"


def test_the_airlock_can_release(engine):
    run = answered(engine, "released")
    assert run.egress_state == "released" and run.retain_until is None


def test_the_airlock_can_withhold_and_the_clock_starts(engine):
    run = answered(engine, "withheld")
    assert run.egress_state == "withheld"
    assert run.retain_until == NOW + timedelta(seconds=KEEP)


def review(engine, act, user="j.silva", **options):
    start(engine, egress.MANUAL)
    with db.writing(engine) as session:
        return act(session, KEYS, node=NODE, run_id="run_1", user=user, now=NOW,
                   **options).id


def test_a_release_is_signed_and_names_the_user(engine):
    decision = review(engine, egress.release, "a.costa")
    with db.reading(engine) as session:
        row = repo.get_decision(session, decision)
    signed = decisions.verify(row.object_raw, row.signature, KEYS.signing.public_key())
    assert (signed["action"], signed["user"], signed["subject_type"]) == (
        "release", "a.costa", "egress")
    assert run_of(engine).egress_state == "released"


def test_a_release_does_not_start_the_clock(engine):
    review(engine, egress.release)
    assert run_of(engine).retain_until is None


def test_withholding_is_signed_and_starts_the_clock(engine):
    review(engine, egress.withhold, keep_seconds=KEEP)
    run = run_of(engine)
    assert run.egress_state == "withheld"
    assert run.retain_until == NOW + timedelta(seconds=KEEP)
    with db.reading(engine) as session:
        assert repo.decisions_about(session, SubjectType.EGRESS, "run_1")[0].action == "withhold"


def test_nothing_can_be_released_before_the_rules_ran(engine):
    with pytest.raises(IllegalTransition):
        with db.writing(engine) as session:
            egress.release(session, KEYS, node=NODE, run_id="run_1", user="j.silva")


def test_a_release_cannot_skip_the_airlock(engine):
    start(engine, egress.AIRLOCK, egress.FakeAirlock())
    assert run_of(engine).egress_state == "awaiting_airlock"
    with db.writing(engine) as session:
        egress.release(session, KEYS, node=NODE, run_id="run_1", user="j.silva")
    # The state machine allows it from either wait: the page is what refuses it
    # in airlock mode, and tests/test_ui_run.py pins that.
    assert run_of(engine).egress_state == "released"


def test_a_decision_needs_the_trail(engine, monkeypatch):
    start(engine, egress.MANUAL)
    monkeypatch.delenv("BIOCHEF_AUDIT_LOG")
    with pytest.raises(decisions.DecisionError):
        with db.writing(engine) as session:
            egress.release(session, KEYS, node=NODE, run_id="run_1", user="j.silva")
    assert run_of(engine).egress_state == "awaiting_review"


def undo(engine, decision):
    with db.writing(engine) as session:
        egress.undo_review(session, repo.get_decision(session, decision), user="a.costa")


def test_a_release_can_be_undone(engine, tmp_path):
    undo(engine, review(engine, egress.release))
    assert run_of(engine).egress_state == "awaiting_review"
    assert audit.read(str(tmp_path / "audit.jsonl"))[-1]["event"] == "node.decision.undone"


def test_a_withholding_can_be_undone_and_the_clock_stops(engine):
    undo(engine, review(engine, egress.withhold, keep_seconds=KEEP))
    run = run_of(engine)
    assert run.egress_state == "awaiting_review" and run.retain_until is None


def test_a_posted_decision_cannot_be_undone(engine):
    decision = review(engine, egress.release)
    with db.writing(engine) as session:
        repo.mark_posted(session, decision, now=NOW)
    with pytest.raises(Conflict, match="already been sent"):
        undo(engine, decision)


def test_a_review_decision_on_its_way_cannot_be_undone(engine):
    decision = review(engine, egress.release)
    with db.writing(engine) as session:
        repo.claim_for_posting(session, decision, now=NOW)
    with pytest.raises(Conflict, match="already been sent"):
        undo(engine, decision)
    assert run_of(engine).egress_state == "released"


def test_a_sent_result_cannot_be_undone(engine):
    decision = review(engine, egress.release)
    with db.writing(engine) as session:
        repo.set_egress_state(session, "run_1", EgressState.SENT, NOW,
                              retain_seconds=KEEP)
    with pytest.raises(Conflict, match="moved on"):
        undo(engine, decision)


class Workspace:
    def open_read(self, name, regular_only=False):
        return io.BytesIO(f"contents of {name}".encode())


def send(engine, coordinator=None, workspace=Workspace()):
    coordinator = coordinator or egress.FakeCoordinator()
    with db.writing(engine) as session:
        egress.seal_released(session, KEYS, lambda run: workspace, node=NODE,
                             keep_seconds=KEEP, now=NOW)
    egress.send_messages(engine, KEYS, coordinator, keep_seconds=KEEP, now=NOW)
    return coordinator


def released(engine):
    review(engine, egress.release)
    return send(engine).posted[0]


def test_a_release_is_sent_and_the_clock_starts(engine):
    released(engine)
    run = run_of(engine)
    assert run.egress_state == "sent"
    assert run.retain_until == NOW + timedelta(seconds=KEEP)


def test_a_run_accepted_before_the_study_ended_still_has_its_result_released(engine):
    with db.writing(engine) as session:
        version = repo.study_version_named(session, "st-01", 1)
        version.ends_at = NOW - timedelta(hours=1)
    document = released(engine)
    assert run_of(engine).egress_state == "sent"
    box = base64.b64decode(document["ciphertext"])
    archive = tarfile.open(fileobj=io.BytesIO(pyrage.decrypt(box, [RESULT])))
    assert archive.getnames() == ["summary.tsv"]


def test_only_passing_files_are_in_the_result(engine):
    document = released(engine)
    box = base64.b64decode(document["ciphertext"])
    archive = tarfile.open(fileobj=io.BytesIO(pyrage.decrypt(box, [RESULT])))
    assert archive.getnames() == ["summary.tsv"]


def test_the_result_is_encrypted_for_the_submitter_only(engine):
    document = released(engine)
    box = base64.b64decode(document["ciphertext"])
    with pytest.raises(pyrage.DecryptError):
        pyrage.decrypt(box, [pyrage.x25519.Identity.generate()])


def test_the_statement_follows_the_contract_and_is_signed(engine):
    document = released(engine)
    statement = document["statement"]
    assert statement["_type"] == "https://in-toto.io/Statement/v1"
    assert statement["predicateType"] == "https://biochef.app/partial/v1"
    assert statement["predicate"]["request_id"] == "req_1"
    digest = hashlib.sha256(b"contents of summary.tsv").hexdigest()
    assert statement["subject"] == [{"name": "summary.tsv", "digest": {"sha256": digest}}]
    data = decisions.canonical(statement)
    KEYS.signing.public_key().verify(
        base64.urlsafe_b64decode(document["signature"] + "=" * (
            -len(document["signature"]) % 4)), data)


def test_a_result_is_sent_once(engine):
    review(engine, egress.release)
    first = send(engine)
    second = send(engine)
    assert len(first.posted) == 1 and second.posted == []


def test_a_workspace_that_is_gone_waits_rather_than_sends(engine):
    review(engine, egress.release)
    coordinator = egress.FakeCoordinator()
    with db.writing(engine) as session:
        egress.seal_released(session, KEYS, lambda run: None, node=NODE,
                             keep_seconds=KEEP, now=NOW)
    egress.send_messages(engine, KEYS, coordinator, keep_seconds=KEEP, now=NOW)
    assert coordinator.posted == [] and run_of(engine).egress_state == "released"


def test_the_statement_names_the_ciphertext_it_carries(engine):
    document = released(engine)
    box = base64.b64decode(document["ciphertext"])
    predicate = document["statement"]["predicate"]
    assert predicate["decision"] == "released"
    assert predicate["ciphertext_digest"] == "sha256:" + hashlib.sha256(box).hexdigest()
    assert predicate["ciphertext_size"] == len(box)
    assert set(document) == {"node", "attempt", "statement", "signature", "ciphertext"}


def test_a_post_that_fails_is_tried_again_and_the_run_waits(engine):
    review(engine, egress.release)

    class Down:
        posted = []

        def post_result(self, partial):
            raise OSError("down")

    send(engine, Down())
    assert run_of(engine).egress_state == "released"
    assert len(send(engine).posted) == 1 and run_of(engine).egress_state == "sent"


def test_a_withheld_statement_has_no_subject_and_no_ciphertext(engine):
    with db.reading(engine) as session:
        request = repo.get_request(session, "req_1")
    document = egress.partial(KEYS, request, "age1x", egress.WITHHELD, node=NODE)
    assert document["ciphertext"] is None
    assert document["statement"]["subject"] == []
    assert document["statement"]["predicate"]["decision"] == "withheld"
    assert document["statement"]["predicate"]["ciphertext_digest"] is None


def test_the_fake_airlock_answers_pending_by_default():
    assert egress.FakeAirlock().status("anything") == "pending"


def test_the_rules_used_are_the_studys():
    class Row:
        egress_files = FILES
    verdicts = FakePolicyEngine().check(Row, RULES)
    assert [row.verdict for row in verdicts] == ["pass", "held_back", "held_back"]


# The withheld notice, kept for part 8 to send


def notice(engine):
    with db.reading(engine) as session:
        return repo.last_message_of(session, "run_1", MessageKind.WITHHELD_RESULT)


def test_withholding_keeps_a_signed_notice_waiting_to_be_sent(engine):
    review(engine, egress.withhold, keep_seconds=KEEP)
    row = notice(engine)
    assert row.sent_at is None and row.created_at == NOW
    document = json.loads(row.document)
    assert document["statement"]["predicate"]["decision"] == "withheld"
    assert document["ciphertext"] is None
    assert document["statement"]["subject"] == []
    statement = decisions.canonical(document["statement"])
    signature = base64.urlsafe_b64decode(document["signature"] + "==")
    KEYS.signing.public_key().verify(signature, statement)
    fingerprint = "sha256:" + hashlib.sha256(str(RESULT.to_public()).encode()).hexdigest()
    assert document["statement"]["predicate"]["recipient_keys"] == [fingerprint]


def test_the_notice_is_the_canonical_form_of_what_was_signed(engine):
    review(engine, egress.withhold, keep_seconds=KEEP)
    row = notice(engine)
    assert decisions.canonical(json.loads(row.document)) == row.document


def test_the_airlock_withholding_keeps_a_notice_too(engine):
    answered(engine, "withheld")
    assert notice(engine) is not None


def test_a_release_keeps_no_notice(engine):
    review(engine, egress.release)
    assert notice(engine) is None


def test_the_airlock_releasing_keeps_no_notice(engine):
    answered(engine, "released")
    assert notice(engine) is None


def test_the_notice_is_audited(engine, tmp_path):
    review(engine, egress.withhold, keep_seconds=KEEP)
    event = [row for row in audit.read(str(tmp_path / "audit.jsonl"))
             if row["event"] == "node.egress.notice"][0]
    assert (event["run_id"], event["decision"], event["message_id"]) == (
        "run_1", "withheld", notice(engine).id)
    assert event["signed_by"] == KEYS.signing_fingerprint


def test_undoing_a_withholding_drops_its_notice(engine):
    undo(engine, review(engine, egress.withhold, keep_seconds=KEEP))
    assert notice(engine) is None


def test_a_withholding_whose_notice_went_cannot_be_undone(engine):
    decision = review(engine, egress.withhold, keep_seconds=KEEP)
    with db.writing(engine) as session:
        repo.mark_message_sent(session, notice(engine).id, now=NOW)
    with pytest.raises(Conflict, match="already been told"):
        undo(engine, decision)
    assert run_of(engine).egress_state == "withheld"
    assert notice(engine).sent_at == NOW


def test_withholding_again_after_an_undo_keeps_a_new_notice(engine):
    undo(engine, review(engine, egress.withhold, keep_seconds=KEEP))
    with db.writing(engine) as session:
        egress.withhold(session, KEYS, node=NODE, run_id="run_1", user="j.silva", now=NOW,
                        keep_seconds=KEEP)
    assert notice(engine) is not None


def test_unsent_messages_are_listed_and_sent_once(engine):
    review(engine, egress.withhold, keep_seconds=KEEP)
    with db.writing(engine) as session:
        waiting = repo.unsent_messages(session)
        assert [row.run_id for row in waiting] == ["run_1"]
        repo.mark_message_sent(session, waiting[0].id, now=NOW)
        assert repo.unsent_messages(session) == []
    with pytest.raises(AlreadyPosted):
        with db.writing(engine) as session:
            repo.mark_message_sent(session, notice(engine).id, now=NOW)


def test_no_trail_no_notice(engine, monkeypatch):
    start(engine, egress.MANUAL)
    monkeypatch.delenv("BIOCHEF_AUDIT_LOG")
    with pytest.raises(decisions.DecisionError):
        with db.writing(engine) as session:
            egress.keep_withheld_notice(session, KEYS, "run_1", node=NODE, now=NOW)
    assert notice(engine) is None


def test_a_notice_cannot_be_rewritten(engine):
    review(engine, egress.withhold, keep_seconds=KEEP)
    with pytest.raises(Exception):
        with db.writing(engine) as session:
            repo.message_of(session, "run_1", MessageKind.WITHHELD_RESULT).document = b"x"
    assert notice(engine).document != b"x"


# Without the Policy Engine: the agent's own check (section 6.5)


def local(engine, mode=egress.MANUAL, airlock=None, rules=None):
    if rules is not None:
        with db.writing(engine) as session:
            repo.study_version_named(session, "st-01", 1).output_rules = rules
    start(engine, mode, airlock, LocalRules())
    return run_of(engine)


def test_the_agent_checks_types_and_sizes_itself(engine):
    run = local(engine)
    assert {row["file"]: row["verdict"] for row in run.egress_files} == {
        "summary.tsv": "pass", "log.txt": "held_back", "big.tsv": "held_back"}


def test_what_it_cannot_check_is_marked_on_every_passing_file(engine):
    run = local(engine)
    assert run.egress_files[0]["unverified"] == ["min_count", "aggregates_only"]
    assert egress.unverified(run) == ["min_count", "aggregates_only"]


def test_held_back_files_carry_no_marking(engine):
    run = local(engine)
    assert all(row["unverified"] == [] for row in run.egress_files
               if row["verdict"] == "held_back")


def test_rules_the_study_does_not_set_are_not_marked(engine):
    rules = {"types": ["tsv"], "max_bytes": 100}
    assert egress.unverified(local(engine, rules=rules)) == []


def test_aggregates_only_false_is_nothing_to_verify(engine):
    rules = {"types": ["tsv"], "aggregates_only": False}
    assert egress.unverified(local(engine, rules=rules)) == []


def test_releasing_unverified_rules_needs_a_confirmation(engine):
    local(engine)
    with pytest.raises(Conflict, match="min_count and aggregates_only have not been"):
        with db.writing(engine) as session:
            egress.release(session, KEYS, node=NODE, run_id="run_1", user="j.silva",
                           now=NOW)
    assert run_of(engine).egress_state == "awaiting_review"


def test_a_confirmed_release_is_signed_and_says_what_was_not_verified(engine, tmp_path):
    local(engine)
    with db.writing(engine) as session:
        decision = egress.release(session, KEYS, node=NODE, run_id="run_1",
                                  user="j.silva", now=NOW, confirm_unverified=True).id
    with db.reading(engine) as session:
        row = repo.get_decision(session, decision)
    signed = decisions.verify(row.object_raw, row.signature, KEYS.signing.public_key())
    assert signed["reason"] == ("released with rules not verified: min_count, "
                                "aggregates_only")
    assert audit.read(str(tmp_path / "audit.jsonl"))[-1]["reason"] == signed["reason"]


def test_a_release_with_everything_verified_needs_no_confirmation(engine):
    decision = review(engine, egress.release)
    with db.reading(engine) as session:
        assert repo.get_decision(session, decision).reason is None


def test_the_airlock_gets_the_same_marking(engine):
    airlock = egress.FakeAirlock()
    run = local(engine, egress.AIRLOCK, airlock)
    assert airlock.unverified[run.airlock_ticket] == ["min_count", "aggregates_only"]
    assert airlock.submitted[run.airlock_ticket] == ["summary.tsv"]


def test_the_fake_engine_marks_nothing(engine):
    airlock = egress.FakeAirlock()
    start(engine, egress.AIRLOCK, airlock)
    assert airlock.unverified[run_of(engine).airlock_ticket] == []


def test_the_studys_rules_verdict_says_what_stays_open():
    verdict = LocalRules().check_rules({**RULES, "aggregates_only": True})
    assert verdict.acceptable is False
    assert "min_count and aggregates_only cannot be" in verdict.text
    assert LocalRules().check_rules({"types": ["tsv"]}).acceptable is True


# Rule 6.2.10: a refusal leaves the store as it was, even for a caller that
# catches the error and commits. Here it would be a result released with no
# signed decision behind it.


def snapshot(engine):
    """The run's egress, its messages and every decision about it."""
    with db.reading(engine) as session:
        run = repo.get_run(session, "run_1")
        rows = [(run.egress_state, run.retain_until, run.cancel_requested)]
        rows += [(kind, getattr(repo.message_of(session, "run_1", kind), "id", None))
                 for kind in MessageKind]
        for subject in (SubjectType.EGRESS, SubjectType.RUN):
            rows += [(row.id, row.action, row.user)
                     for row in repo.decisions_about(session, subject, "run_1")]
        return rows


def caught_and_committed(engine, call):
    before = snapshot(engine)
    with db.writing(engine) as session:
        try:
            call(session)
        except decisions.DecisionError:
            pass
        else:
            pytest.fail("the call was not refused")
    assert snapshot(engine) == before


def test_a_refused_release_caught_and_committed_changes_nothing(engine):
    start(engine, egress.MANUAL)
    caught_and_committed(engine, lambda session: egress.release(
        session, KEYS, node=NODE, run_id="run_1", user=""))


def test_a_release_with_no_trail_caught_and_committed_changes_nothing(engine,
                                                                       monkeypatch):
    start(engine, egress.MANUAL)
    monkeypatch.delenv("BIOCHEF_AUDIT_LOG")
    caught_and_committed(engine, lambda session: egress.release(
        session, KEYS, node=NODE, run_id="run_1", user="j.silva"))


def test_a_refused_withholding_caught_and_committed_changes_nothing(engine):
    start(engine, egress.MANUAL)
    caught_and_committed(engine, lambda session: egress.withhold(
        session, KEYS, node=NODE, run_id="run_1", user="", keep_seconds=KEEP))


@pytest.mark.parametrize("act", [egress.release, egress.withhold])
def test_a_refused_undo_caught_and_committed_changes_nothing(engine, act):
    options = {"keep_seconds": KEEP} if act is egress.withhold else {}
    decision = review(engine, act, **options)
    caught_and_committed(engine, lambda session: egress.undo_review(
        session, repo.get_decision(session, decision), user=""))


def test_a_refused_cancel_caught_and_committed_changes_nothing(engine):
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="RUNNING")
    caught_and_committed(engine, lambda session: node_review.cancel_run(
        session, KEYS, node=NODE, run_id="run_1", user=""))


# What a release lets out, and what leaves


class PassesEverything(FakePolicyEngine):
    """A policy that passes every file, whatever it is."""

    def check(self, run, rules):
        from node.policy import FileVerdict
        return [FileVerdict(entry["file"], "pass", "allowed type")
                for entry in run.egress_files]


def test_a_file_held_when_listed_stays_held_whatever_the_rules_say(engine):
    held = {"file": "pipe.tsv", "size": None, "sha256": None, "verdict": "held_back",
            "reason": "could not be read as a regular file: not a regular file"}
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE", egress_files=FILES + [held])
        egress.start(session, "run_1", PassesEverything(), None, mode=egress.MANUAL, now=NOW)
    files = {row["file"]: row for row in run_of(engine).egress_files}
    assert files["summary.tsv"]["verdict"] == "pass"
    assert files["pipe.tsv"]["verdict"] == "held_back"
    assert files["pipe.tsv"]["reason"] == held["reason"]


def test_the_release_hash_covers_names_and_digests_in_any_order():
    first = [{"file": "a.tsv", "sha256": "1" * 64}, {"file": "b.tsv", "sha256": "2" * 64}]
    assert egress.files_hash(first) == egress.files_hash(list(reversed(first)))
    assert egress.files_hash(first).startswith("sha256:")
    renamed = [{**first[0], "file": "c.tsv"}, first[1]]
    changed = [{**first[0], "sha256": "3" * 64}, first[1]]
    assert egress.files_hash(renamed) != egress.files_hash(first)
    assert egress.files_hash(changed) != egress.files_hash(first)


def test_a_release_signs_the_hash_of_what_it_lets_out(engine):
    decision = review(engine, egress.release)
    with db.reading(engine) as session:
        row = repo.get_decision(session, decision)
    signed = decisions.verify(row.object_raw, row.signature, KEYS.signing.public_key())
    expected = egress.files_hash([{"file": "summary.tsv",
                                   "sha256": _sha256("summary.tsv")}])
    assert signed["subject_hash"] == expected == row.subject_hash


def test_a_release_of_files_listed_without_a_digest_is_refused(engine):
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE",
                      egress_files=[{**row, "sha256": None} for row in FILES])
    start(engine, egress.MANUAL)
    with pytest.raises(Conflict, match="no recorded sha256"):
        with db.writing(engine) as session:
            egress.release(session, KEYS, node=NODE, run_id="run_1", user="j.silva",
                           now=NOW)
    assert run_of(engine).egress_state == "awaiting_review"


def only_a_notice(posted):
    """What left is the signed withheld notice, and no result."""
    return ([document["statement"]["predicate"]["decision"] for document in posted]
            == ["withheld"] and all(document["ciphertext"] is None for document in posted))


def events(tmp_path, name):
    return [row for row in audit.read(str(tmp_path / "audit.jsonl"))
            if row["event"] == name]


def test_what_is_sent_is_audited(engine, tmp_path):
    released(engine)
    sent = events(tmp_path, "node.egress.sent")
    assert len(sent) == 1
    assert (sent[0]["run_id"], sent[0]["request_id"]) == ("run_1", "req_1")
    assert sent[0]["files"] == [{"file": "summary.tsv", "sha256": _sha256("summary.tsv")}]
    assert sent[0]["signed_by"] == KEYS.signing_fingerprint
    assert "ciphertext" not in sent[0] and "contents" not in json.dumps(sent[0])


class Changed(Workspace):
    def open_read(self, name, regular_only=False):
        return io.BytesIO(b"something else")


class Unreadable(Workspace):
    def open_read(self, name, regular_only=False):
        from workspace import UnsafeName
        raise UnsafeName(f"{name!r} is not a regular file")


@pytest.mark.parametrize("workspace", [Changed(), Unreadable()])
def test_files_that_are_not_what_was_released_are_withheld(engine, tmp_path, workspace):
    review(engine, egress.release)
    coordinator = send(engine, workspace=workspace)
    assert only_a_notice(coordinator.posted)
    run = run_of(engine)
    assert run.egress_state == "withheld"
    assert run.retain_until == NOW + timedelta(seconds=KEEP)
    assert (json.loads(notice(engine).document)["statement"]["predicate"]["decision"]
            == "withheld")
    stopped = events(tmp_path, "node.egress.not_sent")
    assert len(stopped) == 1 and stopped[0]["run_id"] == "run_1"
    assert "summary.tsv" in stopped[0]["reason"]
    assert events(tmp_path, "node.egress.sent") == []


def test_the_airlock_release_is_checked_too(engine, tmp_path):
    answered(engine, "released")
    coordinator = send(engine, workspace=Changed())
    assert only_a_notice(coordinator.posted)
    assert run_of(engine).egress_state == "withheld"
    assert notice(engine) is not None


def test_a_withheld_send_cannot_be_undone(engine):
    decision = review(engine, egress.release)
    send(engine, workspace=Changed())
    with pytest.raises(Conflict, match="moved on"):
        undo(engine, decision)


@pytest.mark.parametrize("policy", [LocalRules(), FakePolicyEngine()])
def test_the_rules_hold_back_a_file_with_no_size(policy):
    class Row:
        egress_files = [{"file": "pipe.tsv", "size": None, "sha256": None,
                         "verdict": "held_back", "reason": "could not be read"}]
    verdict = policy.check(Row, {**RULES, "max_bytes": 10})[0]
    assert verdict.verdict == "held_back"


def test_a_file_with_no_recorded_digest_is_withheld_and_says_so(engine, tmp_path):
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE",
                      egress_files=[{**row, "sha256": None} for row in FILES])
    answered(engine, "released")
    assert only_a_notice(send(engine).posted)
    assert run_of(engine).egress_state == "withheld"
    assert "no recorded sha256" in events(tmp_path, "node.egress.not_sent")[0]["reason"]


def test_a_withheld_notice_names_the_coordinators_task(engine):
    with db.writing(engine) as session:
        repo.put_task(session, task_id="tk_9", attempt=2, lease_id="ls_9", request_id="req_1",
                      now=NOW)
    review(engine, egress.withhold, keep_seconds=KEEP)
    predicate = json.loads(notice(engine).document)["statement"]["predicate"]
    assert (predicate["task_id"], predicate["attempt"]) == ("tk_9", 2)


# Sending, and giving up (part 8)


class Refusing:
    """A coordinator that answers every post with `status`, as Client.call raises."""

    def __init__(self, status):
        self.status, self.tried = status, 0

    def post_result(self, partial):
        from node.coordinator import CoordinatorError
        self.tried += 1
        raise CoordinatorError(f"POST /commit: {self.status}", self.status)


def result_message(engine):
    with db.reading(engine) as session:
        return repo.last_message_of(session, "run_1", MessageKind.RELEASED_RESULT)


def a_task(engine, lost=None):
    with db.writing(engine) as session:
        repo.put_task(session, task_id="tk_1", attempt=1, lease_id="ls_1", request_id="req_1",
                      now=NOW)
        if lost:
            repo.mark_task_lost(session, "tk_1", 1, lost, NOW)


def test_a_withheld_notice_goes_through_send_messages(engine, tmp_path):
    review(engine, egress.withhold, keep_seconds=KEEP)
    coordinator = egress.FakeCoordinator()
    egress.send_messages(engine, KEYS, coordinator, keep_seconds=KEEP, now=NOW)
    assert only_a_notice(coordinator.posted)
    assert coordinator.posted[0] == json.loads(notice(engine).document)
    assert notice(engine).sent_at == NOW and run_of(engine).egress_state == "withheld"
    assert events(tmp_path, "node.egress.sent") == []
    egress.send_messages(engine, KEYS, coordinator, keep_seconds=KEEP, now=NOW)
    assert len(coordinator.posted) == 1


def test_the_ciphertext_waits_beside_the_statement_and_goes_once_sent(engine):
    review(engine, egress.release)
    send(engine, Refusing(503))
    row = result_message(engine)
    stored = json.loads(row.document)
    assert "ciphertext" not in stored and row.ciphertext is not None
    predicate = stored["statement"]["predicate"]
    assert predicate["ciphertext_digest"] == "sha256:" + hashlib.sha256(row.ciphertext).hexdigest()
    assert predicate["ciphertext_size"] == len(row.ciphertext)
    kept = row.ciphertext
    posted = send(engine).posted[0]
    assert base64.b64decode(posted["ciphertext"]) == kept
    row = result_message(engine)
    assert row.sent_at == NOW and row.ciphertext is None
    assert json.loads(row.document) == stored


def test_a_ciphertext_may_only_be_cleared(engine):
    review(engine, egress.release)
    send(engine, Refusing(503))
    with pytest.raises(Exception, match="may only be cleared"):
        with db.writing(engine) as session:
            repo.message_of(session, "run_1", MessageKind.RELEASED_RESULT).ciphertext = b"x"
    assert result_message(engine).ciphertext not in (None, b"x")


def test_an_outage_is_tried_again_and_nothing_is_given_up(engine, tmp_path):
    review(engine, egress.release)
    coordinator = Refusing(503)
    send(engine, coordinator)
    send(engine, coordinator)
    assert coordinator.tried == 2
    row = result_message(engine)
    assert (row.abandoned_at, row.sent_at) == (None, None) and row.ciphertext is not None
    assert run_of(engine).egress_state == "released"
    assert events(tmp_path, "node.egress.not_delivered") == []


def test_a_result_whose_task_was_canceled_is_given_up_and_says_so(engine, tmp_path):
    a_task(engine)
    review(engine, egress.release)
    send(engine, Refusing(503))
    with db.writing(engine) as session:
        repo.mark_task_lost(session, "tk_1", 1, "canceled", NOW)
    coordinator = egress.FakeCoordinator()
    send(engine, coordinator)
    send(engine, coordinator)
    assert coordinator.posted == []
    row = result_message(engine)
    assert (row.abandoned_at, row.abandoned_reason) == (NOW, "task_canceled")
    assert row.ciphertext is None and row.sent_at is None
    run = run_of(engine)
    assert run.egress_state == "undelivered"
    assert run.retain_until == NOW + timedelta(seconds=KEEP)
    said = events(tmp_path, "node.egress.not_delivered")
    assert [(e["run_id"], e["kind"], e["reason"]) for e in said] == [
        ("run_1", "released_result", "task_canceled")]


@pytest.mark.parametrize("status", [409, 422])
def test_a_result_the_coordinator_refuses_for_good_is_given_up(engine, status):
    a_task(engine)
    review(engine, egress.release)
    coordinator = Refusing(status)
    send(engine, coordinator)
    send(engine, coordinator)
    assert coordinator.tried == 1
    assert result_message(engine).abandoned_reason == f"result_{status}"
    assert run_of(engine).egress_state == "undelivered"
    with db.reading(engine) as session:
        lost = repo.find_task(session, "tk_1", 1).lost_reason
    assert lost == ("result_404" if status == 404 else None)


def test_a_notice_whose_task_was_let_go_is_given_up_and_the_run_stays_withheld(engine):
    a_task(engine, lost="canceled")
    review(engine, egress.withhold, keep_seconds=KEEP)
    coordinator = egress.FakeCoordinator()
    egress.send_messages(engine, KEYS, coordinator, keep_seconds=KEEP, now=NOW)
    assert coordinator.posted == []
    assert notice(engine).abandoned_reason == "task_canceled"
    assert run_of(engine).egress_state == "withheld"


def test_a_message_given_up_cannot_be_sent_or_given_up_after_it_was_sent(engine):
    review(engine, egress.withhold, keep_seconds=KEEP)
    egress.send_messages(engine, KEYS, egress.FakeCoordinator(), keep_seconds=KEEP, now=NOW)
    with pytest.raises(AlreadyPosted):
        with db.writing(engine) as session:
            repo.abandon_message(session, notice(engine).id, "late", NOW)


# A lost attempt is not a lost result (#166)


def send_at(engine, now, coordinator=None):
    coordinator = coordinator or egress.FakeCoordinator()
    with db.writing(engine) as session:
        egress.seal_released(session, KEYS, lambda run: Workspace(), node=NODE,
                             keep_seconds=KEEP, now=now)
    egress.send_messages(engine, KEYS, coordinator, keep_seconds=KEEP, now=now)
    return coordinator


def released_messages(engine):
    with db.reading(engine) as session:
        return list(session.exec(select(OutgoingMessage)
                                 .where(OutgoingMessage.kind == "released_result")
                                 .order_by(OutgoingMessage.id)))


def sealed_then_lost(engine, coordinator=None):
    """A result sealed for attempt 1, whose lease the coordinator let go."""
    a_task(engine)
    review(engine, egress.release)
    send(engine, Refusing(503))
    with db.writing(engine) as session:
        repo.mark_task_lost(session, "tk_1", 1, "lease_not_valid", NOW)
    return send(engine, coordinator)


def second_attempt(engine):
    with db.writing(engine) as session:
        repo.put_task(session, task_id="tk_1", attempt=2, lease_id="ls_2",
                      request_id="req_1", now=NOW)


def test_a_result_whose_lease_was_lost_is_sealed_for_the_next_attempt(engine, tmp_path):
    assert sealed_then_lost(engine).posted == []
    first = result_message(engine)
    assert (first.abandoned_reason, first.ciphertext, first.sent_at) == (
        "task_lease_not_valid", None, None)
    assert run_of(engine).egress_state == "released"
    held = events(tmp_path, "node.egress.held_for_attempt")
    assert [(e["run_id"], e["request_id"], e["kind"], e["reason"]) for e in held] == [
        ("run_1", "req_1", "released_result", "task_lease_not_valid")]

    second_attempt(engine)
    coordinator = send(engine)
    assert len(coordinator.posted) == 1
    assert coordinator.posted[0]["statement"]["predicate"]["attempt"] == 2
    assert coordinator.posted[0]["attempt"] == 2
    messages = released_messages(engine)
    assert [(m.abandoned_reason, m.sent_at) for m in messages] == [
        ("task_lease_not_valid", None), (None, NOW)]
    assert run_of(engine).egress_state == "sent"
    assert len(events(tmp_path, "node.egress.sent")) == 1
    assert events(tmp_path, "node.egress.not_delivered") == []


def test_a_result_with_no_new_attempt_in_time_is_not_delivered(engine, tmp_path):
    sealed_then_lost(engine)
    later = NOW + timedelta(seconds=KEEP + 1)
    assert send_at(engine, later).posted == []
    run = run_of(engine)
    assert run.egress_state == "undelivered"
    assert run.retain_until == later + timedelta(seconds=KEEP)
    assert len(released_messages(engine)) == 1
    said = events(tmp_path, "node.egress.not_delivered")
    assert [(e["run_id"], e["kind"], e["reason"]) for e in said] == [
        ("run_1", "released_result", "no_attempt_in_time")]


def test_a_404_on_the_post_waits_for_the_next_attempt(engine, tmp_path):
    a_task(engine)
    review(engine, egress.release)
    send(engine, Refusing(404))
    with db.reading(engine) as session:
        assert repo.find_task(session, "tk_1", 1).lost_reason == "result_404"
    assert result_message(engine).abandoned_reason == "result_404"
    assert run_of(engine).egress_state == "released"
    assert events(tmp_path, "node.egress.not_delivered") == []
    second_attempt(engine)
    coordinator = send(engine)
    assert [p["statement"]["predicate"]["attempt"] for p in coordinator.posted] == [2]
    assert run_of(engine).egress_state == "sent"


def test_a_request_delivered_by_file_is_sealed_and_sent_as_before(engine):
    review(engine, egress.release)
    coordinator = send(engine)
    assert [p["statement"]["predicate"]["attempt"] for p in coordinator.posted] == [1]
    assert run_of(engine).egress_state == "sent"


def test_ticks_while_waiting_change_nothing(engine, tmp_path):
    sealed_then_lost(engine)
    for _ in range(3):
        assert send(engine).posted == []
    assert len(released_messages(engine)) == 1
    assert len(events(tmp_path, "node.egress.held_for_attempt")) == 1
    assert run_of(engine).egress_state == "released"


# Nothing is sealed to a key the study no longer lists (#174)


SAME = {"kty": "EC"}
"""The signing key add_version lists for everyone."""
OTHER = {"kty": "EC", "crv": "P-256", "x": "other", "y": "other"}


@pytest.fixture
def engine_b(tmp_path, monkeypatch):
    """As `engine`, with v1 approved, proposed by p, and the request by b."""
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    bind = fresh_database(tmp_path)[1]
    with db.writing(bind) as session:
        version = add_version(session, members=("p", "b"),
                              result_key=str(RESULT.to_public()))
        repo.approve_study_version(session, version.id, now=NOW)
        repo.add_request(session, request_id="req_1", study_id=version.study_id,
                         study_version=1, study_digest=version.digest,
                         workflow_digest="sha256:w", member="b", node=NODE,
                         datasets=[], not_after=NOW, payload_digest="sha256:p",
                         raw=b"{}", now=NOW)
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED, run_id="run_1")
        repo.save_run(session, "run_1", state="COMPLETE", request_id="req_1",
                      workspace_path="/tmp/x", egress_files=FILES)
    return bind


def newer(engine, listed):
    """Version 2 of the same study, proposed by p: {member: (signing key, result key)}."""
    with db.writing(engine) as session:
        row = repo.add_study_version(
            session, study_id="st-01", version=2, digest="sha256:st-01-2",
            raw=b'{"v":2}', goal="A study", proposer="p",
            members=[{"member": name} for name in listed], nodes=[],
            datasets=["EGAD1"], output_rules=RULES, now=NOW)
        for name, (signing_key, result_key) in listed.items():
            repo.add_member_key(session, study_version_id=row.id, member=name,
                                ls_aai_id=f"{name}@example.org", signing_key=signing_key,
                                result_key=result_key, binding_token="token")


def withheld_for_keys(engine, tmp_path):
    assert run_of(engine).egress_state == "withheld"
    assert notice(engine) is not None and result_message(engine) is None
    said = events(tmp_path, "node.egress.not_sealed")
    assert [(e["run_id"], e["request_id"], e["reason"]) for e in said] == [
        ("run_1", "req_1", "the member's keys are no longer in the study")]
    assert events(tmp_path, "node.egress.not_sent") == []


def test_a_result_for_a_member_a_newer_version_removed_is_withheld(engine_b, tmp_path):
    review(engine_b, egress.release)
    newer(engine_b, {"p": (SAME, "age1p")})
    assert only_a_notice(send(engine_b).posted)
    withheld_for_keys(engine_b, tmp_path)


def test_a_result_key_a_newer_version_replaced_is_withheld(engine_b, tmp_path):
    review(engine_b, egress.release)
    newer(engine_b, {"p": (SAME, "age1p"), "b": (SAME, "age1other")})
    assert only_a_notice(send(engine_b).posted)
    withheld_for_keys(engine_b, tmp_path)


def test_a_newer_version_with_another_proposer_key_seals_as_before(engine_b, tmp_path):
    review(engine_b, egress.release)
    newer(engine_b, {"p": (OTHER, "age1p")})
    assert len(send(engine_b).posted) == 1
    assert run_of(engine_b).egress_state == "sent"
    assert events(tmp_path, "node.egress.not_sealed") == []


def test_a_member_a_newer_version_keeps_is_sealed_as_before(engine_b, tmp_path):
    review(engine_b, egress.release)
    newer(engine_b, {"p": (SAME, "age1p"), "b": (SAME, str(RESULT.to_public()))})
    assert len(send(engine_b).posted) == 1
    assert run_of(engine_b).egress_state == "sent"


def withdraw(engine, number):
    with db.writing(engine) as session:
        row = repo.study_version_named(session, "st-01", number)
        repo.withdraw_study_version(session, row.id, now=NOW)


def approve(engine, number, *members):
    with db.writing(engine) as session:
        row = repo.study_version_named(session, "st-01", number)
        for name in members:
            repo.mark_identity_verified(session, row.id, name,
                                        {"sub": f"{name}@example.org"})
        repo.approve_study_version(session, row.id, now=NOW)


def test_withdrawing_the_approved_version_brings_no_key_back(engine_b, tmp_path):
    newer(engine_b, {"p": (SAME, "age1p")})
    withdraw(engine_b, 1)
    review(engine_b, egress.release)
    assert only_a_notice(send(engine_b).posted)
    withheld_for_keys(engine_b, tmp_path)


def test_withdrawing_the_version_that_took_a_member_out_brings_no_key_back(
        engine_b, tmp_path):
    # Signed with another proposer key, so only its approval took b out.
    newer(engine_b, {"p": (OTHER, "age1p")})
    approve(engine_b, 2, "p")
    withdraw(engine_b, 2)
    review(engine_b, egress.release)
    assert only_a_notice(send(engine_b).posted)
    withheld_for_keys(engine_b, tmp_path)


def test_a_member_every_version_lists_is_sealed_after_a_withdrawal(engine_b):
    newer(engine_b, {"p": (SAME, "age1p"), "b": (SAME, str(RESULT.to_public()))})
    withdraw(engine_b, 1)
    review(engine_b, egress.release)
    assert len(send(engine_b).posted) == 1
    assert run_of(engine_b).egress_state == "sent"


def test_a_result_kept_for_the_next_attempt_is_checked_again(engine_b, tmp_path):
    assert sealed_then_lost(engine_b).posted == []
    assert run_of(engine_b).egress_state == "released"
    newer(engine_b, {"p": (SAME, "age1p")})
    second_attempt(engine_b)
    assert only_a_notice(send(engine_b).posted)
    assert run_of(engine_b).egress_state == "withheld"
    said = events(tmp_path, "node.egress.not_sealed")
    assert [(e["run_id"], e["request_id"], e["reason"]) for e in said] == [
        ("run_1", "req_1", "the member's keys are no longer in the study")]
    assert events(tmp_path, "node.egress.not_sent") == []


def test_a_result_sealed_before_a_newer_version_is_not_posted(engine_b, tmp_path):
    review(engine_b, egress.release)
    send(engine_b, Refusing(503))
    newer(engine_b, {"p": (SAME, "age1p")})
    coordinator = egress.FakeCoordinator()
    send(engine_b, coordinator)
    send(engine_b, coordinator)
    assert only_a_notice(coordinator.posted)
    assert run_of(engine_b).egress_state == "withheld"
    row = result_message(engine_b)
    assert (row.abandoned_reason, row.ciphertext, row.sent_at) == ("keys_not_listed", None, None)
    assert notice(engine_b) is not None
    said = events(tmp_path, "node.egress.not_sealed")
    assert [(e["run_id"], e["request_id"], e["reason"]) for e in said] == [
        ("run_1", "req_1", "the member's keys are no longer in the study")]
    assert events(tmp_path, "node.egress.not_sent") == []
    assert events(tmp_path, "node.egress.sent") == []


def test_a_result_sealed_before_a_version_that_does_not_count_is_posted(engine_b):
    review(engine_b, egress.release)
    send(engine_b, Refusing(503))
    newer(engine_b, {"p": (OTHER, "age1p")})
    coordinator = egress.FakeCoordinator()
    send(engine_b, coordinator)
    send(engine_b, coordinator)
    assert [p["statement"]["predicate"]["decision"] for p in coordinator.posted] == ["released"]
    assert run_of(engine_b).egress_state == "sent"


def test_a_result_sealed_for_a_member_who_stays_is_posted(engine_b):
    review(engine_b, egress.release)
    send(engine_b, Refusing(503))
    newer(engine_b, {"p": (SAME, "age1p"), "b": (SAME, str(RESULT.to_public()))})
    coordinator = egress.FakeCoordinator()
    send(engine_b, coordinator)
    send(engine_b, coordinator)
    assert [p["statement"]["predicate"]["decision"] for p in coordinator.posted] == ["released"]
    assert run_of(engine_b).egress_state == "sent"


def test_a_run_accepted_before_its_proposer_ended_the_study_still_has_its_result_released(
        engine):
    with db.writing(engine) as session:
        repo.put_study_end(session, study_id="st-01", version=1,
                           ends_at=NOW - timedelta(hours=1), at=NOW, raw=b"{}")
    released(engine)
    assert run_of(engine).egress_state == "sent"
