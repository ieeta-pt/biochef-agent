"""SingularityCE, run for real, as a user that is not root (SPEC.md, section 14.3).

The parity check's workflow, through the singularity runner and through the host,
with the binary named by BIOCHEF_APPTAINER_BINARY. The same promises as apptainer:
the same result, the step not on the host, another run's data hidden, the agent's
environment not inherited, a file in the workspace executed, and no network. Then
the network check the agent runs at start: it must pass through singularity and
fail on the host. Last, a lost run: the agent's process is killed while a step
runs in the container, and lost_steps.end_processes, what the next start runs,
must leave nothing of it running (SPEC.md, 6.5). It finds processes by their
working directory, and a process in the container may not show the run's
directory as its own, so only this run says whether it holds for singularity.

CI runs it twice, with the setuid starter the package installs and with
`allow setuid = no`, where SingularityCE uses unprivileged user namespaces.
Neither run is as root.
"""

import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import lost_steps  # noqa: E402
from runner import SingularityRunner, SubprocessRunner, check_network  # noqa: E402
from runner_parity import IMAGE, TIMEOUT_S, _prepare, _read  # noqa: E402


def main():
    if os.geteuid() == 0:
        print("FAIL: run this as a user that is not root", file=sys.stderr)
        return 2
    os.environ["BIOCHEF_PARITY_ENV_PROBE"] = "test-value"
    # A host locale other than the tools' one, which the runners must replace.
    os.environ["LANG"] = "en_US.UTF-8"
    os.environ.pop("LC_ALL", None)
    root = tempfile.mkdtemp(prefix="biochef-singularity-")
    sentinel = os.path.join(root, "another-run-secret.txt")
    with open(sentinel, "w") as f:
        f.write("another run's data\n")
    boxed = SingularityRunner(image=IMAGE, cache_dir=os.path.join(root, "cache"))
    print(f"--- {boxed.describe()}", flush=True)

    outcomes = {}
    for label, runner in (("host", SubprocessRunner()), ("singularity", boxed)):
        ws = _prepare(root, runner.snakefile_preamble(), sentinel)
        result = runner.run(ws, timeout_s=TIMEOUT_S)
        if result.returncode != 0:
            print(f"FAIL: {label} exited {result.returncode}", file=sys.stderr)
            print(result.stderr[-4000:], file=sys.stderr)
            return 1
        outcomes[label] = {name: _read(ws, name).strip() for name in (
            "result.txt", "where.txt", "neighbour.txt", "exec.txt",
            "env_inheritance.txt", "network.txt", "locale.txt")}

    host, box = outcomes["host"], outcomes["singularity"]
    failures = []
    if host["result.txt"] != box["result.txt"]:
        failures.append("the outputs differ")
    if host["where.txt"] == box["where.txt"]:
        failures.append(f"both ran on {host['where.txt']!r}: the container was not entered")
    if (host["neighbour.txt"], box["neighbour.txt"]) != (b"readable", b"hidden"):
        failures.append(f"another run's data: host {host['neighbour.txt']!r}, "
                        f"singularity {box['neighbour.txt']!r}")
    if box["exec.txt"] != b"executed-from-workspace":
        failures.append(f"a file in the workspace did not execute: {box['exec.txt']!r}")
    if (host["env_inheritance.txt"], box["env_inheritance.txt"]) != (b"inherited", b"absent"):
        failures.append("the environment probe was not inherited on the host only")
    host_reach, host_up = host["network.txt"].split()
    box_reach, box_up = box["network.txt"].split()
    if host_reach != b"reachable" or int(host_up) == 0:
        failures.append(f"the host could not reach the network ({host['network.txt']!r}), "
                        f"so isolation cannot be told apart")
    if box_reach != b"unreachable" or int(box_up) != 0:
        failures.append(f"a singularity step had the network ({box['network.txt']!r})")

    # In C.UTF-8, "é" and a newline are two characters (three bytes in C).
    for label, outcome in (("host", host), ("singularity", box)):
        if outcome["locale.txt"] != b"C.UTF-8 2":
            failures.append(f"{label}: a step ran in the wrong locale "
                            f"({outcome['locale.txt']!r}, expected b'C.UTF-8 2')")

    probe = ("1.1.1.1", 53)
    for label, runner, wanted in (("singularity", boxed, True),
                                  ("host", SubprocessRunner(), False)):
        result = check_network(runner, root=root, timeout_s=TIMEOUT_S, probe=probe,
                               force=True)
        print(f"    network check, {label}: {result.ok}: {result.detail}", flush=True)
        if result.ok is not wanted:
            failures.append(f"the network check through {label} said {result.ok}")

    failures += _lost_run(root)

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print("OK: SingularityCE, as a user that is not root, gave the same result off the "
          "host, hid another run's data and the agent's environment, executed a file "
          "from the workspace, ran in the tool locale and had no network; the network "
          "check passed through it "
          "and failed on the host, and nothing of a lost run was left running")
    return 0


MARKER = "601"
"""How long the lost run's step sleeps: what tells it apart from any other sleep."""


def _sleeping():
    """The pids on this host running the lost run's step, wherever their cwd is."""
    pids = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as handle:
                argv = handle.read().split(b"\0")
        except OSError:
            continue
        if argv[:2] == [b"sleep", MARKER.encode()]:
            pids.append(int(name))
    return pids


def _lost_run(root):
    """Kill the process running a singularity step, then end what it left."""
    ws_path = tempfile.mkdtemp(dir=root, prefix="biochef-run-")
    with open(os.path.join(ws_path, "Snakefile"), "w") as f:
        f.write(SingularityRunner(image=IMAGE).snakefile_preamble()
                + f'rule all:\n    output: "done.txt"\n'
                  f'    shell: "sleep {MARKER} && touch done.txt"\n')
    agent = subprocess.Popen([sys.executable, "-c", (
        "import os, sys, types; sys.path.insert(0, %r); "
        "from runner import SingularityRunner; "
        "SingularityRunner(image=%r, cache_dir=%r).run("
        "types.SimpleNamespace(path=%r), timeout_s=3600)") % (
            os.path.dirname(HERE), IMAGE, os.path.join(root, "cache"), ws_path)],
        start_new_session=True)
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline and not _sleeping():
        time.sleep(0.5)
    if not _sleeping():
        agent.kill()
        return ["the lost run's step never started in singularity"]
    agent.kill()                                     # the agent's process dies
    agent.wait()
    time.sleep(1)
    found = lost_steps.find(ws_path)
    counted = lost_steps.end_processes(ws_path)
    survivors = _sleeping()
    print(f"    lost run, singularity: {len(found)} found by working directory, "
          f"ended and left {counted}, its step still running: {survivors}",
          flush=True)
    for pid in survivors:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    if survivors:
        return [f"a lost singularity run's step was still running after the start "
                f"ended what it left ({len(survivors)} processes)"]
    return []


if __name__ == "__main__":
    sys.exit(main())
