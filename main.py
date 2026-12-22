from convert import *
from convert import rule_name_for
from convert import provenance as bundle_provenance
import asyncio
import contextlib
import provenance
import threading
import wes
import tempfile
import weakref
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from datetime import datetime, timezone
from typing import List
import json
from pydantic import BaseModel
import os
import signal
import subprocess
import sys
import base64
import logging

import audit
import profiles
from workspace import UnsafeName, Workspace, check_name, make_workspace
from auth import AuthenticationMiddleware, NoAuth, get_auth
from runs import (IllegalTransition, MAX_RUNS, RunCapacityError, RunState,
                  RunStore, TERMINAL, UnknownRun)
from contextlib import asynccontextmanager
from datasource import DataSourceError, get_sources
import retention
from node import keys as node_keys
from node import lslogin as node_lslogin
from node import runtime as node_runtime
from node import coordinator as node_coordinator
from node import deliver as node_deliver
from node import federation as node_federation
from node import intake as node_intake
from node import member_token as node_member_token
from node import tokens as node_tokens
from node import workspaces as node_workspaces
from node.request_path import RequestPath
from node.requests import VisaCheck
from node.sda import SdaSource
from retention import Retained
from store import db, migrate
from steplogs import (LiveLog, Progress, clamp, failing_steps,
                      make_step_log_names, read_node_logs)
from bodylimit import BodySizeLimitMiddleware, MAX_UPLOAD_BYTES
from evidence_verification import EvidenceVerificationError
from runner import (SubprocessRunner, check_limits, check_network, get_runner,
                    limits_refusal, require_network_isolation)
from signing import SignatureError
from starlette.middleware.cors import CORSMiddleware
from cors import get_cors_origins, middleware_options



@asynccontextmanager
async def _node_lifespan(_app):
    """On a node, the API process also serves the database channel (section 3.1).

    Before anything, a runner that says it keeps steps off the network shows it
    does, with one step, and a runner that limits its steps shows a step has those
    limits, with another. The agent does not start if either does not.
    """
    global API_LOOP
    require_run_root()
    require_current_schema()
    record_isolation_choice()
    prepare_node_workspaces()
    await asyncio.to_thread(check_runner_network)
    await asyncio.to_thread(check_runner_limits)
    API_LOOP = asyncio.get_running_loop()
    worker = start_node_worker()
    yield
    if worker is not None:
        worker.stop()


# The service is starting, so say what it is configured to permit. convert
# applied the profile at import, because every setting here is read at import;
# this is the first point at which saying so is not a side effect of somebody
# importing a module. On stderr, with the server's own log, so stdout stays
# clean for whatever imports main and reads it (test_liveness does).
print(profiles.describe(PROFILE), file=sys.stderr)

app = FastAPI(lifespan=_node_lifespan)
logger = logging.getLogger(__name__)

# Before anything reads the body. starlette spools the whole multipart payload
# before the handler is entered, so a limit enforced in /convert would be
# refusing bytes that are already on disk (#11).
app.add_middleware(BodySizeLimitMiddleware)

SOURCES = get_sources()
"""Where this deployment permits inputs to come from.

Resolved at import, like the runner and the auth provider, so a deployment
naming a source that does not exist fails to start rather than refusing every
submission that uses it.
"""

AUTH = get_auth(os.getenv("BIOCHEF_AUTH", NoAuth.name))
"""Who may ask this service to run something.

Resolved at import so a deployment naming a provider it does not have, or asking
for bearer without a token, fails to start rather than accepting work.
"""

# Added last, so it is OUTERMOST and runs before the body limit -- and therefore
# before any of the body is accepted. An anonymous caller should not be able to
# make this service buffer half a gigabyte before being told no (#10).
app.add_middleware(AuthenticationMiddleware, provider=AUTH)

CORS_ORIGINS = get_cors_origins()
"""Browser origins allowed to call this service; empty means no CORS headers."""

# Added after authentication, so it is the OUTERMOST layer. A browser's
# preflight carries no Authorization header, so beneath authentication it would
# be refused with 401 and the real request never sent. Outermost, it answers the
# preflight itself, and it also adds its headers to a 401 the layer below writes
# -- otherwise the page could not even read why it was refused.
if CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, **middleware_options(CORS_ORIGINS))


@app.exception_handler(UnsafeName)
async def unusable_name(request, exc):
    """A bad name is the client's mistake, so say so rather than returning 500."""
    return JSONResponse(status_code=400, content={"detail": f"unusable file name: {exc}"})


@app.exception_handler(audit.AuditError)
async def audit_failure(request, exc):
    """Report that the requested state change could not be audited."""
    return JSONResponse(
        status_code=500,
        content={"detail": {"error": "audit_error", "message": str(exc)}},
    )


@app.exception_handler(ToolIntegrityError)
async def tool_integrity(request, exc):
    """502, because the failure is upstream and not the client's doing.

    Unhandled, this surfaced as a bare "Internal Server Error" -- accurate about
    nothing. Nothing was leaked, but nothing was said either, and an operator
    reading a 500 has no reason to look at the registry.

    The detail is the exception's own message, which names the artifact and the
    two digests and says explicitly that a tag moving mid-pull looks the same
    from here. It carries no local paths.
    """
    return JSONResponse(
        status_code=502,
        content={"detail": {"error": "tool_integrity", "message": str(exc)}},
    )


@app.exception_handler(SignatureError)
@app.exception_handler(EvidenceVerificationError)
async def artifact_verification(request, exc):
    """Refuse an artifact that does not satisfy the local execution policy."""
    return JSONResponse(
        status_code=403,
        content={
            "detail": {
                "error": "artifact_verification",
                "message": str(exc),
            }
        },
    )


RUN_ROOT = os.getenv("BIOCHEF_RUN_ROOT") or None
RUN_TIMEOUT_S = int(os.getenv("BIOCHEF_RUN_TIMEOUT", "900"))
KEEP_WORKSPACE = os.getenv("BIOCHEF_KEEP_WORKSPACE", "false").lower() == "true"


RUNNER = get_runner(os.getenv("BIOCHEF_RUNNER", SubprocessRunner.name))
"""How this deployment executes a workflow.

Resolved at import so a deployment that names a runner it does not have fails to
start, rather than accepting work and failing every submission.
"""


def run_snakemake(ws, timeout_s=RUN_TIMEOUT_S, on_start=None, on_finish=None,
                  on_line=None):
    """Execute the workflow with the configured runner.

    Kept as a function, rather than calling RUNNER.run at the call site, so that
    the timeout default lives in one place and the handler does not have to know
    which provider it got.
    """
    return RUNNER.run(ws, timeout_s, on_start=on_start, on_finish=on_finish,
                      on_line=on_line)


class BiochefWorkflow(BaseModel):
    nodes: list
    edges: list


