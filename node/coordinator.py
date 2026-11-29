"""The coordinator's agent API (biochef-coordinator#7 and #9), polled over mTLS.

The node opens every connection. Each tick makes one poll, fetches what it names
and stores it through node/intake.py and requests.receive, then tells the
coordinator what the node decided. No HTTP happens inside a transaction: a
decision is claimed and committed before its POST (SPEC.md 7.5), and marked
posted after, so an undo either runs first or is refused.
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

from node import federation, intake, requests
from node.decisions import canonical
from store import db, repo
from store.errors import Conflict, StaleList
from store.states import SubjectType

logger = logging.getLogger(__name__)

API = "/api/agent/v1"
API_VERSION = "1"
TIMEOUT = 30
LEAVES = (SubjectType.STUDY_VERSION.value, SubjectType.WORKFLOW_VERSION.value)
"""Decisions posted to /approvals. A request's refusal goes with its task's verdict."""


class CoordinatorError(Exception):
    """The coordinator could not be reached, or refused a call. Says the path and status."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    """One coordinator, with the node's client certificate."""

    def __init__(self, url, *, context=None, send=None):
        if not url.startswith("https://"):
            raise ValueError(f"BIOCHEF_COORDINATOR_URL must be https: {url}")
        self.url = url.rstrip("/")
        self._context = context
        self._send = send or self._urlopen

    @classmethod
    def from_settings(cls):
        """None when BIOCHEF_COORDINATOR_URL is unset."""
        url = (os.getenv("BIOCHEF_COORDINATOR_URL") or "").strip()
        if not url:
            return None
        names = ("BIOCHEF_COORDINATOR_CLIENT_CERT", "BIOCHEF_COORDINATOR_CLIENT_KEY",
                 "BIOCHEF_COORDINATOR_CA")
        cert, key, ca = ((os.getenv(name) or "").strip() for name in names)
        if not (cert and key and ca):
            raise ValueError(f"{', '.join(names)} are required with BIOCHEF_COORDINATOR_URL")
        context = ssl.create_default_context(cafile=ca)
        context.load_cert_chain(cert, key)
        return cls(url, context=context)

    def _urlopen(self, method, url, headers, data):
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        opener = urllib.request.build_opener(
            _NoRedirect(), urllib.request.HTTPSHandler(context=self._context))
        try:
            with opener.open(request, timeout=TIMEOUT) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    def call(self, method, path, body=None, *, raw=None, headers=None, ok=(200, 204)):
        """(status, headers, bytes). CoordinatorError unless the status is in `ok`."""
        sent = {"accept": "application/json"} | (headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            sent["content-type"] = "application/json"
        try:
            status, answer_headers, payload = self._send(method, self.url + API + path,
                                                         sent, data)
        except OSError as failure:
            raise CoordinatorError(f"{method} {path}: {type(failure).__name__}") from None
        if status not in ok:
            raise CoordinatorError(f"{method} {path}: {status}")
        return status, answer_headers, payload

    def json(self, method, path, body=None):
        _, _, payload = self.call(method, path, body)
        try:
            return json.loads(payload)
        except ValueError:
            raise CoordinatorError(f"{method} {path}: not JSON") from None


def _poll_seconds():
    raw = (os.getenv("BIOCHEF_COORDINATOR_POLL_SECONDS") or "30").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        raise ValueError("BIOCHEF_COORDINATOR_POLL_SECONDS must be whole seconds") from None


def _quote(text):
    return urllib.parse.quote(str(text), safe="")


class Poller:
    """The tick's part: poll, store what arrived, send what was decided."""

    def __init__(self, bind, keys, client, *, node, vault, agent, capacity=None,
                 federation_key=None):
        self.bind, self.keys, self.client = bind, keys, client
        self.node, self.vault, self.agent = node, vault, agent
        self.capacity = capacity or (lambda: {"slots_total": 1, "slots_free": 1,
                                              "accepting": True})
        self.federation_key = federation_key
        self.interval = _poll_seconds()
        self._due = 0.0

    def tick(self, now=None):
        if time.monotonic() < self._due:
            return
        now = now or repo.utcnow()
        try:
            answer = self.client.json("POST", "/poll", self._heartbeat())
        except CoordinatorError as failure:
            self._due = time.monotonic() + self.interval
            with db.writing(self.bind) as session:
                repo.record_poll(session, ok=False, error=str(failure), now=now)
            return
        wait = answer.get("next_poll_after_s")
        self._due = time.monotonic() + (wait if isinstance(wait, int) and wait > 0
                                        else self.interval)
        with db.writing(self.bind) as session:
            repo.record_poll(session, ok=True, now=now)
        self._site_list(answer.get("site_list_version"), now)
        for item in answer.get("pending_approvals", []):
            self._fetch_pending(item, now)
        for item in answer.get("acceptances", []):
            self._fetch_acceptances(item, now)
        for task in answer.get("tasks", []):
            self._receive_task(task, now)
        self._post_decisions(now)
        self._post_verdicts(now)

    def _heartbeat(self):
        with db.reading(self.bind) as session:
            latest = repo.latest_federation_list(session)
            active = [{"task_id": row.task_id, "attempt": row.attempt,
                       "lease_id": row.lease_id, "state": "running"}
                      for row in repo.active_tasks(session)]
        return {"api_version": API_VERSION, "agent": self.agent,
                "site_list_version": latest.version if latest else 0,
                "capacity": self.capacity(), "active": active}

    def _site_list(self, version, now):
        if self.federation_key is None or not isinstance(version, int):
            return
        with db.reading(self.bind) as session:
            latest = repo.latest_federation_list(session)
        if latest is not None and latest.version >= version:
            return
        try:
            _, headers, raw = self.client.call("GET", "/site-list")
            with db.writing(self.bind) as session:
                federation.accept(session, raw, headers.get("BioChef-Signature", ""),
                                  self.federation_key, now)
        except (CoordinatorError, federation.FederationError, StaleList):
            pass    # the stored list stays; the Node page shows its age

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
            if item.get("kind") == "study":
                path = f"/studies/{_quote(item['study_id'])}/versions/{int(item['version'])}"
                raw = canonical(self.client.json("GET", path))
                with db.writing(self.bind) as session:
                    intake.receive_study(session, raw, node=self.node, keys=self.keys, now=now)
            elif item.get("kind") == "workflow":
                raw = canonical(self.client.json("GET", f"/workflows/{_quote(item['digest'])}"))
                with db.writing(self.bind) as session:
                    intake.receive_workflow(session, raw, study_id=item["study_id"],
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
            listed = self.client.json("GET", path)
        except (CoordinatorError, KeyError, TypeError, ValueError):
            return
        for entry in listed if isinstance(listed, list) else []:
            try:
                sealed = intake.sealed_from_base64(entry["sealed_token"]["ciphertext"])
                with db.writing(self.bind) as session:
                    intake.receive_acceptance(session, canonical(entry["acceptance"]), sealed,
                                              node=self.node, vault=self.vault, now=now)
            except (intake.IntakeError, Conflict, KeyError, TypeError) as refused:
                logger.warning("acceptance for %s v%s refused: %s", item.get("study_id"),
                               item.get("version"), refused)
                continue

    def _receive_task(self, task, now):
        try:
            raw = canonical({key: task[key] for key in ("job_request", "signature",
                                                         "payload")})
            with db.writing(self.bind) as session:
                if repo.find_request(session, task["job_request"]["request_id"]) is None:
                    requests.receive(session, raw, now=now)
                repo.put_task(session, task_id=task["task_id"], attempt=task["attempt"],
                              lease_id=task["lease_id"],
                              request_id=task["job_request"]["request_id"], now=now)
        except (requests.RequestError, Conflict, KeyError, TypeError) as refused:
            logger.warning("task %s not stored: %s", task.get("task_id"), refused)

    def _post_decisions(self, now):
        with db.reading(self.bind) as session:
            due = [row.id for row in repo.unposted_decisions(session)
                   if row.subject_type in LEAVES]
        for decision_id in due:
            with db.writing(self.bind) as session:
                row = repo.claim_for_posting(session, decision_id, now)
                body = {"decision_id": row.id, "decision": json.loads(row.object_raw),
                        "signature": row.signature}
            try:
                self.client.call("POST", "/approvals", body, ok=(204,))
            except CoordinatorError:
                return      # in order (7.5): the rest waits for this one
            with db.writing(self.bind) as session:
                repo.mark_posted(session, decision_id, now)

    def _post_verdicts(self, now):
        with db.reading(self.bind) as session:
            due = []
            for task in repo.tasks_to_answer(session):
                request = repo.get_request(session, task.request_id)
                refusal = None
                if request.verdict == "refused":
                    row = next(iter(repo.decisions_about(session, SubjectType.REQUEST,
                                                         request.request_id)), None)
                    if row is None:
                        continue
                    refusal = {"decision_id": row.id, "decision": json.loads(row.object_raw),
                               "signature": row.signature}
                due.append((task.task_id, task.attempt, request.verdict, refusal))
        for task_id, attempt, verdict, refusal in due:
            body = {"verdict": verdict} | ({"refusal": refusal} if refusal else {})
            try:
                self.client.call("POST", f"/tasks/{_quote(task_id)}/attempts/{attempt}/decision",
                                 body, ok=(204,))
            except CoordinatorError:
                continue
            with db.writing(self.bind) as session:
                repo.mark_task_answered(session, task_id, attempt, now)
                if refusal:
                    repo.mark_posted(session, refusal["decision_id"], now)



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
