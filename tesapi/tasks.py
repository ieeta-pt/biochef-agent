"""A TES task: what is accepted, how it runs, and what it leaves behind.

A task becomes a Snakefile of one rule and runs through the same runner as a
federated step, so it gets that runner's network, filesystem and environment
guarantees and nothing weaker. It runs in a workspace of its own, made from its
inputs; its outputs are copied out of that workspace to where it asked, and the
workspace is removed. It is never given a path of the node's datasets, and never
runs with a setting of the agent's or a credential of the task's own: a task has
no `env`.

The workspace is recorded in the node database before anything is copied into it,
and a task whose workspace cannot be recorded does not start. A listener that
stopped mid-task leaves the workspace and its copies on disk; the next listener
finds them from those records, ends what the lost task left, and removes them
after the usual retention time (workspace_records.py, SPEC.md 6.5 and 14.4).

Accepted, narrower than TES: one executor; `command` is an argument list;
`workdir` is /work or absent; no env, stdin, stdout, stderr, volumes or resources,
because each would either put something of the caller's into the step or ask for
what this node does not promise. Anything not understood is refused rather than
ignored.
"""

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import signal
import stat
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import List, NamedTuple, Optional

from starlette.concurrency import run_in_threadpool

import audit
import lost_steps
import retention
import workspace_records
from tesapi import records
from tesapi.config import MAX_KEPT_TASKS
from tesapi.policy import WORKDIR, Policy, Refused
from workspace import make_workspace

SOURCE = "tes"
"""The `source` of every audit event written here."""

TERMINAL = ("COMPLETE", "EXECUTOR_ERROR", "SYSTEM_ERROR", "CANCELED")
SWEEP_S = 5
"""How often the listener looks for left-behind directories whose time has run out."""
MAX_INLINE = 1024 * 1024
MAX_LOG = 64 * 1024
_TOP = {"name", "description", "tags", "executors", "inputs", "outputs"}
_REFUSED_TOP = {"resources": "resource requests are not honoured by this node",
                "volumes": "volumes would mount parts of the host"}
_EXECUTOR = {"image", "command", "workdir"}
_INPUT = {"url", "content", "path", "type", "name", "description"}
_OUTPUT = {"url", "path", "type", "name", "description"}


class Item(NamedTuple):
    kind: str
    relative: str
    location: Optional[str]
    content: Optional[str]
    url: Optional[str]


class Plan(NamedTuple):
    name: str
    description: str
    tags: dict
    image: str
    command: List[str]
    inputs: List[Item]
    outputs: List[Item]
    submitted: dict


def _text(value, field, limit, empty=True):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise Refused(f"{field} must be text of at most {limit} characters")
    return value


def _kind(value, field):
    if value in (None, "", "FILE"):
        return "FILE"
    if value == "DIRECTORY":
        return "DIRECTORY"
    raise Refused(f"{field}.type must be FILE or DIRECTORY")