def perform_run(biochef_workflow: str, inputs, progress=None, on_start=None,
                on_finish=None, on_logs=None, cancel_requested=None,
                on_progress=None, on_outputs=None, retain=None,
                on_manifest=None, run_id=None, sources=None):
    """One run, start to finish, given its inputs already resolved.

    Split out of the handler so the synchronous endpoint and the asynchronous one
    execute the same code rather than two copies that drift.

    `inputs` is a list of (source, name, spec). The spec is whatever that source
    needs -- bytes for an upload, a path for localpath -- and uploads arrive
    already read because the asynchronous path has to consume them while the
    request is still open; by the time the work runs there is no request left to
    read from.

    Synchronous on purpose: every step here blocks, and both callers hand it to a
    worker thread. `progress` is called with each RunState as it is entered, and
    is None for the synchronous path, which has nowhere to report it.
    """
    def report(state):
        if progress is not None:
            progress(state)

    report(RunState.INITIALIZING)

    # Parsed and shape-checked in one place, and before anything is created, so
    # a malformed document is a 400 from here rather than a KeyError further in
    # -- which /convert answered as 500 and /runs recorded as SYSTEM_ERROR,
    # taking the blame for what the caller sent (#86).
    #
    # Ahead of make_workspace so a refused submission leaves nothing behind: it
    # was briefly below, and every malformed document made a run directory and
    # then removed it, for a run that never was.
    workflow_dict = read_workflow_document(biochef_workflow)

    ws = new_workspace(run_id)
    try:
        try:
            workflow = through_intermediate(
                parse_biochef_workflow(workflow_dict),
                os.path.join(ws.path, INTERMEDIATE_FILENAME),
            )
        except WorkflowInputError as invalid:
            raise HTTPException(status_code=400, detail=str(invalid)) from invalid

        # The tools go in first, so that an upload named after a binary is
        # refused by O_EXCL rather than quietly replacing what will be executed.
        materialise_tools(workflow, ws)

        # Save uploaded files, against the set the workflow says it needs.
        #
        # The name is checked for shape -- starlette passes the multipart
        # filename through verbatim -- and then for whether this run has any
        # business receiving it. The second gate is what stops an upload
        # occupying a slot the run means to produce: snakemake sees the output
        # already present and up to date, skips the rule that would have made
        # it, and the client's bytes are returned as that tool's output. The
        # tool never ran, and nothing in the response says so.
        #
        # O_EXCL cannot catch that on its own, because at upload time the
        # output does not exist yet.
        expected = expected_uploads(workflow)
        seen = set()
        for source_name, filename, spec in inputs:
            name = check_name(filename)
            if name not in expected:
                raise HTTPException(
                    status_code=400,
                    detail=f"input {name!r} is not an input of this workflow; "
                           f"it expects {sorted(expected)}",
                )
            # Which names are legitimate is settled here, against the workflow,
            # before any provider is asked. A source deciding its own
            # destination is how a fetch becomes a write to somewhere else.
            # A node's run brings its own sources (node/request_path.py), which
            # the open /runs API never offers.
            permitted = sources if sources is not None else SOURCES
            source = permitted.get(source_name)
            if source is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"input {name!r} names source {source_name!r}, which "
                           f"this deployment does not permit; it allows "
                           f"{sorted(permitted)}",
                )
            try:
                source.fetch(ws, name, spec)
            except FileExistsError:
                raise HTTPException(
                    status_code=400,
                    detail=f"input {name!r} was supplied twice, or shadows a "
                           f"file this run already created",
                )
            except DataSourceError as failure:
                raise HTTPException(status_code=400, detail=str(failure))
            seen.add(name)

        if expected - seen:
            raise HTTPException(
                status_code=400,
                detail=f"missing inputs: {sorted(expected - seen)}",
            )

        # The runner may need lines of its own at the top -- a container
        # directive, for the provider that runs each step in one. Asking the
        # runner keeps the emitter from having to know how the workflow will be
        # executed.
        step_logs = (make_step_log_names(len(workflow.nodes))
                     if on_logs is not None else None)
        snakemake = RUNNER.snakefile_preamble() + convert_to_snakemake(
            workflow, step_logs=step_logs)
        # Same mapping as the upload loop. An upload named "Snakefile" -- or,
        # on a case-insensitive filesystem, "SNAKEFILE" -- occupies this slot
        # first, and O_EXCL then refuses the generated write. That is the right
        # refusal, but without this it surfaced as an unhandled 500 for what is
        # a bad request.
        try:
            ws.write_bytes("Snakefile", snakemake.encode())
        except FileExistsError:
            raise HTTPException(
                status_code=400,
                detail="an upload occupies a name this run needs: 'Snakefile'",
            )

        if cancel_requested is not None and cancel_requested():
            return None

        # Input deliveries are recorded in the manifest, so that a run can be reproduced
        manifest_will_be_kept = on_manifest is not None or KEEP_WORKSPACE
        input_identities = (
            provenance._identities(ws, sorted(expected))
            if manifest_will_be_kept else {}
        )

        if cancel_requested is not None and cancel_requested():
            return None

        started_at = datetime.now(timezone.utc).isoformat()

        def record_manifest(code, catalogue):
            """Write the manifest, if there is anywhere for it to be read.

            Skipped when there is not, and that is not laziness: building it
            digests every input and output, a second full read of each. The
            synchronous path deletes its workspace on the way out and has no
            run to attach a manifest to, so a manifest written there could
            never be read.
            """
            if not manifest_will_be_kept:
                return
            document = provenance.build(
                run_id=run_id,
                workflow_document=workflow_dict,
                workflow=workflow,
                ws=ws,
                inputs=input_identities,
                outputs=catalogue,
                bundles={node.id: node.provenance for node in workflow.nodes},
                exit_code=code,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc).isoformat(),
                runner=RUNNER.describe(),
                image=getattr(RUNNER, "image", None),
            )
            provenance.write(ws, document)
            if on_manifest is not None:
                on_manifest(document)

        report(RunState.RUNNING)

        # Built here because this is where the workflow's nodes are known, and
        # fed from the reader threads as snakemake announces each job. Every
        # node starts PENDING, which is what snakemake implies by saying nothing
        # about a job until it starts it.
        tracker = Progress([node.id for node in workflow.nodes], rule_name_for)
        if on_progress is not None:
            on_progress(tracker.snapshot())

        # Accumulated as it arrives so the logs can be read DURING a run, not
        # only once the process has exited. Flushed in batches: a lock per line
        # was the objection to this, and a lock twice a second is not.
        node_ids = [node.id for node in workflow.nodes]
        # A live flush passes 0 for the exit code and no node logs, and both are
        # deliberate. The run has not exited, so there is no code -- and 0 is the
        # value that tells the recorder NOT to parse snakemake-style error
        # headings out of the stream, which is right while the run is still
        # going: a successful tool can print something that looks like one. The
        # per-rule files are read once when the process exits rather than on
        # every flush twice a second, so a client polling mid-run sees run-wide
        # output as it arrives and node logs when it finishes.
        #
        # This lambda was not a conflict. It called a three-argument on_logs,
        # which stopped existing when per-node logs made it five, and nothing
        # would have reported that until a live flush actually fired.
        live = LiveLog(
            on_flush=None if on_logs is None
            else (lambda partial_out, partial_err:
                  on_logs(0, partial_out, partial_err, node_ids, {})))

        def observe(stream, line):
            live.add(stream, line)
            # Only stderr drives progress. snakemake announces jobs there, and
            # observing stdout as well let a tool's own output move the bars.
            if stream == "stderr" and tracker.observe(line) \
                    and on_progress is not None:
                on_progress(tracker.snapshot())

        # Wired when either is wanted, since both are fed from the same lines --
        # not only when progress is, which would have silenced the live log.
        wants_lines = on_progress is not None or on_logs is not None
        try:
            live.start()
            code, out, err = run_snakemake(
                ws, on_start=on_start, on_finish=on_finish,
                on_line=observe if wants_lines else None)
        finally:
            # Always. The ticker is a thread per run, and a run that raised on
            # its way out would otherwise leave one behind for every attempt.
            live.close()

        # The authoritative record, from the runner's own retained tails, and
        # recorded before the failure path raises -- a failed run is exactly the
        # one whose output someone needs. It replaces whatever the live flushes
        # left, so a batch still in the buffer when the process exited costs
        # nothing, and this is where the per-rule files are read.
        if on_logs is not None:
            on_logs(code, out, err, node_ids,
                    read_node_logs(ws, node_ids, step_logs))

        if code != 0:
            # Before raising. E5 asks for a manifest recording exit codes, and
            # the run whose exit code matters most is the one that failed --
            # which was the only kind that did not get one. Outputs that were
            # never produced are recorded as absent rather than omitted.
            expected_outputs = {
                node.id: {
                    output_name.split("-")[-1]: output.file
                    for output_name, output in node.outputs.items()
                }
                for node in workflow.nodes
            }
            record_manifest(code, expected_outputs)
            raise HTTPException(
                status_code=500,
                detail={"error": "execution_failed", "exit_code": code,
                        "stderr_tail": err[-2000:]},
            )

        # Collect results: all data is base64-encoded. Read through the
        # workspace so a tool that replaced its own output with a symlink cannot
        # have the target's contents returned to the client (#41).
        #
        # Whole, and encoded, because that is the response contract the editor
        # speaks. It is also why an output larger than memory cannot come back
        # this way, and why /runs/{id}/outputs/... exists to stream instead.
        results = {}
        catalogue = {}
        for node in workflow.nodes:
            if node.id not in results:
                results[node.id] = {}
                catalogue[node.id] = {}

            for output_name, output in node.outputs.items():
                handle_name = output_name.split("-")[-1]

                # Regular files only, opened without waiting: a tool decides
                # what its outputs are, and one that is not a regular file ends
                # the run with the reason rather than holding it.
                with ws.open_read(output.file, regular_only=True) as file:
                    raw = file.read()
                    encoded = base64.b64encode(raw).decode("ascii")

                results[node.id][handle_name] = encoded
                # What the streaming endpoint serves: the file inside the
                # workspace, never a path the client supplies.
                catalogue[node.id][handle_name] = output.file

        if on_outputs is not None:
            on_outputs(catalogue)

        # After the outputs exist and before the workspace is released,
        # because it records the digest of every one of them (#18).
        record_manifest(code, catalogue)

        return results
    finally:
        # The process was never moved, so there is no global state to restore --
        # only a directory to remove.
        #
        # Kept, if this run's outputs are to remain fetchable. Streaming an
        # output means not having read it into the response, so the file has to
        # still be here when the client asks -- and the alternative, copying
        # everything somewhere on completion, is the same bytes moved twice for
        # no gain. Retention is bounded by time and by count; when it declines,
        # or is switched off, the workspace goes now as it always did.
        #
        # The two keeping branches differ, and the difference is not tidiable.
        # KEEP_WORKSPACE leaves the files for an operator to look at and nothing
        # will read them through this object again, so the descriptor is
        # released. A RETAINED workspace is still live: retention holds this
        # object, and the streaming endpoint reads outputs through its
        # descriptor rather than by path -- which is what keeps a replaced
        # symlink from redirecting the read (#41). Closing it leaves the files
        # on disk and the reader unable to open them; the branch's own tests
        # fail with "output 'out' of 'tool-1' is not there" when it is closed
        # here, which is how this comment came to exist.
        if KEEP_WORKSPACE:
            # Left for an operator to look at, so not for a node to remove later.
            ws.close()
            if WORKSPACES is not None:
                WORKSPACES.forget(ws.path)
        elif retain is not None and retain(ws):
            pass
        else:
            ws.cleanup()


