"""The processes a lost run or task left running in its directory (SPEC.md, 6.5, 14.4).

With the `subprocess`, `apptainer` and `singularity` runners, snakemake and its
steps run on this host, in a session of their own. If the agent's process dies,
they keep running, with no time limit, because the agent is the one that ends
them. At the next start, before the runner finishes a directory a restart left
behind, end_processes ends what is still running in it.

A process belongs to a directory when its working directory is that directory or
is inside it, compared as real paths, so `biochef-run-ab` never takes the
processes of `biochef-run-abc`. Only processes of the agent's own user with no
terminal count, so the shell of someone who went in to look at the files is left
alone. Each one's process group is killed, as the time limit does, never the
agent's own group nor group 0 or 1, and only after checking that the pid is
still the process that was found (its start time in /proc/<pid>/stat).

Nothing is kept in the database: the process table says what runs in a directory
now, so a reused pid is never signalled for a run it has nothing to do with. It
is read from /proc, so it only works for the processes of one node, under its
BIOCHEF_RUN_ROOT. Without /proc (macOS) nothing is looked for, and the log says so.
"""

import logging
import os
import signal
import time

logger = logging.getLogger(__name__)

PROC = "/proc"
ROUNDS = 20
"""How many times the table is read again before giving up, PAUSE apart."""
PAUSE = 0.1


def _stat(proc, pid):
    """(process group, terminal, start time) from /proc/<pid>/stat.

    The command name, in brackets, can hold spaces and brackets, so the fields
    are counted from the last closing bracket.
    """
    with open(os.path.join(proc, pid, "stat"), encoding="utf-8",
              errors="replace") as handle:
        text = handle.read()
    rest = text[text.rindex(")") + 2:].split()
    # rest[0] is field 3 (state): pgrp is 5, tty_nr 7, starttime 22.
    return int(rest[2]), int(rest[4]), rest[19]


def _inside(cwd, real):
    return cwd == real or cwd.startswith(real + os.sep)


def find(path, *, proc=PROC, uid=None):
    """{pid: (process group, start time)} of the processes working in `path`."""
    real = os.path.realpath(path)
    uid = os.getuid() if uid is None else uid
    found = {}
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        base = os.path.join(proc, name)
        try:
            if os.stat(base).st_uid != uid:
                continue
            cwd = os.readlink(os.path.join(base, "cwd"))
            group, terminal, started = _stat(proc, name)
        except (OSError, ValueError, IndexError):
            # Gone since the listing, a zombie, or not ours to read.
            continue
        if terminal != 0 or not _inside(cwd, real):
            continue
        found[int(name)] = (group, started)
    return found


def end_processes(path, *, proc=PROC, uid=None, own_group=None, kill=os.killpg,
                  rounds=ROUNDS, pause=PAUSE):
    """End what still runs in `path`: (how many were ended, how many are left).

    The table is read again, at most `rounds` times, until nothing is left that
    may be ended. None when there is no process table to read. A process whose
    group may not be killed (the agent's own, 0 or 1) is never signalled and
    counts as left.
    """
    if not os.path.isdir(proc):
        logger.info("No %s on this host: processes a lost run left in %s "
                    "were not looked for", proc, os.path.basename(path))
        return None
    own = os.getpgrp() if own_group is None else own_group
    seen = set()
    for _ in range(rounds):
        found = find(path, proc=proc, uid=uid)
        targets = {pid: was for pid, was in found.items()
                   if was[0] not in (0, 1, own)}
        if not targets:
            break
        seen.update(targets)
        for pid, (group, started) in targets.items():
            try:
                again, _, started_again = _stat(proc, str(pid))
            except (OSError, ValueError, IndexError):
                continue                      # gone since it was found
            if started_again != started or again != group:
                continue                      # not the process that was found
            try:
                kill(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                continue
        time.sleep(pause)
    else:
        found = find(path, proc=proc, uid=uid)
    return len(seen - set(found)), len(found)
