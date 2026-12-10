"""What happens to the connection during a long run (#5).

Before this, for the whole thing. /convert still is -- it is the contract the
editor speaks -- and /runs is the same work without the wait.

B1 asks two questions to verify first: is the current REST API synchronous, and
what happens to the HTTP connection during a long run. Yes, and it waits.

/convert does the whole job inside one request: it creates the workspace, pulls
the tools, writes the Snakefile, runs snakemake to completion, reads the outputs
back, base64-encodes them into the response, and only then replies. The default
timeout is 900 seconds, so a single request can legitimately hold a socket for
fifteen minutes and return nothing until the end.

What that costs:

  the client must wait          with no way to reconnect, and no way to ask how
                                far along it is
  a dropped connection loses    nothing survives the request, so a network blip
  everything                    means the work is gone
  a run has no identity         there is nothing to refer to afterwards, which
                                is why cancellation (#7), per-step logs (#6) and
                                progress (#8) all wait on this
  nothing can be polled         there is no second endpoint at all

And it is precisely wrong for what this service is for. Dispatching a step to an
HPC queue means waiting for a scheduler, not for a subprocess; there is no
version of that which fits inside one HTTP request.
"""

import inspect
import tempfile
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

if "oras" not in sys.modules:
    oras = types.ModuleType("oras")
    client_mod = types.ModuleType("oras.client")

    class _Client:
        def __init__(self, *a, **k):
            pass

        def login(self, *a, **k):
            pass

        def pull(self, *a, **k):
            raise AssertionError("a test reached the registry")

    client_mod.OrasClient = _Client
    oras.client = client_mod
    sys.modules["oras"] = oras
    sys.modules["oras.client"] = client_mod

import main


import json
import time

import pytest

import audit
import convert
from runs import (ALLOWED, TERMINAL, IllegalTransition, RunCapacityError,
                  RunState, RunStore, UnknownRun)

BUNDLE = {"id": "tool", "name": "tool", "bin": "tool",
          "io": {"inputs": [{"name": "in", "types": ["T"], "mode": "file"}],
                 "outputs": [{"name": "out", "types": ["T"], "mode": "stdout"}]},
          "parameters": []}

WORKFLOW = json.dumps({
    "nodes": [
        {"id": "input-1", "type": "inputWorkflowNode", "data": {}},
        {"id": "tool-1", "type": "workflowNode",
         "data": {"label": "tool", "repo": "r", "paramValues": {}, "outputs": {}}},
        {"id": "output-1", "type": "outputWorkflowNode", "data": {}},
    ],
    "edges": [
        {"source": "input-1", "sourceHandle": "out",
         "target": "tool-1", "targetHandle": "in"},
        {"source": "tool-1", "sourceHandle": "out",
         "target": "output-1", "targetHandle": "in"},
    ],
})


def _digest(payload):
    import hashlib
    return "sha256:" + hashlib.sha256(payload).hexdigest()


class _Registry:
    def __init__(self):
        self.bundle_bytes = json.dumps(BUNDLE).encode()
        self.binary_bytes = b"#!/bin/sh\n"

    def get_container(self, target):
        return target

    def get_manifest(self, container, *a, **k):
        return {"layers": [
            {"digest": _digest(self.bundle_bytes), "mediaType": "application/octet-stream",
             "annotations": {"org.opencontainers.image.title": "bundle.json"}},
            {"digest": _digest(self.binary_bytes), "mediaType": "application/octet-stream",
             "annotations": {"org.opencontainers.image.title": "tool"}},
        ]}

    def download_blob(self, container, digest, outfile):
        import os
        contents = {"bundle.json": self.bundle_bytes, "tool": self.binary_bytes}
        with open(outfile, "wb") as f:
            f.write(contents[os.path.basename(outfile)])