@app.post("/convert")
async def convert(
    biochef_workflow: str = Form(...),
    files: List[UploadFile] = File(...)
):
    """The editor's synchronous contract, sharing the execution limit.

    Kept as it was because it is the contract the editor speaks today. /runs is
    the same work without the wait.
    """
    async with _slots():
        # The spooled file itself, not its contents. Starlette has already
        # written anything over a megabyte to disk; reading it back with
        # await f.read() would undo that and put the whole input in memory.
        inputs = [("spooled", f.filename, f.file) for f in files]
        try:
            return await run_in_threadpool(perform_run, biochef_workflow, inputs)
        except node_workspaces.NotRecorded as refused:
            # On a node: the reason, as /runs gives it, rather than a bare 500.
            raise HTTPException(status_code=503, detail={
                "error": "system_error", "message": str(refused)}) from None


MAX_CONCURRENT_RUNS = int(os.getenv("BIOCHEF_MAX_CONCURRENT_RUNS", "4"))
"""How many /runs and /convert workflows may execute at once.

Without a bound, a burst of submissions became a burst of snakemake processes:
anyio's default thread limiter is 40, so forty tools could be running at once on
a machine sized for rather fewer, each with its own workspace on the same disk.
Accepting work is cheap; doing it is not, and the two need separating.

Runs beyond the limit wait in QUEUED, which is what that state is for -- WES
means "accepted, not yet started" by it, and a client polling sees exactly that.
"""
if MAX_CONCURRENT_RUNS < 1:
    raise ValueError("BIOCHEF_MAX_CONCURRENT_RUNS must be positive")

_slots_by_loop = weakref.WeakKeyDictionary()
_occupied_by_loop = weakref.WeakKeyDictionary()


def _slots():
    """The semaphore for whichever event loop is running.

    Not one module-level Semaphore. asyncio locks bind themselves to a loop the
    first time a waiter is created -- so a single shared one works until it is
    contended, and from then on any use from a different loop raises
    "is bound to a different event loop".

      loop 1 with contention: ok
      loop 2 with contention: RuntimeError: <Semaphore [locked]> is bound to a
                              different event loop

    A server runs one loop, so this would not have bitten in production. It
    would have bitten in tests, which build a fresh loop per TestClient -- and
    only did not because the test that forces contention substitutes its own
    semaphore. A bound that breaks the moment someone tests it properly is not
    much of a bound.

    Weakly keyed, so a finished loop takes its semaphore with it.

    It also counts how many slots are held, because /capacity has to report
    that and a Semaphore's own count is private. Counting run states instead
    would be wrong: /convert holds a slot for the whole of a synchronous
    conversion without ever creating a run record, so an agent with every slot
    busy converting would report itself entirely free -- which is the exact
    mistake /capacity exists to stop a hub making.

    Decremented in a finally, so a cancelled or failed request gives its slot
    back in the count as well as in the semaphore. The two are released
    together or the number drifts until a restart.
    """
    loop = asyncio.get_running_loop()
    semaphore = _slots_by_loop.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_RUNS)
        _slots_by_loop[loop] = semaphore
    return _holding(loop, semaphore)


