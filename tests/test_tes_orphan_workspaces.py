"""The TES listener's directories a restart leaves behind (SPEC.md, 6.5 and 14.4).

The listener records each directory it makes, before anything is copied in, and
the next listener finds the ones an earlier one left, ends what the lost task
left with its runner once the heartbeat runs, and removes them after the usual
retention time. Each process touches only its own kinds of directory.
"""

import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import audit
import retention
import runner as runner_module
import workspace_records
from node import workspaces as api_workspaces
from runner import RunResult
from store import db, repo
from tesapi import records, tasks
from tesapi import __main__ as tes_main
from tesapi import config as settings
from tesapi.app import create_app
from tests.test_tes_api import (IMAGE, RecordingRunner, alice, api,  # noqa: F401
                                migrated_database, settled, task, url, wait, world)
from workspace import make_workspace

UTC = timezone.utc
ARRIVES = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
DIES = datetime(2026, 12, 7, 10, 5, tzinfo=UTC)
STARTS = datetime(2026, 12, 7, 10, 7, tzinfo=UTC)
DUE = datetime(2026, 12, 7, 11, 7, tzinfo=UTC)
KEEP = 3600


@pytest.fixture(autouse=True)
def quiet_sweep(monkeypatch):
    """The tests remove what is due themselves, at the moment they choose."""
    monkeypatch.setattr(tasks, "SWEEP_S", 3600)
    monkeypatch.setattr(retention, "KEEP_OUTPUTS_SECONDS", KEEP)


