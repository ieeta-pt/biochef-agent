"""The processes a lost run left running are ended at the next start (SPEC.md, 6.5).

Most of these read a process table made of files, laid out as /proc is, so they
run anywhere. One runs the subprocess runner for real, kills the process that ran
it, and needs Linux's /proc.
"""

import functools
import os
import signal
import subprocess
import sys
import textwrap
import time
from datetime import timedelta

import pytest

import audit
import lost_steps
import workspace_records
from node import workspaces
from store import db
from tests.store_support import NOW, fresh_database
from workspace import make_workspace

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OWN = 4242
"""The agent's own process group, in the table made of files."""


class Table:
    """A process table laid out as /proc: <pid>/stat and a <pid>/cwd link."""

    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.killed = []
        self.stubborn = set()

    def add(self, pid, cwd, *, group=None, tty=0, started="1000", name="snake make)"):
        entry = self.path / str(pid)
        entry.mkdir()
        os.symlink(cwd, entry / "cwd")
        group = pid if group is None else group
        fields = ["S", "1", str(group), str(group), str(tty)] + ["0"] * 14 + [started]
        fields += ["0"] * 30
        (entry / "stat").write_text(f"{pid} ({name}) {' '.join(fields)}\n")

    def remove(self, pid):
        entry = self.path / str(pid)
        (entry / "cwd").unlink()
        (entry / "stat").unlink()
        entry.rmdir()

    def pids(self):
        return sorted(int(name) for name in os.listdir(self.path))

    def kill(self, group, sig):
        assert sig == signal.SIGKILL
        self.killed.append(group)
        if group in self.stubborn:
            return
        for pid in self.pids():
            if lost_steps._stat(str(self.path), str(pid))[0] == group:
                self.remove(pid)

    def end(self, path, **kwargs):
        return lost_steps.end_processes(path, proc=str(self.path), own_group=OWN,
                                        kill=self.kill, pause=0, **kwargs)


@pytest.fixture
def table(tmp_path):
    return Table(tmp_path / "proc")


@pytest.fixture
def runs(tmp_path):
    path = tmp_path / "runs"
    path.mkdir()
    return path


def run_dir(runs, name="biochef-run-ab"):
    path = runs / name
    path.mkdir()
    return str(path)


# Found, ended, counted


def test_the_snakemake_and_the_step_a_lost_run_left_are_ended(table, runs):
    path = run_dir(runs)
    os.mkdir(os.path.join(path, ".snakemake"))
    table.add(100, path)
    table.add(101, os.path.join(path, ".snakemake"), group=100)
    assert table.end(path) == (2, 0)
    assert table.killed == [100]
    assert table.pids() == []


def test_a_command_name_with_brackets_and_spaces_is_read(table, runs):
    path = run_dir(runs)
    table.add(100, path, name="a) (b c")
    assert table.end(path) == (1, 0)


def test_a_process_in_another_run_directory_is_left_running(table, runs):
    path, other = run_dir(runs), run_dir(runs, "biochef-run-cd")
    table.add(100, path)
    table.add(200, other)
    assert table.end(path) == (1, 0)
    assert table.pids() == [200]


def test_a_directory_with_the_same_start_of_its_name_is_not_inside(table, runs):
    path, longer = run_dir(runs, "biochef-run-ab"), run_dir(runs, "biochef-run-abc")
    table.add(200, longer)
    assert table.end(path) == (0, 0)
    assert table.pids() == [200] and table.killed == []


def test_paths_are_compared_as_real_paths(table, runs, tmp_path):
    path = run_dir(runs)
    link = tmp_path / "through-a-link"
    os.symlink(runs, link)
    table.add(100, path)
    assert table.end(str(link / "biochef-run-ab")) == (1, 0)


def test_a_process_with_a_terminal_is_left_alone(table, runs):
    path = run_dir(runs)
    table.add(100, path, tty=34816)
    assert table.end(path) == (0, 0)
    assert table.killed == []


def test_a_process_of_another_user_is_left_alone(table, runs):
    path = run_dir(runs)
    table.add(100, path)
    assert table.end(path, uid=os.getuid() + 1) == (0, 0)
    assert table.killed == []


@pytest.mark.parametrize("group", [OWN, 0, 1])
def test_the_agents_own_group_and_groups_0_and_1_are_never_signalled(table, runs, group):
    path = run_dir(runs)
    table.add(100, path, group=group)
    assert table.end(path) == (0, 1), "it counts as left, so it is audited"
    assert table.killed == []


