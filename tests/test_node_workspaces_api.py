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
    # A node starts only with a member token mode, and `none` relies on REMS.
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "none")
    monkeypatch.setenv("BIOCHEF_REMS_URL", "https://rems.example")
    monkeypatch.setenv("BIOCHEF_REMS_BOT_USER", "bot-biochef-agent")
    rems_key = tmp_path / "rems-key"
    rems_key.write_text("KEY\n")
    rems_key.chmod(0o600)
    monkeypatch.setenv("BIOCHEF_REMS_API_KEY_FILE", str(rems_key))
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
    # A node starts only with a member token mode, and `none` relies on REMS.
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "none")
    monkeypatch.setenv("BIOCHEF_REMS_URL", "https://rems.example")
    monkeypatch.setenv("BIOCHEF_REMS_BOT_USER", "bot-biochef-agent")
    rems_key = tmp_path / "rems-key"
    rems_key.write_text("KEY\n")
    rems_key.chmod(0o600)
    monkeypatch.setenv("BIOCHEF_REMS_API_KEY_FILE", str(rems_key))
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


# A node does not start without BIOCHEF_RUN_ROOT


def _start_the_service(tmp_path, monkeypatch, root):
    """The service's own start, with a runner whose choice goes on the record."""
    from runner import SubprocessRunner
    _start_a_node(tmp_path, monkeypatch, root)
    monkeypatch.setenv("BIOCHEF_REQUIRE_NETWORK_ISOLATION", "false")
    monkeypatch.setattr(main, "RUNNER", SubprocessRunner())
    monkeypatch.setattr(main, "check_runner_network", lambda: None)


def _trail(tmp_path):
    trail = tmp_path / "audit.jsonl"
    return trail.read_text().splitlines() if trail.exists() else []