class Clock:
    """One moment for the database's records and the audit trail's `at`."""

    def __init__(self, monkeypatch, moment):
        self.moment = moment
        clock = self

        class Moment(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.moment

        monkeypatch.setattr(audit, "datetime", Moment)
        monkeypatch.setattr(workspace_records, "now", lambda: clock.moment)


def bind_of(world):
    return db.make_engine(world.values["BIOCHEF_DB_URL"])


def rows(world, kinds=None):
    with db.reading(bind_of(world)) as session:
        return {row.path: row for row in workspace_records.workspace_dirs(session, kinds=kinds)}


def left_by_a_listener(world, kind="tes_task", run_id="task-k7pq", made_at=ARRIVES,
                       root=None):
    """A directory an earlier listener made and recorded, with an input copied in."""
    ws = make_workspace(str(root or world.runs))
    ws.write_bytes("coorte.vcf", b"##fileformat=VCFv4.2\n")
    path = os.path.realpath(ws.path)
    ws.close()
    with db.writing(bind_of(world)) as session:
        workspace_records.record_workspace_dir(session, path, kind=kind, run_id=run_id, now=made_at)
    return path


def events(world, name):
    return world.events(name)


class Ending(RecordingRunner):
    """Remembers what it was asked to end, and whether the heartbeat had begun."""

    def __init__(self, engine_of=None):
        super().__init__()
        self.finished = []
        self.engine_of = engine_of

    def finish(self, ws):
        engine = self.engine_of() if self.engine_of else None
        beating = engine is not None and engine._beat_started.is_set()
        self.finished.append((ws.path, beating))


def listener(world, runner, **changes):
    app = create_app(world.config(**changes), runner)
    runner.engine_of = lambda: app.state.engine
    return app


# R1: every directory the listener makes is recorded before anything is in it


@pytest.mark.parametrize("command,outputs,cancel,state", [
    (["true"], False, False, "COMPLETE"),
    (["false"], False, False, "EXECUTOR_ERROR"),
    (["true"], True, False, "SYSTEM_ERROR"),
    (["sleep", "30"], False, True, "CANCELED"),
])
def test_a_tasks_directory_is_recorded_before_stage_in_and_dropped_when_it_ends(
        api, monkeypatch, command, outputs, cancel, state):
    seen = []
    real = tasks.stage_in

    def staging(plan, workspace, budget):
        seen.append({path: (row.kind, row.run_id) for path, row in rows(api).items()})
        seen.append(sorted(os.listdir(workspace)))
        return real(plan, workspace, budget)

    monkeypatch.setattr(tasks, "stage_in", staging)
    (api.exchange / "coorte.vcf").write_text("##fileformat=VCFv4.2\n")
    body = task(api, command, inputs=[{"url": url(api.exchange / "coorte.vcf"),
                                       "path": "/work/coorte.vcf"}])
    if outputs:
        body["outputs"] = [{"url": url(api.outbox / "never.txt"), "path": "/work/never.txt"}]
    task_id = api.client.post("/v1/tasks", headers=alice(), json=body).json()["id"]
    if cancel:
        for _ in range(200):
            if api.client.get(f"/v1/tasks/{task_id}", headers=alice()).json()[
                    "state"] == "RUNNING":
                break
            time.sleep(0.05)
        api.client.post(f"/v1/tasks/{task_id}:cancel", headers=alice())
    assert wait(api, task_id)["state"] == state
    settled(api)
    recorded, listed = seen
    assert list(recorded.values()) == [("tes_task", task_id)]
    assert listed == [], "recorded before anything was copied in"
    assert rows(api) == {}, "the record goes with the directory"
    assert os.listdir(api.runs) == []


# R2: a task whose directory cannot be recorded does not start


def test_a_task_whose_directory_cannot_be_recorded_ends_as_a_system_error(api, monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("database is locked")

    def staged(*args, **kwargs):
        raise AssertionError("an input was copied into an unrecorded directory")

    monkeypatch.setattr(workspace_records, "record_workspace_dir", refuse)
    monkeypatch.setattr(tasks, "stage_in", staged)
    (api.exchange / "coorte.vcf").write_text("x\n")
    task_id = api.client.post("/v1/tasks", headers=alice(), json=task(
        api, ["true"], inputs=[{"url": url(api.exchange / "coorte.vcf"),
                                "path": "/work/coorte.vcf"}])).json()["id"]
    view = wait(api, task_id)
    settled(api)
    reason = "this node could not record the task's directory in its database"
    assert view["state"] == "SYSTEM_ERROR"
    assert any(reason in line for line in view["logs"][0]["system_logs"])
    final = [event for event in events(api, "tes.task.state")
             if event["state"] == "SYSTEM_ERROR"]
    assert len(final) == 1 and reason in final[0]["error"]
    assert final[0]["task_id"] == task_id
    assert os.listdir(api.runs) == [], "the directory is removed"


# The scenario: a listener dies mid-task, the next one finds and removes its directory


class Holding(RecordingRunner):
    """A step that runs until it is let go: the task is RUNNING when the listener dies."""

    def __init__(self):
        super().__init__()
        self.running, self.hold = threading.Event(), threading.Event()

    def with_image(self, image):
        return self

    def run(self, ws, timeout_s, on_start=None, on_finish=None, **kwargs):
        self.running.set()
        self.hold.wait(60)
        return RunResult(0, "", "")


def test_a_directory_a_dead_listener_left_is_found_ended_and_removed(world, monkeypatch):
    from ui.views import _left_behind
    clock = Clock(monkeypatch, ARRIVES)
    (world.exchange / "coorte.vcf").write_text("##fileformat=VCFv4.2\n")
    first_runner = Holding()
    first = create_app(world.config(), first_runner)
    with TestClient(first) as client:
        # 10:00: a task arrives; its directory is recorded, then coorte.vcf is copied in.
        created = client.post("/v1/tasks", headers=alice(), json=task(
            world, ["sleep", "3600"], inputs=[{"url": url(world.exchange / "coorte.vcf"),
                                               "path": "/work/coorte.vcf"}]))
        task_id = created.json()["id"]
        assert first_runner.running.wait(30)
        (path, row), = rows(world).items()
        assert (row.kind, row.run_id, row.created_at) == ("tes_task", task_id, ARRIVES)
        assert sorted(os.listdir(path)) == ["Snakefile", "coorte.vcf"]
        name = os.path.basename(path)

        # 10:05: the process dies. Nothing of it runs again: no write, no removal.
        clock.moment = DIES
        dead = first.state.engine
        dead.lost = True
        records.release(bind_of(world), dead.holder)

        # 10:07: another listener starts.
        clock.moment = STARTS
        second_runner = Ending()
        second = listener(world, second_runner)
        try:
            with TestClient(second) as client2:
                engine = second.state.engine
                found = events(world, workspace_records.EVENT_FOUND)
                assert [(e["directory"], e["source"], e["task_id"], e["remove_at"])
                        for e in found] == [(name, "tes", task_id, DUE.isoformat())]
                assert "run_id" not in found[0]
                checked = events(world, workspace_records.EVENT_CHECKED)
                assert [(e["found"], e["source"], e["at"]) for e in checked] == [
                    (0, "tes", ARRIVES.isoformat()), (1, "tes", STARTS.isoformat())]
                assert second_runner.finished == [(path, True)], \
                    "ended with the listener's runner, once the heartbeat had begun"
                assert client2.get(f"/v1/tasks/{task_id}", headers=alice()).json()[
                    "state"] == "SYSTEM_ERROR"

                # Before 11:07 it is still there; at 11:07 it goes.
                clock.moment = DUE - timedelta(seconds=1)
                assert engine.remove_due() == [] and os.path.isdir(path)
                clock.moment = DUE
                assert engine.remove_due() == [path]
                assert not os.path.exists(path)
                assert rows(world) == {}
                removed = events(world, workspace_records.EVENT_REMOVED)
                assert [(e["directory"], e["source"], e["task_id"], e["at"])
                        for e in removed] == [(name, "tes", task_id, DUE.isoformat())]
        finally:
            first_runner.hold.set()

    # The next day the Node screen still says what that start found and when it went.
    clock.moment = DUE + timedelta(days=1)
    words = _left_behind(audit.read(), SimpleNamespace(run_root=str(world.runs)), tes=True)
    assert words == ("", "1 found at the last start (7 Dec 10:07), removed at 11:07")


# R5: found again after another restart, its time starts again; a gone one is dropped


def test_found_again_after_another_restart_its_time_starts_again(world, monkeypatch):
    clock = Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)
    with TestClient(listener(world, Ending())):
        pass
    later = STARTS + timedelta(minutes=30)
    clock.moment = later
    with TestClient(listener(world, Ending())):
        pass
    assert rows(world)[path].remove_at == later + timedelta(seconds=KEEP)
    assert [e["found"] for e in events(world, workspace_records.EVENT_CHECKED)] == [1, 1]


def test_a_record_whose_directory_is_gone_is_dropped_at_start(world, monkeypatch):
    Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)
    shutil.rmtree(path)
    runner_ = Ending()
    with TestClient(listener(world, runner_)):
        pass
    assert rows(world) == {}
    assert runner_.finished == []
    assert [e["found"] for e in events(world, workspace_records.EVENT_CHECKED)] == [0]


