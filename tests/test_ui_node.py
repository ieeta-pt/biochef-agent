"""The Node screen (mock 07) and the audit check of section 8.7."""

import json
from datetime import timedelta

import pytest
from sqlmodel import select

import audit
import workspace_records
from node import decisions, review
from store import db, repo, seed
from store.fixtures import mock
from store.models import Decision
from store.states import Action, SubjectType
from tests.store_support import NOW, add_version, fresh_database
from tests.ui_support import KEYS, client_for, dev_settings
from ui.views import events_without_decision


@pytest.fixture
def trail(tmp_path, monkeypatch):
    path = tmp_path / "audit.jsonl"
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(path))
    return path


@pytest.fixture
def engine(tmp_path, trail):
    bind = fresh_database(tmp_path)[1]
    seed.seed(bind, keys=KEYS)
    return bind


def web(engine, **settings):
    return client_for(dev_settings(node_name=mock.NODE, **settings), bind=engine)


def test_the_four_cards(engine):
    text = web(engine).get("/ui/node").text
    assert "Ready" in text and "Up to date" in text and "5 nodes" in text
    assert "Online" in text and "Last poll" in text
    assert "subprocess" in text


def test_fingerprints_are_short_with_the_full_ones_behind_a_toggle(engine):
    text = web(engine).get("/ui/node").text
    print_ = KEYS.signing_fingerprint
    assert f"ed25519:{print_[8:12]}…{print_[-4:]}" in text
    assert print_ in text and "Show fingerprints" in text
    assert KEYS.encryption_fingerprint in text


def test_no_private_key_reaches_the_page(engine):
    assert "PRIVATE" not in web(engine).get("/ui/node").text


def test_isolation_is_off_in_warn_colours(engine):
    text = web(engine, runner="apptainer").get("/ui/node").text
    assert '<span class="text-[13px] font-medium text-warn">Network isolation: off</span>' in text
    assert "steps run without network" not in text


def test_isolation_is_on_only_when_the_runner_says_so(engine):
    text = web(engine, runner="apptainer", network_isolated=True).get("/ui/node").text
    assert "Network isolation: on" in text and "Network isolation: off" not in text


def test_busy_slots_are_counted_from_the_store(engine):
    assert "1 of 4 slots busy" in web(engine).get("/ui/node").text


def test_the_settings(engine):
    text = web(engine, egress_mode="manual", bindings_from_ui=True, local_root="/data",
               signing_mode="strict").get("/ui/node").text
    assert "Review in the agent" in text and "through the TRE airlock" in text
    assert "Config file and this page" in text and "/data" in text
    assert "Kept 1 hour, at most 32 runs, then deleted" in text
    assert "strict · unsigned tools never run" in text


def test_the_other_settings(engine):
    text = web(engine).get("/ui/node").text
    assert "Through the TRE airlock" in text and "Config file only" in text
    assert "off · tool signatures are not checked" in text


def test_a_silent_coordinator_goes_offline_in_bad_colours(engine):
    with db.writing(engine) as session:
        repo.record_poll(session, ok=True, now=repo.utcnow() - timedelta(minutes=10))
    text = web(engine).get("/ui/node").text
    assert "Offline since" in text and "text-bad" in text


@pytest.mark.parametrize("seconds, shown", [(85, "Online"), (95, "Offline since")])
def test_three_poll_intervals_is_the_limit(engine, seconds, shown):
    """Polls every 30 seconds: online up to 90 seconds after the last success."""
    with db.writing(engine) as session:
        repo.record_poll(session, ok=True, now=repo.utcnow() - timedelta(seconds=seconds))
    assert shown in web(engine).get("/ui/node").text


def test_a_node_that_never_polled_says_so(tmp_path, trail):
    (tmp_path / "e").mkdir()
    bind = fresh_database(tmp_path / "e")[1]
    text = web(bind).get("/ui/node").text
    assert "Not connected yet" in text and "No signed site list yet" in text
    assert "Nothing in the audit trail yet." in text