@pytest.fixture
def service(tmp_path, monkeypatch):
    """A service whose runs succeed without touching a registry or snakemake."""
    monkeypatch.setattr(convert, "TOOL_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(convert, "client", _Registry())
    monkeypatch.setattr(main, "RUN_ROOT", str(tmp_path / "runs"))
    convert.tools.clear()

    def fake_run(ws, timeout_s=None, **kwargs):
        import os
        with open(os.path.join(ws.path, "tool-1-out"), "wb") as f:
            f.write(b"the output")
        return 0, "", ""

    monkeypatch.setattr(main, "run_snakemake", fake_run)
    monkeypatch.setattr(main, "RUNS", RunStore())
    yield main.RUNS
    convert.tools.clear()


def _bare_request(http_request_id=None, caller=None, authenticated_by=None):
    """A real Request for the two tests that call submit_run directly.

    The handler takes one so it can read the id RequestIdMiddleware validated
    (#84) and the caller the audit trail records (#19), and these two bypass
    fastapi's dependency resolution -- so the request is theirs to supply. A
    real Request rather than a stub, so they break if the way either is read
    changes, which is the point of them.
    """
    from starlette.requests import Request

    return Request({
        "type": "http", "method": "POST", "path": "/runs", "headers": [],
        "state": {"http_request_id": http_request_id, "caller": caller,
                  "authenticated_by": authenticated_by},
    })


def _submit(client):
    return client.post("/runs", data={"biochef_workflow": WORKFLOW},
                       files=[("files", ("input-1-out", b"in",
                                         "application/octet-stream"))])


def _poll(client, run_id, until=TERMINAL, tries=200):
    for _ in range(tries):
        body = client.get(f"/runs/{run_id}").json()
        if body["state"] in {s.value for s in until}:
            return body
        time.sleep(0.02)
    return client.get(f"/runs/{run_id}").json()


# --------------------------------------------------------------------------
# submitting and polling


def test_submitting_answers_immediately_with_something_to_poll(service):
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        response = _submit(client)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["run_id"]
    assert body["state"] in {s.value for s in RunState}
    assert "outputs" not in body, "a run that has not finished has no outputs"


def test_a_run_reaches_COMPLETE_and_carries_its_outputs(service):
    import base64

    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        run_id = _submit(client).json()["run_id"]
        body = _poll(client, run_id)

    assert body["state"] == RunState.COMPLETE.value, body
    assert body["outputs"]["tool-1"]["out"] == base64.b64encode(b"the output").decode()


def test_a_failing_run_reaches_EXECUTOR_ERROR_and_says_why(service, monkeypatch):
    """A tool exiting non-zero is the run's failure, not the service's."""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "run_snakemake",
                        lambda ws, timeout_s=None, **kw: (2, "", "it went wrong"))

    with TestClient(main.app) as client:
        run_id = _submit(client).json()["run_id"]
        body = _poll(client, run_id)

    assert body["state"] == RunState.EXECUTOR_ERROR.value, body
    assert "error" in body
    assert "outputs" not in body


def test_a_defect_in_the_service_is_SYSTEM_ERROR_not_the_workflows_fault(service, monkeypatch):
    from fastapi.testclient import TestClient

    def boom(ws, timeout_s=None, **kwargs):
        raise RuntimeError("a bug in this service")

    monkeypatch.setattr(main, "run_snakemake", boom)

    with TestClient(main.app) as client:
        run_id = _submit(client).json()["run_id"]
        body = _poll(client, run_id)

    assert body["state"] == RunState.SYSTEM_ERROR.value, body


@pytest.mark.parametrize("failed_state", [RunState.INITIALIZING, RunState.RUNNING])
def test_an_initializing_or_running_audit_failure_stops_before_the_runner(
        service, monkeypatch, failed_state):
    from fastapi.testclient import TestClient

    launched = []

    def fail_transition(event, **fields):
        if fields.get("state") == failed_state.value:
            raise audit.AuditError("audit destination is unavailable")

    monkeypatch.setattr(audit, "record", fail_transition)
    monkeypatch.setattr(main, "run_snakemake",
                        lambda *args, **kwargs: launched.append(True))

    with TestClient(main.app) as client:
        run_id = _submit(client).json()["run_id"]
        body = _poll(client, run_id)

    assert body["state"] == RunState.SYSTEM_ERROR.value, body
    assert body["error"]["error"] == "audit_error"
    assert not launched, "runner started after its INITIALIZING event failed"
    assert "outputs" not in body


