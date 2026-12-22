"""Directories on a node, and the ones a restart leaves behind (SPEC.md, 6.5, 14.4).

Two processes make directories on a node: the API process (a run's, and the
network check's at start) and the TES listener (a task's, and its own network
check's at start). Each records every directory it makes in the node database,
before anything is written in it, with a kind that says whose it is: `run` and
`check` for the API process, `tes_task` and `tes_check` for the listener. The
record is kept there and not in the directory, because a step can write anything
in its own directory. The record goes when the directory is removed the usual way.

A directory whose run or task never finished, because the process stopped first,
is otherwise known to nobody after a restart, and stays on disk for good. At the
next start, with BIOCHEF_RUN_ROOT set, each process finds these from its own
records: one made before this process started is audited, given the usual
retention time, and removed when it runs out. On an agent that is not a node,
without BIOCHEF_RUN_ROOT, the directories are in the system's shared temporary
directory, and nothing is looked for there. A node does not start without it.

Each process only ever touches the kinds it records. The API process never finds,
ends or removes a directory of the listener's, which may belong to a task that is
running right now, and the listener never touches the API process's. A directory
nothing recorded is never touched.

Both processes use this module, so it knows the `workspace_dir` table and nothing
else of the node's database: the TES listener must not reach a study, request,
decision, key or run through it (tests/test_tes_api.py). What only the API process
knows, the runs that still name their directory, it is given by node/workspaces.py.
"""

import logging
import os
import stat
import types
from datetime import datetime, timedelta, timezone

from sqlmodel import select

import audit
from store import db
from store.models import WorkspaceDir
from workspace import Workspace

logger = logging.getLogger(__name__)

PREFIX = "biochef-run-"
"""What workspace.make_workspace names every directory it makes."""

API_KINDS = ("run", "check")
"""What the API process records: a run's directory and its network check's."""

TES_KINDS = ("tes_task", "tes_check")
"""What the TES listener records: a task's directory and its network check's."""

TES = "tes"
"""The `source` of the listener's events, as tesapi/tasks.py writes it."""

EVENT_FOUND = "node.workspace.orphan_found"
EVENT_REMOVED = "node.workspace.orphan_removed"
EVENT_KEPT = "node.workspace.orphan_kept"
EVENT_NOT_REMOVED = "node.workspace.orphan_not_removed"
EVENT_NOT_FINISHED = "node.workspace.orphan_not_finished"
EVENT_PROCESSES_ENDED = "node.workspace.orphan_processes_ended"
EVENT_CHECKED = "node.workspace.orphans_checked"

STILL_THERE = ("still on disk after it was removed: something in it is not the "
               "agent's user's to remove")


def now():
    return datetime.now(timezone.utc)


def _moment():
    # Looked up when called, so `now` is the one clock for every record.
    return now()


# The workspace_dir table


def record_workspace_dir(session, path, *, kind, run_id=None, now=None):
    """A directory a process has just made, before anything is written in it."""
    session.add(WorkspaceDir(path=path, kind=kind, run_id=run_id,
                             created_at=now or _moment()))
    session.flush()


def forget_workspace_dir(session, path):
    row = session.get(WorkspaceDir, path)
    if row is not None:
        session.delete(row)
        session.flush()


def workspace_dir(session, path):
    return session.get(WorkspaceDir, path)


def workspace_dirs(session, kinds=None):
    """Every recorded directory, or only those of `kinds`: one process's own."""
    query = select(WorkspaceDir)
    if kinds is not None:
        query = query.where(WorkspaceDir.kind.in_(tuple(kinds)))
    return list(session.exec(query.order_by(WorkspaceDir.created_at)))


def leftover_workspace_dirs(session, kinds=None):
    """Directories found left behind at the last start, soonest to go first."""
    query = select(WorkspaceDir).where(WorkspaceDir.remove_at.is_not(None))
    if kinds is not None:
        query = query.where(WorkspaceDir.kind.in_(tuple(kinds)))
    return list(session.exec(query.order_by(WorkspaceDir.remove_at, WorkspaceDir.path)))


# Recording a directory


class NotRecorded(RuntimeError):
    """A directory this node could not record, so nothing is run in it."""


