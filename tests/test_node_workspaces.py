"""Run directories a restart leaves behind on a node (SPEC.md, section 6.5)."""

import os
from datetime import timedelta

import pytest

import audit
import workspace_records
import runner
from node import runtime
from node import workspaces
from node.keys import generate
from retention import Retained
from store import db, repo
from tests.store_support import NOW, fresh_database
from tests.test_node_runtime import seeded_run
from workspace import Workspace, make_workspace

KEEP = 3600
BEFORE = NOW - timedelta(hours=2)
LATER = NOW + timedelta(seconds=KEEP + 1)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    return fresh_database(tmp_path)[1]


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "runs"
    path.mkdir()
    return str(path)


def events(tmp_path, name):
    return [row for row in audit.read(str(tmp_path / "audit.jsonl"))
            if row["event"] == name]


def left_by_a_restart(engine, root, made_at=BEFORE, run_id="run_lost"):
    """A directory an earlier process made and recorded, with a result in it."""
    ws = make_workspace(root)
    ws.write_bytes("result.tsv", b"data")
    with db.writing(engine) as session:
        workspace_records.record_workspace_dir(session, ws.path, kind="run", run_id=run_id,
                                  now=made_at)
    ws.close()
    return ws.path


def start(engine, root, now=NOW):
    with db.writing(engine) as session:
        return workspaces.find_left_behind(session, root, started_at=now,
                                           keep_seconds=KEEP, now=now)


def worker(engine, root, retained=None):
    return runtime.NodeWorker(engine, cancel=print, keys=generate(), node="n",
                              retained=retained or Retained(keep_seconds=KEEP,
                                                            max_retained=1),
                              keep_seconds=KEEP, run_root=root)


def recorded(engine):
    with db.reading(engine) as session:
        return {row.path: row for row in workspace_records.workspace_dirs(session)}


# Found at start, kept for the usual time, then removed


def test_a_directory_left_by_a_restart_is_audited_and_removed_when_its_time_runs_out(
        engine, root, tmp_path):
    path = left_by_a_restart(engine, root)
    assert start(engine, root) == [path]
    found = events(tmp_path, workspace_records.EVENT_FOUND)
    assert [event["directory"] for event in found] == [os.path.basename(path)]
    assert "result.tsv" not in str(found)
    assert recorded(engine)[path].remove_at == NOW + timedelta(seconds=KEEP)
    chosen = worker(engine, root)
    chosen.tick(now=NOW + timedelta(seconds=KEEP - 1))
    assert os.path.isdir(path)
    chosen.tick(now=LATER)
    assert not os.path.exists(path)
    assert [event["directory"] for event in events(tmp_path, workspace_records.EVENT_REMOVED)] \
        == [os.path.basename(path)]
    assert recorded(engine) == {}


def test_directories_left_behind_do_not_fill_the_node(engine, root):
    left_by_a_restart(engine, root)
    start(engine, root)
    retained = Retained(keep_seconds=KEEP, max_retained=1)
    worker(engine, root, retained).tick(now=NOW)
    assert not retained.full


def test_found_again_after_another_restart_its_time_starts_again(engine, root):
    path = left_by_a_restart(engine, root)
    start(engine, root)
    again = NOW + timedelta(minutes=30)
    start(engine, root, now=again)
    assert recorded(engine)[path].remove_at == again + timedelta(seconds=KEEP)


def test_a_record_whose_directory_is_gone_is_dropped_at_start(engine, root):
    path = left_by_a_restart(engine, root)
    Workspace(path).cleanup()
    assert start(engine, root) == []
    assert recorded(engine) == {}


# What is never touched


def test_without_a_run_root_nothing_is_looked_for_or_removed(engine, root, tmp_path):
    path = left_by_a_restart(engine, root)
    assert start(engine, None) == []
    assert recorded(engine)[path].remove_at is None
    with db.writing(engine) as session:
        row = session.get(workspace_records.WorkspaceDir, path)
        row.remove_at = NOW
    worker(engine, None).tick(now=LATER)
    assert os.path.isdir(path)
    assert events(tmp_path, workspace_records.EVENT_FOUND) == []