def test_a_completion_audit_failure_is_pollable_and_has_no_outputs(
        service, monkeypatch):
    from fastapi.testclient import TestClient

    def fail_completion(event, **fields):
        if fields.get("state") == RunState.COMPLETE.value:
            raise audit.AuditError("completion event was not recorded")

    monkeypatch.setattr(audit, "record", fail_completion)

    with TestClient(main.app) as client:
        run_id = _submit(client).json()["run_id"]
        body = _poll(client, run_id)

    assert body["state"] == RunState.SYSTEM_ERROR.value, body
    assert body["error"]["error"] == "audit_error"
    assert "completion event was not recorded" in body["error"]["message"]
    assert "outputs" not in body


def test_an_unknown_run_is_404_not_500(service):
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        response = client.get("/runs/does-not-exist")

    assert response.status_code == 404
    assert "no run" in response.text


def test_the_synchronous_endpoint_still_works(service):
    """/convert is the contract the editor speaks; this must not have moved."""
    import base64

    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        response = client.post("/convert", data={"biochef_workflow": WORKFLOW},
                               files=[("files", ("input-1-out", b"in",
                                                 "application/octet-stream"))])

    assert response.status_code == 200, response.text
    assert response.json()["tool-1"]["out"] == base64.b64encode(b"the output").decode()


# --------------------------------------------------------------------------
# the state machine


def test_every_wes_state_exists_and_is_spelled_the_same():
    """WES's vocabulary verbatim, so F5 is an adapter rather than a rewrite."""
    assert {s.value for s in RunState} == {
        "QUEUED", "INITIALIZING", "RUNNING", "COMPLETE",
        "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELING", "CANCELED",
    }


def test_a_terminal_state_has_no_successors():
    """A run must not report COMPLETE after failing, or run again after ending."""
    for state in TERMINAL:
        assert ALLOWED[state] == set(), state


@pytest.mark.parametrize("first,second", [
    (RunState.COMPLETE, RunState.RUNNING),
    (RunState.EXECUTOR_ERROR, RunState.COMPLETE),
    (RunState.SYSTEM_ERROR, RunState.RUNNING),
    (RunState.QUEUED, RunState.COMPLETE),
    (RunState.QUEUED, RunState.RUNNING),
])
def test_an_illegal_transition_is_refused(first, second):
    """Refused rather than tolerated.

    A run allowed to move from EXECUTOR_ERROR to COMPLETE would claim something
    untrue about itself, and a client would go looking for outputs that were
    never produced.
    """
    store = RunStore()
    run = store.create()
    if first is not RunState.QUEUED:
        store.advance(run.run_id, RunState.INITIALIZING)
        if first is not RunState.INITIALIZING:
            store.advance(run.run_id, RunState.RUNNING)
            store.advance(run.run_id, first)

    with pytest.raises(IllegalTransition):
        store.advance(run.run_id, second)


def test_advancing_a_run_that_does_not_exist_is_not_a_silent_success():
    store = RunStore()
    with pytest.raises(UnknownRun):
        store.advance("nope", RunState.RUNNING)


def test_the_store_is_bounded_and_forgets_finished_runs_first():
    """It only ever grew before, so a long-lived service used memory in
    proportion to its uptime."""
    store = RunStore(max_runs=3)
    finished = []
    for _ in range(3):
        run = store.create()
        store.advance(run.run_id, RunState.INITIALIZING)
        store.advance(run.run_id, RunState.RUNNING)
        store.advance(run.run_id, RunState.COMPLETE)
        finished.append(run.run_id)

    store.create()
    with pytest.raises(UnknownRun):
        store.get(finished[0])
    assert store.get(finished[-1]) is not None


def test_a_run_still_in_flight_is_never_forgotten():
    """Evicting one would lose the only handle to work that is still happening."""
    store = RunStore(max_runs=2)
    in_flight = [store.create().run_id for _ in range(2)]
    for run_id in in_flight:
        store.advance(run_id, RunState.INITIALIZING)

    with pytest.raises(RunCapacityError):
        store.create()
    for run_id in in_flight:
        assert store.get(run_id).state is RunState.INITIALIZING