@contextlib.asynccontextmanager
async def _holding(loop, semaphore):
    """Hold a slot, and be counted while holding it."""
    async with semaphore:
        _occupied_by_loop[loop] = _occupied_by_loop.get(loop, 0) + 1
        try:
            yield
        finally:
            _occupied_by_loop[loop] = _occupied_by_loop.get(loop, 1) - 1


def slots_busy() -> int:
    """Slots held right now on the running loop, by either route.

    Clamped, because a number outside the bounds would be reported as fact. If
    the count ever drifts, a wrong free count is the one thing this endpoint
    must not produce.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return 0
    return max(0, min(MAX_CONCURRENT_RUNS, _occupied_by_loop.get(loop, 0)))

_running = set()
"""Strong references to the tasks in flight.

asyncio.create_task returns a task the caller is expected to keep. The event
loop holds only a WEAK reference, so a task nobody else refers to can be
garbage collected part-way through -- documented CPython behaviour, and a
particularly unpleasant one here, because the run would simply stop, stay
non-terminal, and be polled forever by a client waiting for an answer that is
never coming.
"""

RETAINED = Retained()
"""Workspaces kept so their outputs can be streamed.

Bounded by time and by count, because "stop deleting" is how a service fills a
disk. Disabled by setting either bound to zero, which restores the old behaviour
of removing a workspace the moment its run ends.
"""

MIRROR = None

WORKSPACES = None
"""On a node, what records each directory this process makes (node/workspaces.py)."""

NODE_STARTED_AT = None
"""When this process started, on a node. A recorded directory older than this, that
no run names, was left behind by an earlier one."""
"""On a node, what copies runs into the database."""

NODE_TICK_SECONDS = 5

RUNS = RunStore()
"""Runs this process is aware of.

