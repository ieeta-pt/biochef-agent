"""The limits check at start: a step has the limits its runner asks for (#179)."""

import json
import os
import re
from pathlib import Path

import pytest

import runner
import workspace_records
from runner import (ENFORCED, NONE, PodmanRunner, Runner, StepLimits,
                    SubprocessRunner, check_limits)
from tests.test_container_runner import host  # noqa: F401
from tests.test_tes_api import (RecordingRunner, migrated_database,  # noqa: F401
                                world)

PAGE = 4096
FOUR_G = 4 * 1024 ** 3


@pytest.fixture(autouse=True)
def page(monkeypatch):
    """A Linux page, whatever this machine's is, so the rounding is the kernel's."""
    monkeypatch.setattr(runner, "PAGE_SIZE", PAGE)


def report(pids="256", memory=str(FOUR_G), swap="0"):
    """What the step writes, one line per file, as the real rule does."""
    return f"pids.max {pids}\nmemory.max {memory}\nmemory.swap.max {swap}\n"


class Limited(Runner):
    """Limits its steps, and its "step" writes what a test says it saw."""

    name = "limited"

    def __init__(self, seen, code=0, limits=None, network=NONE):
        self.seen, self.code, self.network = seen, code, network
        self.limits = limits or StepLimits(256, FOUR_G, "BIOCHEF_STEP_PIDS=256 and "
                                                         "BIOCHEF_STEP_MEMORY=4g")

    @property
    def guarantees(self):
        return {"network": self.network, "filesystem": ENFORCED, "environment": ENFORCED}

    @property
    def step_limits(self):
        return self.limits

    def command(self, ws):
        return ["sh", "-c", f"printf '{self.seen}' > limits-check.txt; exit {self.code}"]


# --------------------------------------------------------------------------
# what the step saw


def test_the_limits_asked_for_pass(tmp_path):
    result = check_limits(Limited(report()), root=str(tmp_path))
    assert result.ok, result.detail
    assert "pids.max 256 and memory.max 4294967296" in result.detail
    assert "BIOCHEF_STEP_PIDS=256" in result.detail
    assert list(tmp_path.iterdir()) == [], "the check leaves nothing behind"


def test_memory_is_compared_rounded_down_to_the_page(tmp_path):
    """The kernel keeps 4097k as one page less than asked: that is a pass."""
    asked = 4097 * 1024
    stored = asked // PAGE * PAGE
    assert stored != asked
    limits = StepLimits(256, asked, "BIOCHEF_STEP_MEMORY=4097k")
    assert check_limits(Limited(report(memory=str(stored)), limits=limits),
                        root=str(tmp_path)).ok
    unrounded = check_limits(Limited(report(memory=str(asked)), limits=limits),
                             root=str(tmp_path))
    assert not unrounded.ok, "a value the kernel would not store is not the limit"


@pytest.mark.parametrize("seen,shown", [
    (report(pids="max"), "pids.max max"),
    (report(memory="max"), "memory.max max"),
    (report(pids="512"), "pids.max 512"),
    (report(memory=str(2 * FOUR_G)), f"memory.max {2 * FOUR_G}"),
    (report(swap="max"), "memory.swap.max max"),
    (report(swap="1048576"), "memory.swap.max 1048576"),
    (report(pids="unreadable"), "pids.max unreadable"),
    (report(memory="absent"), "memory.max absent"),
    ("", "pids.max unreadable, memory.max unreadable"),
])
def test_anything_but_the_limits_fails_and_says_what_it_saw(tmp_path, seen, shown):
    result = check_limits(Limited(seen), root=str(tmp_path))
    assert not result.ok
    assert "asked for pids.max 256 and memory.max 4294967296" in result.detail
    assert shown in result.detail


def test_without_a_swap_file_the_memory_limit_is_enough(tmp_path):
    result = check_limits(Limited(report(swap="absent")), root=str(tmp_path))
    assert result.ok and "memory.swap.max absent" in result.detail


def test_a_step_that_did_not_run_fails(tmp_path):
    result = check_limits(Limited(report(), code=3), root=str(tmp_path))
    assert not result.ok and "did not run (exit 3)" in result.detail
    assert list(tmp_path.iterdir()) == []


def test_a_runner_without_limits_is_not_checked_and_runs_nothing(tmp_path):
    class Unlimited(SubprocessRunner):
        def run(self, ws, **kwargs):
            raise AssertionError("a step ran")

    assert check_limits(Unlimited(), root=str(tmp_path)) is None
    assert list(tmp_path.iterdir()) == []


def test_the_steps_directory_is_recorded_and_removed(tmp_path):
    made, removed = [], []
    check_limits(Limited(report()), root=str(tmp_path), made=made.append,
                 removed=removed.append)
    assert made == removed and len(made) == 1
    assert not os.path.exists(made[0]) and list(tmp_path.iterdir()) == []


