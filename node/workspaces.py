"""Run directories on a node, and the ones a restart leaves behind (SPEC.md, 6.5).

The API process records every directory it makes on a node (a run's, and the
network check's at start) in the node database, before any step runs in it. The
record is kept there and not in the directory, because a run's steps can write
anything in their own directory. The record goes when the directory is removed
the usual way.

A directory whose run never reached `run_summary`, because the process stopped
first or the database refused the write, is otherwise known to nobody after a
restart, and stays on disk for good. At the next start, with BIOCHEF_RUN_ROOT
set, the node finds these from their records: one made before this process
started that no run names is audited, given the usual retention time, and
removed when it runs out. Without BIOCHEF_RUN_ROOT the directories are in the
system's shared temporary directory, and nothing is looked for there.

Only what this process recorded is ever touched. The TES listener makes its
directories with the same prefix, often in the same root, and records none of
them here, so they are never found.
"""

import logging
import os
import stat
import types
from datetime import timedelta

import audit
from store import db, repo
from workspace import Workspace

logger = logging.getLogger(__name__)

PREFIX = "biochef-run-"
"""What workspace.make_workspace names every directory it makes."""

EVENT_FOUND = "node.workspace.orphan_found"
EVENT_REMOVED = "node.workspace.orphan_removed"
EVENT_KEPT = "node.workspace.orphan_kept"
EVENT_NOT_REMOVED = "node.workspace.orphan_not_removed"
EVENT_NOT_FINISHED = "node.workspace.orphan_not_finished"

STILL_THERE = ("still on disk after it was removed: something in it is not the "
               "agent's user's to remove")


def now():
    return repo.utcnow()


class NotRecorded(RuntimeError):
    """A directory this node could not record, so nothing is run in it."""


class Registry:
    """Records the API process's directories in the node database."""

    def __init__(self, bind):
        self.bind = bind

    def made(self, path, *, kind, run_id=None):
        """Record a directory just made. Raises NotRecorded when the database refuses."""
        path = os.path.realpath(path)
        try:
            with db.writing(self.bind) as session:
                repo.record_workspace_dir(session, path, kind=kind, run_id=run_id)
        except Exception:                            # noqa: BLE001
            logger.exception("could not record the directory %s", path)
            raise NotRecorded(
                "this node could not record the run's directory in its database, "
                "so the run does not start") from None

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
                    repo.forget_workspace_dir(session, os.path.realpath(path))
            else:
                with db.writing(self.bind) as session:
                    repo.forget_workspace_dir(session, os.path.realpath(path))
        except Exception:                            # noqa: BLE001
            # The next start drops a record whose directory is gone.
            logger.exception("could not drop the record of %s", path)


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


def find_left_behind(session, root, *, started_at, keep_seconds, now):
    """At start: give each directory a restart left behind its retention time.

    One is left behind when its record is older than this process and no run
    names it. Found again after another restart, its time starts again. Without
    a run root nothing is looked for.
    """
    if not root:
        return []
    known = {os.path.realpath(row.workspace_path)
             for row in repo.runs_with_workspaces(session)}
    found = []
    for row in repo.workspace_dirs(session):
        if row.created_at >= started_at or row.path in known:
            continue
        if not os.path.lexists(row.path):
            repo.forget_workspace_dir(session, row.path)
            continue
        name = os.path.basename(row.path)
        reason = unsafe(row.path, root)
        if reason is not None:
            audit.record(EVENT_KEPT, directory=name, reason=reason)
            repo.forget_workspace_dir(session, row.path)
            continue
        row.remove_at = now + timedelta(seconds=keep_seconds)
        row.removal_failed_at = None
        audit.record(EVENT_FOUND, directory=name, run_id=row.run_id,
                     remove_at=row.remove_at.isoformat())
        found.append(row.path)
    session.flush()
    return found


def finish_left_behind(paths, runner, root):
    """At start, outside any transaction: end what each run left with its runner.

    As at the end of a run (Runner.after_run): its containers go, and the
    directory is given back to the agent's user. Only for a path that is still
    a run directory directly in the root, because under rootful podman this
    hands the path to root's helper. A failure is audited and the start goes on.
    """
    for path in paths:
        if unsafe(path, root) is not None:
            continue
        try:
            runner.finish(types.SimpleNamespace(path=path))
        except Exception as failure:                 # noqa: BLE001
            audit.record(EVENT_NOT_FINISHED, directory=os.path.basename(path),
                         reason=str(failure)[:200] or type(failure).__name__)


def remove_due(session, root, *, now):
    """Remove the left-behind directories whose time has run out.

    One still on disk afterwards is not said to be removed: it is audited once
    and kept on record, and tried again at the next start.
    """
    removed = []
    for row in repo.leftover_workspace_dirs(session):
        if row.remove_at > now or row.removal_failed_at is not None:
            continue
        name = os.path.basename(row.path)
        reason = unsafe(row.path, root)
        if reason is None:
            # Checked just above not to be a link. Were it replaced by one since,
            # rmtree refuses a link and nothing is removed.
            try:
                Workspace(row.path).cleanup()
            except OSError:
                reason = "could not be opened"
            if reason is None and os.path.lexists(row.path):
                row.removal_failed_at = now
                audit.record(EVENT_NOT_REMOVED, directory=name, reason=STILL_THERE)
                continue
        if reason is None:
            audit.record(EVENT_REMOVED, directory=name, run_id=row.run_id)
            removed.append(row.path)
        else:
            audit.record(EVENT_KEPT, directory=name, reason=reason)
        repo.forget_workspace_dir(session, row.path)
    return removed
