"""node/coordinator.py against a fake coordinator shaped like biochef-coordinator#9's mocks."""

import base64
import hashlib
import json

import pytest

from node import age, coordinator, decisions, review, tokens
from node.decisions import canonical
from node.keys import generate
from store import db, repo
from store.models import NodeStatus
from store.states import Verdict
from tests.fixtures.federation import Member as RequestSigner, signed_request
from tests.store_support import NOW, add_version, fresh_database
from tests.test_node_intake import ANA, BRUNO, NODE, study

AGENT = {"version": "0.1.0", "profile": "tre", "runner": "subprocess", "signing_mode": "off",
         "state": "alive"}


class FakeCoordinator:
    """Routes (method, path) to answers; remembers every call."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, method, url, headers, data):
        path = url.split(coordinator.API, 1)[1]
        try:
            body = json.loads(data) if data else None
        except ValueError:
            body = data     # an upload: the ciphertext's bytes
        self.calls.append((method, path, body))
        status, answer = self.answers.get((method, path), (404, {"title": "Not Found"}))
        if callable(answer):
            answer = answer(body)
        return status, {}, json.dumps(answer).encode() if answer is not None else b""


def poll(**fields):
    return {"server_time": "2026-11-29T10:00:00Z", "site_list_version": 0,
            "next_poll_after_s": 30, "leases": [], "tasks": [], "pending_approvals": [],
            "acceptances": [], "control": []} | fields


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    _, engine = fresh_database(tmp_path)
    return engine, generate()


def poller(engine, keys, answers):
    fake = FakeCoordinator(answers)
    client = coordinator.Client("https://coordinator.test", send=fake)
    made = coordinator.Poller(engine, keys, client, node=NODE,
                              vault=tokens.Vault(engine, keys, None), agent=AGENT)
    made.fake = fake
    return made


def test_a_poll_says_what_the_node_is_and_holds(node):
    engine, keys = node
    step = poller(engine, keys, {("POST", "/poll"): (200, poll())})
    step.tick(NOW)
    method, path, body = step.fake.calls[0]
    assert (method, path) == ("POST", "/poll")
    assert set(body) == {"api_version", "agent", "site_list_version", "capacity", "active"}
    with db.reading(engine) as session:
        assert session.get(NodeStatus, 1).last_error is None


def test_an_outage_is_recorded_and_nothing_else_happens(node):
    engine, keys = node
    step = poller(engine, keys, {("POST", "/poll"): (503, {})})
    step.tick(NOW)
    assert len(step.fake.calls) == 1
    with db.reading(engine) as session:
        assert "503" in session.get(NodeStatus,
                                    1).last_error


def test_a_pending_study_its_acceptances_and_its_workflow_are_stored(node):
    engine, keys = node
    document = ANA.sign(study(keys))
    unsigned = {k: v for k, v in document.items() if k != "signature"}
    digest = "sha256:" + hashlib.sha256(canonical(unsigned)).hexdigest()
    sealed = age.encrypt(age.recipient(keys), b"rt")
    acceptance = BRUNO.sign({"study_id": "st-01", "version": 1, "digest": digest,
                             "member": "m-02", "at": "2026-11-29T10:00:00Z",
                             "sealed_tokens": {NODE: tokens.sealed_hash(sealed)}})
    workflow = {"nodes": [], "edges": []}
    workflow_digest = "sha256:" + hashlib.sha256(canonical(workflow)).hexdigest()
    step = poller(engine, keys, {
        ("POST", "/poll"): (200, poll(
            pending_approvals=[
                {"kind": "study", "study_id": "st-01", "version": 1, "digest": digest},
                {"kind": "workflow", "study_id": "st-01", "version": 1,
                 "digest": workflow_digest}],
            acceptances=[{"study_id": "st-01", "version": 1, "member": "m-02"}])),
        ("GET", "/studies/st-01/versions/1"): (200, document),
        ("GET", "/studies/st-01/versions/1/acceptances"): (200, [
            {"acceptance": acceptance,
             "sealed_token": {"enc": "age-x25519",
                              "ciphertext": base64.b64encode(sealed).decode()}}]),
        ("GET", f"/workflows/{workflow_digest.replace(':', '%3A')}"): (200, workflow),
    })
    step.tick(NOW)
    with db.reading(engine) as session:
        version = repo.study_version_named(session, "st-01", 1)
        assert version.digest == digest
        assert repo.current_token(session, version.id, "m-02").state == "new"
        assert [w.digest for w in repo.workflow_versions(session, version.id)] == [workflow_digest]
    step._due = 0
    step.tick(NOW)
    fetched = [path for method, path, _ in step.fake.calls
               if method == "GET" and "acceptances" not in path]
    assert len(fetched) == 2      # once each: held documents are not fetched again


def test_a_decision_is_claimed_before_it_is_posted_and_sent_once(node):
    engine, keys = node
    with db.writing(engine) as session:
        row = add_version(session)
        review.approve_study(session, keys, node=NODE, version_id=row.id, user="dm",
                             dac_confirmed=True, now=NOW)

    def approval(body):
        with db.reading(engine) as session:
            claimed = repo.get_decision(session, body["decision_id"])
        assert claimed.posting_started_at is not None
        decisions.verify(canonical(body["decision"]), body["signature"],
                         keys.signing.public_key())
        return None

    step = poller(engine, keys, {("POST", "/poll"): (200, poll()),
                                 ("POST", "/approvals"): (204, approval)})
    step.tick(NOW)
    step._due = 0
    step.tick(NOW)
    assert [path for _, path, _ in step.fake.calls].count("/approvals") == 1


def test_a_task_is_stored_and_its_verdict_goes_back(node):
    engine, keys = node
    raw = json.loads(signed_request(RequestSigner(), age.recipient(keys), now=NOW, node=NODE))
    task = {"task_id": "tk_1", "attempt": 1, "lease_id": "ls_1", **raw}
    step = poller(engine, keys, {
        ("POST", "/poll"): (200, poll(tasks=[task])),
        ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None)})
    step.tick(NOW)
    with db.writing(engine) as session:
        assert repo.get_request(session, "req_1").verdict is None
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED)
    step._due = 0
    step.tick(NOW)
    decided = [body for _, path, body in step.fake.calls if path.endswith("/decision")]
    assert decided == [{"verdict": "accepted"}]
    with db.reading(engine) as session:
        assert repo.tasks_to_answer(session) == []
        assert [t.task_id for t in repo.active_tasks(session)] == ["tk_1"]


def test_plain_http_is_refused():
    with pytest.raises(ValueError, match="https"):
        coordinator.Client("http://coordinator.test")


def test_a_released_partial_is_uploaded_then_committed():
    data = b"age-encryption.org/v1 ciphertext"
    partial = {"node": NODE, "attempt": 1, "signature": "s",
               "ciphertext": base64.b64encode(data).decode(),
               "statement": {"predicate": {"task_id": "tk_1", "attempt": 1,
                                           "decision": "released"}}}
    fake = FakeCoordinator({("PUT", "/tasks/tk_1/attempts/1/partial"): (204, None),
                            ("POST", "/tasks/tk_1/attempts/1/commit"): (200, {})})
    seen = []

    def send(method, url, headers, body):
        seen.append(headers)
        return fake(method, url, headers, body)

    coordinator.Results(coordinator.Client("https://coordinator.test", send=send)).post_result(
        partial)
    assert [path for _, path, _ in fake.calls] == ["/tasks/tk_1/attempts/1/partial",
                                                    "/tasks/tk_1/attempts/1/commit"]
    expected = base64.b64encode(hashlib.sha256(data).digest()).decode()
    assert seen[0]["Content-Digest"] == f"sha-256=:{expected}:"
    assert fake.calls[1][2] == {"statement": partial["statement"], "signature": "s"}


def test_a_withheld_partial_is_only_committed():
    partial = {"node": NODE, "attempt": 1, "signature": "s", "ciphertext": None,
               "statement": {"predicate": {"task_id": "tk_1", "attempt": 1}}}
    fake = FakeCoordinator({("POST", "/tasks/tk_1/attempts/1/commit"): (200, {})})
    coordinator.Results(coordinator.Client("https://coordinator.test", send=fake)).post_result(
        partial)
    assert [path for _, path, _ in fake.calls] == ["/tasks/tk_1/attempts/1/commit"]