def parse(body, policy: Policy) -> Plan:
    """A task body to a plan, or a refusal that says why."""
    if not isinstance(body, dict):
        raise Refused("a task is a JSON object")
    for key, reason in _REFUSED_TOP.items():
        if body.get(key):
            raise Refused(f"{key}: {reason}")
    unknown = sorted(set(body) - _TOP - set(_REFUSED_TOP))
    if unknown:
        raise Refused(f"not understood, and so refused: {', '.join(unknown)}")
    name = _text(body.get("name"), "name", 128)
    description = _text(body.get("description"), "description", 1000)
    tags = body.get("tags") or {}
    if (not isinstance(tags, dict) or len(tags) > 16
            or any(not isinstance(k, str) or not isinstance(v, str)
                   or len(k) > 128 or len(v) > 256 for k, v in tags.items())):
        raise Refused("tags are at most 16 pairs of short text")

    executors = body.get("executors")
    if not isinstance(executors, list) or len(executors) != 1:
        raise Refused("a task has exactly one executor on this node")
    executor = executors[0]
    if not isinstance(executor, dict):
        raise Refused("an executor is an object")
    unknown = sorted(set(executor) - _EXECUTOR)
    if unknown:
        raise Refused(f"executor: not understood, and so refused: {', '.join(unknown)}"
                      f" (env, stdin, stdout, stderr and ignore_error are not accepted)")
    image = policy.image(executor.get("image"))
    command = executor.get("command")
    if (not isinstance(command, list) or not 1 <= len(command) <= 256
            or any(not isinstance(a, str) or len(a) > 8192 or "\x00" in a
                   for a in command)
            or sum(len(a) for a in command) > 65536):
        raise Refused("command is a list of 1 to 256 arguments of text")
    if executor.get("workdir") not in (None, "", WORKDIR):
        raise Refused(f"workdir must be {WORKDIR} or absent")

    inputs = []
    for number, item in enumerate(_list(body.get("inputs"), "inputs"), 1):
        field = f"inputs[{number}]"
        _members(item, _INPUT, field)
        kind = _kind(item.get("type"), field)
        relative = policy.workspace_path(item.get("path"), kind == "DIRECTORY")
        if (item.get("url") is None) == (item.get("content") is None):
            raise Refused(f"{field} needs exactly one of url and content")
        if item.get("content") is not None:
            content = item["content"]
            if (kind != "FILE" or not isinstance(content, str)
                    or len(content.encode()) > MAX_INLINE):
                raise Refused(f"{field}.content is text of at most {MAX_INLINE} bytes, "
                              f"for a FILE")
            inputs.append(Item(kind, relative, None, content, None))
        else:
            location = policy.source(item["url"])
            is_directory = os.path.isdir(location)
            if (kind == "DIRECTORY") != is_directory:
                raise Refused(f"{field}: {location} is "
                              f"{'a directory' if is_directory else 'a file'}, "
                              f"not the {kind} the task says")
            inputs.append(Item(kind, relative, location, None, item["url"]))
    outputs = []
    for number, item in enumerate(_list(body.get("outputs"), "outputs"), 1):
        field = f"outputs[{number}]"
        _members(item, _OUTPUT, field)
        kind = _kind(item.get("type"), field)
        relative = policy.workspace_path(item.get("path"))
        outputs.append(Item(kind, relative, policy.destination(item.get("url")), None,
                            item["url"]))
    for kind, items in (("inputs", inputs), ("outputs", outputs)):
        seen = []
        for item in items:
            for other in seen:
                if (item.relative == other or item.relative.startswith(other + "/")
                        or other.startswith(item.relative + "/")):
                    raise Refused(f"two {kind} overlap at /work/{item.relative}")
            seen.append(item.relative)
    return Plan(name, description, tags, image, command, inputs, outputs, body)


def _list(value, field):
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 64:
        raise Refused(f"{field} is a list of at most 64")
    return value


def _members(item, allowed, field):
    if not isinstance(item, dict):
        raise Refused(f"{field} is an object")
    unknown = sorted(set(item) - allowed)
    if unknown:
        raise Refused(f"{field}: not understood, and so refused: {', '.join(unknown)}")


def snakefile(preamble: str, plan: Plan, workspace: str) -> str:
    """One rule that runs the command, in the workspace, then marks itself done.

    Arguments that start with /work name the workspace, which is where the command
    runs, so they are written as its path. The text is a Python literal, and its
    braces are doubled because Snakemake formats a shell string. ascii() and not
    json.dumps: JSON writes a character beyond U+FFFF as two surrogate escapes,
    which Python reads back as two lone surrogates, and the step then fails.
    """
    def local(argument):
        if argument == WORKDIR or argument.startswith(WORKDIR + "/"):
            return workspace + argument[len(WORKDIR):]
        return argument

    text = shlex.join(local(a) for a in plan.command) + "\ntouch .biochef-done\n"
    literal = ascii(text.replace("{", "{{").replace("}", "}}"))
    return (f"{preamble}\nrule all:\n    input: \".biochef-done\"\n\n"
            f"rule task:\n    output: \".biochef-done\"\n    shell: {literal}\n")


# --------------------------------------------------------------------------
# files in and out of the workspace


class TooBig(Exception):
    pass


class Budget:
    def __init__(self, limit):
        self.left = limit

    def spend(self, size):
        self.left -= size
        if self.left < 0:
            raise TooBig()