def test_a_runner_that_cannot_end_it_is_audited_with_the_task(world, monkeypatch):
    Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)

    class Refusing(RecordingRunner):
        def finish(self, ws):
            raise runner_module.RunnerError("podman rm exited 125")

    with TestClient(listener(world, Refusing())):
        pass
    failed = events(world, workspace_records.EVENT_NOT_FINISHED)
    assert [(e["directory"], e["source"], e["task_id"], e["reason"]) for e in failed] == [
        (os.path.basename(path), "tes", "task-k7pq", "podman rm exited 125")]
    assert rows(world)[path].remove_at == STARTS + timedelta(seconds=KEEP)


# A directory that does not come off the disk (case 4)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root removes it anyway")
def test_one_that_stays_on_disk_is_audited_once_and_tried_again_only_at_the_next_start(
        world, monkeypatch):
    clock = Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)
    inner = os.path.join(path, "step-output")
    os.mkdir(inner)
    open(os.path.join(inner, "written-by-a-step"), "w").close()
    os.chmod(inner, 0o500)
    try:
        app = listener(world, Ending())
        with TestClient(app):
            engine = app.state.engine
            for seconds in (0, 5, 10):
                clock.moment = DUE + timedelta(seconds=seconds)
                assert engine.remove_due() == []
            assert os.path.isdir(path)
            stuck = events(world, workspace_records.EVENT_NOT_REMOVED)
            assert [(e["directory"], e["source"], e["task_id"]) for e in stuck] == [
                (os.path.basename(path), "tes", "task-k7pq")]
            assert rows(world)[path].removal_failed_at == DUE
        os.chmod(inner, 0o700)
        clock.moment = DUE + timedelta(hours=1)
        app = listener(world, Ending())
        with TestClient(app):
            assert rows(world)[path].removal_failed_at is None, "tried again from this start"
            clock.moment += timedelta(seconds=KEEP)
            assert app.state.engine.remove_due() == [path]
        assert not os.path.exists(path)
        assert len(events(world, workspace_records.EVENT_NOT_REMOVED)) == 1
    finally:
        if os.path.isdir(inner):
            os.chmod(inner, 0o700)


# Paths that are not removed (case 5)