def decide(session, user="j.silva", subject_id=7, action=Action.REFUSE, at=NOW,
           subject_type=SubjectType.WORKFLOW_VERSION):
    return decisions.decide(session, KEYS, node="n",
                            subject_type=subject_type,
                            subject_id=subject_id, action=action, user=user, at=at)


def test_the_audit_log_shows_the_newest_first(engine, trail):
    with db.writing(engine) as session:
        decide(session, subject_id=1)
        decide(session, subject_id=2, action=Action.APPROVE)
    text = web(engine).get("/ui/node").text
    assert text.index("Workflow version approved") < text.index("Workflow version refused")
    assert "node key" in text


def test_only_the_newest_50_are_shown(engine, trail):
    for index in range(60):
        audit.record("run.state", run_id=f"run_{index}", state="RUNNING")
    text = web(engine).get("/ui/node").text
    assert "run_59" in text and "run_10<" in text and "run_9<" not in text


def test_every_kind_of_event_has_words(engine, trail):
    audit.record("node.request.checked", request_id="r1", verdict="refused",
                 failed_check="expired")
    audit.record("node.request.checked", request_id="r2", verdict="joined")
    audit.record("node.request.checked", request_id="r3", verdict="accepted")
    text = web(engine).get("/ui/node").text
    assert "Request refused, expired" in text
    assert "Repeated request joined existing run" in text and "Request accepted" in text


def test_a_bad_line_in_the_trail_is_shown_not_hidden(engine, trail):
    audit.record("run.state", run_id="r1", state="RUNNING")
    with open(trail, "a") as handle:
        handle.write("not json\n")
    text = web(engine).get("/ui/node").text
    assert "Unreadable line 2" in text and '<tr class="bg-bad-soft">' in text


def test_the_export_is_the_file(engine, trail):
    audit.record("run.state", run_id="r1", state="RUNNING")
    response = web(engine).get("/ui/node/audit.jsonl")
    assert "attachment" in response.headers["content-disposition"]
    assert json.loads(response.text)["run_id"] == "r1"


def test_a_trail_that_does_not_exist_yet_is_a_404(engine):
    assert web(engine).get("/ui/node/audit.jsonl").status_code == 404


def test_the_api_has_no_audit_route():
    import main
    paths = [route.path for route in main.app.routes]
    assert not [path for path in paths if "audit" in path]


# The audit check


def orphans(engine):
    with db.reading(engine) as session:
        return events_without_decision(session, audit.read())


@pytest.fixture
def bare(tmp_path, trail):
    return fresh_database(tmp_path)[1]


def test_a_healthy_trail_has_nothing_to_show(engine, trail):
    with db.writing(engine) as session:
        decide(session)
    assert orphans(engine) == []
    assert "✓ Every decision event in the audit trail has its decision." in (
        web(engine).get("/ui/node").text)


def test_a_failed_commit_leaves_an_event_with_no_decision(bare, trail):
    with pytest.raises(RuntimeError):
        with db.writing(bare) as session:
            decide(session)
            raise RuntimeError("the commit failed")
    assert len(orphans(bare)) == 1


def test_the_screen_lists_it_in_warn_colours(bare, trail):
    with pytest.raises(RuntimeError):
        with db.writing(bare) as session:
            decide(session, user="a.costa")
            raise RuntimeError("the commit failed")
    text = web(bare).get("/ui/node").text
    assert "1 audit event with no decision behind it." in text
    assert '<tr class="bg-warn-soft">' in text and "a.costa" in text


def test_an_undone_decision_is_accounted_for(bare, trail):
    with db.writing(bare) as session:
        version = add_version(session).id
        decision = review.approve_study(session, KEYS, node="n", version_id=version,
                                         user="j.silva", dac_confirmed=True, now=NOW).id
    with db.writing(bare) as session:
        review.undo(session, decision, user="j.silva")
    assert orphans(bare) == []


@pytest.mark.parametrize("change", [
    dict(subject_id=2), dict(subject_type=SubjectType.STUDY_VERSION),
    dict(action=Action.APPROVE), dict(user="a.costa")],
    ids=["subject", "subject-type", "action", "user"])
