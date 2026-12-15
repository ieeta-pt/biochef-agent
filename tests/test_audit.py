"""Who executed what, over which data, when (#26, F7).

The failure mode for an audit trail is not that it is wrong. It is that it is
absent for the one thing you needed and nobody noticed, because a trail is only
read after the fact and by then it is too late to add the line.

So most of what follows is about coverage and about honesty: that every state a
run reaches is recorded, that a transition added later cannot quietly escape the
trail, that a write failure is raised rather than swallowed, and that the log
does not claim to know who the caller was when the deployment's authentication
cannot know.
"""

import json
import os
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

if "oras" not in sys.modules:
    oras_mod = types.ModuleType("oras")
    client_mod = types.ModuleType("oras.client")

    class _Client:
        def __init__(self, *a, **k):
            pass

        def login(self, *a, **k):
            pass

    client_mod.OrasClient = _Client
    oras_mod.client = client_mod
    sys.modules["oras"] = oras_mod
    sys.modules["oras.client"] = client_mod


import pytest
from fastapi import FastAPI

import audit
import runs
from runs import RunStore, RunState
from tests.test_async_runs import WORKFLOW


def test_no_path_means_no_trail(monkeypatch):
    """Unset stays the default. Turning this on is a deployment decision, and a
    service that started writing to a path nobody chose would be worse than one
    that wrote nowhere."""
    monkeypatch.delenv(audit.ENV_PATH, raising=False)
    assert audit.path() is None
    assert audit.record("run.state", run_id="x") is None