def test_a_prefixed_directory_nothing_recorded_is_left_alone(engine, root):
    """The TES listener makes its directories the same way, in the same root."""
    other = make_workspace(root)
    other.close()
    start(engine, root)
    worker(engine, root).tick(now=LATER)
    assert os.path.isdir(other.path)


def test_a_directory_a_run_names_is_left_as_it_was(engine, root):
    path = left_by_a_restart(engine, root, run_id="run_kept")
    with db.writing(engine) as session:
        repo.save_run(session, "run_kept", state="COMPLETE", workspace_path=path)
    assert start(engine, root) == []
    assert recorded(engine)[path].remove_at is None
    worker(engine, root).tick(now=LATER)
    assert os.path.isdir(path)


def test_a_directory_made_after_the_start_is_left_alone(engine, root):
    path = left_by_a_restart(engine, root, made_at=NOW + timedelta(seconds=1))
    assert start(engine, root) == []
    worker(engine, root).tick(now=LATER)
    assert os.path.isdir(path)


def test_a_link_with_a_run_directorys_name_is_not_followed(engine, root, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.txt").write_text("not the node's")
    link = os.path.join(os.path.realpath(root), "biochef-run-link")
    os.symlink(target, link)
    with db.writing(engine) as session:
        workspace_records.record_workspace_dir(session, link, kind="run", now=BEFORE)
    assert start(engine, root) == []
    worker(engine, root).tick(now=LATER)
    assert os.path.islink(link) and (target / "keep.txt").exists()
    assert events(tmp_path, workspace_records.EVENT_KEPT)[0]["reason"] == "a link"
    assert recorded(engine) == {}


@pytest.mark.parametrize("where,reason", [
    ("outside", "not directly inside BIOCHEF_RUN_ROOT"),
    ("unprefixed", "not named like a run directory"),
    ("file", "not a directory"),
])
def test_only_a_run_directory_directly_in_the_root_is_removed(engine, root, tmp_path,
                                                               where, reason):
    real = os.path.realpath(root)
    if where == "outside":
        os.makedirs(tmp_path / "deeper" / "biochef-run-x")
        path = os.path.realpath(tmp_path / "deeper" / "biochef-run-x")
    elif where == "unprefixed":
        path = os.path.join(real, "results")
        os.mkdir(path)
    else:
        path = os.path.join(real, "biochef-run-file")
        open(path, "w").close()
    with db.writing(engine) as session:
        workspace_records.record_workspace_dir(session, path, kind="run", now=BEFORE)
        row = session.get(workspace_records.WorkspaceDir, path)
        row.remove_at = NOW
    worker(engine, root).tick(now=LATER)
    assert os.path.lexists(path)
    assert events(tmp_path, workspace_records.EVENT_KEPT)[0]["reason"] == reason


def test_the_checks_hold_at_start_too(engine, root, tmp_path):
    path = os.path.join(os.path.realpath(root), "results")
    os.mkdir(path)
    with db.writing(engine) as session:
        workspace_records.record_workspace_dir(session, path, kind="run", now=BEFORE)
    assert start(engine, root) == []
    assert os.path.isdir(path) and recorded(engine) == {}


# Records: made before anything runs, dropped when the directory goes


class _Claims:
    """A runner that says it keeps steps off the network, for the check at start."""
    guarantees = {"network": runner.ENFORCED}

    def snakefile_preamble(self):
        return ""


def test_a_workspace_is_recorded_and_its_record_goes_with_it(engine, root):
    registry = workspaces.Registry(engine)
    ws = registry.created(make_workspace(root), kind="run", run_id="run_1")
    assert recorded(engine)[ws.path].run_id == "run_1"
    ws.cleanup()
    assert recorded(engine) == {}


def test_a_kept_workspace_reopened_after_a_restart_drops_its_record_when_evicted(
        engine, root):
    registry = workspaces.Registry(engine)
    ws = registry.created(make_workspace(root), kind="run")
    ws.close()
    kept = Retained(keep_seconds=10, max_retained=4)
    kept.adopt("run_1", registry.reopen(ws.path), 0)
    kept.workspace(None, now=100)
    assert not os.path.exists(ws.path) and recorded(engine) == {}


def test_a_directory_the_database_refuses_is_not_made(root):
    class Down:
        def execution_options(self, **options):
            raise OSError("no database")
    with pytest.raises(workspaces.NotRecorded, match="does not start"):
        workspaces.Registry(Down()).made(os.path.join(root, "biochef-run-x"), kind="run")


def test_the_network_check_records_its_directory_and_drops_it(engine, root):
    registry = workspaces.Registry(engine)
    seen = []

    class Isolating(_Claims):

        def run(self, ws, timeout_s=None, **kwargs):
            seen.append(dict(recorded(engine)))
            raise RuntimeError("stop here")

    with pytest.raises(RuntimeError, match="stop here"):
        runner.check_network(Isolating(), root=root, probe=False,
                             made=lambda path: registry.made(path, kind="check"),
                             removed=registry.forget)
    assert [row.kind for row in seen[0].values()] == ["check"]
    assert recorded(engine) == {} and os.listdir(root) == []


def test_a_network_check_whose_directory_cannot_be_recorded_does_not_run(root):
    class Isolating(_Claims):

        def run(self, ws, timeout_s=None, **kwargs):
            raise AssertionError("ran without a record")

    def refuse(path):
        raise workspaces.NotRecorded("refused")

    with pytest.raises(workspaces.NotRecorded):
        runner.check_network(Isolating(), root=root, probe=False, made=refuse)
    assert os.listdir(root) == []


# A directory that does not come off the disk


def stuck(path):
    """Something in the directory the agent's user cannot remove."""
    inner = os.path.join(path, "step-output")
    os.mkdir(inner)
    open(os.path.join(inner, "written-by-a-step"), "w").close()
    os.chmod(inner, 0o500)
    return inner


def unstick(inner):
    os.chmod(inner, 0o700)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root removes it anyway")
def test_a_directory_that_stays_on_disk_is_not_said_to_be_removed(engine, root,
                                                                  tmp_path):
    path = left_by_a_restart(engine, root)
    inner = stuck(path)
    try:
        start(engine, root)
        chosen = worker(engine, root)
        for seconds in (1, 5, 10):
            chosen.tick(now=LATER + timedelta(seconds=seconds))
        assert os.path.isdir(path)
        assert events(tmp_path, workspace_records.EVENT_REMOVED) == []
        assert len(events(tmp_path, workspace_records.EVENT_NOT_REMOVED)) == 1
        assert path in recorded(engine)
    finally:
        unstick(inner)


def test_a_directory_rmtree_leaves_is_kept_on_record(engine, root, tmp_path,
                                                     monkeypatch):
    import workspace as workspace_module
    path = left_by_a_restart(engine, root)
    start(engine, root)
    monkeypatch.setattr(workspace_module.shutil, "rmtree", lambda *a, **k: None)
    chosen = worker(engine, root)
    for seconds in (1, 5, 10):
        chosen.tick(now=LATER + timedelta(seconds=seconds))
    assert os.path.isdir(path)
    assert events(tmp_path, workspace_records.EVENT_REMOVED) == []
    not_removed = events(tmp_path, workspace_records.EVENT_NOT_REMOVED)
    assert len(not_removed) == 1
    assert not_removed[0]["directory"] == os.path.basename(path)
    assert recorded(engine)[path].removal_failed_at is not None


def test_one_that_stayed_is_tried_again_at_the_next_start(engine, root, tmp_path,
                                                          monkeypatch):
    import workspace as workspace_module
    path = left_by_a_restart(engine, root)
    start(engine, root)
    with monkeypatch.context() as stuck_for_now:
        stuck_for_now.setattr(workspace_module.shutil, "rmtree", lambda *a, **k: None)
        worker(engine, root).tick(now=LATER)
    assert os.path.isdir(path)
    again = LATER + timedelta(minutes=5)
    assert start(engine, root, now=again) == [path]
    assert recorded(engine)[path].removal_failed_at is None
    worker(engine, root).tick(now=again + timedelta(seconds=KEEP + 1))
    assert not os.path.exists(path) and recorded(engine) == {}
    assert len(events(tmp_path, workspace_records.EVENT_REMOVED)) == 1


class Finishing:
    def __init__(self, fail=None):
        self.finished, self.fail = [], fail

    def finish(self, ws):
        self.finished.append(ws.path)
        if self.fail:
            raise self.fail


def test_at_start_the_runner_ends_what_each_lost_run_left(engine, root):
    path = left_by_a_restart(engine, root)
    runner_ = Finishing()
    workspaces.finish_left_behind(start(engine, root), runner_, root)
    assert runner_.finished == [path]


def test_the_runner_is_not_handed_a_path_the_checks_refuse(engine, root, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = os.path.join(os.path.realpath(root), "biochef-run-link")
    os.symlink(target, link)
    runner_ = Finishing()
    workspaces.finish_left_behind([link, str(target)], runner_, root)
    assert runner_.finished == []


def test_a_runner_that_cannot_end_it_does_not_stop_the_start(engine, root, tmp_path):
    path = left_by_a_restart(engine, root)
    other = left_by_a_restart(engine, root, run_id="run_other")
    runner_ = Finishing(fail=runner.RunnerError("podman ps exited 125"))
    workspaces.finish_left_behind(start(engine, root), runner_, root)
    assert sorted(runner_.finished) == sorted([path, other])
    failed = events(tmp_path, workspace_records.EVENT_NOT_FINISHED)
    assert {event["reason"] for event in failed} == {"podman ps exited 125"}
    assert len(failed) == 2


# A record dropped inside a write that is already open


def test_at_start_what_expired_while_the_node_was_down_leaves_no_record(engine, root):
    registry = workspaces.Registry(engine)
    paths = []
    for run_id in ("run_1", "run_2"):
        ws = registry.created(make_workspace(root), kind="run", run_id=run_id)
        ws.close()
        seeded_run(engine, run_id, "sent", workspace_path=ws.path)
        paths.append(ws.path)
    kept = Retained(keep_seconds=KEEP, max_retained=8)
    with db.writing(engine) as session:
        runtime.rebuild_retention(session, kept, registry.reopen, KEEP,
                                  now=NOW + timedelta(hours=2))
    assert not any(os.path.exists(path) for path in paths)
    assert recorded(engine) == {}


def test_looking_a_directory_up_inside_a_write_drops_what_expired(engine, root):
    registry = workspaces.Registry(engine)
    expired = registry.created(make_workspace(root), kind="run", run_id="run_old")
    current = registry.created(make_workspace(root), kind="run", run_id="run_new")
    expired.close()
    current.close()
    kept = Retained(keep_seconds=KEEP, max_retained=8)
    kept.adopt("run_old", registry.reopen(expired.path), 0)
    kept.adopt("run_new", registry.reopen(current.path), 3000)
    with db.writing(engine) as session:
        workspace_records.workspace_dirs(session)
        found = kept.workspace("run_new", now=KEEP + 100)
    assert found.path == current.path
    assert set(recorded(engine)) == {current.path}


def test_outside_any_write_forget_drops_the_record_in_a_write_of_its_own(engine,
                                                                         root):
    registry = workspaces.Registry(engine)
    path = make_workspace(root).path
    registry.made(path, kind="run")
    registry.forget(path)
    assert recorded(engine) == {}


def test_a_forget_that_fails_inside_a_write_leaves_that_write_as_it_was(
        engine, root, monkeypatch):
    registry = workspaces.Registry(engine)
    path = make_workspace(root).path
    other = make_workspace(root).path
    registry.made(path, kind="run")
    real = workspace_records.forget_workspace_dir

    def fails_after_the_delete(session, dropped):
        real(session, dropped)
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(workspace_records, "forget_workspace_dir", fails_after_the_delete)
    with db.writing(engine) as session:
        workspace_records.record_workspace_dir(session, other, kind="run")
        registry.forget(path)
    assert set(recorded(engine)) == {os.path.realpath(path), os.path.realpath(other)}