In memory, so nothing survives a restart and nothing is shared between replicas.
Both are real limits rather than oversights, and both are why a persistent store
is its own piece of work.
"""


async def _execute(run_id: str, biochef_workflow: str, inputs, sources=None):
    """Do the run, and record how it ended.

    Every path out of here reaches a terminal state. A run stuck in RUNNING
    because something raised on the way to recording a failure would be worse
    than a run that failed: a client polling it would wait forever.
    """
    def progress(state):
        _advance(run_id, state)

    def started(pgid):
        if RUNS.attach(run_id, pgid):
            # Cancellation may have arrived while the runner was starting.
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def finished():
        RUNS.detach(run_id)

    def step_progress(step_status):
        # Named apart from `progress` above, which reports RUN state rather
        # than per-step state. Two callbacks, two vocabularies.
        RUNS.record_progress(run_id, step_status)

    def outputs(catalogue):
        RUNS.record_outputs(run_id, catalogue)

    def manifest(document):
        RUNS.record_manifest(run_id, document)

    def retain(ws):
        run = RUNS.get(run_id)
        kept = RETAINED.keep(run_id, ws, hold=run.request_id is not None)
        if kept and MIRROR is not None:
            MIRROR.workspace_kept(run_id, ws, run.manifest, run.output_files)
        return kept

    def logs(exit_code, stdout, stderr, node_ids, node_logs):
        # Attributed here, where the emitter is already imported, so the run
        # store does not have to reach for it.
        # A successful tool can print a Snakemake-looking error heading. Only
        # parse a failed workflow, and only from the retained stderr tail.
        steps = (failing_steps(clamp(stderr), node_ids, rule_name_for)
                 if exit_code != 0 else {})
        RUNS.record_logs(run_id, stdout, stderr, steps, node_logs,
                         exit_code=exit_code)

    try:
        # Waits here while the service is busy, and the run stays QUEUED until a
        # slot frees. Acquiring before anything else means a queued run has not
        # yet made a workspace or pulled a tool.
        async with _slots():
            # What /capacity counts as in flight. Held for as long as the slot
            # is, and no longer, so a run cancelled while it waited never
            # counts and one that has just been given its slot already does.
            RUNS.hold_slot(run_id, True)
            try:
                # Asked for while queued, and never started. Nothing was
                # executed, so there is nothing to kill -- only a state to
                # settle.
                if RUNS.get(run_id).state is RunState.CANCELING:
                    _advance(run_id, RunState.CANCELED)
                    return
                results = await run_in_threadpool(
                    perform_run, biochef_workflow, inputs, progress, started,
                    finished, logs,
                    cancel_requested=lambda: _was_cancelled(run_id),
                    on_progress=step_progress, on_outputs=outputs,
                    retain=retain, on_manifest=manifest, run_id=run_id,
                    sources=sources)
            finally:
                RUNS.hold_slot(run_id, False)
    except HTTPException as refusal:
        if _was_cancelled(run_id):
            _advance(run_id, RunState.CANCELED)
            return
        # The run failed for a reason attributable to what was submitted or to
        # the tools it named -- a bad workflow, a missing input, a tool exiting
        # non-zero. WES calls that EXECUTOR_ERROR.
        _advance(run_id, RunState.EXECUTOR_ERROR, error=refusal.detail)
    except Exception as failure:                     # noqa: BLE001
        if _was_cancelled(run_id):
            _advance(run_id, RunState.CANCELED)
            return
        # Anything else is us, not the submission. SYSTEM_ERROR says so rather
        # than blaming the workflow for a defect in this service.
        _advance(run_id, RunState.SYSTEM_ERROR,
                 error={"error": "system_error", "message": str(failure)})
    else:
        if _was_cancelled(run_id):
            # The kill lost the race and the work finished anyway. It was still
            # asked to stop, and saying COMPLETE would hand back outputs the
            # caller has said they do not want.
            _advance(run_id, RunState.CANCELED)
            return
        _advance(run_id, RunState.COMPLETE, outputs=results)
    finally:
        # Release canceled files after the worker has recorded its diagnostics.
        try:
            if RUNS.get(run_id).state is RunState.CANCELED:
                RETAINED.release(run_id)
        except UnknownRun:
            pass

        # Clean staging files even when source fetching never started.
        for source, _, path in inputs:
            if source == "handedover":
                try:
                    os.unlink(path)
                except OSError:
                    pass


def _was_cancelled(run_id) -> bool:
    try:
        return RUNS.get(run_id).state is RunState.CANCELING
    except UnknownRun:
        return False


def _advance(run_id, state, **detail):
    """Record a transition, tolerating one that is no longer legal.

    A cancellation can arrive after the worker checks the state but before it
    records a terminal result. In that case the worker must settle CANCELING,
    not leave it there forever.
    """
    try:
        RUNS.advance(run_id, state, **detail)
    except audit.AuditError:
        logger.exception("could not audit transition for run %s", run_id)
        if state not in (RunState.COMPLETE, RunState.EXECUTOR_ERROR,
                         RunState.SYSTEM_ERROR, RunState.CANCELED):
            raise
    except IllegalTransition:
        if state in (RunState.COMPLETE, RunState.EXECUTOR_ERROR,
                     RunState.SYSTEM_ERROR) and _was_cancelled(run_id):
            _advance(run_id, RunState.CANCELED)
    except UnknownRun:
        pass


def _admit_run(request):
    # Whatever the authentication provider knew about the caller, which for the
    # bearer provider is nothing. Recorded as None rather than as a guess: the
    # audit trail says which provider authorised the request, so "we do not know
    # who" reads as a fact about the deployment and not as a hole in the log.
    state = getattr(request, "scope", {}).get("state") or {}

    # Admission first, and the upload read only after it. Master added this
    # refusal so a submission the agent is about to turn away is never read, and
    # a test pins it -- spooling first would write every byte of it to disk.
    try:
        if RETAINED.full:
            # Every slot holds outputs that are waiting for egress, and those
            # are never evicted, so another run would have nowhere to keep its own.
            raise RunCapacityError("every retained slot is waiting for egress")
        return RUNS.create(caller=state.get("caller"),
                           authenticated_by=state.get("authenticated_by"))
    except RunCapacityError:
        raise HTTPException(
            status_code=503, detail="agent run capacity reached; retry later",
            headers={"Retry-After": "1"},
        ) from None


@app.post("/runs", status_code=202, responses={
    503: {"description": "Agent capacity reached; retry later"},
})
async def submit_run(
    request: Request,
    biochef_workflow: str = Form(...),
    files: List[UploadFile] = File(...)
):
    """Accept a workflow and answer immediately with something to poll.

    The uploads are read here, while the request is still open. By the time the
    work runs there is no request left to read them from -- which is the whole
    difference between this and /convert, and the reason it cannot simply call
    the same handler in the background.
    """
    run = _admit_run(request)
    inputs = []
    try:
        # Read to disk here rather than kept as the request's own spooled file.
        # The request is over long before the work starts, and starlette closes
        # what it spooled when it ends -- so the asynchronous path has to take
        # ownership of the bytes while it still can, without holding them in
        # memory.
        for f in files:
            spooled = tempfile.NamedTemporaryFile(delete=False)
            # Recorded before it is written, not after: a failure part way
            # through the copy would otherwise leave a file nothing knows the
            # name of, and the cleanup below could not reach it.
            inputs.append(("handedover", f.filename, spooled.name))
            try:
                while True:
                    chunk = await f.read(1024 * 1024)
                    if not chunk:
                        break
                    spooled.write(chunk)
            finally:
                spooled.close()
        task = asyncio.create_task(_execute(run.run_id, biochef_workflow, inputs))
    except BaseException:
        # The handedover source deletes each file once the workspace has it, on
        # every path -- but nothing has reached it yet, so these are ours. A
        # refused submission would otherwise leave one temporary file per input
        # behind, on a service built for large ones.
        for _, _, path in inputs:
            try:
                os.unlink(path)
            except OSError:
                pass
        RUNS.discard(run.run_id)
        raise
    # Held until it finishes, then dropped. See _running above: without this the
    # task can be collected mid-run and the run never reaches a terminal state.
    _running.add(task)
    task.add_done_callback(_running.discard)
    return run.as_dict()


@app.get("/runs/{run_id}")
async def get_run(run_id: str):
    """Where a run has got to, and its outputs once it is COMPLETE."""
    try:
        return RUNS.get(run_id).as_dict()
    except UnknownRun:
        raise HTTPException(
            status_code=404,
            detail=f"no run {run_id!r}; it never existed, or it finished long "
                   f"enough ago to have been forgotten",
        )


def cancel_from_store(run_id):
    """A cancellation asked for on the page. Only this process can carry it out."""
    try:
        run = RUNS.get(run_id)
    except UnknownRun:
        return
    if run.state in TERMINAL:
        return
    try:
        RUNS.advance(run_id, RunState.CANCELING)
    except IllegalTransition:
        return
    pgid = run.pgid
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass


class _NodeLoop:
    """Runs NodeWorker.tick every few seconds on a thread of its own."""

    def __init__(self, worker, interval=NODE_TICK_SECONDS):
        self._worker = worker
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.wait(self._interval):
            try:
                self._worker.tick()
            except Exception:                        # noqa: BLE001
                logger.exception("the node worker failed; trying again")

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=self._interval + 1)


def retention_keep_seconds():
    return retention.KEEP_OUTPUTS_SECONDS


EVENT_NETWORK_CHECK = "node.runner.network_check"
EVENT_LIMITS_CHECK = "node.runner.limits_check"
EVENT_ISOLATION_NOT_REQUIRED = "node.runner.isolation_not_required"


def record_isolation_choice():
    """At start, put a deployment that turned the isolation rule off on the record.

    BIOCHEF_REQUIRE_NETWORK_ISOLATION is on unless set to false, so this is
    always someone's explicit choice, and the trail says which runner it let in.
    """
    if require_network_isolation():
        return None
    return audit.record(EVENT_ISOLATION_NOT_REQUIRED, runner=RUNNER.name,
                        network=RUNNER.guarantees["network"],
                        setting="BIOCHEF_REQUIRE_NETWORK_ISOLATION=false")


class RunRootMissing(RuntimeError):
    """A node was started without a directory of its own for its runs."""


def require_run_root():
    """On a node, refuse to start unless BIOCHEF_RUN_ROOT is a directory that exists.

    Without it a run's directory is made in the system's shared temporary
    directory, where nothing looks for what a restart leaves behind. Checked
    before anything else at start, so a node that is refused writes nothing and
    makes no directory. The agent does not create it. An agent that is not a
    node starts without it.
    """
    if node_runtime.mode() is None:
        return
    if not RUN_ROOT or not os.path.isdir(RUN_ROOT):
        raise RunRootMissing(
            f"BIOCHEF_RUN_ROOT={RUN_ROOT or ''!r} is not a directory that exists, "
            f"and a node does not start without one: its runs' directories are "
            f"made there, and only there is what a restart leaves behind found "
            f"and removed. The agent does not create it. See UPGRADING.md")


class SchemaNotCurrent(RuntimeError):
    """A node was started against a database that is not at the latest migration."""


def require_current_schema():
    """On a node, refuse to start against a database that is not at the latest migration.

    The page and the TES listener already refuse it. Against an older database
    the API process would fail later, with an error from the database that does
    not say what to do. Checked right after BIOCHEF_RUN_ROOT, before anything is
    written to the audit log. An agent that is not a node checks nothing.
    """
    if node_runtime.mode() is None:
        return
    bind = db.engine()
    if not migrate.is_current(bind):
        raise SchemaNotCurrent(
            f"the database schema is not current; run: python -m store migrate. "
            f"It is at {migrate.current(bind) or 'no migration'}, and this agent "
            f"needs {migrate.head()}. See UPGRADING.md")


class NetworkCheckFailed(RuntimeError):
    """The runner says it isolates the network, and a step showed it does not."""


def check_runner_network():
    """Run the runner's network check, record it, and refuse to start on a failure.

    Recorded in the audit trail, and on a node in node_status for the Node
    screen, before the refusal, so that the reason outlives the process.
    """
    made = removed = None
    if WORKSPACES is not None:
        made = lambda path: WORKSPACES.made(path, kind="check")       # noqa: E731
        removed = WORKSPACES.forget
    result = check_network(RUNNER, root=RUN_ROOT, timeout_s=RUN_TIMEOUT_S,
                           made=made, removed=removed)
    if result is None:
        return None
    audit.record(EVENT_NETWORK_CHECK, runner=RUNNER.name, ok=result.ok,
                 detail=result.detail)
    if node_runtime.mode() is not None:
        from store import repo
        with db.writing(db.engine()) as session:
            repo.record_network_check(session, ok=result.ok, detail=result.detail)
    if not result.ok:
        raise NetworkCheckFailed(
            f"BIOCHEF_RUNNER={RUNNER.name} says its steps have no network, and the "
            f"check at start found otherwise: {result.detail}. The agent does not "
            f"start.")
    logger.info("network check: %s", result.detail)
    return result


class LimitsCheckFailed(RuntimeError):
    """The runner says it limits every step, and a step showed it does not."""


def check_runner_limits():
    """Run the runner's limits check, record it, and refuse to start on a failure.

    Recorded as the network check is, in the audit trail and on a node in
    node_status for the Node screen, before the refusal.
    """
    made = removed = None
    if WORKSPACES is not None:
        made = lambda path: WORKSPACES.made(path, kind="check")       # noqa: E731
        removed = WORKSPACES.forget
    result = check_limits(RUNNER, root=RUN_ROOT, timeout_s=RUN_TIMEOUT_S,
                          made=made, removed=removed)
    if result is None:
        return None
    audit.record(EVENT_LIMITS_CHECK, runner=RUNNER.name, ok=result.ok,
                 detail=result.detail)
    if node_runtime.mode() is not None:
        from store import repo
        with db.writing(db.engine()) as session:
            repo.record_limits_check(session, ok=result.ok, detail=result.detail)
    if not result.ok:
        raise LimitsCheckFailed(limits_refusal(RUNNER.name, result.detail))
    logger.info("limits check: %s", result.detail)
    return result


API_LOOP = None
"""The API process's event loop, where a node's runs execute like any other."""


def start_request_run(request_id, workflow, inputs, sources, *, task_id=None, attempt=None):
    """Start the run of an accepted request, from the worker's thread. Returns its id.

    The request, and the task and attempt that brought it, are the run's before its
    first audit event."""
    run = RUNS.create(caller=None, authenticated_by="node", request_id=request_id,
                      task_id=task_id, attempt=attempt)
    # The sources hold no token: an archive fetch asks the vault for one when it
    # stages its file (node/request_path.RequestInputs).
    asyncio.run_coroutine_threadsafe(
        _execute(run.run_id, json.dumps(workflow), inputs, sources=sources), API_LOOP)
    return run.run_id


def _binding_types(bind):
    """The types of the dataset bindings in force and in the config file, for the
    member token mode's start rules (an `sda` binding cannot work in `none`)."""
    from node import datasets as node_datasets
    from store import repo
    with db.reading(bind) as session:
        found = {row.type for row in repo.dataset_bindings(session)}
    path = (os.getenv("BIOCHEF_DATASET_BINDINGS_FILE") or "").strip()
    if path:
        try:
            entries = node_datasets.load_file(path, os.getenv("BIOCHEF_LOCAL_ROOT"))
        except node_datasets.BindingError:
            entries = {}    # refused where the file is synced, with its reason
        found |= {entry.type for entry in entries.values()}
    return tuple(sorted(found))