def _copy_file(source, destination, budget, mode=0o600):
    # O_NONBLOCK so that a FIFO opens at once and is refused below, rather than
    # waiting for a writer while it holds the task's slot. Reads of a regular file
    # ignore it.
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as origin:
        info = os.fstat(origin.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise Refused(f"{source} is not a regular file", 403)
        budget.spend(info.st_size)
        handle, partial = tempfile.mkstemp(prefix=".tes-", dir=os.path.dirname(destination))
        try:
            with os.fdopen(handle, "wb") as target:
                shutil.copyfileobj(origin, target)
            os.chmod(partial, mode | (0o100 if info.st_mode & 0o100 else 0))
            os.replace(partial, destination)
        except BaseException:
            try:
                os.unlink(partial)
            except OSError:
                pass
            raise


def _copy_tree(source, destination, budget, replace):
    os.makedirs(destination, mode=0o750, exist_ok=True)
    if os.path.islink(destination) or not os.path.isdir(destination):
        raise Refused(f"{destination} is not a directory", 403)
    for top, dirs, files in os.walk(source):
        relative = os.path.relpath(top, source)
        target = destination if relative == "." else os.path.join(destination, relative)
        for name in dirs:
            if not stat.S_ISDIR(os.lstat(os.path.join(top, name)).st_mode):
                raise Refused(f"{os.path.join(top, name)} is a link", 403)
            path = os.path.join(target, name)
            os.makedirs(path, mode=0o750, exist_ok=True)
            if os.path.islink(path):
                raise Refused(f"{path} is a link", 403)
        for name in files:
            origin, path = os.path.join(top, name), os.path.join(target, name)
            if not stat.S_ISREG(os.lstat(origin).st_mode):
                raise Refused(f"{origin} is not a plain file", 403)
            if os.path.lexists(path) and not stat.S_ISREG(os.lstat(path).st_mode):
                raise Refused(f"{path} is not a plain file", 403)
            _copy_file(origin, path, budget)


def stage_in(plan: Plan, workspace: str, budget: Budget):
    for item in plan.inputs:
        target = os.path.join(workspace, item.relative) if item.relative else workspace
        parent = os.path.dirname(target)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if item.content is not None:
            data = item.content.encode()
            budget.spend(len(data))
            with open(target, "xb") as stream:
                stream.write(data)
            os.chmod(target, 0o600)
        elif item.kind == "DIRECTORY":
            _copy_tree(item.location, target, budget, replace=False)
        else:
            _copy_file(item.location, target, budget)


def stage_out(plan: Plan, workspace: str, budget: Budget, policy: Policy):
    """Copy outputs to where the task asked, checking again that it is allowed."""
    sizes = []
    for item in plan.outputs:
        source = os.path.join(workspace, item.relative)
        info = os.lstat(source) if os.path.lexists(source) else None
        if info is None:
            raise Refused(f"the task did not produce /work/{item.relative}", 500)
        destination = policy.destination(item.url)
        if item.kind == "DIRECTORY":
            if not stat.S_ISDIR(info.st_mode):
                raise Refused(f"/work/{item.relative} is not a directory", 500)
            _copy_tree(source, destination, budget, replace=True)
            sizes.append(None)
        else:
            if not stat.S_ISREG(info.st_mode):
                raise Refused(f"/work/{item.relative} is not a regular file", 500)
            if os.path.lexists(destination) and not stat.S_ISREG(
                    os.lstat(destination).st_mode):
                raise Refused(f"{destination} is not a plain file", 403)
            _copy_file(source, destination, budget, mode=0o640)
            sizes.append(info.st_size)
    return sizes


# --------------------------------------------------------------------------
# the tasks the listener knows


def now():
    return datetime.now(timezone.utc).isoformat()


class Task:
    def __init__(self, owner: str, plan: Plan):
        self.id = uuid.uuid4().hex
        self.owner = owner
        self.plan = plan
        self.state = "QUEUED"
        self.created = now()
        self.started = self.ended = None
        self.stdout = self.stderr = ""
        self.exit_code = None
        self.system_logs: List[str] = []
        self.sizes: List[Optional[int]] = []
        self.pgid = None
        self.counted = False
        self.cancel = threading.Event()

    @classmethod
    def from_row(cls, row):
        """A task read back from the database. It has no location to read from: only
        what the caller was told, which is all a finished task is asked for."""
        def items(entries):
            return [Item(e["kind"], e["relative"], None, None, e.get("url"))
                    for e in entries]

        plan = Plan(row.name, row.description, dict(row.tags), row.image,
                    list(row.command), items(row.inputs), items(row.outputs), {})
        found = cls.__new__(cls)
        found.id, found.owner, found.plan = row.id, row.owner, plan
        found.state = row.state
        found.created = records._text(row.created_at)
        found.started, found.ended = records._text(row.started_at), records._text(row.ended_at)
        found.stdout, found.stderr, found.exit_code = row.stdout, row.stderr, row.exit_code
        found.system_logs, found.sizes = list(row.system_logs), list(row.sizes)
        found.pgid, found.counted = None, False
        found.cancel = threading.Event()
        return found

    def view(self, level="BASIC"):
        if level == "MINIMAL":
            return {"id": self.id, "state": self.state}
        body = {"id": self.id, "state": self.state, "name": self.plan.name,
                "description": self.plan.description, "tags": self.plan.tags,
                "creation_time": self.created,
                "executors": [{"image": self.plan.image, "command": self.plan.command,
                               "workdir": WORKDIR}],
                "inputs": [{"url": i.url, "path": f"{WORKDIR}/{i.relative}",
                            "type": i.kind} for i in self.plan.inputs if i.url],
                "outputs": [{"url": o.url, "path": f"{WORKDIR}/{o.relative}",
                             "type": o.kind} for o in self.plan.outputs]}
        if level == "FULL":
            executor_log = {"start_time": self.started, "end_time": self.ended,
                            "stdout": self.stdout, "stderr": self.stderr}
            if self.exit_code is not None:
                executor_log["exit_code"] = self.exit_code
            body["logs"] = [{
                "start_time": self.started, "end_time": self.ended,
                "logs": [executor_log] if self.started else [],
                "outputs": [{"url": o.url, "path": f"{WORKDIR}/{o.relative}",
                             **({"size_bytes": str(size)} if size is not None else {})}
                            for o, size in zip(self.plan.outputs, self.sizes)],
                "system_logs": self.system_logs}]
        return body


class Full(Exception):
    """The queue is full."""


class Lost(Exception):
    """This listener no longer holds the database, and takes no task."""


class Engine:
    """Tasks, their separate queue and their separate slots.

    Not the agent's `_slots()` or its run store: a task never waits for, takes the
    place of, or fills the room of a request the coordinator sent. It is also a
    process of its own, so nothing here can reach one.
    """

    def __init__(self, config, policy: Policy, runner, bind=None):
        self.config = config
        self.policy = policy
        self.runner = runner
        self.bind = bind
        self.holder = uuid.uuid4().hex
        self.lost = False
        self.tasks: "OrderedDict[str, Task]" = OrderedDict()
        self.active = 0
        self._slots = None
        self._lock = threading.Lock()
        self._running = set()
        # Every directory this listener makes is recorded, when there is a database.
        self.registry = (None if bind is None
                         else workspace_records.Registry(bind, noun="task"))
        self.started_at = None
        self.left_behind: List[str] = []
        self._left_ids = {}
        self._beat_started = threading.Event()

    def open(self):
        """Read the tasks back, and end the ones a restart left unfinished.

        A task that was queued or running when the process stopped has nothing left
        to finish: its workspace, its runner and its place in the queue were in the
        process. It is read back as SYSTEM_ERROR and the record says why, so a
        caller who polls it learns that, and not that it is still running.
        """
        if self.bind is None:
            return
        records.check(self.bind)
        took_over = records.acquire(self.bind, self.holder)
        self.audit("tes.lock.acquired",
                   took_over_from=None if took_over is None else {
                       "pid": took_over.pid, "host": took_over.host,
                       "last_heard_from": took_over.heartbeat_at.isoformat()})
        for row in records.load(self.bind, MAX_KEPT_TASKS):
            task = Task.from_row(row)
            if task.state not in TERMINAL:
                was = task.state
                task.system_logs.append(
                    f"the TES listener stopped while this task was {was}; "
                    f"it did not finish and will not be resumed")
                task.state, task.ended = "SYSTEM_ERROR", now()
                records.save(self.bind, task)
                self.audit("tes.task.state", task, state="SYSTEM_ERROR",
                           error="restarted", was=was)
            self.tasks[task.id] = task
        self.started_at = workspace_records.now()
        self.find_left_behind()

    def find_left_behind(self):
        """The directories an earlier listener left, found from its records.

        Each is audited and given the usual retention time from this start. What the
        lost task left is ended later, by finish_left_behind, once the heartbeat
        runs. Every start with a run root writes how many it found, for the Node
        screen. Without one nothing is looked for.
        """
        root = self.config.run_root
        if self.bind is None or not root:
            return
        self._left_ids = {}
        self.left_behind = workspace_records.look_for_left_behind(
            self.bind, root, started_at=self.started_at,
            keep_seconds=retention.KEEP_OUTPUTS_SECONDS,
            kinds=workspace_records.TES_KINDS, source=SOURCE, ids=self._left_ids)

    def finish_left_behind(self):
        """End what each lost task left: its processes, then with this listener's
        runner, its containers.

        Called once the heartbeat has begun, because under podman this can take
        longer than the lease, and outside any transaction.
        """
        paths, self.left_behind = self.left_behind, []
        if paths:
            workspace_records.finish_left_behind(paths, self.runner, self.config.run_root,
                                               source=SOURCE, ids=self._left_ids,
                                               end_processes=lost_steps.end_processes)

    def remove_due(self, now=None):
        """Remove the left-behind directories whose time has run out.

        No transaction is held while a directory is removed, so the heartbeat is
        never held up by it, and a listener that has lost its place removes nothing.
        """
        root = self.config.run_root
        if self.bind is None or not root or self.lost:
            return []
        return workspace_records.remove_due_unlocked(
            self.bind, root, now=now or workspace_records.now(),
            kinds=workspace_records.TES_KINDS, source=SOURCE,
            may_go=lambda: not self.lost)

    async def sweep(self, interval=None):
        """remove_due every SWEEP_S seconds, in a thread, until the place is lost."""
        interval = SWEEP_S if interval is None else interval
        while not self.lost:
            await asyncio.sleep(interval)
            if self.lost:
                return
            try:
                await asyncio.to_thread(self.remove_due)
            except Exception:                        # noqa: BLE001
                # The database or the trail is down for now; the next pass tries again.
                pass

    async def heartbeat_started(self):
        """Return once the heartbeat coroutine has begun."""
        while not self._beat_started.is_set():
            await asyncio.sleep(0)

    async def heartbeat(self, interval=None):
        """Renew the place while the listener runs, and lose it loudly.

        A listener that cannot renew it, because another has it or because the
        database cannot be reached for most of the lease, stops taking tasks and
        cancels the ones it has: after that another listener may end them anyway,
        and what this one wrote down would overwrite what that one did.
        """
        interval = records.BEAT_S if interval is None else interval
        self._beat_started.set()
        last = time.monotonic()
        while True:
            await asyncio.sleep(interval)
            try:
                kept = await asyncio.to_thread(records.beat, self.bind, self.holder)
            except records.RecordError:
                kept = None
            if kept:
                last = time.monotonic()
            elif kept is False or time.monotonic() - last > records.LEASE_S - interval:
                self._lose("another listener holds the database" if kept is False
                           else "the database could not be reached for most of the lease")
                return

    def _lose(self, reason):
        self.lost = True
        try:
            self.audit("tes.lock.lost", reason=reason)
        except audit.AuditError:
            pass
        for task in list(self.tasks.values()):
            if task.state not in TERMINAL:
                self.cancel(task)

    def close(self):
        """Give the place up, so the next listener need not wait for it to expire."""
        if self.bind is not None and not self.lost:
            records.release(self.bind, self.holder)

    def _keep(self, task, strict=True):
        """Write the task down. A task that cannot be written down does not start."""
        if self.bind is None or self.lost:
            return
        try:
            records.save(self.bind, task)
        except records.RecordError:
            if strict:
                raise

    def _semaphore(self):
        if self._slots is None:
            self._slots = asyncio.Semaphore(self.config.max_concurrent)
        return self._slots

    def audit(self, event, task=None, **fields):
        if task is not None:
            fields.setdefault("task_id", task.id)
            fields.setdefault("caller", task.owner)
        audit.record(event, source=SOURCE, **fields)

    def submit(self, owner: str, plan: Plan) -> Task:
        if self.lost:
            raise Lost()
        with self._lock:
            if self.active >= self.config.max_queued + self.config.max_concurrent:
                raise Full()
            task = Task(owner, plan)
            task.counted = True
            self.active += 1
        try:
            self.audit(
                "tes.task.created", task, image=plan.image,
                command_sha256=hashlib.sha256(
                    json.dumps(plan.command).encode()).hexdigest(),
                inputs=[i.url or "inline" for i in plan.inputs],
                outputs=[o.url for o in plan.outputs])
        except audit.AuditError:
            self._release(task)
            raise
        try:
            self._keep(task)
        except records.RecordError:
            self._release(task)
            raise
        with self._lock:
            self.tasks[task.id] = task
            self._prune()
        runner_task = asyncio.get_running_loop().create_task(self._drive(task))
        self._running.add(runner_task)
        runner_task.add_done_callback(self._running.discard)
        return task

    def _release(self, task):
        """Give back the place a task held in the queue and the slots, once."""
        with self._lock:
            if task.counted:
                task.counted = False
                self.active -= 1

    def _prune(self):
        finished = [key for key, task in self.tasks.items() if task.state in TERMINAL]
        dropped = False
        while len(self.tasks) > MAX_KEPT_TASKS and finished:
            self.tasks.pop(finished.pop(0), None)
            dropped = True
        if dropped and self.bind is not None:
            try:
                records.prune(self.bind, MAX_KEPT_TASKS)
            except records.RecordError:
                pass

    def get(self, owner, task_id) -> Optional[Task]:
        task = self.tasks.get(task_id)
        return task if task is not None and task.owner == owner else None

    def list(self, owner, prefix="", state=None):
        return [t for t in reversed(self.tasks.values())
                if t.owner == owner and t.plan.name.startswith(prefix)
                and (not state or t.state == state)]

    def _advance(self, task, state, **fields):
        task.state = state
        if state in TERMINAL:
            task.ended = now()
        failure = None
        try:
            self.audit("tes.task.state", task, state=state, **fields)
        except audit.AuditError as error:
            failure = error
        # Written whether or not the audit trail took the event, so a restart does not
        # read a finished task back as unfinished.
        try:
            self._keep(task)
        except records.RecordError as error:
            failure = failure or error
        if failure is not None and state not in TERMINAL:
            # The run may not go on unrecorded, and may not stay unfinished.
            raise failure

    def cancel(self, task: Task):
        if task.state in TERMINAL or task.state == "CANCELING":
            return task
        task.cancel.set()
        if task.state == "QUEUED":
            self._advance(task, "CANCELED")
            self._release(task)
        else:
            task.state = "CANCELING"
            self._keep(task, strict=False)
            if task.pgid is not None:
                try:
                    os.killpg(task.pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        return task

    async def _drive(self, task):
        try:
            async with self._semaphore():
                if task.cancel.is_set():
                    return
                await run_in_threadpool(self.execute, task)
        except BaseException as failure:            # noqa: BLE001
            if task.state not in TERMINAL:
                task.system_logs.append(f"{type(failure).__name__}: {failure}")
                self._advance(task, "SYSTEM_ERROR")
        finally:
            self._release(task)

    def execute(self, task: Task):
        """One task, start to finish, in a thread. Every way out ends in a state."""
        plan, config = task.plan, self.config
        budget = Budget(config.max_bytes)
        workspace = None
        try:
            self._advance(task, "INITIALIZING")
            workspace = make_workspace(config.run_root or None)
            if self.registry is not None:
                try:
                    self.registry.created(workspace, kind="tes_task", run_id=task.id)
                except workspace_records.NotRecorded as refused:
                    # Nothing is copied into a directory a restart could not find.
                    workspace.cleanup()
                    workspace = None
                    task.system_logs.append(str(refused))
                    self._advance(task, "SYSTEM_ERROR", error=str(refused)[:200])
                    return
            stage_in(plan, workspace.path, budget)
            runner = self.runner.with_image(plan.image)
            body = snakefile(runner.snakefile_preamble(), plan, workspace.path)
            with open(os.path.join(workspace.path, "Snakefile"), "x") as stream:
                stream.write(body)
            if task.cancel.is_set():
                self._advance(task, "CANCELED")
                return
            task.started = now()
            self._advance(task, "RUNNING")
            result = runner.run(workspace, config.timeout_s,
                                on_start=lambda pgid: self._attached(task, pgid),
                                on_finish=lambda: setattr(task, "pgid", None))
            task.stdout, task.stderr = result.stdout[-MAX_LOG:], result.stderr[-MAX_LOG:]
            task.exit_code = result.returncode
            if task.cancel.is_set():
                self._advance(task, "CANCELED")
                return
            if result.returncode != 0:
                self._advance(task, "EXECUTOR_ERROR", exit_code=result.returncode)
                return
            task.sizes = stage_out(plan, workspace.path, budget, self.policy)
            self._advance(task, "COMPLETE", exit_code=0,
                          bytes=config.max_bytes - budget.left)
        except TooBig:
            task.system_logs.append(f"more than {config.max_bytes} bytes in and out")
            self._advance(task, "SYSTEM_ERROR", error="too_big")
        except Refused as refusal:
            task.system_logs.append(refusal.reason)
            self._advance(task, "SYSTEM_ERROR", error=refusal.reason[:200])
        except Exception as failure:                 # noqa: BLE001
            task.system_logs.append(f"{type(failure).__name__}: {failure}")
            self._advance(task, "SYSTEM_ERROR", error=type(failure).__name__)
        finally:
            if workspace is not None:
                try:
                    workspace.cleanup()
                except Exception:                    # noqa: BLE001
                    pass

    def _attached(self, task, pgid):
        task.pgid = pgid
        if task.cancel.is_set():
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