def test_a_directory_that_cannot_be_recorded_runs_nothing(tmp_path):
    class Refused(Limited):
        def run(self, ws, **kwargs):
            raise AssertionError("ran without a record")

    def refuse(path):
        raise workspace_records.NotRecorded("refused")

    with pytest.raises(workspace_records.NotRecorded):
        check_limits(Refused(report()), root=str(tmp_path), made=refuse)
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------
# the real rule, run by snakemake, against a cgroup of a test's own


@pytest.fixture
def cgroup(tmp_path, monkeypatch):
    folder = tmp_path / "cgroup"
    folder.mkdir()
    monkeypatch.setattr(runner, "CGROUP", str(folder))

    def write(**files):
        for name, value in files.items():
            (folder / name.replace("_", ".")).write_text(f"{value}\n")
        return folder
    return write


class HostLimited(SubprocessRunner):
    @property
    def step_limits(self):
        return StepLimits(256, FOUR_G, "BIOCHEF_STEP_PIDS=256 and BIOCHEF_STEP_MEMORY=4g")


def runs(tmp_path):
    path = tmp_path / "runs"
    path.mkdir()
    return str(path)


def test_the_real_rule_reads_the_three_files(cgroup, tmp_path):
    cgroup(pids_max=256, memory_max=FOUR_G, memory_swap_max=0)
    result = check_limits(HostLimited(), root=runs(tmp_path))
    assert result.ok, result.detail


def test_the_real_rule_without_a_swap_file(cgroup, tmp_path):
    cgroup(pids_max=256, memory_max=FOUR_G)
    result = check_limits(HostLimited(), root=runs(tmp_path))
    assert result.ok and "memory.swap.max absent" in result.detail


def test_the_real_rule_sees_no_limit(cgroup, tmp_path):
    cgroup(pids_max="max", memory_max="max", memory_swap_max="max")
    result = check_limits(HostLimited(), root=runs(tmp_path))
    assert not result.ok
    assert "pids.max max, memory.max max, memory.swap.max max" in result.detail


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of mode 000")
def test_the_real_rule_says_when_a_file_cannot_be_read(cgroup, tmp_path):
    folder = cgroup(pids_max=256, memory_max=FOUR_G, memory_swap_max=0)
    (folder / "memory.max").chmod(0)
    try:
        result = check_limits(HostLimited(), root=runs(tmp_path))
    finally:
        (folder / "memory.max").chmod(0o644)
    assert not result.ok and "memory.max unreadable" in result.detail


def test_the_real_rule_without_a_cgroup_fails(cgroup, tmp_path):
    result = check_limits(HostLimited(), root=runs(tmp_path))
    assert not result.ok and "pids.max absent, memory.max absent" in result.detail


# --------------------------------------------------------------------------
# what podman asks for


def test_rootless_podman_asks_for_its_settings():
    limits = PodmanRunner(mode="rootless", selinux="disable", pids="256",
                          memory="4g").step_limits
    assert limits == StepLimits(256, FOUR_G,
                                "BIOCHEF_STEP_PIDS=256 and BIOCHEF_STEP_MEMORY=4g")


def test_rootful_podman_asks_for_its_configuration(host):  # noqa: F811
    limits = host.make().step_limits
    assert (limits.pids, limits.memory_bytes) == (128, 2 * 1024 ** 3)
    assert limits.asked == f"PIDS=128 and MEMORY=2g of {host.conf}"


def test_the_other_runners_set_no_limits():
    assert SubprocessRunner().step_limits is None


# --------------------------------------------------------------------------
# the API process at start


@pytest.fixture
def api(monkeypatch, tmp_path):
    import main
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(trail))
    monkeypatch.delenv("BIOCHEF_EGRESS_MODE", raising=False)
    monkeypatch.setattr(main, "RUN_ROOT", str(tmp_path))
    return main, trail


def test_a_runner_without_limits_starts_unchecked(api, monkeypatch):
    main, trail = api
    monkeypatch.setattr(main, "RUNNER", SubprocessRunner())
    assert main.check_runner_limits() is None
    assert not trail.exists()


def test_a_passing_check_is_audited(api, monkeypatch):
    main, trail = api
    monkeypatch.setattr(main, "RUNNER", Limited(report()))
    assert main.check_runner_limits().ok
    event = json.loads(trail.read_text())
    assert event["event"] == "node.runner.limits_check" and event["ok"] is True
    assert event["runner"] == "limited"


def test_a_failing_check_stops_the_agent_and_is_audited_first(api, monkeypatch):
    main, trail = api
    monkeypatch.setattr(main, "RUNNER", Limited(report(memory="max")))
    with pytest.raises(main.LimitsCheckFailed) as refused:
        main.check_runner_limits()
    message = str(refused.value)
    assert "cgroups cannot be written" in message and "delegated" in message
    assert "README" in message and message.endswith("The agent does not start.")
    event = json.loads(trail.read_text())
    assert event["ok"] is False and "memory.max max" in event["detail"]