def test_the_agents_own_group_is_read_from_the_process_by_default(table, runs):
    path = run_dir(runs)
    table.add(100, path, group=os.getpgrp())
    assert lost_steps.end_processes(path, proc=str(table.path), kill=table.kill,
                                    pause=0) == (0, 1)
    assert table.killed == []


def test_one_that_goes_between_the_reading_and_the_kill_is_not_signalled(table, runs,
                                                                        monkeypatch):
    path = run_dir(runs)
    table.add(100, path)
    found = lost_steps.find(path, proc=str(table.path))
    table.remove(100)
    calls = iter([found])
    monkeypatch.setattr(lost_steps, "find",
                        lambda *a, **k: next(calls, {}))
    assert table.end(path) == (1, 0)
    assert table.killed == []


def test_a_pid_taken_by_another_process_since_it_was_read_is_not_signalled(
        table, runs, monkeypatch):
    path = run_dir(runs)
    table.add(100, path, started="1000")
    found = lost_steps.find(path, proc=str(table.path))
    table.remove(100)
    table.add(100, path, started="2000")
    calls = iter([found])
    monkeypatch.setattr(lost_steps, "find", lambda *a, **k: next(calls, {}))
    table.end(path)
    assert table.killed == []


def test_one_that_does_not_go_is_counted_as_left_after_a_bounded_wait(table, runs):
    path = run_dir(runs)
    table.add(100, path)
    table.stubborn.add(100)
    assert table.end(path, rounds=3) == (0, 1)
    assert table.killed == [100, 100, 100]


def test_without_a_process_table_nothing_is_looked_for_and_the_log_says_so(
        runs, tmp_path, caplog):
    path = run_dir(runs)
    with caplog.at_level("INFO", logger="lost_steps"):
        assert lost_steps.end_processes(path, proc=str(tmp_path / "no-proc")) is None
    assert "were not looked for" in caplog.text
    assert "biochef-run-ab" in caplog.text


# At start, before the runner finishes the directory


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    return fresh_database(tmp_path)[1]


def events(tmp_path, name):
    return [row for row in audit.read(str(tmp_path / "audit.jsonl"))
            if row["event"] == name]


def left(engine, root, kind="run", run_id="run_lost"):
    ws = make_workspace(root)
    with db.writing(engine) as session:
        workspace_records.record_workspace_dir(session, ws.path, kind=kind, run_id=run_id,
                                               now=NOW - timedelta(hours=2))
    ws.close()
    return ws.path


def found_at_start(engine, root):
    with db.writing(engine) as session:
        return workspaces.find_left_behind(session, root, started_at=NOW,
                                           keep_seconds=3600, now=NOW)


class Order:
    """What happened at start, in order: ending the processes, then the runner."""

    def __init__(self, counted=(0, 0), fail=None, finish_fails=None):
        self.seen, self.counted, self.fail = [], counted, fail
        self.finish_fails = finish_fails

    def end_processes(self, path):
        self.seen.append(("processes", path))
        if self.fail:
            raise self.fail
        return self.counted

    def finish(self, ws):
        self.seen.append(("finish", ws.path))
        if self.finish_fails:
            raise self.finish_fails


def test_the_processes_are_ended_before_the_runner_finishes_and_audited(engine, runs,
                                                                         tmp_path):
    root = str(runs)
    path = left(engine, root)
    order = Order(counted=(2, 0))
    workspaces.finish_left_behind(found_at_start(engine, root), order, root,
                                  end_processes=order.end_processes)
    assert order.seen == [("processes", path), ("finish", path)]
    ended, = events(tmp_path, workspace_records.EVENT_PROCESSES_ENDED)
    assert ended["directory"] == os.path.basename(path)
    assert ended["processes"] == 2
    assert set(ended) - {"event", "at", "schema"} == {"directory", "processes"}, \
        "no command line, which can name files"
    assert events(tmp_path, workspace_records.EVENT_NOT_FINISHED) == []


def test_nothing_running_and_no_process_table_write_no_event(engine, runs, tmp_path):
    root = str(runs)
    for counted in ((0, 0), None):
        left(engine, root, run_id=f"run_{counted}")
    order = Order()
    results = iter([(0, 0), None])
    workspaces.finish_left_behind(found_at_start(engine, root), order, root,
                                  end_processes=lambda path: next(results))
    assert events(tmp_path, workspace_records.EVENT_PROCESSES_ENDED) == []
    assert events(tmp_path, workspace_records.EVENT_NOT_FINISHED) == []
    assert len([step for step in order.seen if step[0] == "finish"]) == 2


