"""The step a run is on, as the coordinator is told it (SPEC.md 6.4)."""

import json
from datetime import timedelta

import pytest

from node import steps
from store import db, repo
from store.states import Verdict
from tests.store_support import NOW, add_request, add_version
from tests.test_node_coordinator import node, poll, poller  # noqa: F401

LOG_LINE = "samtools: cannot open /data/secret-sample-42.bam"


def workflow(*edges, ids=("tool-3", "tool-2", "tool-1")):
    """Steps `ids` wired by `edges` (pairs of ids), with an input and an output block."""
    nodes = [{"id": step, "type": "workflowNode"} for step in sorted(ids)]
    nodes += [{"id": "input-1", "type": "inputWorkflowNode"},
              {"id": "output-1", "type": "outputWorkflowNode"}]
    wired = [{"source": "input-1", "target": ids[0]},
             {"source": ids[-1], "target": "output-1"}]
    return {"nodes": nodes,
            "edges": wired + [{"source": a, "target": b} for a, b in edges]}


LINE = workflow(("tool-3", "tool-2"), ("tool-2", "tool-1"))
"""Three steps whose ids run against their order: tool-3, tool-2, tool-1."""

BRANCHES = workflow(("bcftools.view-1", "bcftools.query-2"),
                    ids=("bcftools.view-1", "bcftools.query-2", "samtools.stats-3"))
"""bcftools.view-1 -> bcftools.query-2, and samtools.stats-3 on its own."""


def at(minutes):
    return NOW + timedelta(minutes=minutes)


def row(step, state, started=None, ended=None):
    stamp = lambda m: None if m is None else at(m).isoformat()          # noqa: E731
    return {"id": step, "state": state, "started_at": stamp(started),
            "ended_at": stamp(ended)}


def seed(engine, document, rows, state="RUNNING", started=NOW, digest="sha256:w1"):
    with db.writing(engine) as session:
        version = add_version(session)
        repo.add_workflow_version(session, study_version_id=version.id,
                                  digest=digest, raw=json.dumps(document).encode(),
                                  steps=[], now=NOW)
        add_request(session)
        repo.save_run(session, "run_1", state=state, request_id="req_1", steps=rows,
                      started_at=started, log_stderr=LOG_LINE)
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED, run_id="run_1")
        repo.put_task(session, task_id="tk_1", attempt=1, lease_id="ls_1",
                      request_id="req_1", now=NOW)


def progress(engine, rows, state="RUNNING"):
    with db.writing(engine) as session:
        run = repo.get_run(session, "run_1")
        run.steps, run.state = rows, state


def said(engine):
    with db.reading(engine) as session:
        return steps.current(session, repo.get_run(session, "run_1"))


def stepper(engine, keys):
    return poller(engine, keys, {("POST", "/poll"): (200, poll()),
                                 ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None),
                                 ("POST", "/tasks/tk_1/attempts/1/events"): (204, None)})


def heartbeat(step):
    return step._heartbeat(NOW)["active"]


def events(step):
    return [body for _, path, body in step.fake.calls if path.endswith("/events")]


def stamp(minutes):
    return at(minutes).isoformat().replace("+00:00", "Z")


# The order


def test_steps_follow_what_feeds_them_not_their_ids():
    assert steps.order(LINE) == ["tool-3", "tool-2", "tool-1"]


def test_among_steps_that_could_come_next_the_lowest_id_comes_first():
    assert steps.order(BRANCHES) == ["bcftools.view-1", "bcftools.query-2",
                                     "samtools.stats-3"]


def test_a_workflow_that_loops_has_no_order():
    assert steps.order(workflow(("tool-3", "tool-2"), ("tool-2", "tool-3"))) == []


# The step a running task is on


def test_a_run_of_three_steps_says_one_two_and_three_of_three(node):
    engine, keys = node
    seed(engine, LINE, [row("tool-3", "RUNNING", 0), row("tool-2", "PENDING"),
                        row("tool-1", "PENDING")])
    step = stepper(engine, keys)
    assert heartbeat(step)[0]["step"] == {"number": 1, "of": 3, "since": stamp(0)}
    progress(engine, [row("tool-3", "COMPLETE", 0, 5), row("tool-2", "RUNNING", 5),
                      row("tool-1", "PENDING")])
    assert heartbeat(step)[0]["step"] == {"number": 2, "of": 3, "since": stamp(5)}
    progress(engine, [row("tool-3", "COMPLETE", 0, 5), row("tool-2", "COMPLETE", 5, 9),
                      row("tool-1", "RUNNING", 9)])
    assert heartbeat(step)[0]["step"] == {"number": 3, "of": 3, "since": stamp(9)}