def prepare_node_workspaces():
    """On a node, record every directory this process makes, from the first one."""
    global WORKSPACES, NODE_STARTED_AT
    if node_runtime.mode() is None:
        return None
    NODE_STARTED_AT = node_workspaces.now()
    WORKSPACES = node_workspaces.Registry(db.engine())
    return WORKSPACES


def new_workspace(run_id=None):
    """A run's directory. On a node, recorded before anything runs in it, or not made."""
    ws = make_workspace(RUN_ROOT)
    if WORKSPACES is not None:
        try:
            WORKSPACES.created(ws, kind="run", run_id=run_id)
        except node_workspaces.NotRecorded:
            ws.cleanup()
            raise
    return ws


def start_node_worker():
    """Everything a node adds. An agent that is not a node starts none of it."""
    global MIRROR
    if node_runtime.mode() is None:
        return None
    bind = db.engine()
    MIRROR = node_runtime.RunMirror(bind)
    RUNS.observer = MIRROR
    registry = WORKSPACES or prepare_node_workspaces()
    with db.writing(bind) as session:
        node_runtime.settle_lost_runs(session)
        node_runtime.rebuild_retention(session, RETAINED, registry.reopen,
                                       retention_keep_seconds())
        left_behind = node_workspaces.find_left_behind(
            session, RUN_ROOT, started_at=NODE_STARTED_AT,
            keep_seconds=retention_keep_seconds(), now=node_workspaces.now())
        if RUN_ROOT:
            # What the Node screen says this start found, until the next one.
            node_workspaces.checked(left_behind)
    # Outside the transaction: under rootful podman this waits on root's helper.
    node_workspaces.finish_left_behind(left_behind, RUNNER, RUN_ROOT)
    keys = node_keys.load()
    node = os.getenv("BIOCHEF_NODE_NAME") or ""
    mode = node_member_token.from_settings(binding_types=_binding_types(bind))
    vault = node_tokens.Vault.from_settings(bind, keys, mode)
    intake = node_intake.Intake.from_settings(bind)
    # LS Login, to read a member's Passport with their token: not in `none`.
    client = None
    if mode == node_member_token.OWN:
        client = vault.client
    elif mode == node_member_token.REQUEST:
        client = node_lslogin.Client.from_settings()
    sda = SdaSource.from_settings() if os.getenv("BIOCHEF_SDA_URL") else None
    paths = RequestPath(bind, keys, node=node, mode=mode, vault=vault, client=client,
                        rems=intake.rems,
                        visa_check=None if mode == node_member_token.NONE
                        else VisaCheck.from_settings(),
                        start=start_request_run, sda=sda,
                        local_root=os.getenv("BIOCHEF_LOCAL_ROOT"),
                        can_start=lambda: RUNS.accepting() and not RETAINED.full)
    coordinator = node_coordinator.Client.from_settings()
    poller = None
    if coordinator is not None:
        poller = node_coordinator.Poller(
            bind, keys, coordinator, node=node,
            agent={"version": AGENT_VERSION or "dev", "profile": "tre", "runner": RUNNER.name,
                   "signing_mode": os.getenv("BIOCHEF_SIGNING_MODE") or "off",
                   "state": "alive"},
            capacity=lambda: {"slots_total": MAX_CONCURRENT_RUNS,
                              "slots_free": MAX_CONCURRENT_RUNS - slots_busy(),
                              "accepting": RUNS.accepting() and not RETAINED.full},
            federation_key=(node_federation.load_key()
                            if os.getenv("BIOCHEF_FEDERATION_KEY") else None))
    worker = node_runtime.NodeWorker(
        bind, cancel=cancel_from_store, retained=RETAINED, keys=keys,
        node=node, run_root=RUN_ROOT, vault=vault, intake=intake, requests=paths,
        poller=poller,
        # Results go to the coordinator, or to a folder without one (tre-simulation).
        coordinator=(node_coordinator.Results(coordinator) if coordinator is not None
                     else node_deliver.FolderCoordinator.from_settings()))
    return _NodeLoop(worker)