class Registry:
    """Records one process's directories in the node database.

    `noun` is what the directory is for, in the reason given when it cannot be
    recorded: a run for the API process, a task for the listener.
    """

    def __init__(self, bind, noun="run"):
        self.bind = bind
        self.noun = noun

    def made(self, path, *, kind, run_id=None):
        """Record a directory just made. Raises NotRecorded when the database refuses."""
        path = os.path.realpath(path)
        try:
            with db.writing(self.bind) as session:
                record_workspace_dir(session, path, kind=kind, run_id=run_id)
        except Exception:                            # noqa: BLE001
            logger.exception("could not record the directory %s", path)
            raise NotRecorded(
                f"this node could not record the {self.noun}'s directory in its "
                f"database, so the {self.noun} does not start") from None

    def created(self, ws, *, kind, run_id=None):
        """Record a workspace, and drop the record when it is cleaned up."""
        self.made(ws.path, kind=kind, run_id=run_id)
        return self.watch(ws)

    def watch(self, ws):
        ws.on_cleanup = lambda path=ws.path: self.forget(path)
        return ws

    def reopen(self, path):
        """A workspace kept before a restart, whose record goes when it does."""
        return self.watch(Workspace(path))

    def forget(self, path):
        try:
            # The start of a node and looking a run's directory up both remove
            # what expired while they hold a write on this database. A write of
            # its own would wait for theirs, so the record goes in theirs, in a
            # savepoint that leaves it as it was if this fails.
            session = db.open_write(self.bind)
            if session is not None:
                with session.begin_nested():
                    forget_workspace_dir(session, os.path.realpath(path))
            else:
                with db.writing(self.bind) as session:
                    forget_workspace_dir(session, os.path.realpath(path))
        except Exception:                            # noqa: BLE001
            # The next start drops a record whose directory is gone.
            logger.exception("could not drop the record of %s", path)


# Finding, ending and removing what a restart left behind


def _whose(source, run_id=None):
    """The fields that say which process an event is about, and which run or task."""
    if source == TES:
        fields = {"source": TES}
        if run_id is not None:
            fields["task_id"] = run_id
        return fields
    return {} if run_id is None else {"run_id": run_id}


def _record(event, source, run_id=None, **fields):
    audit.record(event, **fields, **_whose(source, run_id))


def unsafe(path, root):
    """Why a recorded path must not be removed, or None when it may be."""
    if os.path.dirname(path) != os.path.realpath(root):
        return "not directly inside BIOCHEF_RUN_ROOT"
    if not os.path.basename(path).startswith(PREFIX):
        return "not named like a run directory"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return "already gone"
    if stat.S_ISLNK(info.st_mode):
        return "a link"
    if not stat.S_ISDIR(info.st_mode):
        return "not a directory"
    return None


def find_left_behind(session, root, *, started_at, keep_seconds, now, kinds,
                     known=(), source=None, ids=None):
    """At start: give each directory a restart left behind its retention time.

    Only rows of `kinds` are looked at: one process's own. One is left behind
    when its record is older than this process and it is not in `known`, the
    directories something still names (for the API process, its runs). Found
    again after another restart, its time starts again. Without a run root
    nothing is looked for. `ids`, when given, is filled with the run or task id
    of each path found, for finish_left_behind's events.
    """
    if not root:
        return []
    found = []
    for row in workspace_dirs(session, kinds=kinds):
        if row.created_at >= started_at or row.path in known:
            continue
        if not os.path.lexists(row.path):
            forget_workspace_dir(session, row.path)
            continue
        name = os.path.basename(row.path)
        reason = unsafe(row.path, root)
        if reason is not None:
            _record(EVENT_KEPT, source, row.run_id, directory=name, reason=reason)
            forget_workspace_dir(session, row.path)
            continue
        row.remove_at = now + timedelta(seconds=keep_seconds)
        row.removal_failed_at = None
        _record(EVENT_FOUND, source, row.run_id, directory=name,
                remove_at=row.remove_at.isoformat())
        found.append(row.path)
        if ids is not None:
            ids[row.path] = row.run_id
    session.flush()
    return found


def checked(found, source=None):
    """At each start with a run root: how many directories this start found.

    What the Node screen reads to say what the last start found, until the next.
    """
    audit.record(EVENT_CHECKED, found=len(found), **_whose(source))


def look_for_left_behind(bind, root, *, started_at, keep_seconds, kinds, source=None,
                         ids=None):
    """find_left_behind in a transaction of its own, then `checked`, at a start."""
    if not root:
        return []
    with db.writing(bind) as session:
        found = find_left_behind(session, root, started_at=started_at,
                                 keep_seconds=keep_seconds, now=started_at,
                                 kinds=kinds, source=source, ids=ids)
    checked(found, source)
    return found