def test_once_every_step_has_finished_and_the_run_has_not_it_is_the_last(node):
    engine, keys = node
    seed(engine, LINE, [row("tool-3", "COMPLETE", 0, 5), row("tool-2", "COMPLETE", 5, 9),
                        row("tool-1", "COMPLETE", 9, 12)])
    assert said(engine) == {"number": 3, "of": 3, "since": stamp(9)}


def test_with_two_branches_the_number_and_the_time_only_go_up(node):
    engine, keys = node
    seed(engine, BRANCHES, [row("bcftools.view-1", "RUNNING", 0),
                            row("bcftools.query-2", "PENDING"),
                            row("samtools.stats-3", "RUNNING", 0)])
    seen = [said(engine)]
    # samtools.stats-3 is step 3, and it finishes before step 2 has begun.
    progress(engine, [row("bcftools.view-1", "RUNNING", 0), row("bcftools.query-2", "PENDING"),
                      row("samtools.stats-3", "COMPLETE", 0, 2)])
    seen.append(said(engine))
    progress(engine, [row("bcftools.view-1", "COMPLETE", 0, 4),
                      row("bcftools.query-2", "RUNNING", 4),
                      row("samtools.stats-3", "COMPLETE", 0, 2)])
    seen.append(said(engine))
    progress(engine, [row("bcftools.view-1", "COMPLETE", 0, 4),
                      row("bcftools.query-2", "COMPLETE", 4, 7),
                      row("samtools.stats-3", "COMPLETE", 0, 2)])
    seen.append(said(engine))
    assert [(s["number"], s["since"]) for s in seen] == [
        (1, stamp(0)), (1, stamp(0)), (2, stamp(4)), (3, stamp(7))]


def test_a_step_that_has_not_begun_yet_is_the_one_the_run_is_on(node):
    engine, keys = node
    seed(engine, BRANCHES, [row("bcftools.view-1", "COMPLETE", 0, 4),
                            row("bcftools.query-2", "PENDING"),
                            row("samtools.stats-3", "RUNNING", 1)])
    assert said(engine) == {"number": 2, "of": 3, "since": stamp(4)}


def test_only_a_running_task_says_a_step(node):
    engine, keys = node
    seed(engine, LINE, [row("tool-3", "RUNNING", 0), row("tool-2", "PENDING"),
                        row("tool-1", "PENDING")], state="QUEUED")
    assert "step" not in heartbeat(stepper(engine, keys))[0]


@pytest.mark.parametrize("rows", [
    # Seen again after a restart: step 1 is done, but not when.
    [row("tool-3", "COMPLETE", 0), row("tool-2", "RUNNING", 5), row("tool-1", "PENDING")],
    # A step the run does not report.
    [row("tool-3", "RUNNING", 0), row("tool-2", "PENDING")],
    # Nothing reported yet.
    [],
])
def test_a_step_the_node_cannot_tell_is_not_said(node, rows):
    engine, keys = node
    seed(engine, LINE, rows)
    assert "step" not in heartbeat(stepper(engine, keys))[0]


def test_a_run_whose_start_the_node_did_not_see_says_no_first_step(node):
    engine, keys = node
    seed(engine, LINE, [row("tool-3", "RUNNING", 0), row("tool-2", "PENDING"),
                        row("tool-1", "PENDING")], started=None)
    assert "step" not in heartbeat(stepper(engine, keys))[0]


def test_a_workflow_of_more_steps_than_the_coordinator_takes_says_no_step(node):
    """It would refuse the whole poll, and every task would lose its lease."""
    engine, keys = node
    ids = [f"tool-{number:04}" for number in range(steps.MOST_STEPS + 1)]
    seed(engine, workflow(ids=ids), [row(step, "RUNNING", 0) for step in ids])
    assert said(engine) is None