@app.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str):
    """Ask a run to stop, and end the processes doing it.

    The path is WES's, so exposing this as a WES endpoint later (F5) does not
    move it.

    Two shapes of run, and they differ. One waiting for a slot has executed
    nothing, so cancelling it is a matter of state: it settles CANCELED when its
    turn comes and it declines to start. One that is running has a process
    group, and that group is ended -- the tool and children that remain in the
    group, exactly as the timeout does it.

    The reply is normally CANCELING while the worker tidies up. It may already
    be CANCELED if the worker finishes before the response; CANCELED is only
    recorded after cleanup.
    """
    try:
        run = RUNS.get(run_id)
    except UnknownRun:
        raise HTTPException(
            status_code=404,
            detail=f"no run {run_id!r}; it never existed, or it finished long "
                   f"enough ago to have been forgotten",
        )

    if run.state in TERMINAL:
        raise HTTPException(
            status_code=409,
            detail={"error": "already_finished", "run_id": run_id,
                    "state": run.state.value,
                    "message": "this run has already ended; there is nothing "
                               "to cancel"},
        )

    try:
        try:
            RUNS.advance(run_id, RunState.CANCELING)
        except IllegalTransition:
            # Someone else asked first, or it ended between the check and here.
            return RUNS.get(run_id).as_dict()
    finally:
        # Kill after an audit failure, but not after the run already finished.
        pgid = run.pgid
        if run.state is RunState.CANCELING and pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                # Already gone -- it finished on its own in the meantime. The
                # worker will settle the state.
                pass

    return RUNS.get(run_id).as_dict()


AGENT_VERSION = os.getenv("BIOCHEF_AGENT_VERSION", "").strip()
"""What this deployment calls itself, for a hub that talks to several.

Empty by default and reported as null rather than invented. A version this
service made up would be worse than none, because a hub routing work would
believe it and act on it. A deployment that wants one sets it, usually to the
commit it was built from.

Stripped, because a value that is only whitespace is a deployment that did not
set one. A CI template substituting an empty variable produces exactly that,
and "   " reported as a version is believed as readily as a real one.
"""

@app.get("/health")
async def health():
    """Up. Nothing else.

    Answers without credentials -- see AuthenticationMiddleware.OPEN -- because
    the thing that probes it is an orchestrator and not a person, and has none
    to offer. An endpoint that demanded a token would turn a mistyped token into
    a healthy service that looks dead and is restarted forever.

    Which is exactly why it says nothing else. Capacity, runner and provider all
    describe this deployment, they live behind authentication in /capacity, and
    putting any of them here would publish them to whatever can reach the port.
    """
    return {"status": "ok"}


@app.head("/health")
async def health_probe():
    """The same answer to a HEAD probe, which several checkers send by default.

    Declared separately rather than as api_route(methods=["GET", "HEAD"]):
    fastapi derives one operation id per route, so a two-method route puts the
    same id on both operations -- and labelled the GET one `..._head` -- which
    collides in any generated client. The contract is exported and checked, so
    that lands in openapi.json.

    fastapi's APIRoute, unlike starlette's Route, does not add HEAD to a GET
    route on its own; without this a HEAD probe gets 405 from a service that is
    up, and 405 reads as unhealthy. A HEAD carries no body back, so this
    withholds nothing the GET does not already say.
    """
    return {"status": "ok"}


@app.get("/capacity")
async def capacity():
    """What this agent is, and how much of it is free.

    For a hub deciding where to send work. Authenticated, because every field
    here describes the deployment rather than merely whether it is up.

    Today the only way to discover saturation is to submit and be refused with
    503, which is finding out after the work went to the wrong site.

    Occupancy is read from the slot semaphore and not from run states, because
    /convert holds a slot for a whole synchronous conversion without creating a
    run record. Counting run states would report an agent with every slot busy
    converting as entirely free. `runs.in_flight` is the asynchronous subset,
    so the gap between it and `slots.busy` is exactly the /convert calls in
    progress.
    """
    counts = RUNS.state_counts()
    busy = slots_busy()
    return {
        "version": AGENT_VERSION or None,
        # The provider the middleware actually enforces with, not a second
        # reading of the environment. A field that says `bearer` while the stack
        # admits anyone is worse than no field.
        "authentication": AUTH.name,
        "runner": RUNNER.name,
        # What a hub routes on. Both routes draw on these.
        "slots": {
            "total": MAX_CONCURRENT_RUNS,
            "busy": busy,
            "free": MAX_CONCURRENT_RUNS - busy,
        },
        "runs": {
            # Runs whose worker holds a slot, as the worker records it. Not
            # read from the states: a run cancelled while queued is CANCELING
            # and holds none. Not the same as slots.busy, which also counts
            # synchronous /convert.
            "in_flight": RUNS.in_flight(),
            # Admitted and waiting for a slot, so not counted as busy: an agent
            # with a queue still has free slots the moment one is released, and
            # a hub told otherwise would route away from a site that is free.
            "queued": counts.get(RunState.QUEUED.value, 0),
            # Whether a submission would be admitted at all, which free slots
            # do not answer: a full set of non-terminal runs refuses with 503
            # even with every slot idle. A hub told only about slots routes
            # work to an agent that will refuse it.
            "accepting": RUNS.accepting(),
            "by_state": counts,
        },
        "retained": {"runs": RUNS.retained(), "cap": MAX_RUNS},
        # Null, not []. The plain API has no catalogue of what a site holds. A
        # node's datasets are its bindings, listed on the data manager's page
        # and not published here, and [] would read as "this site holds none".
        "datasets": None,
    }


@app.get("/runs/{run_id}/logs")
async def get_run_logs(run_id: str):
    """Run-level output and separately captured output from each executed node.

    `stdout` and `stderr` are Snakemake's run-wide streams. `node_logs` has
    stdout and stderr from separate files for each rule that started, including
    a failing tool's actual stderr. Stdout already directed into a declared
    scientific output remains in that output and is not copied into a log.
    `failed_steps` is a diagnostic index of Snakemake-style error headings in the
    run-wide stderr; tools can imitate those headings, so it is not proof of
    failure or a substitute for `node_logs`.

    Run-wide stdout and stderr are updated during execution. Per-node logs are
    recorded after the workflow process exits, before output collection and the
    run's terminal state.
    Each stream's retained per-node tails share BIOCHEF_MAX_LOG_BYTES across
    nodes; log files on disk can grow until the run ends.
    """
    try:
        run = RUNS.get(run_id)
    except UnknownRun:
        raise HTTPException(
            status_code=404,
            detail=f"no run {run_id!r}; it never existed, or it finished long "
                   f"enough ago to have been forgotten",
        )
    return run.logs_as_dict()