def test_an_id_reused_after_a_rollback_does_not_hide_the_event(bare, trail, change):
    """Each of subject, its type, action and user tells the two apart (section 8.7)."""
    with pytest.raises(RuntimeError):
        with db.writing(bare) as session:
            first = decide(session, subject_id=1).id
            raise RuntimeError("the commit failed")
    with db.writing(bare) as session:
        second = decide(session, **{"subject_id": 1, **change}).id
    assert first == second
    found = orphans(bare)
    assert [(e["subject_id"], e["action"], e["user"]) for e in found] == [
        ("1", "refuse", "j.silva")]


def test_an_undo_matches_the_latest_event_with_that_id(bare, trail):
    """A rolled back event, then a real decision with the same id, then its undo."""
    with pytest.raises(RuntimeError):
        with db.writing(bare) as session:
            decide(session, subject_id=1)
            raise RuntimeError("the commit failed")
    with db.writing(bare) as session:
        decision = decide(session, subject_id=2).id
    with db.writing(bare) as session:
        decisions.undo(session, decision, user="j.silva")
    assert [event["subject_id"] for event in orphans(bare)] == ["1"]


def test_the_check_only_reads(bare, trail):
    with pytest.raises(RuntimeError):
        with db.writing(bare) as session:
            decide(session)
            raise RuntimeError("the commit failed")
    before = trail.read_text()
    web(bare).get("/ui/node")
    assert trail.read_text() == before


# What the runner guarantees, and its network check at start (section 14.1)

ALL_ENFORCED = (("network", "enforced"), ("filesystem", "enforced"),
                ("environment", "enforced"))


def test_the_card_lists_the_three_guarantees(engine):
    text = web(engine).get("/ui/node").text
    for aspect in ("Network:", "Filesystem:", "Environment:"):
        assert aspect in text
    assert text.count('<span class="font-medium text-warn">none</span>') == 3


def test_enforced_guarantees_are_in_ok_colours(engine):
    text = web(engine, runner="podman", network_isolated=True,
               guarantees=ALL_ENFORCED).get("/ui/node").text
    assert text.count('<span class="text-ok">enforced by the agent</span>') == 3


def test_an_attested_guarantee_says_it_is_not_verified(engine):
    text = web(engine, guarantees=(("network", "attested"), ("filesystem", "none"),
                                   ("environment", "none"))).get("/ui/node").text
    assert ('<span class="font-medium text-warn">left to the backend, not verified'
            '</span>') in text


def test_no_check_is_shown_for_a_runner_that_claims_no_isolation(engine):
    assert "at start" not in web(engine).get("/ui/node").text


def test_an_isolating_runner_not_checked_yet_says_so(engine):
    text = web(engine, network_isolated=True, guarantees=ALL_ENFORCED).get(
        "/ui/node").text
    assert '<span class="text-[13px] text-muted">Not checked at start yet</span>' in text


def test_a_passed_check_is_shown(engine):
    with db.writing(engine) as session:
        repo.record_network_check(session, ok=True, detail="no route or address but loopback",
                                  now=NOW)
    text = web(engine, network_isolated=True, guarantees=ALL_ENFORCED).get(
        "/ui/node").text
    assert "text-ok\">Checked at start" in text and "no route or address but loopback" in text


def test_a_failed_check_is_shown_in_bad_colours(engine):
    with db.writing(engine) as session:
        repo.record_network_check(session, ok=False, detail="a step saw 1 routes or addresses besides loopback",
                                  now=NOW)
    text = web(engine, network_isolated=True, guarantees=ALL_ENFORCED).get(
        "/ui/node").text
    assert 'font-medium text-bad">Check at start failed' in text
    assert "a step saw 1 routes or addresses besides loopback" in text


def test_no_limits_check_is_shown_for_a_runner_without_limits(engine):
    assert "Limits" not in web(engine, network_isolated=True,
                               guarantees=ALL_ENFORCED).get("/ui/node").text


def test_a_limiting_runner_not_checked_yet_says_so(engine):
    text = web(engine, step_limits=True).get("/ui/node").text
    assert ('<span class="text-[13px] text-muted">Limits not checked at start yet'
            '</span>') in text