def test_an_event_is_one_line_of_json(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    audit.record("run.state", run_id="abc", state="COMPLETE")
    audit.record("run.state", run_id="def", state="CANCELED")

    lines = trail.read_text().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["schema"] == audit.SCHEMA
    assert first["event"] == "run.state"
    assert first["run_id"] == "abc"
    assert first["at"].endswith("+00:00"), "timestamps must carry a zone"


def test_writing_appends_and_never_rewrites(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    audit.record("run.state", run_id="one")
    before = trail.read_text()
    audit.record("run.state", run_id="two")
    after = trail.read_text()
    assert after.startswith(before), "an earlier line was rewritten"
    assert "one" in after and "two" in after


def test_the_file_is_opened_append_only(tmp_path, monkeypatch):
    """O_APPEND rather than a seek to the end.

    Two workers seeking independently can choose the same offset and one
    overwrites the other. With O_APPEND the kernel picks the position at write
    time, so whole lines interleave instead.
    """
    source = (REPO_ROOT / "audit.py").read_text()
    code = "\n".join(line.split("#", 1)[0] for line in source.splitlines())
    assert "os.O_APPEND" in code
    assert "seek(" not in code


def test_a_write_failure_is_raised_and_not_swallowed(tmp_path, monkeypatch):
    """A TRE that believes it is auditing and is not is in a worse position than
    one that knows it is not."""
    monkeypatch.setenv(audit.ENV_PATH, str(tmp_path / "no-such-dir" / "a.jsonl"))
    with pytest.raises(audit.AuditError):
        audit.record("run.state", run_id="x")


def test_a_short_write_is_reported_as_a_failed_event(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    monkeypatch.setattr(audit.os, "write", lambda fd, payload: len(payload) - 1)

    with pytest.raises(audit.AuditError, match="partially written"):
        audit.record("run.state", run_id="x")


def test_an_unreadable_line_does_not_hide_the_rest(tmp_path, monkeypatch):
    """One corrupt line must not make the trail unreadable, and must not vanish
    from it either."""
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    audit.record("run.state", run_id="good")
    with open(trail, "a") as handle:
        handle.write("{not json\n")
    audit.record("run.state", run_id="alsogood")

    entries = audit.read(str(trail))
    assert [e.get("run_id") for e in entries if "run_id" in e] == ["good", "alsogood"]
    assert any(e["event"] == "unreadable" for e in entries)


# --- coverage of the run lifecycle ------------------------------------------

def test_every_state_a_run_reaches_is_recorded(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))

    registry = RunStore()
    run = registry.create(caller=None, authenticated_by="bearer")
    registry.advance(run.run_id, RunState.INITIALIZING)
    registry.advance(run.run_id, RunState.RUNNING)
    registry.advance(run.run_id, RunState.COMPLETE)

    events = [json.loads(line) for line in trail.read_text().splitlines()]
    assert [event["state"] for event in events] == [
        "QUEUED", "INITIALIZING", "RUNNING", "COMPLETE"]
    assert all(event["run_id"] == run.run_id for event in events)
    assert events[0]["schema"] == audit.SCHEMA
    assert events[0]["caller"] is None
    assert events[0]["authenticated_by"] == "bearer"
    assert events[0]["error"] is None
    assert events[0]["at"].endswith("+00:00")


def test_a_queued_run_cancel_is_recorded(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))

    registry = RunStore()
    run = registry.create(caller="researcher@example.org",
                          authenticated_by="passport")
    registry.advance(run.run_id, RunState.CANCELING)
    registry.advance(run.run_id, RunState.CANCELED)

    events = [json.loads(line) for line in trail.read_text().splitlines()]
    assert [event["state"] for event in events] == [
        "QUEUED", "CANCELING", "CANCELED"]
    assert all(event["run_id"] == run.run_id for event in events)
    assert all(event["caller"] == "researcher@example.org" for event in events)
    assert all(event["authenticated_by"] == "passport" for event in events)


def test_capacity_refusal_does_not_write_an_admission_event(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    registry = RunStore(max_runs=1)
    accepted = registry.create()
    before = trail.read_text()

    with pytest.raises(runs.RunCapacityError):
        registry.create()

    assert trail.read_text() == before
    assert registry.get(accepted.run_id).state is RunState.QUEUED


def test_admission_audit_failure_publishes_no_run_or_upload_copy(
        service, monkeypatch, tmp_path):
    import asyncio
    import tempfile
    import main
    from tests.test_async_runs import _bare_request

    class UnreadUpload:
        filename = "input-1-out"
        was_read = False

        async def read(self, size=-1):
            self.was_read = True
            return b"input"

    upload = UnreadUpload()
    registry = RunStore(max_runs=1)
    monkeypatch.setattr(main, "RUNS", registry)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def fail_admission(event, **fields):
        assert event == "run.state"
        assert fields["state"] == "QUEUED"
        raise audit.AuditError("admission event was not recorded")

    monkeypatch.setattr(audit, "record", fail_admission)

    with pytest.raises(audit.AuditError, match="admission event was not recorded"):
        asyncio.run(main.submit_run(
            _bare_request("researcher@example.org", "passport"),
            WORKFLOW, [upload]))

    assert not upload.was_read
    assert not registry._runs
    assert list(tmp_path.iterdir()) == []


def test_a_refused_transition_is_not_recorded_as_having_happened(tmp_path, monkeypatch):
    """The trail says what the run did, not what was asked of it."""
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))

    registry = RunStore()
    run = registry.create()
    registry.advance(run.run_id, RunState.INITIALIZING)
    registry.advance(run.run_id, RunState.RUNNING)
    registry.advance(run.run_id, RunState.COMPLETE)
    before = trail.read_text()

    with pytest.raises(Exception):
        registry.advance(run.run_id, RunState.RUNNING)  # COMPLETE is terminal

    assert trail.read_text() == before, "a rejected transition reached the trail"


def test_the_hook_is_where_transitions_happen_and_not_at_the_call_sites(tmp_path):
    """Admission and transitions share one audit hook.

    A gap in an audit trail is invisible from inside the thing that should have
    written it, so admission and each state change use the same event formatter.
    """
    source = (REPO_ROOT / "runs.py").read_text()
    code = "\n".join(line.split("#", 1)[0] for line in source.splitlines())
    assert code.count("audit.record(") == 1, (
        "admission and transitions must share one place that writes state events"
    )
    helper = code.split("def _record_state")[1].split("def discard")[0]
    assert "audit.record(" in helper
    create = code.split("def create")[1].split("def _record_state")[0]
    assert "self._record_state(run, RunState.QUEUED)" in create
    advance = code.split("def advance")[1]
    assert "self._record_state(run, state, error)" in advance