def finish_left_behind(paths, runner, root, *, source=None, ids=None,
                       end_processes=None):
    """At start, outside any transaction: end what each run left with its runner.

    First, with `end_processes` (lost_steps.end_processes, given by the caller so
    this module opens nothing more), the processes still running in the
    directory are ended: the snakemake and steps of the subprocess, apptainer and
    singularity runners, which nothing else ends once the agent's process has
    died. How many is audited, without their command lines, which can name files.
    Then, as at the end of a run (Runner.after_run): its containers go, and the
    directory is given back to the agent's user, whatever ending the processes
    came to. Only for a path that is still a run directory directly in the root,
    because under rootful podman this hands the path to root's helper. A failure
    is audited and the start goes on.
    """
    for path in paths:
        if unsafe(path, root) is not None:
            continue
        name, run_id = os.path.basename(path), (ids or {}).get(path)
        if end_processes is not None:
            try:
                counted = end_processes(path)
            except Exception as failure:             # noqa: BLE001
                _record(EVENT_NOT_FINISHED, source, run_id, directory=name,
                        reason=str(failure)[:200] or type(failure).__name__)
            else:
                ended, left = counted or (0, 0)
                if ended:
                    _record(EVENT_PROCESSES_ENDED, source, run_id, directory=name,
                            processes=ended)
                if left:
                    _record(EVENT_NOT_FINISHED, source, run_id, directory=name,
                            reason=f"{left} processes still running in it")
        try:
            runner.finish(types.SimpleNamespace(path=path))
        except Exception as failure:                 # noqa: BLE001
            _record(EVENT_NOT_FINISHED, source, run_id, directory=name,
                    reason=str(failure)[:200] or type(failure).__name__)


def _remove(path, root):
    """Remove one left-behind directory: None when it is gone, or why not.

    STILL_THERE when removing it left it on disk.
    """
    reason = unsafe(path, root)
    if reason is not None:
        return reason
    # Checked just above not to be a link. Were it replaced by one since,
    # rmtree refuses a link and nothing is removed.
    try:
        Workspace(path).cleanup()
    except OSError:
        return "could not be opened"
    if os.path.lexists(path):
        return STILL_THERE
    return None


def _settle(session, row, outcome, now, source):
    """Write down what removing one row's directory came to, and audit it once."""
    name = os.path.basename(row.path)
    if outcome == STILL_THERE:
        row.removal_failed_at = now
        _record(EVENT_NOT_REMOVED, source, row.run_id, directory=name,
                reason=STILL_THERE)
        return False
    if outcome is None:
        _record(EVENT_REMOVED, source, row.run_id, directory=name)
    else:
        _record(EVENT_KEPT, source, row.run_id, directory=name, reason=outcome)
    forget_workspace_dir(session, row.path)
    return outcome is None


def _due(rows, now):
    return [row for row in rows
            if row.remove_at <= now and row.removal_failed_at is None]


def remove_due(session, root, *, now, kinds, source=None):
    """Remove the left-behind directories of `kinds` whose time has run out.

    One still on disk afterwards is not said to be removed: it is audited once
    and kept on record, and tried again at the next start.
    """
    removed = []
    for row in _due(leftover_workspace_dirs(session, kinds=kinds), now):
        if _settle(session, row, _remove(row.path, root), now, source):
            removed.append(row.path)
    return removed


def remove_due_unlocked(bind, root, *, now, kinds, source=None, may_go=None):
    """remove_due, holding no transaction while a directory is removed.

    For the TES listener, whose lease must be renewed while a large directory is
    removed: the rows due are read in one short transaction, each directory is
    removed with none open, and what came of it is written in another. `may_go`
    is asked before each removal; when it says no, nothing more is removed.
    """
    with db.reading(bind) as session:
        due = [row.path for row in _due(
            leftover_workspace_dirs(session, kinds=kinds), now)]
    removed = []
    for path in due:
        if may_go is not None and not may_go():
            break
        outcome = _remove(path, root)
        with db.writing(bind) as session:
            row = workspace_dir(session, path)
            if row is None or row.kind not in kinds:
                continue
            if _settle(session, row, outcome, now, source):
                removed.append(path)
    return removed