def test_processes_left_running_are_audited_as_not_finished(engine, runs, tmp_path):
    root = str(runs)
    path = left(engine, root)
    order = Order(counted=(1, 2))
    workspaces.finish_left_behind(found_at_start(engine, root), order, root,
                                  end_processes=order.end_processes)
    not_finished, = events(tmp_path, workspace_records.EVENT_NOT_FINISHED)
    assert not_finished["reason"] == "2 processes still running in it"
    assert not_finished["directory"] == os.path.basename(path)
    assert len(events(tmp_path, workspace_records.EVENT_PROCESSES_ENDED)) == 1
    assert ("finish", path) in order.seen


def test_a_failure_to_end_them_does_not_stop_the_start_and_the_runner_still_finishes(
        engine, runs, tmp_path):
    root = str(runs)
    path = left(engine, root)
    other = left(engine, root, run_id="run_other")
    order = Order(fail=PermissionError("/proc is not readable"))
    workspaces.finish_left_behind(found_at_start(engine, root), order, root,
                                  end_processes=order.end_processes)
    assert sorted(p for step, p in order.seen if step == "finish") == sorted([path, other])
    failed = events(tmp_path, workspace_records.EVENT_NOT_FINISHED)
    assert {event["reason"] for event in failed} == {"/proc is not readable"}


def test_a_path_the_checks_refuse_has_nothing_ended(runs, tmp_path, table):
    root = str(runs)
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = os.path.join(os.path.realpath(root), "biochef-run-link")
    os.symlink(target, link)
    table.add(100, str(target))
    order = Order()
    workspaces.finish_left_behind([link, str(target)], order, root,
                                  end_processes=table.end)
    assert table.killed == [] and order.seen == []


def test_the_api_process_ends_nothing_in_a_listeners_directory(engine, runs, table):
    root = str(runs)
    path = left(engine, root)
    task = left(engine, root, kind="tes_task", run_id="task-1")
    table.add(100, path)
    table.add(200, task)
    workspaces.finish_left_behind(found_at_start(engine, root), Order(), root,
                                  end_processes=table.end)
    assert table.killed == [100]
    assert table.pids() == [200], "the listener's task may be running right now"


def test_the_listener_ends_nothing_in_the_api_processs_directories(engine, runs, table):
    root = str(runs)
    path = left(engine, root)
    task = left(engine, root, kind="tes_task", run_id="task-1")
    table.add(100, path)
    table.add(200, task)
    with db.writing(engine) as session:
        found = workspace_records.find_left_behind(
            session, root, started_at=NOW, keep_seconds=3600, now=NOW,
            kinds=workspace_records.TES_KINDS, source="tes")
    workspace_records.finish_left_behind(found, Order(), root, source="tes",
                                         end_processes=table.end)
    assert table.killed == [200]
    assert table.pids() == [100]


# For real: the agent's process is killed, the steps it ran are not


LINUX = sys.platform.startswith("linux") and os.path.isdir("/proc/self")


def _snakemake():
    from shutil import which
    return which("snakemake")


@pytest.mark.skipif(not LINUX, reason="reads Linux's /proc, which this host has not got")
@pytest.mark.skipif(LINUX and _snakemake() is None, reason="snakemake is not on PATH")
def test_a_killed_agent_s_snakemake_and_step_are_ended_at_the_next_start(runs, tmp_path):
    ws = make_workspace(str(runs))
    ws.write_bytes("Snakefile", textwrap.dedent("""\
        rule all:
            output: "done.txt"
            shell: "sleep 600 && touch done.txt"
        """).encode())
    path = ws.path
    ws.close()
    script = textwrap.dedent(f"""\
        import sys, types
        sys.path.insert(0, {REPO_ROOT!r})
        from runner import SubprocessRunner
        SubprocessRunner().run(types.SimpleNamespace(path={path!r}), timeout_s=3600)
        """)
    agent = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            running = lost_steps.find(path)
            if any(_comm(pid) == "sleep" for pid in running):
                break
            time.sleep(0.2)
        else:
            pytest.fail(f"the step never started: {lost_steps.find(path)}")
        agent.kill()                                  # the agent's process dies
        agent.wait()
        time.sleep(0.5)
        still = lost_steps.find(path)
        assert still, "snakemake and its step outlive the agent"
        assert all(group != os.getpgrp() for group, _ in still.values())

        ended, left_running = lost_steps.end_processes(path)
        assert ended == len(still) and left_running == 0
        assert lost_steps.find(path) == {}
    finally:
        for pid, (group, _) in lost_steps.find(path).items():
            try:
                os.killpg(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def _comm(pid):
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return None