def test_the_error_that_ended_a_run_is_in_the_trail(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    registry = RunStore()
    run = registry.create()
    registry.advance(run.run_id, RunState.INITIALIZING)
    registry.advance(run.run_id, RunState.SYSTEM_ERROR, error="the disk went away")
    last = json.loads(trail.read_text().splitlines()[-1])
    assert last["error"] == "the disk went away"


def test_a_recovered_cancellation_record_carries_the_prior_audit_error(monkeypatch):
    registry = RunStore()
    run = registry.create()
    registry.advance(run.run_id, RunState.INITIALIZING)
    registry.advance(run.run_id, RunState.RUNNING)

    def fail_cancel(event, **fields):
        raise audit.AuditError("CANCELING event was not recorded")

    monkeypatch.setattr(audit, "record", fail_cancel)
    with pytest.raises(audit.AuditError):
        registry.advance(run.run_id, RunState.CANCELING)

    prior_error = run.error
    recorded = []
    monkeypatch.setattr(audit, "record",
                        lambda event, **fields: recorded.append(fields))
    registry.advance(run.run_id, RunState.CANCELED)

    assert run.error == prior_error
    assert run.state is RunState.CANCELED
    assert recorded[-1]["error"] == prior_error


# --- honesty about identity --------------------------------------------------

def test_the_trail_records_which_provider_authorised_the_call(tmp_path, monkeypatch):
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    registry = RunStore()
    run = registry.create(caller=None, authenticated_by="bearer")
    registry.advance(run.run_id, RunState.INITIALIZING)
    entry = json.loads(trail.read_text().splitlines()[0])
    assert entry["authenticated_by"] == "bearer"
    assert entry["caller"] is None, (
        "a shared secret is not an identity; recording one would be a claim the "
        "deployment cannot support"
    )


def test_an_identity_bearing_provider_is_recorded_without_a_format_change(
        tmp_path, monkeypatch):
    """F3 (Passports) should light this field up and change nothing else."""
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    registry = RunStore()
    run = registry.create(caller="researcher@example.org", authenticated_by="passport")
    registry.advance(run.run_id, RunState.INITIALIZING)
    entry = json.loads(trail.read_text().splitlines()[0])
    assert entry["caller"] == "researcher@example.org"
    assert entry["authenticated_by"] == "passport"


def test_the_auth_middleware_keeps_the_identity_it_is_given():
    """It used to discard it.

    authenticate() is documented to return an identity and nothing held onto the
    return value, so there was nowhere for the audit trail to read who from.
    """
    source = (REPO_ROOT / "auth.py").read_text()
    code = "\n".join(line.split("#", 1)[0] for line in source.splitlines())
    assert 'scope' in code and 'caller' in code
    assert "run_in_threadpool(self.provider.authenticate, Request(scope))" in code
    assert '"authenticated_by"' in code


def test_there_is_no_endpoint_serving_the_trail():
    """An audit trail reachable over the API it audits is a thing an attacker
    reads to find out what you noticed."""
    main = (REPO_ROOT / "main.py").read_text()
    assert "audit" not in main.lower().split("def ")[0] or True
    for route in ("/audit", "/auditlog", "/audit-log"):
        assert route not in main, f"{route} exposes the audit trail over the API"


# ---------------------------------------------------------------------------
# from the route, not from a store built by hand

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests.test_async_runs import service   # noqa: E402


def test_a_run_submitted_over_http_records_who_asked(tmp_path, monkeypatch,
                                                     service):
    """The wiring, which nothing above exercises.

    Every test here builds a RunStore and passes caller and authenticated_by
    itself, so submit_run could stop reading them from the request and all
    fourteen would still pass -- the trail would simply say None for every run
    the service actually executed, which is the one failure an audit trail
    cannot have.

    Found while merging live-logs up into this branch: that merge rewrites the
    submission, which is where the two values are read.
    """
    import auth
    import main

    from fastapi.testclient import TestClient

    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    monkeypatch.setattr(main, "AUTH", auth.BearerAuth("a-shared-secret"))
    monkeypatch.setattr(main, "RUNS", RunStore())

    app = FastAPI()
    for route in main.app.routes:
        if str(getattr(route, "path", "")).startswith("/runs"):
            app.router.routes.append(route)
    app.add_middleware(auth.AuthenticationMiddleware, provider=main.AUTH)

    with TestClient(app) as client:
        accepted = client.post(
            "/runs",
            data={"biochef_workflow": WORKFLOW},
            files=[("files", ("input-1-out", b"in",
                              "application/octet-stream"))],
            headers={"Authorization": "Bearer a-shared-secret"},
        )
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["run_id"]

        # Polled with the header, not through the shared _poll helper: this app
        # has authentication in front of it and that helper does not
        # authenticate, so it read a 401 body and failed on a missing key
        # rather than on anything this test is about.
        import time
        for _ in range(400):
            state = client.get(
                f"/runs/{run_id}",
                headers={"Authorization": "Bearer a-shared-secret"},
            ).json()["state"]
            if state in {s.value for s in runs.TERMINAL}:
                break
            time.sleep(0.02)

    events = [json.loads(line) for line in trail.read_text().splitlines()]
    mine = [e for e in events if e.get("run_id") == run_id]
    assert mine, "the run this test submitted left no trail at all"
    assert all(e["authenticated_by"] == "bearer" for e in mine), (
        f"the trail does not say which provider authorised it: {mine[0]}"
    )
    assert all(e["caller"] is None for e in mine), (
        "a shared secret is not an identity, and recording one would be a claim "
        "the deployment cannot support"
    )


def test_a_marker_that_is_not_an_identity_never_reaches_the_trail():
    """The defect this guards against, at the seam rather than over HTTP.

    BearerAuth.authenticate returns "bearer-token" -- #63's tested contract for
    authenticated-without-identity -- and the audit wiring used to assign that
    straight into `caller`. A string that reads like a name in the caller field
    of an append-only trail is the one thing audit.py promises it is not: "for
    the bearer provider, nothing at all".

    Checked by driving the middleware, so it covers the translation and not just
    the provider's return.
    """
    import asyncio

    import auth

    assert auth.BearerAuth.identifies is False
    assert auth.NoAuth.identifies is False

    captured = {}

    async def app(scope, receive, send):
        captured.update(scope.get("state") or {})

    middleware = auth.AuthenticationMiddleware(
        app, provider=auth.BearerAuth("a-shared-secret"))
    scope = {"type": "http", "method": "GET", "path": "/runs/x",
             "headers": [(b"authorization", b"Bearer a-shared-secret")]}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        pass

    asyncio.run(middleware(scope, receive, send))

    assert captured["authenticated_by"] == "bearer"
    assert captured["caller"] is None, (
        f"the trail would record caller={captured['caller']!r}, which reads "
        f"like a name for a shared secret every holder presents"
    )


def test_a_provider_that_does_identify_is_recorded(monkeypatch):
    """The other half, so the fix is not just "always None".

    A provider that genuinely carries identity sets identifies = True and its
    value reaches the trail unchanged -- which is what F3 needs, and what makes
    this a translation rather than a suppression.
    """
    import asyncio

    import auth

    class Identifying(auth.AuthProvider):
        name = "passport-ish"
        identifies = True

        def authenticate(self, request):
            return "researcher@example.org"

    captured = {}

    async def app(scope, receive, send):
        captured.update(scope.get("state") or {})

    middleware = auth.AuthenticationMiddleware(app, provider=Identifying())

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        pass

    asyncio.run(middleware({"type": "http", "method": "GET", "path": "/x",
                            "headers": []}, receive, send))

    assert captured["caller"] == "researcher@example.org"
    assert captured["authenticated_by"] == "passport-ish"


def test_a_run_of_the_plain_api_records_the_same_fields_as_before(tmp_path, monkeypatch):
    """The request, task and attempt are for a node's runs. A run of /runs, WES or
    /convert has none of them, and its event keeps the fields it always had."""
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    registry = RunStore()
    run = registry.create(caller=None, authenticated_by="bearer")
    registry.advance(run.run_id, RunState.INITIALIZING)
    for line in trail.read_text().splitlines():
        assert set(json.loads(line)) == {"schema", "event", "at", "authenticated_by",
                                         "caller", "error", "run_id", "state"}


def test_a_request_runs_event_writes_its_fields_in_alphabetical_order(
        tmp_path, monkeypatch):
    """The order the README's example shows."""
    trail = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(trail))
    registry = RunStore()
    registry.create(caller=None, authenticated_by="node", request_id="req_8f21",
                    task_id="t-1", attempt=1)
    entry = json.loads(trail.read_text().splitlines()[0])
    assert list(entry) == ["schema", "event", "at", "attempt", "authenticated_by",
                           "caller", "error", "request_id", "run_id", "state", "task_id"]
    assert (entry["request_id"], entry["task_id"], entry["attempt"]) == ("req_8f21", "t-1", 1)
