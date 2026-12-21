"""The coordinator's agent API (biochef-coordinator#7, #9 and #11), polled over mTLS.

The node opens every connection, to the configured coordinator only, over https
with its client certificate and without following redirects. Each tick makes one
poll, fetches what it names and stores it through node/intake.py and
requests.receive, then tells the coordinator what the node decided. No HTTP
happens inside a transaction: a decision is claimed and committed before its POST
(SPEC.md 7.5), and marked posted after, so an undo either runs first or is refused.

Whatever the coordinator sends, the tick goes on: each step is caught and logged
on its own, so a bad answer to one never stops the rest of the node. Answers are
read up to MAX_ANSWER_BYTES, and what they name is checked against the contract's
limits before it is used or stored.

Every task the node holds is listed in each poll, which renews its lease: from
delivery, through its checks and its run, until its result or withheld notice has
left (`barrier_1` while it waits for review or the airlock). A run that ends with
an error or is canceled is reported at once as an event (`failed` with its reason,
or `canceled`). A lease the coordinator says is no longer valid, a `cancel` in
`control`, or a 404 or 409 for a task makes the node let go of that attempt:
it is not answered or listed again, and its run is canceled unless another
attempt of the same request still holds it.
"""

import base64
import hashlib
import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import audit
from node import decisions, federation, intake, keys as node_keys, requests
from node.decisions import canonical
from store import db, repo
from store.errors import Conflict, StaleList, StoreError
from store.states import CANCELLABLE_RUN_STATES, SubjectType

logger = logging.getLogger(__name__)

API = "/api/agent/v1"
API_VERSION = "1"
TIMEOUT = 30
LEAVES = (SubjectType.STUDY_VERSION.value, SubjectType.WORKFLOW_VERSION.value)
"""Decisions posted to /approvals. A request's refusal goes with its task's verdict."""

MAX_ANSWER_BYTES = 8 * 1024 * 1024
"""The most the node reads of any answer. A study version or workflow is far smaller."""

MAX_POLL_SECONDS = 300
"""The longest wait between polls the node accepts from the coordinator. A lease lasts
three intervals, so a coordinator slowing the node down past this would cost it tasks."""

MAX_TASK_ID_CHARS = 128
MAX_ATTEMPT = 1_000

EVENT_DECISION_REFUSED = "node.coordinator.decision_refused"
EVENT_TASK_LOST = "node.coordinator.task_lost"
EVENT_CERTIFICATE_RENEWED = "node.coordinator.certificate_renewed"