def test_a_passed_limits_check_is_shown(engine):
    with db.writing(engine) as session:
        repo.record_limits_check(session, ok=True, detail="a step had them", now=NOW)
    text = web(engine, step_limits=True).get("/ui/node").text
    assert 'text-ok">Limits checked at start' in text and "a step had them" in text


def test_a_failed_limits_check_is_shown_in_bad_colours(engine):
    with db.writing(engine) as session:
        repo.record_limits_check(session, ok=False, detail="a step saw memory.max max",
                                 now=NOW)
    text = web(engine, step_limits=True).get("/ui/node").text
    assert 'font-medium text-bad">Limits check at start failed' in text
    assert "a step saw memory.max max" in text


@pytest.mark.parametrize("required,words", [
    (True, "Required: a runner the agent does not isolate is refused"),
    (False, "Not required")])
def test_the_rule_is_among_the_settings(engine, required, words):
    text = web(engine, require_network_isolation=required).get("/ui/node").text
    assert f"<span>{words}</span>" in text

# --------------------------------------------------------------------------
# the words of the trail: names a person knows, for every kind of event



def audit_text(engine):
    page = web(engine).get("/ui/node").text
    start = page.index("Append only")
    return page[start:]


def test_a_version_is_named_in_the_trail_and_not_numbered(engine, trail):
    with db.reading(engine) as session:
        study = repo.get_study_version(session, 3)
        workflow = repo.get_workflow_version(session, 4)
    with db.writing(engine) as session:
        review.approve_study(session, KEYS, node="n", version_id=study.id,
                             user="j.silva", dac_confirmed=True, now=NOW)
        decisions.decide(session, KEYS, node="n", subject_type=SubjectType.WORKFLOW_VERSION,
                         subject_id=workflow.id, action=Action.APPROVE, user="j.silva", at=NOW)
    text = audit_text(engine)
    assert "cardio-pt · CARDIO-PT cohort · v3" in text
    assert "gwas-qc · 1.4.0" in text
    assert f'<td class="mono">{study.id}</td>' not in text
    assert f'<td class="mono">{workflow.id}</td>' not in text


def test_a_version_the_trail_names_that_is_gone_is_shown_by_its_number(engine, trail):
    with db.writing(engine) as session:
        decide(session, subject_id=9999, action=Action.APPROVE)
    assert '<td class="mono">9999</td>' in audit_text(engine)


def test_an_undo_names_the_subject_it_took_back(bare, trail):
    with db.writing(bare) as session:
        version = add_version(session)
        decision = review.approve_study(session, KEYS, node="n", version_id=version.id,
                                         user="j.silva", dac_confirmed=True, now=NOW).id
    with db.writing(bare) as session:
        review.undo(session, decision, user="j.silva")
    text = audit_text(bare)
    assert "Decision undone" in text
    assert text.count("st-01 · A study · v1") == 2, "the decision and the undo name it"
    assert f'<td class="mono">decision {decision}</td>' not in text


def test_an_undo_with_no_decision_event_before_it_still_has_a_subject(bare, trail):
    audit.record("node.decision.undone", decision_id=41, user="j.silva")
    assert '<td class="mono">decision 41</td>' in audit_text(bare)


@pytest.mark.parametrize("name,words", [
    ("node.egress.notice", "Notice of a withheld result signed"),
    ("node.egress.sent", "Result encrypted, signed and sent"),
    ("node.egress.not_sent", "Result withheld, the files no longer match the release"),
    ("node.egress.not_sealed", "Result withheld, the member&#39;s keys are no longer in the study"),
    ("node.workspace.orphan_found", "Run directory left by a restart found, kept for now"),
    ("node.workspace.orphan_removed", "Run directory left by a restart removed"),
    ("node.workspace.orphan_kept", "Run directory left by a restart not removed"),
    ("node.workspace.orphan_not_removed", "Run directory left by a restart still on disk"),
    ("node.workspace.orphan_not_finished", "What a lost run left could not be ended"),
    ("node.something.new_kind", "Node something new kind"),
    ("a_plain_name", "A plain name"),
])
def test_every_event_is_in_words(engine, trail, name, words):
    audit.record(name, run_id="run_x")
    text = audit_text(engine)
    assert words in text
    assert f"<td>{name}</td>" not in text


