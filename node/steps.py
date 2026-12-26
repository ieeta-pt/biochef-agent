"""The step a request's run is on, as the coordinator is told it (spec section 6.4).

The editor names a step by its number, so the node counts the workflow's steps as
the editor does: each step after every step that feeds it, and among those that
could come next, the lowest id first. Only `workflowNode`s count. The order of
`nodes` in the document is not that order.

Only numbers and a time leave: never a step's id, a file name or a line of a log.
A time the node did not see is not guessed, so then no step is said at all.
"""

import heapq
import json
from datetime import datetime

from store import repo

STEP = "workflowNode"

MOST_STEPS = 1000
"""The most the coordinator takes. It refuses the whole poll that says more, and the
poll is what renews every lease."""


def order(workflow):
    """The ids of the workflow's steps, in the editor's order."""
    ids = {node["id"] for node in workflow.get("nodes", ()) if node.get("type") == STEP}
    feeds = {node: set() for node in ids}
    for edge in workflow.get("edges", ()):
        if edge.get("source") in ids and edge.get("target") in ids:
            feeds[edge["target"]].add(edge["source"])
    ready = [node for node, sources in feeds.items() if not sources]
    heapq.heapify(ready)
    found = []
    while ready:
        node = heapq.heappop(ready)
        found.append(node)
        for other, sources in feeds.items():
            if node in sources:
                sources.discard(node)
                if not sources:
                    heapq.heappush(ready, other)
    return found if len(found) == len(ids) else []


def workflow_of(session, run):
    """The workflow a request's run ran, or None if the store does not have it.

    By its digest, whatever its state now: an approval withdrawn, or a newer study
    version, while the run goes changes nothing about what it runs.
    """
    request = run.request_id and repo.get_request(session, run.request_id)
    if not request:
        return None
    version = repo.study_version_named(session, request.study_id, request.study_version)
    row = version and next((row for row in repo.workflow_versions(session, version.id)
                            if row.digest == request.workflow_digest), None)
    return json.loads(row.raw) if row else None


def _stamp(moment):
    if moment is None:
        return None
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    return moment.isoformat().replace("+00:00", "Z")


def _said(number, of, since):
    since = _stamp(since)
    return None if since is None else {"number": number, "of": of, "since": since}


def current(session, run):
    """{number, of, since} for a running run: the first step that has not finished,
    or the last once all have. None when the node cannot tell."""
    steps, rows = _steps(session, run)
    if not steps:
        return None
    for index, step in enumerate(steps):
        if rows[step].get("state") != "COMPLETE":
            break
    if index == 0:
        return _said(1, len(steps), run.started_at)
    ended = [rows[step].get("ended_at") for step in steps[:index]]
    if None in ended:
        return None
    return _said(index + 1, len(steps), max(ended, key=_stamp))


def failed(session, run):
    """{number, of, since} for the first step in order that failed, from when it
    started. None when no step failed, or the node cannot tell."""
    steps, rows = _steps(session, run)
    for index, step in enumerate(steps):
        if rows[step].get("state") == "FAILED":
            return _said(index + 1, len(steps), rows[step].get("started_at"))
    return None


def _steps(session, run):
    rows = {row.get("id"): row for row in run.steps or ()}
    if not 0 < len(rows) <= MOST_STEPS:
        return [], {}
    workflow = workflow_of(session, run)
    steps = order(workflow) if workflow else []
    if not steps or any(step not in rows for step in steps):
        return [], {}
    return steps, rows