class CoordinatorError(Exception):
    """The coordinator could not be reached, or refused a call. Says the path and status."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _lower(headers):
    """Header names in lower case: HTTP's are case-insensitive, a dict's are not."""
    return {str(name).lower(): value for name, value in (headers or {}).items()}


def _tls(ca, certificate, key=None):
    # Without a file of its own, the public authorities this machine trusts.
    context = ssl.create_default_context(cafile=ca)
    context.load_cert_chain(certificate, key)
    return context


class Client:
    """One coordinator, with the node's client certificate.

    A coordinator that answers 403 is asked again with the next certificate, if one
    waits (`python -m node.keys renew`). Once it takes that one, a site list has it,
    and it replaces the current one, with no restart.
    """

    def __init__(self, url, *, files=None, send=None):
        """`files`: the certificate, its key, and the coordinator's authority or None."""
        if not url.startswith("https://"):
            raise ValueError(f"BIOCHEF_COORDINATOR_URL must be https: {url}")
        self.url = url.rstrip("/")
        self._files = files
        self._context = self._shown = None
        if files:
            certificate, key, ca = files
            node_keys.finish_renewal(certificate, key)
            node_keys.check_certificate_key(key)
            self._context = _tls(ca, certificate, key)
            self._shown = node_keys.read_certificate(certificate).sha256
        self._send = send or self._urlopen

    @classmethod
    def from_settings(cls):
        """None when BIOCHEF_COORDINATOR_URL is unset."""
        url = (os.getenv("BIOCHEF_COORDINATOR_URL") or "").strip()
        if not url:
            return None
        names = node_keys.CERTIFICATE_SETTINGS
        cert, key = ((os.getenv(name) or "").strip() for name in names)
        if not (cert and key):
            raise ValueError(f"{' and '.join(names)} are required with BIOCHEF_COORDINATOR_URL")
        ca = (os.getenv("BIOCHEF_COORDINATOR_CA") or "").strip() or None
        return cls(url, files=(cert, key, ca))

    def _opener(self, context=None):
        return urllib.request.build_opener(
            _NoRedirect(), urllib.request.HTTPSHandler(context=context or self._context))

    def _urlopen(self, method, url, headers, data, context=None):
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener(context).open(request, timeout=TIMEOUT) as response:
                return response.status, response.headers, response.read(MAX_ANSWER_BYTES + 1)
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read(MAX_ANSWER_BYTES + 1)

    def _with_another(self, *request):
        """The answer once the coordinator refuses the certificate in use, to another of
        this node's that it takes: the one on disk, when another process replaced it, or
        the next one. None when it takes neither, and then nothing changes."""
        certificate, key, ca = self._files
        following = node_keys.next_path(certificate)
        try:
            for found, files in ((node_keys.read_certificate(certificate), (certificate, key)),
                                 (node_keys.next_certificate(certificate), (following,))):
                if found is None or found.sha256 == self._shown:
                    continue
                context = _tls(ca, *files)
                answer = self._urlopen(*request, context=context)
                if 200 <= answer[0] < 300:
                    break
            else:
                return None
            if files == (following,):
                audit.record(EVENT_CERTIFICATE_RENEWED, certificate=found.sha256,
                             previous=self._shown)
        except (node_keys.NodeKeyError, audit.AuditError, OSError) as failure:
            logger.error("the coordinator refuses this node's certificate, and no other "
                         "could be tried: %s", failure)
            return None
        self._context, self._shown = context, found.sha256
        try:
            node_keys.take_next(certificate, key, found.sha256)
        except (node_keys.NodeKeyError, OSError) as failure:
            # In use all the same. A restart finds it again the same way.
            logger.error("the next certificate is in use, but could not leave %s: %s",
                         following, failure)
        return answer

    def call(self, method, path, body=None, *, raw=None, headers=None, ok=(200, 204)):
        """(status, headers, bytes). CoordinatorError unless the status is in `ok`.

        Header names come back in lower case.
        """
        sent = {"accept": "application/json"} | (headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            sent["content-type"] = "application/json"
        request = (method, self.url + API + path, sent, data)
        try:
            answer = self._send(*request)
            if answer[0] == 403 and self._files:
                answer = self._with_another(*request) or answer
            status, answer_headers, payload = answer
        except OSError as failure:
            # urllib wraps what went wrong, such as a certificate nobody here trusts.
            cause = getattr(failure, "reason", None)
            cause = cause if isinstance(cause, Exception) else failure
            raise CoordinatorError(f"{method} {path}: {type(cause).__name__}") from None
        if len(payload or b"") > MAX_ANSWER_BYTES:
            raise CoordinatorError(f"{method} {path}: the answer is larger than "
                                   f"{MAX_ANSWER_BYTES} bytes", status)
        if status not in ok:
            raise CoordinatorError(f"{method} {path}: {status}", status)
        return status, _lower(answer_headers), payload

    def json(self, method, path, body=None, *, kind=dict):
        """The answer as JSON of the type `kind` (an object by default)."""
        _, _, payload = self.call(method, path, body)
        try:
            document = json.loads(payload)
        except ValueError:
            raise CoordinatorError(f"{method} {path}: not JSON") from None
        if not isinstance(document, kind):
            raise CoordinatorError(f"{method} {path}: not a JSON {kind.__name__}")
        return document


def _poll_seconds():
    raw = (os.getenv("BIOCHEF_COORDINATOR_POLL_SECONDS") or "30").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        raise ValueError("BIOCHEF_COORDINATOR_POLL_SECONDS must be whole seconds") from None


def _quote(text):
    return urllib.parse.quote(str(text), safe="")


def _items(answer, field):
    """The objects listed under `field`; anything else there is skipped and logged."""
    listed = answer.get(field)
    if not isinstance(listed, list):
        if listed is not None:
            logger.warning("poll: %s is not a list", field)
        return []
    objects = [item for item in listed if isinstance(item, dict)]
    if len(objects) != len(listed):
        logger.warning("poll: %d of %s are not objects", len(listed) - len(objects), field)
    return objects


def _task_key(item):
    """(task_id, attempt) of a task, lease or control, or ValueError if out of contract."""
    task_id, attempt = item.get("task_id"), item.get("attempt")
    if not isinstance(task_id, str) or not 0 < len(task_id) <= MAX_TASK_ID_CHARS:
        raise ValueError("task_id is missing or too long")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 0 <= attempt <= MAX_ATTEMPT:
        raise ValueError("attempt is not a whole number in range")
    return task_id, attempt


def _lease_id(item):
    lease_id = item.get("lease_id")
    if not isinstance(lease_id, str) or not 0 < len(lease_id) <= MAX_TASK_ID_CHARS:
        raise ValueError("lease_id is missing or too long")
    return lease_id


def _cancel_run(session, run_id):
    """Ask the API process to stop a run, if it can still be stopped."""
    if repo.get_run(session, run_id).state in CANCELLABLE_RUN_STATES:
        repo.request_cancel(session, run_id)


class Poller:
    """The tick's part: poll, store what arrived, send what was decided."""

    def __init__(self, bind, keys, client, *, node, agent, capacity=None,
                 federation_key=None, cancel=None):
        self.bind, self.keys, self.client = bind, keys, client
        self.node, self.agent = node, agent
        self.capacity = capacity or (lambda: {"slots_total": 1, "slots_free": 1,
                                              "accepting": True})
        self.federation_key = federation_key
        # Asks for a run to stop, for an attempt the node lets go (_cancel_run by default).
        self.cancel = cancel or _cancel_run
        self.interval = _poll_seconds()
        self._due = 0.0

    def tick(self, now=None):
        if time.monotonic() < self._due:
            return
        now = now or repo.utcnow()
        self._due = time.monotonic() + self.interval
        try:
            answer = self.client.json("POST", "/poll", self._heartbeat(now))
        except CoordinatorError as failure:
            with db.writing(self.bind) as session:
                repo.record_poll(session, ok=False, error=str(failure), now=now)
            return
        wait = answer.get("next_poll_after_s")
        if isinstance(wait, int) and not isinstance(wait, bool) and wait > 0:
            self._due = time.monotonic() + min(wait, MAX_POLL_SECONDS)
        with db.writing(self.bind) as session:
            repo.record_poll(session, ok=True, now=now)
        self._step("site list", self._site_list, answer.get("site_list_version"), now)
        for lease in _items(answer, "leases"):
            self._step("lease", self._lease, lease, now)
        for control in _items(answer, "control"):
            self._step("control", self._control, control, now)
        for item in _items(answer, "pending_approvals"):
            self._step("pending approval", self._fetch_pending, item, now)
        for item in _items(answer, "acceptances"):
            self._step("acceptances", self._fetch_acceptances, item, now)
        for task in _items(answer, "tasks"):
            self._step("task", self._receive_task, task, now)
        self._step("decisions", self._post_decisions, now)
        self._step("verdicts", self._post_verdicts, now)
        self._step("ends", self._report_ends, now)

    def _step(self, what, step, *args):
        """One step of the tick. Whatever it raises is logged, and the tick goes on."""
        try:
            step(*args)
        except Exception:                                    # noqa: BLE001
            logger.exception("coordinator: the %s step failed; the tick goes on", what)

    def _heartbeat(self, now):
        with db.reading(self.bind) as session:
            latest = repo.latest_federation_list(session)
            held = repo.site_list_expired(session, now)
            active = [{"task_id": task.task_id, "attempt": task.attempt,
                       "lease_id": task.lease_id, "state": state}
                      for task, state in repo.held_tasks(session, held=held)]
        return {"api_version": API_VERSION, "agent": self.agent,
                "site_list_version": latest.version if latest else 0,
                "capacity": self.capacity(), "active": active}

    def _site_list(self, version, now):
        if self.federation_key is None or isinstance(version, bool) or not isinstance(version, int):
            return
        with db.reading(self.bind) as session:
            latest = repo.latest_federation_list(session)
        if latest is not None and latest.version >= version:
            return
        try:
            _, headers, raw = self.client.call("GET", "/site-list")
            with db.writing(self.bind) as session:
                federation.accept(session, raw, headers.get("biochef-signature", ""),
                                  self.federation_key, now)
        except (CoordinatorError, federation.FederationError, StaleList) as failure:
            # The stored list stays; the Node page shows its age.
            logger.warning("site list v%s not accepted: %s", version, failure)

    def _let_go(self, task_id, attempt, reason, now):
        """The coordinator no longer holds this attempt for the node."""
        with db.writing(self.bind) as session:
            task = repo.find_task(session, task_id, attempt)
            if task is None or task.lost_at is not None:
                return
            request_id = task.request_id
            repo.mark_task_lost(session, task_id, attempt, reason, now)
            run_id = repo.get_request(session, request_id).run_id
            if run_id is not None and not repo.other_live_tasks(session, task_id, attempt,
                                                                request_id):
                self.cancel(session, run_id)
        audit.record(EVENT_TASK_LOST, task_id=task_id, attempt=attempt,
                     request_id=request_id, reason=reason)

    def _lease(self, lease, now):
        if lease.get("valid") is not False:
            return
        lease_id = _lease_id(lease)
        with db.reading(self.bind) as session:
            found = [(task.task_id, task.attempt) for task, _ in repo.held_tasks(session)
                     if task.lease_id == lease_id]
        for task_id, attempt in found:
            self._let_go(task_id, attempt, "lease_not_valid", now)

    def _control(self, control, now):
        if control.get("type") != "cancel":
            logger.warning("control %r ignored: not a type this node knows",
                           str(control.get("type"))[:32])
            return
        task_id, attempt = _task_key(control)
        self._let_go(task_id, attempt, "canceled", now)

    def _held(self, item):
        """Whether a pending study version or workflow is already stored here."""
        with db.reading(self.bind) as session:
            version = repo.study_version_named(session, item.get("study_id"),
                                               item.get("version"))
            if version is None or item.get("kind") != "workflow":
                return version is not None
            return any(row.digest == item.get("digest")
                       for row in repo.workflow_versions(session, version.id))

    def _fetch_pending(self, item, now):
        try:
            if self._held(item):
                return      # it waits for the data manager, not for another fetch
            named = item.get("digest")
            if item.get("kind") == "study":
                path = f"/studies/{_quote(item['study_id'])}/versions/{int(item['version'])}"
                document = self.client.json("GET", path)
                if intake.study_digest(document) != named:
                    raise intake.IntakeError("the study version is not the one the poll named")
                with db.writing(self.bind) as session:
                    intake.receive_study(session, canonical(document), node=self.node,
                                         keys=self.keys, now=now)
            elif item.get("kind") == "workflow":
                document = self.client.json("GET", f"/workflows/{_quote(named)}")
                if intake.workflow_digest(document) != named:
                    raise intake.IntakeError("the workflow is not the one the poll named")
                with db.writing(self.bind) as session:
                    intake.receive_workflow(session, canonical(document),
                                            study_id=item["study_id"],
                                            version=int(item["version"]), now=now)
        except (intake.IntakeError, Conflict) as refused:
            # Said by kind and reason only: never what the document carried.
            logger.warning("%s %s v%s refused: %s", item.get("kind"), item.get("study_id"),
                           item.get("version"), refused)
        except (CoordinatorError, KeyError, TypeError, ValueError) as failure:
            logger.warning("pending %s not fetched: %s", item.get("kind"), failure)

    def _fetch_acceptances(self, item, now):
        try:
            path = (f"/studies/{_quote(item['study_id'])}/versions/{int(item['version'])}"
                    f"/acceptances")
            listed = self.client.json("GET", path, kind=list)
        except (CoordinatorError, KeyError, TypeError, ValueError) as failure:
            logger.warning("acceptances not fetched: %s", failure)
            return
        for entry in listed:
            try:
                # Each entry is {acceptance}: it carries no token (biochef-coordinator#11).
                with db.writing(self.bind) as session:
                    intake.receive_acceptance(session, canonical(entry["acceptance"]),
                                              now=now)
            except (intake.IntakeError, Conflict, KeyError, TypeError,
                    decisions.DecisionError) as refused:
                logger.warning("acceptance for %s v%s refused: %s", item.get("study_id"),
                               item.get("version"), refused)

    def _receive_task(self, task, now):
        """Store a task and its request, with the sealed token beside it.

        Other bytes under a request_id held here go through requests.repeat: a
        replay the member signed is refused for that task alone, with the node's
        signed refusal, and the request held here is left as it is. Anything else
        (a forgery, or a delivery that fails an earlier check) signs nothing, as
        requests.repeat has it: the attempt is let go unanswered, and the audit
        trail says why.
        """
        try:
            task_id, attempt = _task_key(task)
            lease_id = _lease_id(task)
            raw, sealed = requests.split({key: task[key] for key in (
                "job_request", "signature", "payload", "sealed_token") if key in task})
            request_id = json.loads(raw)["job_request"]["request_id"]
            with db.writing(self.bind) as session:
                if repo.find_task(session, task_id, attempt) is not None:
                    repo.put_task(session, task_id=task_id, attempt=attempt,
                                  lease_id=lease_id, request_id=request_id, now=now)
                    return
                found = repo.find_request(session, request_id)
                refusal_id = unanswered = None
                if found is None:
                    requests.receive(session, raw, now=now, sealed_token=sealed)
                elif found.raw != raw:
                    refusal_id, unanswered = self._repeat(session, raw, request_id, now)
                repo.put_task(session, task_id=task_id, attempt=attempt, lease_id=lease_id,
                              request_id=request_id, refusal_id=refusal_id, now=now)
                if unanswered is not None:
                    repo.mark_task_lost(session, task_id, attempt, unanswered, now)
            if unanswered is not None:
                logger.error("task %s attempt %s carries another %s: let go unanswered (%s)",
                             task_id, attempt, request_id, unanswered)
                audit.record(EVENT_TASK_LOST, task_id=task_id, attempt=attempt,
                             request_id=request_id, reason=unanswered)
        except (requests.RequestError, StoreError, KeyError, TypeError,
                ValueError) as refused:
            logger.warning("task %s not stored: %s", str(task.get("task_id"))[:64], refused)

    def _repeat(self, session, raw, request_id, now):
        """(refusal decision id, None) for a replay; (None, reason) for anything else."""
        before = {row.id for row in repo.decisions_about(session, SubjectType.REQUEST,
                                                         request_id)}
        result = requests.repeat(session, self.keys, raw, node=self.node, visas=None, now=now)
        made = [row.id for row in repo.decisions_about(session, SubjectType.REQUEST,
                                                       request_id) if row.id not in before]
        if made:
            return made[0], None
        code = result.failed_check.value if result.failed_check else "not_the_same"
        return None, f"not_answered:{code}"

    def _post_decisions(self, now):
        with db.reading(self.bind) as session:
            due = [row.id for row in repo.unposted_decisions(session)
                   if row.subject_type in LEAVES]
        for decision_id in due:
            try:
                with db.writing(self.bind) as session:
                    row = repo.claim_for_posting(session, decision_id, now)
                    body = {"decision_id": row.id, "decision": json.loads(row.object_raw),
                            "signature": row.signature}
            except StoreError:
                continue    # undone between the listing and the claim: nothing to send
            try:
                self.client.call("POST", "/approvals", body, ok=(204,))
            except CoordinatorError as failure:
                if failure.status not in (404, 409):
                    return      # in order (7.5): the rest waits for this one
                # Final: the coordinator holds another decision under this id, or the
                # subject is no longer pending here. Sending it again changes nothing.
                logger.error("decision %s refused by the coordinator: %s", decision_id, failure)
                audit.record(EVENT_DECISION_REFUSED, decision_id=decision_id,
                             status=failure.status)
            with db.writing(self.bind) as session:
                repo.mark_posted(session, decision_id, now)

    def _post_verdicts(self, now):
        with db.reading(self.bind) as session:
            due = []
            for task in repo.tasks_to_answer(session):
                request = repo.get_request(session, task.request_id)
                verdict, row = request.verdict, None
                if task.refusal_id is not None:
                    verdict, row = "refused", repo.get_decision(session, task.refusal_id)
                elif verdict == "refused":
                    # The request's own refusal: the oldest, before any replay's.
                    row = min(repo.decisions_about(session, SubjectType.REQUEST,
                                                   request.request_id),
                              key=lambda found: found.id, default=None)
                    if row is None:
                        continue
                refusal = None if row is None else {
                    "decision_id": row.id, "decision": json.loads(row.object_raw),
                    "signature": row.signature}
                due.append((task.task_id, task.attempt, verdict, refusal))
        for task_id, attempt, verdict, refusal in due:
            body = {"verdict": verdict} | ({"refusal": refusal} if refusal else {})
            path = f"/tasks/{_quote(task_id)}/attempts/{attempt}/decision"
            try:
                self.client.call("POST", path, body, ok=(204,))
            except CoordinatorError as failure:
                if failure.status in (404, 409):
                    self._let_go(task_id, attempt, f"decision_{failure.status}", now)
                continue
            with db.writing(self.bind) as session:
                repo.mark_task_answered(session, task_id, attempt, now)
                # The same refusal goes with every task of its request: posted once.
                if refusal and repo.get_decision(
                        session, refusal["decision_id"]).posted_to_coordinator_at is None:
                    repo.mark_posted(session, refusal["decision_id"], now)

    def _report_ends(self, now):
        """A run that ended without a result, said at once: `failed` with its reason
        (`executor_error`, `system_error`) or `canceled`."""
        with db.reading(self.bind) as session:
            due = [(task.task_id, task.attempt, task.event_seq + 1, state, reason)
                   for task, state, reason in repo.task_ends_to_report(session)]
        for task_id, attempt, seq, state, reason in due:
            event = {"seq": seq, "at": now.isoformat().replace("+00:00", "Z"),
                     "state": state} | ({"reason": reason} if reason else {})
            path = f"/tasks/{_quote(task_id)}/attempts/{attempt}/events"
            try:
                self.client.call("POST", path, event, ok=(204,))
            except CoordinatorError as failure:
                if failure.status == 404:
                    self._let_go(task_id, attempt, "event_404", now)
                continue
            with db.writing(self.bind) as session:
                repo.mark_task_ended(session, task_id, attempt, state, seq)


class Results:
    """egress.Coordinator for the real coordinator: upload the ciphertext, then commit.

    Called from egress.send_messages, outside any transaction. The upload is the
    exact bytes the statement's ciphertext_digest names, with its Content-Digest.
    """

    def __init__(self, client):
        self.client = client

    def post_result(self, partial):
        predicate = partial["statement"]["predicate"]
        path = f"/tasks/{_quote(predicate['task_id'])}/attempts/{int(predicate['attempt'])}"
        if partial.get("ciphertext") is not None:
            data = base64.b64decode(partial["ciphertext"])
            digest = base64.b64encode(hashlib.sha256(data).digest()).decode()
            self.client.call("PUT", f"{path}/partial", raw=data, ok=(204,),
                             headers={"content-type": "application/octet-stream",
                                      "Content-Digest": f"sha-256=:{digest}:"})
        self.client.call("POST", f"{path}/commit", {"statement": partial["statement"],
                                                    "signature": partial["signature"]},
                         ok=(200,))