def test_concurrent_admission_cannot_exceed_one_slot():
    import threading

    store = RunStore(max_runs=1)
    start = threading.Barrier(8)
    admitted = []
    refused = []
    guard = threading.Lock()

    def submit():
        start.wait()
        try:
            run = store.create()
        except RunCapacityError:
            with guard:
                refused.append(True)
        else:
            with guard:
                admitted.append(run.run_id)

    threads = [threading.Thread(target=submit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(admitted) == 1
    assert len(refused) == 7
    assert store.get(admitted[0]).state is RunState.QUEUED


def test_upload_read_failure_releases_reserved_capacity(service, monkeypatch,
                                                        tmp_path):
    """And leaves no half-written spool behind.

    read() takes a size now, because the submission copies the upload to disk a
    megabyte at a time rather than calling read() for the whole of it -- which
    is what starlette's own UploadFile.read(size=-1) has always accepted. The
    stub followed the code.

    The second assertion is new with that change: the copy creates a temporary
    file of our own, and the handedover source only deletes it once a workspace
    has taken it. A submission that fails here never reaches the source, so the
    file is the handler's to remove, and a service built for large inputs cannot
    leak one per failed input.
    """
    import asyncio

    class BrokenUpload:
        filename = "input-1-out"
        size = 1

        async def read(self, size=-1):
            raise OSError("input stream failed")

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    store = RunStore(max_runs=1)
    monkeypatch.setattr(main, "RUNS", store)
    with pytest.raises(OSError, match="input stream failed"):
        asyncio.run(main.submit_run(_bare_request(), WORKFLOW,
                                    [BrokenUpload()]))
    assert store.create().state is RunState.QUEUED
    assert list(tmp_path.iterdir()) == [], (
        f"a failed submission left {[p.name for p in tmp_path.iterdir()]} behind"
    )


def test_full_store_refuses_before_upload_is_read(service, monkeypatch):
    import asyncio
    from fastapi import HTTPException

    class UnreadUpload:
        filename = "input-1-out"
        size = 0

        async def read(self):
            raise AssertionError("the rejected request read its upload")

    store = RunStore(max_runs=1)
    accepted = store.create()
    monkeypatch.setattr(main, "RUNS", store)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(main.submit_run(_bare_request(http_request_id="hub-7", caller="someone"), WORKFLOW,
                                    [UnreadUpload()]))
    assert refused.value.status_code == 503
    assert store.get(accepted.run_id).state is RunState.QUEUED


def test_a_full_agent_refuses_new_work_and_keeps_the_accepted_run(
        service, monkeypatch):
    import threading
    from fastapi.testclient import TestClient

    entered = threading.Event()
    release = threading.Event()

    def blocked(ws, timeout_s=None, **kwargs):
        entered.set()
        assert release.wait(5)
        with open(os.path.join(ws.path, "tool-1-out"), "wb") as output:
            output.write(b"done")
        return 0, "", ""

    import os
    monkeypatch.setattr(main, "run_snakemake", blocked)
    monkeypatch.setattr(main, "RUNS", RunStore(max_runs=1))
    with TestClient(main.app) as client:
        accepted = _submit(client)
        assert accepted.status_code == 202
        run_id = accepted.json()["run_id"]
        assert entered.wait(5)
        rejected = _submit(client)
        assert rejected.status_code == 503
        assert rejected.headers["retry-after"] == "1"
        assert "run_id" not in rejected.json()
        assert client.get(f"/runs/{run_id}").json()["state"] == "RUNNING"
        release.set()
        assert _poll(client, run_id)["state"] == "COMPLETE"
        assert _submit(client).status_code == 202


def test_bearer_protects_submission_and_polling(service):
    from auth import AuthenticationMiddleware, BearerAuth
    from fastapi.testclient import TestClient

    guarded = AuthenticationMiddleware(main.app, provider=BearerAuth(token="test-secret"))
    payload = {
        "data": {"biochef_workflow": WORKFLOW},
        "files": [("files", ("input-1-out", b"in", "application/octet-stream"))],
    }
    with TestClient(guarded) as client:
        assert client.post("/runs", **payload).status_code == 401
        admitted = client.post(
            "/runs", headers={"Authorization": "Bearer test-secret"}, **payload)
        assert admitted.status_code == 202
        run_id = admitted.json()["run_id"]
        assert client.get(f"/runs/{run_id}").status_code == 401
        assert client.get(
            f"/runs/{run_id}", headers={"Authorization": "Bearer test-secret"}
        ).status_code == 200


# --------------------------------------------------------------------------
# the document B1 asks to be the source of truth


def test_the_committed_openapi_document_is_current():
    """A spec that has drifted is worse than none, because clients come from it.

    Comparing the committed file against what the app serves means a route
    added without regenerating fails here rather than shipping a document that
    lies.

    Regenerate with: python ci/export_openapi.py
    """
    import importlib.util

    committed = REPO_ROOT / "openapi.json"
    assert committed.exists(), "missing; run python ci/export_openapi.py"

    spec = importlib.util.spec_from_file_location(
        "_export_openapi", REPO_ROOT / "ci" / "export_openapi.py")
    exporter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(exporter)

    assert committed.read_text() == exporter.document(), (
        "openapi.json is out of date; run python ci/export_openapi.py"
    )


def test_the_document_describes_both_ways_of_running_a_workflow():
    """The synchronous contract and the asynchronous one, both."""
    document = json.loads((REPO_ROOT / "openapi.json").read_text())
    assert "post" in document["paths"]["/convert"]
    assert "post" in document["paths"]["/runs"]
    assert "get" in document["paths"]["/runs/{run_id}"]


# --------------------------------------------------------------------------
# what happens when more than one run is asked for at once


def test_many_runs_submitted_at_once_all_succeed(service):
    """Concurrency is the point of this endpoint, so it has to survive it.

    Twenty simultaneous submissions used to leave one COMPLETE and nineteen
    SYSTEM_ERROR: every run pulled the same tool into the same fixed .part
    directory, and they deleted each other's work --

      [Errno 17] File exists: .../cache/tool.part
      [Errno  2] No such file or directory: .../cache/tool.part

    The race predates this endpoint -- two concurrent /convert calls could
    always hit it -- but nothing made it easy to reach until runs could be
    submitted without waiting.
    """
    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        run_ids = [_submit(client).json()["run_id"] for _ in range(20)]
        states = [_poll(client, run_id)["state"] for run_id in run_ids]

    assert states == [RunState.COMPLETE.value] * 20, {
        state: states.count(state) for state in set(states)
    }


def test_a_background_task_is_referenced_until_it_finishes():
    """asyncio.create_task returns a task the caller must keep.

    The event loop holds only a WEAK reference, so a task nobody refers to can
    be collected part-way through. Here that would stop the run, leave it
    non-terminal, and have a client poll forever for an answer that is never
    coming.
    """
    source = inspect.getsource(main.submit_run)
    assert "_running.add(task)" in source
    assert "add_done_callback" in source, (
        "held forever is a leak; it has to be dropped when the task finishes"
    )


def test_execution_is_bounded_and_the_rest_wait_in_QUEUED(service, monkeypatch):
    """Accepting work is cheap; doing it is not.

    anyio's default thread limiter is 40, so without a bound a burst of
    submissions became up to forty snakemake processes at once. Runs beyond the
    limit wait in QUEUED, which is precisely what WES means by it.
    """
    import threading

    # The limit itself, not a substituted semaphore. Patching in a fresh one
    # was how the loop-binding defect stayed hidden: the module-level semaphore
    # was never contended in a test, so it was never bound, so nothing noticed
    # that a second loop could not use it.
    monkeypatch.setattr(main, "MAX_CONCURRENT_RUNS", 2)
    main._slots_by_loop.clear()

    live = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def slow(ws, timeout_s=None, **kwargs):
        import os
        with lock:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        time.sleep(0.25)
        with lock:
            live["now"] -= 1
        with open(os.path.join(ws.path, "tool-1-out"), "wb") as f:
            f.write(b"the output")
        return 0, "", ""

    monkeypatch.setattr(main, "run_snakemake", slow)

    from fastapi.testclient import TestClient

    with TestClient(main.app) as client:
        run_ids = [_submit(client).json()["run_id"] for _ in range(8)]
        states = [_poll(client, run_id)["state"] for run_id in run_ids]

    assert states == [RunState.COMPLETE.value] * 8
    assert live["peak"] <= 2, (
        f"{live['peak']} runs executed at once against a limit of 2"
    )


def test_convert_and_runs_share_the_same_execution_slot(service, monkeypatch):
    import os
    import threading
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "MAX_CONCURRENT_RUNS", 1)
    main._slots_by_loop.clear()
    entered = threading.Event()
    release = threading.Event()
    live = {"now": 0, "peak": 0}
    guard = threading.Lock()

    def blocked(ws, timeout_s=None, **kwargs):
        with guard:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
        entered.set()
        if live["now"] == 1:
            assert release.wait(5)
        with open(os.path.join(ws.path, "tool-1-out"), "wb") as output:
            output.write(b"done")
        with guard:
            live["now"] -= 1
        return 0, "", ""

    monkeypatch.setattr(main, "run_snakemake", blocked)
    with TestClient(main.app) as client:
        run_id = _submit(client).json()["run_id"]
        assert entered.wait(5)
        result = {}

        def legacy():
            result["response"] = client.post(
                "/convert", data={"biochef_workflow": WORKFLOW},
                files=[("files", ("input-1-out", b"in",
                                   "application/octet-stream"))],
            )

        thread = threading.Thread(target=legacy)
        thread.start()
        try:
            assert _poll(client, run_id, until={RunState.RUNNING})["state"] == "RUNNING"
        finally:
            release.set()
            thread.join(timeout=5)

        assert not thread.is_alive()
        assert result["response"].status_code == 200
        assert _poll(client, run_id)["state"] == "COMPLETE"
        assert live["peak"] == 1


def test_the_default_limit_is_well_below_the_threadpool_size():
    """The bound only means something if it is lower than what it bounds.

    run_in_threadpool draws on anyio's default limiter, which is 40. A limit set
    at or above that would be no limit at all, and the burst it exists to
    prevent would go through untouched.
    """
    import anyio.to_thread

    assert main.MAX_CONCURRENT_RUNS >= 1
    assert main.MAX_CONCURRENT_RUNS <= 16, (
        f"{main.MAX_CONCURRENT_RUNS} concurrent runs is not a meaningful bound "
        f"against a threadpool of 40; each run is a real snakemake process"
    )


def test_the_bound_survives_a_second_event_loop(service):
    """Each TestClient builds its own loop, and a server may be restarted.

    asyncio locks bind to a loop once contended. A single module-level
    semaphore therefore worked exactly until something waited on it, and then
    refused every later loop. Two contended runs in two loops is the smallest
    thing that shows it.
    """
    import threading

    monkeypatch_free_limit = 1
    main.MAX_CONCURRENT_RUNS = monkeypatch_free_limit
    main._slots_by_loop.clear()

    from fastapi.testclient import TestClient

    try:
        for _ in range(2):                        # two separate event loops
            with TestClient(main.app) as client:
                run_ids = [_submit(client).json()["run_id"] for _ in range(3)]
                states = [_poll(client, r)["state"] for r in run_ids]
            assert states == [RunState.COMPLETE.value] * 3, states
    finally:
        main.MAX_CONCURRENT_RUNS = 4
        main._slots_by_loop.clear()


def test_capacity_shows_a_real_run_holding_a_real_slot(service, monkeypatch):
    """End to end, through the route rather than by holding a slot by hand.

    tests/test_liveness.py exercises the counting by entering _slots() directly,
    which proves the counter works but not that /runs goes through it. This
    submits an actual run, blocks its runner inside the threadpool, and asks
    /capacity while it is there -- so a future change that acquires the
    semaphore without the counting wrapper fails here.
    """
    import threading

    from fastapi.testclient import TestClient

    inside = threading.Event()
    release = threading.Event()
    original = main.run_snakemake

    def blocking_run(ws, timeout_s=None, **kwargs):
        inside.set()
        release.wait(timeout=10)
        return original(ws, timeout_s=timeout_s, **kwargs)

    monkeypatch.setattr(main, "run_snakemake", blocking_run)
    main._slots_by_loop.clear()
    main._occupied_by_loop.clear()

    with TestClient(main.app) as client:
        assert client.get("/capacity").json()["slots"]["busy"] == 0

        run_id = _submit(client).json()["run_id"]
        assert inside.wait(timeout=10), "the run never reached the runner"

        held = client.get("/capacity").json()
        assert held["slots"]["busy"] == 1, (
            "a run executing right now was not counted against the slots"
        )
        assert held["slots"]["free"] == main.MAX_CONCURRENT_RUNS - 1
        assert held["runs"]["in_flight"] == 1

        release.set()
        _poll(client, run_id)
        assert client.get("/capacity").json()["slots"]["busy"] == 0, (
            "the slot was not given back once the run finished"
        )


def test_a_run_cancelled_in_the_queue_is_not_counted_in_flight(service,
                                                               monkeypatch):
    """One slot, run A executing, run B cancelled while it waited.

    B is CANCELING until its turn comes, and holds no slot meanwhile. Counting
    CANCELING as in flight reported 2 here against a slots.busy of 1.
    """
    import threading

    from fastapi.testclient import TestClient

    inside = threading.Event()
    release = threading.Event()
    original = main.run_snakemake

    def blocking_run(ws, timeout_s=None, **kwargs):
        inside.set()
        release.wait(timeout=10)
        return original(ws, timeout_s=timeout_s, **kwargs)

    monkeypatch.setattr(main, "run_snakemake", blocking_run)
    monkeypatch.setattr(main, "MAX_CONCURRENT_RUNS", 1)
    main._slots_by_loop.clear()
    main._occupied_by_loop.clear()

    try:
        with TestClient(main.app) as client:
            first = _submit(client).json()["run_id"]
            assert inside.wait(timeout=10), "the run never reached the runner"
            second = _submit(client).json()["run_id"]
            assert client.get(f"/runs/{second}").json()["state"] == "QUEUED"
            cancel = client.post(f"/runs/{second}/cancel").json()
            assert cancel["state"] == "CANCELING"

            held = client.get("/capacity").json()
            assert held["slots"]["busy"] == 1
            assert held["runs"]["by_state"].get("CANCELING") == 1
            assert held["runs"]["in_flight"] == 1, (
                "a run cancelled while it waited was counted as holding a slot"
            )

            release.set()
            assert _poll(client, first)["state"] == "COMPLETE"
            assert _poll(client, second)["state"] == "CANCELED"
            after = client.get("/capacity").json()
            assert after["runs"]["in_flight"] == 0
            assert after["slots"]["busy"] == 0
    finally:
        release.set()
        main._slots_by_loop.clear()
        main._occupied_by_loop.clear()


# --------------------------------------------------------------------------
# on a node


def test_on_a_node_a_real_submission_reaches_the_store(service, tmp_path, monkeypatch):
    """Through the API, the mirror and the retained workspace, end to end."""
    import json as json_
    import os

    from fastapi.testclient import TestClient

    from node.runtime import RunMirror
    from store import db, migrate, repo

    url = f"sqlite:///{tmp_path}/agent.db"
    migrate.upgrade(url)
    bind = db.make_engine(url)
    mirror = RunMirror(bind)
    monkeypatch.setattr(main, "MIRROR", mirror)
    main.RUNS.observer = mirror

    with TestClient(main.app) as client:
        run_id = _submit(client).json()["run_id"]
        body = _poll(client, run_id)

    assert body["state"] == RunState.COMPLETE.value, body
    with db.reading(bind) as session:
        row = repo.get_run(session, run_id)
    assert row.state == "COMPLETE"
    assert row.started_at is not None and row.ended_at is not None
    assert os.path.isdir(row.workspace_path)
    assert json_.load(open(row.manifest_path))
    assert [entry["file"] for entry in row.egress_files] == ["tool-1-out"]
    assert row.egress_files[0]["size"] == len(b"the output")