def test_a_node_without_a_run_root_does_not_start(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    _start_the_service(tmp_path, monkeypatch, None)
    with pytest.raises(main.RunRootMissing, match="BIOCHEF_RUN_ROOT"):
        with TestClient(main.app):
            pass
    assert _trail(tmp_path) == []


@pytest.mark.parametrize("kind", ["missing", "a file"])
def test_a_node_whose_run_root_is_not_a_directory_does_not_start(tmp_path, monkeypatch,
                                                                kind):
    from fastapi.testclient import TestClient
    root = tmp_path / "runs"
    if kind == "a file":
        root.write_text("")
    _start_the_service(tmp_path, monkeypatch, str(root))
    with pytest.raises(main.RunRootMissing, match="BIOCHEF_RUN_ROOT"):
        with TestClient(main.app):
            pass
    assert _trail(tmp_path) == []


def test_an_agent_that_is_not_a_node_starts_without_a_run_root(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    _start_the_service(tmp_path, monkeypatch, None)
    monkeypatch.delenv("BIOCHEF_EGRESS_MODE")
    with TestClient(main.app):
        pass


def test_a_node_with_a_run_root_that_exists_starts(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    root = tmp_path / "runs"
    root.mkdir()
    _start_the_service(tmp_path, monkeypatch, str(root))
    with TestClient(main.app):
        pass
    assert main.WORKSPACES is not None


def test_the_upgrade_note_quotes_the_message_a_node_without_a_run_root_gives(
        tmp_path, monkeypatch):
    """UPGRADING.md tells an operator what they will see; it must be what they see."""
    import re
    from fastapi.testclient import TestClient
    note = (Path(__file__).resolve().parent.parent / "UPGRADING.md").read_text()
    section = note[note.index("## A node needs `BIOCHEF_RUN_ROOT`"):]
    quoted = re.search(r"```\n(.+?) \.\.\.\n```", section).group(1)
    _start_the_service(tmp_path, monkeypatch, None)
    with pytest.raises(main.RunRootMissing) as refused:
        with TestClient(main.app):
            pass
    assert str(refused.value).startswith(quoted)
    assert "UPGRADING.md" in str(refused.value)


def test_the_listener_without_a_run_root_points_to_the_upgrade_note(tmp_path):
    from tesapi import config as settings
    with pytest.raises(settings.ConfigError) as refused:
        settings.load({"BIOCHEF_AUDIT_LOG": str(tmp_path / "audit.jsonl")})
    assert "BIOCHEF_RUN_ROOT" in str(refused.value)
    assert "UPGRADING.md" in str(refused.value)


# A node's API process does not start against a database that is not current

REFUSAL = "the database schema is not current; run: python -m store migrate"


def _at(tmp_path, monkeypatch, revision):
    """The service's database, at `revision`, or never migrated when it is None."""
    from store import migrate
    url = f"sqlite:///{tmp_path}/older.db"
    if revision is not None:
        migrate.upgrade(url, revision)
    bind = db.make_engine(url)
    monkeypatch.setattr(db, "engine", lambda: bind)
    return bind


def _a_run_root(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    return str(root)


@pytest.mark.parametrize("revision", ["0008", None], ids=["older", "never-migrated"])
def test_a_node_whose_database_is_not_current_does_not_start(tmp_path, monkeypatch,
                                                              revision):
    from fastapi.testclient import TestClient
    _start_the_service(tmp_path, monkeypatch, _a_run_root(tmp_path))
    _at(tmp_path, monkeypatch, revision)
    with pytest.raises(main.SchemaNotCurrent) as refused:
        with TestClient(main.app):
            pass
    assert str(refused.value).startswith(REFUSAL)
    assert "UPGRADING.md" in str(refused.value)
    assert _trail(tmp_path) == []


def test_a_node_whose_database_is_current_starts(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from store import migrate
    _start_the_service(tmp_path, monkeypatch, _a_run_root(tmp_path))
    assert migrate.is_current(db.engine())
    with TestClient(main.app):
        pass
    assert main.WORKSPACES is not None


def test_an_agent_that_is_not_a_node_starts_against_a_database_never_migrated(
        tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    _start_the_service(tmp_path, monkeypatch, None)
    _at(tmp_path, monkeypatch, None)
    monkeypatch.delenv("BIOCHEF_EGRESS_MODE")
    with TestClient(main.app):
        pass


def test_the_upgrade_note_quotes_the_message_a_node_with_an_older_database_gives(
        tmp_path, monkeypatch):
    """UPGRADING.md tells an operator what they will see; it must be what they see."""
    import re
    from fastapi.testclient import TestClient
    note = (Path(__file__).resolve().parent.parent / "UPGRADING.md").read_text()
    section = note[note.index("## A node checks its database at start"):]
    quoted = re.search(r"```\n(.+?) \.\.\.\n```", section).group(1)
    _start_the_service(tmp_path, monkeypatch, _a_run_root(tmp_path))
    _at(tmp_path, monkeypatch, "0008")
    with pytest.raises(main.SchemaNotCurrent) as refused:
        with TestClient(main.app):
            pass
    assert str(refused.value).startswith(quoted)


def test_at_start_the_api_process_ends_a_lost_runs_processes_before_its_runner(
        tmp_path, monkeypatch):
    root = str(tmp_path / "runs")
    bind, finished = _start_a_node(tmp_path, monkeypatch, root)
    lost = make_workspace(root)
    lost.close()
    with db.writing(bind) as session:
        workspace_records.record_workspace_dir(session, lost.path, kind="run",
                                               now=workspaces.now() - timedelta(hours=1))
    ended = []

    def end_processes(path):
        ended.append((path, list(finished)))
        return (1, 0)
    monkeypatch.setattr(main.lost_steps, "end_processes", end_processes)
    assert main.prepare_node_workspaces() is not None
    loop = main.start_node_worker()
    try:
        assert ended == [(lost.path, [])], "its processes first, then the runner"
        assert finished == [lost.path]
    finally:
        loop.stop()