@app.get("/runs/{run_id}/outputs/{node_id}/{handle}", responses={
    409: {"description": "Outputs are available only after the run completes"},
})
async def stream_output(run_id: str, node_id: str, handle: str):
    """One output, streamed, without base64 and without holding it in memory.

    The endpoint D2 needs. /convert and /runs still return everything encoded in
    one response, because that is the contract the editor speaks -- but an
    output larger than memory cannot come back that way, and this is how it
    comes back instead.

    A client names a node and a handle, never a path. What those mean is read
    from what the run recorded, so nothing a caller sends decides which file is
    opened, and the file is opened through the workspace -- so a tool that
    replaced its own output with a symlink still cannot have the target's
    contents served (#41).
    """
    try:
        run = RUNS.get(run_id)
    except UnknownRun:
        raise HTTPException(
            status_code=404,
            detail=f"no run {run_id!r}; it never existed, or it finished long "
                   f"enough ago to have been forgotten",
        )

    if run.state is not RunState.COMPLETE:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "outputs_not_available",
                "run_id": run_id,
                "state": run.state.value,
                "message": "outputs are available only after a run completes",
            },
        )

    filename = (run.output_files.get(node_id) or {}).get(handle)
    if filename is None:
        raise HTTPException(
            status_code=404,
            detail=f"run {run_id!r} has no output {handle!r} on node "
                   f"{node_id!r}",
        )

    try:
        handle_in = RETAINED.open_read(run_id, filename)
    except (FileNotFoundError, UnsafeName) as failure:
        raise HTTPException(
            status_code=404,
            detail=f"output {handle!r} of {node_id!r} is not there: {failure}",
        )

    if handle_in is None:
        raise HTTPException(
            status_code=410,
            detail={
                "error": "outputs_expired",
                "run_id": run_id,
                "message": "this run's outputs are no longer on disk. They are "
                           "kept for BIOCHEF_KEEP_OUTPUTS seconds and for the "
                           "most recent BIOCHEF_MAX_RETAINED_RUNS runs.",
            },
        )

    def chunks():
        # Closed by the generator rather than a context manager, because the
        # response outlives this function -- starlette iterates it after the
        # handler has returned.
        try:
            while True:
                chunk = handle_in.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            handle_in.close()

    return StreamingResponse(
        chunks(),
        media_type="application/octet-stream",
        headers={"Content-Disposition":
                 f'attachment; filename="{node_id}-{handle}"'},
    )


# --- the GA4GH WES surface (#24) --------------------------------------------
#
# A mapping, not a second implementation. Every endpoint below reads the same
# RunStore the bespoke API reads, and a run submitted through either is the same
# run -- which is why B1 took the WES RunState vocabulary and put cancel at
# WES's path in the first place.


@app.get(f"{wes.BASE}/service-info")
async def wes_service_info():
    """What this server is, and what it will refuse."""
    return wes.service_info(
        RUNS.state_counts(), auth_provider=AUTH.name, service_version=app.version,
    )


@app.get(f"{wes.BASE}/runs")
async def wes_list_runs(page_size: int = None, page_token: str = None):
    """Every run still held.

    page_size and page_token are accepted and ignored, which service-info says
    under not_implemented. Refusing them would fail conformant clients that send
    a page size by default; pretending to honour them would silently return a
    different set than was asked for.
    """
    return wes.run_list(RUNS.all())


@app.post(f"{wes.BASE}/runs", status_code=200, responses={
    503: {"description": "Agent capacity reached; retry later"},
})
async def wes_run_workflow(
    request: Request,
    workflow_type: str = Form(...),
    workflow_url: str = Form(...),
    workflow_params: str = Form("{}"),
    workflow_type_version: str = Form(""),
    workflow_attachment: List[UploadFile] = File(default=[]),
    tags: str = Form("{}"),
):
    """WES's submission, mapped onto the same machinery as POST /runs.

    Answers 200 with a run_id, which is what WES specifies -- the bespoke
    endpoint answers 202, and the difference is the specification's rather than
    a disagreement about what happened.
    """
    try:
        wes.check_type(workflow_type, workflow_type_version)
    except wes.UnsupportedWorkflow as refusal:
        raise HTTPException(status_code=400, detail=str(refusal))

    try:
        params = json.loads(workflow_params)
    except ValueError:
        raise HTTPException(status_code=400, detail="workflow_params must be a JSON object") from None
    if not isinstance(params, dict):
        raise HTTPException(status_code=400, detail="workflow_params must be a JSON object")
    if params:
        raise HTTPException(
            status_code=400,
            detail="Non-empty workflow_params are not supported; set tool parameters in the workflow JSON",
        )

    run = _admit_run(request)
    attachments = []
    try:
        for f in workflow_attachment:
            spooled = tempfile.NamedTemporaryFile(delete=False)
            attachments.append((f.filename, spooled.name))
            try:
                while True:
                    chunk = await f.read(1024 * 1024)
                    if not chunk:
                        break
                    spooled.write(chunk)
            finally:
                spooled.close()

        try:
            workflow, inputs = wes.select_workflow(workflow_url, attachments)
        except wes.MissingWorkflow as refusal:
            raise HTTPException(status_code=400, detail=str(refusal))

        with open(workflow[1], "r", encoding="utf-8") as handle:
            document = handle.read()
        os.unlink(workflow[1])
        attachments.remove(workflow)
        handed = [("handedover", name, path) for name, path in inputs]
        task = asyncio.create_task(_execute(run.run_id, document, handed))
        attachments.clear()  # Input ownership passes to the worker.
    except BaseException:
        RUNS.discard(run.run_id)
        raise
    finally:
        for _, path in attachments:
            try:
                os.unlink(path)
            except OSError:
                pass

    _running.add(task)
    task.add_done_callback(_running.discard)
    return {"run_id": run.run_id}


@app.get(f"{wes.BASE}/runs/{{run_id}}/status")
async def wes_run_status(run_id: str):
    try:
        return wes.run_status(RUNS.get(run_id))
    except UnknownRun:
        raise HTTPException(status_code=404, detail=f"no run {run_id!r}")


@app.get(f"{wes.BASE}/runs/{{run_id}}")
async def wes_run_log(run_id: str):
    try:
        return wes.run_log(RUNS.get(run_id))
    except UnknownRun:
        raise HTTPException(status_code=404, detail=f"no run {run_id!r}")


@app.post(f"{wes.BASE}/runs/{{run_id}}/cancel")
async def wes_cancel_run(run_id: str):
    """The same cancellation the bespoke endpoint performs, called rather than
    repeated: two implementations of stopping a process group would be two
    things to keep correct, and the second is the one that gets forgotten."""
    await cancel_run(run_id)
    return {"run_id": run_id}


@app.get("/runs/{run_id}/manifest")
async def get_run_manifest(run_id: str):
    """How this run was produced, in enough detail to attempt it again.

    The workflow by digest, each tool by the digests the registry stated for it,
    every input and output by content, the runner and image, and the exit code.

    What it does not claim is that re-execution is guaranteed. A tool that reads
    the clock or the network will not reproduce, and the manifest records what
    was fixed rather than promising that was everything.
    """
    try:
        run = RUNS.get(run_id)
    except UnknownRun:
        raise HTTPException(
            status_code=404,
            detail=f"no run {run_id!r}; it never existed, or it finished long "
                   f"enough ago to have been forgotten",
        )

    if not run.manifest:
        raise HTTPException(
            status_code=404,
            detail=f"run {run_id!r} has no manifest; it did not finish, or it "
                   f"failed before its outputs existed",
        )
    return run.manifest