@pytest.mark.parametrize("name,fields,words", [
    ("node.egress.not_delivered", {"kind": "released_result", "reason": "task_canceled"},
     "Result not delivered, given up: the coordinator canceled the task"),
    ("node.egress.not_delivered", {"kind": "withheld_result", "reason": "something_else"},
     "Notice not delivered, given up: something_else"),
    ("node.coordinator.task_lost", {"task_id": "tk_1", "attempt": 2, "reason": "canceled"},
     "Task tk_1 attempt 2 let go (canceled)"),
    ("node.coordinator.decision_refused", {"decision_id": 7, "status": 409},
     "Decision 7 refused by the coordinator (409), not sent again"),
])
def test_the_coordinators_events_are_in_words(engine, trail, name, fields, words):
    audit.record(name, **fields)
    text = audit_text(engine)
    assert words in text
    assert f"<td>{name}</td>" not in text


def test_a_demo_trail_has_no_raw_event_names(engine, trail):
    written = seed.write_audit(engine)
    assert written > 10
    text = audit_text(engine)
    for raw in ("node.decision<", "node.request.checked<", "run.state<", ">node."):
        assert raw not in text, raw
    assert "Study version approved" in text and "Request refused" in text
    assert "Run COMPLETE" in text and "Run RUNNING" in text


def test_a_demo_trail_passes_its_own_check(engine, trail):
    seed.write_audit(engine)
    assert orphans(engine) == []
    assert "✓ Every decision event in the audit trail has its decision." in (
        web(engine).get("/ui/node").text)


def test_a_demo_trail_is_in_time_order_and_every_decision_has_one_event(engine, trail):
    seed.write_audit(engine)
    events = audit.read()
    stamps = [event["at"] for event in events]
    assert stamps == sorted(stamps)
    with db.reading(engine) as session:
        ids = {row.id for row in session.exec(select(Decision))}
    assert sorted(e["decision_id"] for e in events if e["event"] == "node.decision") == \
        sorted(ids)


def test_no_trail_means_no_demo_events(engine, monkeypatch):
    monkeypatch.delenv("BIOCHEF_AUDIT_LOG")
    assert seed.write_audit(engine) == 0


def test_a_demo_event_carries_the_time_of_what_it_records(engine, trail):
    seed.write_audit(engine)
    approvals = [e for e in audit.read()
                 if e["event"] == "node.decision" and e["action"] == "approve"
                 and e["subject_type"] == "study_version"]
    assert approvals, "the seed approves study versions"
    with db.reading(engine) as session:
        for event in approvals:
            row = session.get(Decision, event["decision_id"])
            assert event["at"] == row.at.isoformat()


def test_the_runners_events_are_in_words_and_name_the_runner(engine, trail):
    audit.record("node.runner.isolation_not_required", runner="subprocess", network="none",
                 setting="BIOCHEF_REQUIRE_NETWORK_ISOLATION=false")
    audit.record("node.runner.network_check", runner="podman", ok=True,
                 detail="no route or address but loopback")
    audit.record("node.runner.network_check", runner="podman", ok=False, detail="a route")
    text = audit_text(engine)
    assert "Network isolation turned off for the subprocess runner" in text
    assert "podman network check passed" in text and "podman network check failed" in text
    assert '<td class="mono">subprocess</td>' in text
    assert text.count('<td class="mono">podman</td>') == 2
    assert "node.runner" not in text


def test_the_limits_check_events_are_in_words(engine, trail):
    audit.record("node.runner.limits_check", runner="podman", ok=True, detail="had them")
    audit.record("node.runner.limits_check", runner="podman", ok=False, detail="max")
    audit.record("node.runner.limits_check")
    text = audit_text(engine)
    assert "podman limits check passed" in text and "podman limits check failed" in text
    assert "Runner limits check failed" in text and "node.runner" not in text


