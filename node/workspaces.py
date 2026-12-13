"""The API process's run directories, and the ones a restart leaves behind (SPEC.md, 6.5).

The API process records every directory it makes on a node (a run's, and the
network check's at start) before any step runs in it, finds at start the ones an
earlier process left, and removes them when their time runs out. The code for
that is in workspace_records.py, which the TES listener uses for its own
directories too and which knows only the `workspace_dir` table. What is the API
process's alone is here: it handles only its own kinds (`run`, `check`), and a
directory one of its runs still names is never one a restart left behind.
"""

import os

from store import repo
import workspace_records
from workspace_records import (NotRecorded, Registry, checked,  # noqa: F401
                               finish_left_behind, now)


def find_left_behind(session, root, *, started_at, keep_seconds, now):
    """At start: the API process's directories a restart left behind.

    One that a run still names is not among them: its workspace is kept for that
    run, and rebuild_retention reads it back.
    """
    if not root:
        return []
    known = {os.path.realpath(row.workspace_path)
             for row in repo.runs_with_workspaces(session)}
    return workspace_records.find_left_behind(
        session, root, started_at=started_at, keep_seconds=keep_seconds, now=now,
        kinds=workspace_records.API_KINDS, known=known)


def remove_due(session, root, *, now):
    """Remove the API process's left-behind directories whose time has run out."""
    return workspace_records.remove_due(session, root, now=now,
                                        kinds=workspace_records.API_KINDS)