def test_what_is_not_a_task_directory_directly_in_the_root_is_kept_and_audited(
        world, monkeypatch, tmp_path):
    Clock(monkeypatch, STARTS)
    nested_root = world.runs / "deeper"
    nested_root.mkdir()
    nested = left_by_a_listener(world, run_id="task-nested", root=nested_root)
    unnamed = os.path.realpath(str(world.runs / "someone-elses"))
    os.mkdir(unnamed)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("not the agent's\n")
    link = os.path.join(os.path.realpath(str(world.runs)), "biochef-run-link")
    os.symlink(elsewhere, link)
    with db.writing(bind_of(world)) as session:
        workspace_records.record_workspace_dir(session, unnamed, kind="tes_task", run_id="task-unnamed",
                                  now=ARRIVES)
        workspace_records.record_workspace_dir(session, link, kind="tes_task", run_id="task-link",
                                  now=ARRIVES)
    with TestClient(listener(world, Ending())):
        pass
    kept = {e["task_id"]: (e["reason"], e["source"])
            for e in events(world, workspace_records.EVENT_KEPT)}
    assert kept == {"task-nested": ("not directly inside BIOCHEF_RUN_ROOT", "tes"),
                    "task-unnamed": ("not named like a run directory", "tes"),
                    "task-link": ("a link", "tes")}
    assert os.path.isdir(nested) and os.path.isdir(unnamed) and os.path.islink(link)
    assert (elsewhere / "keep.txt").exists()
    assert rows(world) == {}


def test_a_directory_replaced_by_a_link_before_it_is_due_is_not_followed(
        world, monkeypatch, tmp_path):
    clock = Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)
    app = listener(world, Ending())
    with TestClient(app):
        shutil.rmtree(path)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep.txt").write_text("x")
        os.symlink(elsewhere, path)
        clock.moment = DUE
        assert app.state.engine.remove_due() == []
    assert (elsewhere / "keep.txt").exists() and os.path.islink(path)
    assert [e["reason"] for e in events(world, workspace_records.EVENT_KEPT)] == ["a link"]


# R4: each process touches only its own directories (case 6)


def test_the_listener_never_touches_the_api_process_s_directories(world, monkeypatch):
    clock = Clock(monkeypatch, STARTS)
    run_dir = left_by_a_listener(world, kind="run", run_id="run_lost")
    check_dir = left_by_a_listener(world, kind="check", run_id=None)
    runner_ = Ending()
    app = listener(world, runner_)
    with TestClient(app):
        clock.moment = DUE + timedelta(days=1)
        assert app.state.engine.remove_due() == []
    assert runner_.finished == []
    assert all(row.remove_at is None for row in rows(world).values())
    assert os.path.isdir(run_dir) and os.path.isdir(check_dir)
    assert events(world, workspace_records.EVENT_FOUND) == []
    assert [e["found"] for e in events(world, workspace_records.EVENT_CHECKED)] == [0]


def test_the_api_process_never_touches_a_running_task_s_directory(world, monkeypatch):
    """A restart of the API process while a task runs: its directory is not the API's."""
    Clock(monkeypatch, STARTS)
    (world.exchange / "in.txt").write_text("x\n")
    held = Holding()
    app = create_app(world.config(), held)
    with TestClient(app) as client:
        task_id = client.post("/v1/tasks", headers=alice(), json=task(
            world, ["sleep", "3600"], inputs=[{"url": url(world.exchange / "in.txt"),
                                               "path": "/work/in.txt"}])).json()["id"]
        try:
            assert held.running.wait(30)
            (path, row), = rows(world).items()
            assert row.run_id == task_id
            later = STARTS + timedelta(hours=1)
            bind = bind_of(world)
            finished = []

            class Ending_:
                def finish(self, ws):
                    finished.append(ws.path)

            with db.writing(bind) as session:
                found = api_workspaces.find_left_behind(
                    session, str(world.runs), started_at=later, keep_seconds=0, now=later)
            api_workspaces.finish_left_behind(found, Ending_(), str(world.runs))
            with db.writing(bind) as session:
                removed = api_workspaces.remove_due(session, str(world.runs),
                                                now=later + timedelta(days=1))
            assert found == [] and finished == [] and removed == []
            assert rows(world)[path].remove_at is None
            assert os.path.isdir(path)
        finally:
            held.hold.set()


# R1: the listener's network check (case 7)


class Isolating(RecordingRunner):
    """Claims to keep steps off the network, so the check at start runs."""

    def __init__(self, seen, world):
        super().__init__(network=runner_module.ENFORCED)
        self.seen, self.world = seen, world

    def run(self, ws, timeout_s=None, **kwargs):
        self.seen.append({path: row.kind for path, row in rows(self.world).items()})
        raise RuntimeError("stop here")


def test_the_listeners_network_check_records_its_directory_as_tes_check(world):
    seen = []
    provider = Isolating(seen, world)
    check = tes_main.start_checks(world.config(), provider, bind_of(world))
    with pytest.raises(RuntimeError, match="stop here"):
        check()
    assert [list(each.values()) for each in seen] == [["tes_check"]]
    assert rows(world) == {} and os.listdir(world.runs) == []