def test_a_step_that_cannot_be_worked_out_does_not_stop_the_poll(node, monkeypatch):
    engine, keys = node
    seed(engine, LINE, [row("tool-3", "RUNNING", 0)])

    def broken(session, run):
        raise KeyError("id")

    monkeypatch.setattr(steps, "current", broken)
    assert heartbeat(stepper(engine, keys)) == [
        {"task_id": "tk_1", "attempt": 1, "lease_id": "ls_1", "state": "running"}]


def test_a_run_whose_workflow_is_not_stored_says_no_step(node):
    engine, keys = node
    seed(engine, LINE, [row("tool-3", "RUNNING", 0)], digest="sha256:other")
    assert "step" not in heartbeat(stepper(engine, keys))[0]


# The step a run failed at


def failed_event(engine, keys, rows, state="EXECUTOR_ERROR"):
    progress(engine, rows, state)
    step = stepper(engine, keys)
    step.tick(NOW)
    (event,) = events(step)
    return event


def test_a_run_that_fails_at_its_second_step_says_so(node):
    engine, keys = node
    seed(engine, LINE, [])
    event = failed_event(engine, keys, [row("tool-3", "COMPLETE", 0, 5),
                                        row("tool-2", "FAILED", 5, 6),
                                        row("tool-1", "PENDING")])
    assert event["state"] == "failed" and event["reason"] == "executor_error"
    assert event["step"] == {"number": 2, "of": 3, "since": stamp(5)}


def test_step_three_failing_while_step_two_runs_is_step_three(node):
    engine, keys = node
    seed(engine, BRANCHES, [])
    event = failed_event(engine, keys, [row("bcftools.view-1", "COMPLETE", 0, 4),
                                        row("bcftools.query-2", "RUNNING", 4),
                                        row("samtools.stats-3", "FAILED", 1, 6)])
    assert event["step"] == {"number": 3, "of": 3, "since": stamp(1)}


def test_of_two_steps_that_failed_the_first_in_order_is_said(node):
    engine, keys = node
    seed(engine, BRANCHES, [])
    event = failed_event(engine, keys, [row("bcftools.view-1", "COMPLETE", 0, 4),
                                        row("bcftools.query-2", "FAILED", 4, 8),
                                        row("samtools.stats-3", "FAILED", 1, 6)])
    assert event["step"]["number"] == 2


@pytest.mark.parametrize("state", ["SYSTEM_ERROR", "CANCELED"])
def test_an_end_that_is_not_the_workflows_says_no_step(node, state):
    engine, keys = node
    seed(engine, LINE, [])
    event = failed_event(engine, keys, [row("tool-3", "FAILED", 0, 1),
                                        row("tool-2", "PENDING"), row("tool-1", "PENDING")],
                         state)
    assert "step" not in event


def test_a_failed_step_whose_start_the_node_did_not_see_says_no_step(node):
    engine, keys = node
    seed(engine, LINE, [])
    event = failed_event(engine, keys, [row("tool-3", "FAILED", None, 1),
                                        row("tool-2", "PENDING"), row("tool-1", "PENDING")])
    assert "step" not in event


def test_nothing_sent_to_the_coordinator_names_a_step_a_file_or_a_log_line(node):
    engine, keys = node
    seed(engine, BRANCHES, [row("bcftools.view-1", "RUNNING", 0),
                            row("bcftools.query-2", "PENDING"),
                            row("samtools.stats-3", "RUNNING", 0)])
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="RUNNING", log_stdout=LOG_LINE,
                      egress_files=[{"file": "secret-sample-42.vcf", "size": 1}])
    step = stepper(engine, keys)
    step.tick(NOW)
    progress(engine, [row("bcftools.view-1", "COMPLETE", 0, 4),
                      row("bcftools.query-2", "FAILED", 4, 8),
                      row("samtools.stats-3", "COMPLETE", 0, 2)], "EXECUTOR_ERROR")
    step._due = 0
    step.tick(NOW)
    assert events(step) and len(step.fake.paths("POST")) >= 3
    sent = json.dumps([body for _, _, body in step.fake.calls])
    for word in ("bcftools", "samtools", "secret-sample-42", "cannot open", "/data"):
        assert word not in sent