def test_on_a_node_the_check_reaches_the_node_screen(api, monkeypatch, tmp_path):
    main, trail = api
    from store import db, repo
    from tests.store_support import fresh_database
    bind = fresh_database(tmp_path)[1]
    monkeypatch.setenv("BIOCHEF_EGRESS_MODE", "manual")
    monkeypatch.setattr(db, "engine", lambda: bind)
    monkeypatch.setattr(main, "RUNNER", Limited(report(pids="max")))
    with pytest.raises(main.LimitsCheckFailed):
        main.check_runner_limits()
    with db.reading(bind) as session:
        status = repo.node_status(session)
        assert status.limits_check_ok is False
        assert "pids.max max" in status.limits_check_detail
        assert status.limits_checked_at is not None


def test_the_check_runs_when_the_api_starts(api, monkeypatch):
    """The lifespan is what makes it a check at start: a failing one stops it."""
    from fastapi.testclient import TestClient
    main, trail = api
    monkeypatch.setenv("BIOCHEF_REQUIRE_NETWORK_ISOLATION", "false")
    monkeypatch.setattr(main, "RUNNER", Limited(report(memory="max")))
    with pytest.raises(main.LimitsCheckFailed):
        with TestClient(main.app):
            pass
    events = [json.loads(line)["event"] for line in trail.read_text().splitlines()]
    assert "node.runner.limits_check" in events


def test_the_refusal_names_a_section_the_readme_has():
    message = runner.limits_refusal("podman", "detail")
    section = re.search(r'see "([^"]+)" in the README', message).group(1)
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    assert re.search(rf"^#+ {re.escape(section)}$", readme, re.MULTILINE)


def test_the_refusal_says_the_host_may_be_on_cgroup_v1():
    """The check reads cgroup v2 files, so on cgroup v1 it fails even where rootful podman applies the limits."""
    message = runner.limits_refusal("podman", "detail")
    assert "cgroup v1" in message


# --------------------------------------------------------------------------
# the TES listener at start


class TesLimited(RecordingRunner):
    """Runs on the host for the listener, and limits its steps."""

    def __init__(self, seen, code=0):
        super().__init__()
        self.seen, self.code = seen, code

    @property
    def step_limits(self):
        return StepLimits(256, FOUR_G, "BIOCHEF_STEP_PIDS=256 and BIOCHEF_STEP_MEMORY=4g")

    def command(self, ws):
        return ["sh", "-c", f"printf '{self.seen}' > limits-check.txt; exit {self.code}"]


def test_the_listener_audits_a_passing_check(world, monkeypatch):
    from tesapi.__main__ import start_checks
    monkeypatch.setenv("BIOCHEF_REQUIRE_NETWORK_ISOLATION", "false")
    start_checks(world.config(), TesLimited(report()))()
    events = world.events()
    assert [e["event"] for e in events] == ["node.runner.isolation_not_required",
                                            "node.runner.limits_check", "tes.start"]
    assert events[1]["ok"] is True and events[1]["source"] == "tes"


def test_the_listener_does_not_start_on_a_failing_check(world, monkeypatch):
    from tesapi.__main__ import start_checks
    monkeypatch.setenv("BIOCHEF_REQUIRE_NETWORK_ISOLATION", "false")
    with pytest.raises(RuntimeError, match="The agent does not start"):
        start_checks(world.config(), TesLimited(report(pids="max")))()
    events = world.events()
    assert [e["event"] for e in events] == ["node.runner.isolation_not_required",
                                            "node.runner.limits_check"]
    assert events[1]["ok"] is False and "pids.max max" in events[1]["detail"]


def test_the_listener_records_the_checks_directory_as_tes_check(world, monkeypatch):
    from store import db
    from tesapi.__main__ import start_checks
    monkeypatch.setenv("BIOCHEF_REQUIRE_NETWORK_ISOLATION", "false")
    bind = db.make_engine(world.values["BIOCHEF_DB_URL"])
    seen = []

    class Watching(TesLimited):
        def run(self, ws, **kwargs):
            with db.reading(bind) as session:
                seen.append([row.kind for row in workspace_records.workspace_dirs(session)])
            return super().run(ws, **kwargs)

    start_checks(world.config(), Watching(report()), bind)()
    assert seen == [["tes_check"]]
    with db.reading(bind) as session:
        assert workspace_records.workspace_dirs(session) == []
    assert os.listdir(world.runs) == []


def test_the_upgrade_note_quotes_the_message_the_agent_gives():
    """UPGRADING.md tells an operator what they will see; it must be what they see."""
    note = (Path(__file__).resolve().parent.parent / "UPGRADING.md").read_text()
    section = note[note.index("## A podman agent checks at start"):]
    quoted = re.search(r"```\n(.+?) \.\.\.\n```", section).group(1)
    assert runner.limits_refusal("podman", "detail").startswith(quoted)