def test_a_runner_event_without_its_fields_still_reads(engine, trail):
    audit.record("node.runner.network_check")
    audit.record("node.runner.isolation_not_required")
    text = audit_text(engine)
    assert "Runner network check failed" in text
    assert "Network isolation turned off for the runner runner" in text


# Directories a restart left behind, as the last start of each process found them
# (6.5, 14.4). Read from the audit trail, so the line stays until the next start.


def written(trail, event, at, **fields):
    """An event as audit.record writes it, at a chosen moment."""
    with open(trail, "a") as stream:
        stream.write(json.dumps({"schema": 1, "event": event, "at": at, **fields}) + "\n")


START = "2026-12-07T10:07:00+00:00"
DUE = "2026-12-07T11:07:00+00:00"
TES = {"source": "tes"}


def a_start(trail, found=1, tes=False, name="biochef-run-k7pq", at=START, due=DUE):
    whose = ({"source": "tes", "task_id": "task-1"} if tes else {"run_id": "run_1"})
    for number in range(found):
        written(trail, "node.workspace.orphan_found", at,
                directory=name if number == 0 else f"{name}{number}", remove_at=due,
                **whose)
    written(trail, "node.workspace.orphans_checked", at, found=found,
            **({"source": "tes"} if tes else {}))


def lines(text):
    """The two lines, the API process's and the listener's."""
    run = text.split("Run directories left by a restart</span>")[1].split("</div>")[0]
    task = text.split("Task directories left by a restart</span>")[1].split("</div>")[0]
    return run, task


def test_without_a_run_root_the_node_says_nothing_is_looked_for(engine):
    run, task = lines(web(engine).get("/ui/node").text)
    assert "Not looked for: BIOCHEF_RUN_ROOT is not set, so run directories" in run
    assert "Not looked for: BIOCHEF_RUN_ROOT is not set, so task directories" in task


def test_with_a_run_root_and_no_start_in_the_trail_it_says_so(engine):
    run, task = lines(web(engine, run_root="/srv/runs").get("/ui/node").text)
    assert "Not looked for yet: no start is in the audit trail" in run
    assert "Not looked for yet: no start is in the audit trail" in task


@pytest.mark.parametrize("tes", [False, True])
def test_none_found_at_the_last_start(engine, trail, tes):
    a_start(trail, found=0, tes=tes)
    run, task = lines(web(engine, run_root="/srv/runs").get("/ui/node").text)
    mine, other = (task, run) if tes else (run, task)
    assert "None found at the last start (7 Dec 10:07)" in mine
    assert "Not looked for yet" in other, "one process's start says nothing of the other's"


@pytest.mark.parametrize("tes", [False, True])
def test_found_and_waiting_says_when_they_go(engine, trail, tes):
    a_start(trail, found=1, tes=tes)
    run, task = lines(web(engine, run_root="/srv/runs").get("/ui/node").text)
    mine = task if tes else run
    assert "1 found at the last start (7 Dec 10:07), removed by 11:07" in mine
    assert "text-warn" in mine


@pytest.mark.parametrize("tes", [False, True])
def test_found_and_removed_says_when_they_went_until_the_next_start(engine, trail, tes):
    a_start(trail, found=1, tes=tes)
    # Removed a little after it was due, when the next pass came round.
    written(trail, "node.workspace.orphan_removed", "2026-12-07T11:09:05+00:00",
            directory="biochef-run-k7pq", **(TES if tes else {}))
    # The next day, with other events in between, it still says what that start found.
    written(trail, "run.state", "2026-12-08T09:00:00+00:00", run_id="run_2")
    run, task = lines(web(engine, run_root="/srv/runs").get("/ui/node").text)
    mine = task if tes else run
    assert "1 found at the last start (7 Dec 10:07), removed at 11:09" in mine


def test_the_next_start_replaces_what_the_last_one_found(engine, trail):
    a_start(trail, found=2)
    a_start(trail, found=0, at="2026-12-08T08:00:00+00:00")
    run, _ = lines(web(engine, run_root="/srv/runs").get("/ui/node").text)
    assert "None found at the last start (8 Dec 08:00)" in run