def test_a_network_check_whose_directory_cannot_be_recorded_does_not_run(world,
                                                                        monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(workspace_records, "record_workspace_dir", refuse)
    seen = []
    check = tes_main.start_checks(world.config(), Isolating(seen, world), bind_of(world))
    with pytest.raises(workspace_records.NotRecorded):
        check()
    assert seen == [] and os.listdir(world.runs) == []


# R7 and case 8: the listener does not start without BIOCHEF_RUN_ROOT


@pytest.mark.parametrize("run_root", ["", "missing"])
def test_without_a_run_root_the_listener_does_not_start(world, tmp_path, run_root):
    value = str(tmp_path / run_root) if run_root else ""
    with pytest.raises(settings.ConfigError, match="BIOCHEF_RUN_ROOT"):
        world.config(BIOCHEF_RUN_ROOT=value)


def test_each_start_with_a_run_root_says_how_many_it_found(world, monkeypatch):
    Clock(monkeypatch, STARTS)
    with TestClient(listener(world, Ending())):
        pass
    left_by_a_listener(world, run_id="task-a")
    left_by_a_listener(world, run_id="task-b")
    with TestClient(listener(world, Ending())):
        pass
    assert [(e["found"], e["source"]) for e in events(world, workspace_records.EVENT_CHECKED)] == [
        (0, "tes"), (2, "tes")]


# R6: a listener that has lost its place removes nothing (case 9)


def test_a_listener_that_lost_its_place_removes_nothing(world, monkeypatch):
    clock = Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)
    app = listener(world, Ending())
    with TestClient(app):
        engine = app.state.engine
        engine.lost = True
        clock.moment = DUE
        assert engine.remove_due() == []
        engine.lost = False
    assert os.path.isdir(path)
    assert events(world, workspace_records.EVENT_REMOVED) == []


def test_losing_the_place_mid_sweep_stops_the_removals(world, monkeypatch):
    clock = Clock(monkeypatch, STARTS)
    first = left_by_a_listener(world, run_id="task-a", made_at=ARRIVES)
    second = left_by_a_listener(world, run_id="task-b",
                                made_at=ARRIVES + timedelta(minutes=1))
    app = listener(world, Ending())
    with TestClient(app):
        engine = app.state.engine
        real = workspace_records._remove

        def remove_then_lose(path, root):
            outcome = real(path, root)
            engine.lost = True
            return outcome

        monkeypatch.setattr(workspace_records, "_remove", remove_then_lose)
        clock.moment = DUE
        removed = engine.remove_due()
        engine.lost = False
    assert len(removed) == 1
    assert sum(os.path.isdir(p) for p in (first, second)) == 1


def test_the_sweep_does_not_hold_the_database_while_it_removes(world, monkeypatch):
    """A slow removal leaves the lease free to be renewed, the second one included."""
    clock = Clock(monkeypatch, STARTS)
    left_by_a_listener(world, run_id="task-a", made_at=ARRIVES)
    left_by_a_listener(world, run_id="task-b", made_at=ARRIVES + timedelta(minutes=1))
    app = listener(world, Ending())
    renewed = []
    with TestClient(app):
        engine = app.state.engine
        real = workspace_records._remove

        def slow(path, root):
            renewed.append(records.beat(bind_of(world), engine.holder))
            return real(path, root)

        monkeypatch.setattr(workspace_records, "_remove", slow)
        clock.moment = DUE
        assert len(engine.remove_due()) == 2
    assert renewed == [True, True]


# Case 11: the runner ends what a lost task left only once the heartbeat has begun


def test_the_runner_ends_a_lost_task_only_once_the_heartbeat_has_begun(world, monkeypatch):
    Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)
    runner_ = Ending()
    with TestClient(listener(world, runner_)):
        pass
    assert runner_.finished == [(path, True)]


def test_the_listener_ends_a_lost_tasks_processes_before_its_runner(world, monkeypatch):
    Clock(monkeypatch, STARTS)
    path = left_by_a_listener(world)
    runner_ = Ending()
    ended = []

    def end_processes(seen):
        ended.append((seen, list(runner_.finished)))
        return (2, 0)
    monkeypatch.setattr(tasks.lost_steps, "end_processes", end_processes)
    with TestClient(listener(world, runner_)):
        pass
    assert ended == [(path, [])], "its processes first, then the runner"
    assert runner_.finished == [(path, True)]
    done, = events(world, workspace_records.EVENT_PROCESSES_ENDED)
    assert (done["processes"], done["source"], done["task_id"]) == (2, "tes", "task-k7pq")
