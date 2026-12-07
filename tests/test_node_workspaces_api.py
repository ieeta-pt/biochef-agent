"""The API process records its run directories on a node (SPEC.md, section 6.5)."""

import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests.test_async_runs import WORKFLOW, _poll, _submit, service   # noqa: E402,F401

import main   # noqa: E402
from node import workspaces   # noqa: E402
from node.keys import generate   # noqa: E402
from runs import RunState   # noqa: E402
from store import db, repo   # noqa: E402
from tests.store_support import fresh_database   # noqa: E402
from workspace import make_workspace   # noqa: E402
import workspace_records   # noqa: E402


@pytest.fixture
def node(service, tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    bind = fresh_database(tmp_path)[1]
    monkeypatch.setattr(main, "WORKSPACES", workspaces.Registry(bind))
    return bind


def rows(bind):
    with db.reading(bind) as session:
        return workspace_records.workspace_dirs(session)


def test_a_run_s_directory_is_recorded_before_its_steps_and_dropped_after(
        node, monkeypatch):
    seen = []

    def run(ws, timeout_s=None, **kwargs):
        seen.extend((row.path, row.kind, row.run_id) for row in rows(node))
        with open(os.path.join(ws.path, "tool-1-out"), "wb") as handle:
            handle.write(b"out")
        return 0, "", ""

    monkeypatch.setattr(main, "run_snakemake", run)
    main.perform_run(WORKFLOW, [("upload", "input-1-out", b"in")], run_id="run_x")
    assert len(seen) == 1 and seen[0][1:] == ("run", "run_x")
    assert rows(node) == []


def test_a_run_whose_directory_cannot_be_recorded_does_not_start(service, tmp_path,
                                                                 monkeypatch):
    from fastapi.testclient import TestClient

    class Down:
        def execution_options(self, **options):
            raise OSError("no database")

    monkeypatch.setattr(main, "WORKSPACES", workspaces.Registry(Down()))
    monkeypatch.setattr(main, "run_snakemake",
                        lambda ws, **kw: pytest.fail("a step ran without a record"))
    with TestClient(main.app) as client:
        body = _poll(client, _submit(client).json()["run_id"])
    assert body["state"] == RunState.SYSTEM_ERROR.value
    assert "could not record the run's directory" in str(body["error"])
    root = main.RUN_ROOT
    assert not os.path.isdir(root) or os.listdir(root) == []


def test_a_directory_kept_for_an_operator_is_not_recorded_as_left_behind(
        node, monkeypatch):
    monkeypatch.setattr(main, "KEEP_WORKSPACE", True)
    main.perform_run(WORKFLOW, [("upload", "input-1-out", b"in")], run_id="run_k")
    assert rows(node) == []
    assert len(os.listdir(main.RUN_ROOT)) == 1


def test_a_node_looks_for_directories_left_behind_when_it_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("BIOCHEF_EGRESS_MODE", "manual")
    bind = fresh_database(tmp_path)[1]
    root = str(tmp_path / "runs")
    left = make_workspace(root)
    left.close()
    with db.writing(bind) as session:
        workspace_records.record_workspace_dir(session, left.path, kind="run",
                                  now=workspaces.now() - timedelta(hours=1))
    kept = make_workspace(root)
    kept.close()
    with db.writing(bind) as session:
        workspace_records.record_workspace_dir(session, kept.path, kind="run", run_id="run_kept",
                                  now=workspaces.now() - timedelta(hours=1))
        repo.save_run(session, "run_kept", state="COMPLETE", workspace_path=kept.path)
    from retention import Retained
    monkeypatch.setattr(main, "RETAINED", Retained(keep_seconds=3600, max_retained=4))
    monkeypatch.setattr(db, "engine", lambda: bind)
    monkeypatch.setattr(main.node_keys, "load", generate)
    monkeypatch.setattr(main, "RUN_ROOT", root)
    for name in ("WORKSPACES", "NODE_STARTED_AT", "MIRROR"):
        monkeypatch.setattr(main, name, None)
    monkeypatch.setattr(main.RUNS, "observer", None)
    finished = []

    class Ending:
        def finish(self, ws):
            finished.append(ws.path)
    monkeypatch.setattr(main, "RUNNER", Ending())
    assert main.prepare_node_workspaces() is not None
    loop = main.start_node_worker()
    try:
        assert loop._worker.run_root == root
        by_path = {row.path: row for row in rows(bind)}
        assert by_path[left.path].remove_at is not None
        assert by_path[kept.path].remove_at is None
        assert finished == [left.path], "only the lost run's directory is ended"
    finally:
        loop.stop()
    # The kept run's workspace, read back at start, drops its record when it goes.
    main.RETAINED.release("run_kept")
    assert kept.path not in {row.path for row in rows(bind)}


def test_convert_on_a_node_says_why_when_the_directory_cannot_be_recorded(
        service, monkeypatch):
    from fastapi.testclient import TestClient

    class Down:
        def execution_options(self, **options):
            raise OSError("no database")

    monkeypatch.setattr(main, "WORKSPACES", workspaces.Registry(Down()))
    with TestClient(main.app) as client:
        response = client.post("/convert", data={"biochef_workflow": WORKFLOW},
                               files=[("files", ("input-1-out", b"in",
                                                 "application/octet-stream"))])
    assert response.status_code == 503
    assert "could not record the run's directory" in response.json()["detail"]["message"]


def _start_a_node(tmp_path, monkeypatch, root):
    """start_node_worker as a node runs it, with a runner that says what it ends."""
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("BIOCHEF_EGRESS_MODE", "manual")
    bind = fresh_database(tmp_path)[1]
    from retention import Retained
    monkeypatch.setattr(main, "RETAINED", Retained(keep_seconds=3600, max_retained=4))
    monkeypatch.setattr(db, "engine", lambda: bind)
    monkeypatch.setattr(main.node_keys, "load", generate)
    monkeypatch.setattr(main, "RUN_ROOT", root)
    for name in ("WORKSPACES", "NODE_STARTED_AT", "MIRROR"):
        monkeypatch.setattr(main, name, None)
    monkeypatch.setattr(main.RUNS, "observer", None)
    finished = []

    class Ending:
        def finish(self, ws):
            finished.append(ws.path)
    monkeypatch.setattr(main, "RUNNER", Ending())
    return bind, finished


def _checked(tmp_path):
    import audit
    return [event for event in audit.read(str(tmp_path / "audit.jsonl"))
            if event["event"] == workspace_records.EVENT_CHECKED]


def test_a_start_of_the_api_process_leaves_a_tes_task_s_directory_alone(tmp_path,
                                                                     monkeypatch):
    root = str(tmp_path / "runs")
    bind, finished = _start_a_node(tmp_path, monkeypatch, root)
    task_dir = make_workspace(root)
    task_dir.close()
    lost = make_workspace(root)
    lost.close()
    earlier = workspaces.now() - timedelta(hours=1)
    with db.writing(bind) as session:
        workspace_records.record_workspace_dir(session, task_dir.path, kind="tes_task",
                                  run_id="task-running", now=earlier)
        workspace_records.record_workspace_dir(session, lost.path, kind="run", now=earlier)
    assert main.prepare_node_workspaces() is not None
    loop = main.start_node_worker()
    try:
        by_path = {row.path: row for row in rows(bind)}
        assert by_path[task_dir.path].remove_at is None
        assert by_path[lost.path].remove_at is not None
        assert finished == [lost.path], "the running task's directory is not ended"
        # Long after, the API process's removals still leave it alone.
        loop._worker.tick(now=workspaces.now() + timedelta(days=2))
        assert os.path.isdir(task_dir.path) and not os.path.exists(lost.path)
    finally:
        loop.stop()
    assert [(event["found"], event.get("source")) for event in _checked(tmp_path)] == [
        (1, None)]


def test_without_a_run_root_the_api_process_writes_no_start_event(tmp_path, monkeypatch):
    _start_a_node(tmp_path, monkeypatch, None)
    assert main.prepare_node_workspaces() is not None
    loop = main.start_node_worker()
    loop.stop()
    assert _checked(tmp_path) == []