def test_a_removal_on_another_day_names_the_day(engine, trail):
    a_start(trail, found=1, due="2026-12-08T10:07:00+00:00")
    run, _ = lines(web(engine, run_root="/srv/runs").get("/ui/node").text)
    assert "removed by 8 Dec 10:07" in run


def test_one_still_on_disk_is_said_and_named_with_whose_it_is(engine, trail):
    from datetime import datetime, timezone
    a_start(trail, found=1, tes=True)
    written(trail, "node.workspace.orphan_not_removed", "2026-12-07T11:07:05+00:00",
            directory="biochef-run-k7pq", **TES)
    when = datetime(2026, 12, 7, 11, 7, tzinfo=timezone.utc)
    with db.writing(engine) as session:
        workspace_records.record_workspace_dir(session, "/srv/runs/biochef-run-k7pq", kind="tes_task",
                                  run_id="task-1")
        row = session.get(workspace_records.WorkspaceDir, "/srv/runs/biochef-run-k7pq")
        row.remove_at = row.removal_failed_at = when
        workspace_records.record_workspace_dir(session, "/srv/runs/biochef-run-r2", kind="run")
        row = session.get(workspace_records.WorkspaceDir, "/srv/runs/biochef-run-r2")
        row.remove_at = row.removal_failed_at = when
    text = web(engine, run_root="/srv/runs").get("/ui/node").text
    _, task = lines(text)
    assert "1 found at the last start (7 Dec 10:07): 1 still on disk" in task
    assert "Could not be removed" in text
    assert "biochef-run-k7pq · TES listener" in text
    assert "biochef-run-r2 · API process" in text
    assert "restart the agent or the TES listener, whichever is named" in text


@pytest.mark.parametrize("tes,words", [
    (False, "Run directories left by a restart looked for at start, 2 found"),
    (True, "Task directories left by a restart looked for at start, 2 found"),
])
def test_the_start_event_is_in_words(engine, trail, tes, words):
    audit.record("node.workspace.orphans_checked", found=2, **(TES if tes else {}))
    assert words in audit_text(engine)


@pytest.mark.parametrize("name,words", [
    ("node.workspace.orphan_found", "Task directory left by a restart found, kept for now"),
    ("node.workspace.orphan_removed", "Task directory left by a restart removed"),
    ("node.workspace.orphan_not_finished", "What a lost task left could not be ended"),
])
def test_the_listeners_events_say_task(engine, trail, name, words):
    audit.record(name, source="tes", task_id="task-1")
    assert words in audit_text(engine)


@pytest.mark.parametrize(("mode", "shown"), [
    ("none", "the data is inside the TRE, and REMS decides"),
    ("request", "used for that run, then dropped"),
    ("own", "exchanged from a request, renewed, revoked when the study ends"),
    (None, "the node does not start without BIOCHEF_MEMBER_TOKEN")])
def test_the_member_token_mode_is_on_the_node_page(engine, mode, shown):
    text = web(engine, member_token=mode).get("/ui/node").text
    assert '<span class="text-label">Member token</span>' in text and shown in text


@pytest.mark.parametrize(("mode", "refused", "shown"), [
    ("own", "invalid_client", True),
    ("own", None, False),
    ("request", "invalid_client", False),
])
def test_a_refused_node_client_is_on_the_node_page_in_own(engine, mode, refused, shown):
    with db.writing(engine) as session:
        repo.record_lslogin_client(session, refused=refused)
    text = web(engine, member_token=mode).get("/ui/node").text
    assert ("LS Login refuses this node&#39;s client (invalid_client)" in text) is shown
    assert ("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE" in text) is shown


@pytest.mark.parametrize("name,words", [
    ("node.lslogin.client_refused", "LS Login refused the node&#39;s own client (invalid_client)"),
    ("node.lslogin.client_accepted", "LS Login took the node&#39;s own client again"),
])
def test_the_client_events_are_in_words(engine, trail, name, words):
    audit.record(name, code="invalid_client")
    assert words in audit_text(engine)
