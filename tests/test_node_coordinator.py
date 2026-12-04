"""node/coordinator.py against a fake coordinator shaped like biochef-coordinator's mocks."""

import base64
import hashlib
import json
import time
from datetime import timedelta

import pytest

from node import age, coordinator, decisions, review
from node.decisions import canonical
from node.keys import generate
from store import db, repo
from store.errors import NotFound
from store.models import NodeStatus, RunSummary
from store.states import SubjectType, Verdict
from tests.fixtures.federation import Member as RequestSigner, signed_request
from tests.store_support import NOW, add_version, fresh_database
from tests.test_node_intake import ANA, BRUNO, NODE, study

AGENT = {"version": "0.1.0", "profile": "tre", "runner": "subprocess", "signing_mode": "off",
         "state": "alive"}
SIGNER = RequestSigner()


class FakeCoordinator:
    """Routes (method, path) to (status, answer[, headers]); remembers every call.

    An answer of bytes is sent as it is; anything else as JSON; a callable is
    called with the body first.
    """

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, method, url, headers, data):
        path = url.split(coordinator.API, 1)[1]
        try:
            body = json.loads(data) if data else None
        except ValueError:
            body = data     # an upload: the ciphertext's bytes
        self.calls.append((method, path, body))
        status, answer, *sent = self.answers.get((method, path), (404, {"title": "Not Found"}))
        if callable(answer):
            answer = answer(body)
        if not isinstance(answer, bytes):
            answer = json.dumps(answer).encode() if answer is not None else b""
        return status, (sent[0] if sent else {}), answer

    def paths(self, method=None):
        return [path for m, path, _ in self.calls if method in (None, m)]


def poll(**fields):
    return {"server_time": "2026-11-29T10:00:00Z", "site_list_version": 0,
            "next_poll_after_s": 30, "leases": [], "tasks": [], "pending_approvals": [],
            "acceptances": [], "control": []} | fields


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    _, engine = fresh_database(tmp_path)
    return engine, generate()


def poller(engine, keys, answers, **options):
    fake = FakeCoordinator(answers)
    client = coordinator.Client("https://coordinator.test", send=fake)
    made = coordinator.Poller(engine, keys, client, node=NODE, agent=AGENT, **options)
    made.fake = fake
    return made


def again(step, now=NOW):
    step._due = 0
    step.tick(now)


def a_task(keys, task_id="tk_1", attempt=1, request_id="req_1", **fields):
    raw = json.loads(signed_request(SIGNER, age.recipient(keys), now=NOW, node=NODE,
                                    request_id=request_id, **fields))
    return {"task_id": task_id, "attempt": attempt, "lease_id": f"ls_{task_id}_{attempt}",
            **raw}


def next_attempt(task, attempt=2):
    """What the coordinator sends for a new attempt: the same signed bytes."""
    return task | {"attempt": attempt, "lease_id": f"ls_{task['task_id']}_{attempt}"}


def decided(step):
    return [body for _, path, body in step.fake.calls if path.endswith("/decision")]


def task_row(engine, task_id="tk_1", attempt=1):
    with db.reading(engine) as session:
        return repo.find_task(session, task_id, attempt)


def active(step):
    return step._heartbeat(NOW)["active"]


# The poll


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
        assert "503" in session.get(NodeStatus, 1).last_error


@pytest.mark.parametrize("answer", [[], "poll", 7, None, b"not json"],
                         ids=["a list", "a string", "a number", "null", "not json"])
def test_a_poll_answer_that_is_not_an_object_is_an_error_and_nothing_more(node, answer):
    engine, keys = node
    step = poller(engine, keys, {("POST", "/poll"): (200, answer)})
    step.tick(NOW)
    assert step.fake.paths() == ["/poll"]
    with db.reading(engine) as session:
        assert session.get(NodeStatus, 1).last_error


def test_what_is_not_an_object_in_a_list_is_skipped_and_the_rest_goes_on(node):
    engine, keys = node
    step = poller(engine, keys, {
        ("POST", "/poll"): (200, poll(tasks=["tk_1", 7, None, a_task(keys)], leases="all",
                                      control=[[]], pending_approvals={"kind": "study"})),
        ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None)})
    step.tick(NOW)
    assert task_row(engine) is not None


def test_an_answer_larger_than_the_limit_is_refused(node, monkeypatch):
    engine, keys = node
    monkeypatch.setattr(coordinator, "MAX_ANSWER_BYTES", 64)
    step = poller(engine, keys, {("POST", "/poll"): (200, poll(tasks=[a_task(keys)]))})
    step.tick(NOW)
    assert task_row(engine) is None
    with db.reading(engine) as session:
        assert "larger than" in session.get(NodeStatus, 1).last_error


@pytest.mark.parametrize(("asked", "waited"), [(10, 10), (10 ** 9, coordinator.MAX_POLL_SECONDS),
                                               (0, 30), (True, 30), ("60", 30)])
def test_the_coordinator_paces_the_polls_within_bounds(node, monkeypatch, asked, waited):
    engine, keys = node
    monkeypatch.delenv("BIOCHEF_COORDINATOR_POLL_SECONDS", raising=False)
    step = poller(engine, keys, {("POST", "/poll"): (200, poll(next_poll_after_s=asked))})
    before = time.monotonic()
    step.tick(NOW)
    assert waited <= step._due - before < waited + 5


@pytest.mark.parametrize(("value", "seconds"), [("0", 1), ("-5", 1), ("45", 45)])
def test_the_poll_interval_is_at_least_a_second(monkeypatch, value, seconds):
    monkeypatch.setenv("BIOCHEF_COORDINATOR_POLL_SECONDS", value)
    assert coordinator._poll_seconds() == seconds


def test_whatever_a_step_raises_the_tick_goes_on(node, monkeypatch):
    engine, keys = node

    def broken(*args):
        raise RuntimeError("a bug in one step")

    step = poller(engine, keys, {("POST", "/poll"): (200, poll(tasks=[a_task(keys)])),
                                 ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None)})
    monkeypatch.setattr(step, "_site_list", broken)
    step.tick(NOW)
    assert task_row(engine) is not None


def test_a_poller_that_raises_does_not_stop_the_worker(node, tmp_path):
    from node import runtime
    from retention import Retained
    engine, keys = node

    class Broken:
        def tick(self, now):
            raise RuntimeError("the coordinator sent something odd")

    ticked = []
    worker = runtime.NodeWorker(engine, cancel=lambda run_id: None, retained=Retained(4),
                                keys=keys, node=NODE, poller=Broken())
    worker._cancellations = lambda: ticked.append("cancellations")
    worker.tick(NOW)
    assert ticked == ["cancellations"]


# The client


def test_plain_http_is_refused():
    with pytest.raises(ValueError, match="https"):
        coordinator.Client("http://coordinator.test")


def test_redirects_are_never_followed():
    opener = coordinator.Client("https://coordinator.test")._opener()
    assert any(isinstance(handler, coordinator._NoRedirect) for handler in opener.handlers)
    assert coordinator._NoRedirect().redirect_request(None, None, 302, "Found", {},
                                                      "https://elsewhere.test") is None


@pytest.mark.parametrize("missing", ["BIOCHEF_COORDINATOR_CLIENT_CERT",
                                     "BIOCHEF_COORDINATOR_CLIENT_KEY", "BIOCHEF_COORDINATOR_CA"])
def test_the_client_certificate_key_and_ca_are_required(monkeypatch, missing):
    monkeypatch.setenv("BIOCHEF_COORDINATOR_URL", "https://coordinator.test")
    for name in ("BIOCHEF_COORDINATOR_CLIENT_CERT", "BIOCHEF_COORDINATOR_CLIENT_KEY",
                 "BIOCHEF_COORDINATOR_CA"):
        monkeypatch.setenv(name, "/etc/biochef/x.pem")
    monkeypatch.delenv(missing)
    with pytest.raises(ValueError, match=missing):
        coordinator.Client.from_settings()


def test_no_url_is_no_client(monkeypatch):
    monkeypatch.delenv("BIOCHEF_COORDINATOR_URL", raising=False)
    assert coordinator.Client.from_settings() is None


# The site list


def test_the_site_list_is_accepted_whatever_the_case_of_its_signature_header(node):
    from tests.test_node_federation import PUBLIC, signed
    engine, keys = node
    raw, signature = signed(version=3)
    step = poller(engine, keys, {
        ("POST", "/poll"): (200, poll(site_list_version=3)),
        ("GET", "/site-list"): (200, raw, {"biochef-signature": signature})},
        federation_key=PUBLIC)
    step.tick(NOW)
    with db.reading(engine) as session:
        assert repo.latest_federation_list(session).version == 3


def test_the_site_list_is_fetched_only_when_newer(node):
    from tests.test_node_federation import PUBLIC, signed
    engine, keys = node
    raw, signature = signed(version=3)
    answers = {("POST", "/poll"): (200, poll(site_list_version=3)),
               ("GET", "/site-list"): (200, raw, {"BioChef-Signature": signature})}
    step = poller(engine, keys, answers, federation_key=PUBLIC)
    step.tick(NOW)
    again(step)
    answers[("POST", "/poll")] = (200, poll(site_list_version=2))
    again(step)
    assert step.fake.paths("GET") == ["/site-list"]


# Studies, workflows and acceptances


def _study(keys):
    document = ANA.sign(study(keys))
    return document, coordinator.intake.study_digest(document)


def test_a_pending_study_its_acceptances_and_its_workflow_are_stored(node):
    engine, keys = node
    document, digest = _study(keys)
    acceptance = BRUNO.sign({"study_id": "st-01", "version": 1, "digest": digest,
                             "member": "m-02", "at": "2026-11-29T10:00:00Z"})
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
        ("GET", "/studies/st-01/versions/1/acceptances"): (200, [{"acceptance": acceptance}]),
        ("GET", f"/workflows/{workflow_digest.replace(':', '%3A')}"): (200, workflow),
    })
    step.tick(NOW)
    with db.reading(engine) as session:
        version = repo.study_version_named(session, "st-01", 1)
        assert version.digest == digest
        assert repo.acceptance_of(session, version.id, "m-02") is not None
        assert repo.current_token(session, version.id, "m-02") is None
        assert [w.digest for w in repo.workflow_versions(session, version.id)] == [workflow_digest]
    again(step)
    fetched = [path for path in step.fake.paths("GET") if "acceptances" not in path]
    assert len(fetched) == 2      # once each: held documents are not fetched again


@pytest.mark.parametrize("kind", ["study", "workflow"])
def test_a_document_that_is_not_the_one_the_poll_named_is_not_stored(node, kind):
    engine, keys = node
    document, digest = _study(keys)
    other = "sha256:" + "0" * 64
    answers = {("GET", "/studies/st-01/versions/1"): (200, document)}
    if kind == "study":
        pending = {"kind": "study", "study_id": "st-01", "version": 1, "digest": other}
    else:
        answers[("POST", "/poll")] = (200, poll(pending_approvals=[
            {"kind": "study", "study_id": "st-01", "version": 1, "digest": digest}]))
        poller(engine, keys, answers).tick(NOW)
        pending = {"kind": "workflow", "study_id": "st-01", "version": 1, "digest": other}
        answers[("GET", f"/workflows/{other.replace(':', '%3A')}")] = (
            200, {"nodes": [], "edges": []})
    answers[("POST", "/poll")] = (200, poll(pending_approvals=[pending]))
    poller(engine, keys, answers).tick(NOW)
    with db.reading(engine) as session:
        version = repo.study_version_named(session, "st-01", 1)
        assert (version is None) if kind == "study" else (
            repo.workflow_versions(session, version.id) == [])


def test_an_acceptance_above_the_contracts_limits_is_refused(node):
    engine, keys = node
    document, digest = _study(keys)
    licenses = {f"node-{n:02}": [] for n in range(65)}
    acceptance = BRUNO.sign({"study_id": "st-01", "version": 1, "digest": digest,
                             "member": "m-02", "at": "2026-11-29T10:00:00Z",
                             "licenses": licenses})
    step = poller(engine, keys, {
        ("POST", "/poll"): (200, poll(
            pending_approvals=[{"kind": "study", "study_id": "st-01", "version": 1,
                                "digest": digest}],
            acceptances=[{"study_id": "st-01", "version": 1, "member": "m-02"}])),
        ("GET", "/studies/st-01/versions/1"): (200, document),
        ("GET", "/studies/st-01/versions/1/acceptances"): (200, [{"acceptance": acceptance}])})
    step.tick(NOW)
    with db.reading(engine) as session:
        version = repo.study_version_named(session, "st-01", 1)
        assert repo.acceptance_of(session, version.id, "m-02") is None


# Decisions


def _approved(engine, keys, version=1):
    with db.writing(engine) as session:
        row = add_version(session, version)
        return review.approve_study(session, keys, node=NODE, version_id=row.id, user="dm",
                                    dac_confirmed=True, now=NOW).id


def test_a_decision_is_claimed_before_it_is_posted_and_sent_once(node):
    engine, keys = node
    _approved(engine, keys)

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
    again(step)
    assert step.fake.paths().count("/approvals") == 1


def _unposted(engine):
    with db.reading(engine) as session:
        return [row.id for row in repo.unposted_decisions(session)
                if row.subject_type in coordinator.LEAVES]


def test_decisions_are_posted_in_order_and_wait_behind_one_that_failed(node):
    engine, keys = node
    _approved(engine, keys, 1), _approved(engine, keys, 2)
    first, *rest = _unposted(engine)
    answers = {("POST", "/poll"): (200, poll()), ("POST", "/approvals"): (503, {})}
    step = poller(engine, keys, answers)
    step.tick(NOW)
    assert [body["decision_id"] for _, path, body in step.fake.calls
            if path == "/approvals"] == [first]
    answers[("POST", "/approvals")] = (204, None)
    again(step)
    assert [body["decision_id"] for _, path, body in step.fake.calls
            if path == "/approvals"] == [first, first, *rest]
    assert rest and _unposted(engine) == []


@pytest.mark.parametrize("status", [404, 409])
def test_a_decision_the_coordinator_refuses_for_good_is_not_sent_again(node, tmp_path, status):
    engine, keys = node
    _approved(engine, keys, 1), _approved(engine, keys, 2)
    first, *rest = _unposted(engine)
    refused = {"first": True}
    calls = []

    class Once(FakeCoordinator):
        def __call__(self, method, url, headers, data):
            if url.endswith("/approvals"):
                calls.append(json.loads(data)["decision_id"])
                if refused.pop("first", False):
                    return status, {}, b"{}"
                return 204, {}, b""
            return super().__call__(method, url, headers, data)

    step = poller(engine, keys, {("POST", "/poll"): (200, poll())})
    step.client._send = Once(step.fake.answers)
    step.tick(NOW)
    again(step)
    assert calls == [first, *rest] and _unposted(engine) == []
    trail = (tmp_path / "audit.jsonl").read_text()
    assert '"event":"node.coordinator.decision_refused"' in trail


def test_a_decision_undone_between_listing_and_claim_is_skipped(node, monkeypatch):
    engine, keys = node
    _approved(engine, keys, 1), _approved(engine, keys, 2)
    first, *rest = _unposted(engine)
    real = repo.claim_for_posting

    def undone_first(session, decision_id, now=None):
        if decision_id == first:
            raise NotFound(f"decision {decision_id}")
        return real(session, decision_id, now)

    monkeypatch.setattr(repo, "claim_for_posting", undone_first)
    step = poller(engine, keys, {("POST", "/poll"): (200, poll()),
                                 ("POST", "/approvals"): (204, None)})
    step.tick(NOW)
    assert [body["decision_id"] for _, path, body in step.fake.calls
            if path == "/approvals"] == rest


# Tasks


def test_a_task_goes_through_requests_receive_with_its_sealed_token(node, monkeypatch):
    engine, keys = node
    sealed = age.encrypt(age.recipient(keys), b"at-SECRET")
    digest = "sha256:" + hashlib.sha256(sealed).hexdigest()
    task = a_task(keys, token_digest=digest)
    task["sealed_token"] = {"enc": "age-x25519",
                            "ciphertext": base64.b64encode(sealed).decode()}
    received = []
    real = coordinator.requests.receive
    monkeypatch.setattr(coordinator.requests, "receive",
                        lambda *a, **k: received.append(k) or real(*a, **k))
    poller(engine, keys, {("POST", "/poll"): (200, poll(tasks=[task]))}).tick(NOW)
    assert [k["sealed_token"] for k in received] == [sealed]
    with db.reading(engine) as session:
        request = repo.get_request(session, "req_1")
    assert (request.token_digest, request.sealed_token) == (digest, sealed)
    assert b"sealed_token" not in request.raw


def test_a_task_is_stored_and_its_verdict_goes_back(node):
    engine, keys = node
    step = poller(engine, keys, {
        ("POST", "/poll"): (200, poll(tasks=[a_task(keys)])),
        ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None)})
    step.tick(NOW)
    with db.writing(engine) as session:
        assert repo.get_request(session, "req_1").verdict is None
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED)
    again(step)
    assert decided(step) == [{"verdict": "accepted"}]
    with db.reading(engine) as session:
        assert repo.tasks_to_answer(session) == []
    assert [t["task_id"] for t in active(step)] == ["tk_1"]


@pytest.mark.parametrize(("change", "value"), [
    ("attempt", -1), ("attempt", "1"), ("attempt", True), ("attempt", 10 ** 6),
    ("task_id", "t" * 200), ("task_id", ""), ("lease_id", "l" * 200), ("lease_id", None)])
def test_a_task_out_of_the_contracts_bounds_is_not_stored(node, change, value):
    engine, keys = node
    task = a_task(keys) | {change: value}
    step = poller(engine, keys, {("POST", "/poll"): (200, poll(tasks=[task]))})
    step.tick(NOW)
    with db.reading(engine) as session:
        assert repo.find_request(session, "req_1") is None
        assert repo.held_tasks(session) == []
    assert not any("/tasks/" in path for path in step.fake.paths())


def _refuse(engine, keys, request_id="req_1"):
    from node import requests
    from store.states import Action, RefusalCode
    with db.writing(engine) as session:
        repo.set_verdict(session, request_id, Verdict.REFUSED,
                         failed_check=RefusalCode.VISA_MISSING.value)
        decisions.decide(session, keys, node=NODE, subject_type=SubjectType.REQUEST,
                         subject_id=request_id, action=Action.REFUSE,
                         user=requests.AGENT_USER, at=NOW, reason="visa_missing")


def test_a_refused_request_delivered_again_is_refused_again_and_the_node_goes_on(node):
    engine, keys = node
    task = a_task(keys)
    answers = {("POST", "/poll"): (200, poll(tasks=[task])),
               ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None),
               ("POST", "/tasks/tk_1/attempts/2/decision"): (204, None)}
    step = poller(engine, keys, answers)
    step.tick(NOW)
    _refuse(engine, keys)
    again(step)
    answers[("POST", "/poll")] = (200, poll(tasks=[next_attempt(task)]))
    again(step)
    sent = decided(step)
    assert [body["verdict"] for body in sent] == ["refused", "refused"]
    assert sent[0]["refusal"] == sent[1]["refusal"]
    assert sent[0]["refusal"]["decision"]["reason"] == "visa_missing"
    decisions.verify(canonical(sent[0]["refusal"]["decision"]), sent[0]["refusal"]["signature"],
                     keys.signing.public_key())
    with db.reading(engine) as session:
        assert repo.tasks_to_answer(session) == []


def _a_study_this_member_runs(engine):
    """What checks 1 to 6 need, so a repeat reaches check 7 (test_node_verify's fixture)."""
    from store.states import BindingSource
    from tests.fixtures.federation import workflow_digest
    with db.writing(engine) as session:
        version = repo.add_study_version(
            session, study_id="st", version=1, digest="sha256:st", raw=b"{}", goal="g",
            proposer="m-01", members=[{"member": "m-01"}], nodes=[],
            datasets=["EGAD1", "EGAD2"], output_rules={}, now=NOW)
        repo.add_member_key(session, study_version_id=version.id, member="m-01",
                            ls_aai_id="m-01@lifescience-ri.eu", signing_key=SIGNER.jwk(),
                            result_key="age1", binding_token="t")
        session.flush()
        repo.mark_identity_verified(session, version.id, "m-01",
                                    {"sub": "m-01@lifescience-ri.eu"})
        repo.approve_study_version(session, version.id, now=NOW)
        workflow = repo.add_workflow_version(
            session, study_version_id=version.id, digest=workflow_digest(), raw=b"{}",
            steps=[], now=NOW)
        repo.approve_workflow_version(session, workflow.id, now=NOW)
        repo.bind_dataset(session, dataset_id="EGAD1", source=BindingSource.CONFIG,
                          type="localpath", location="x", bound_by="config", now=NOW)


def test_other_bytes_under_a_request_id_held_here_are_refused_as_a_replay(node):
    engine, keys = node
    _a_study_this_member_runs(engine)
    answers = {("POST", "/poll"): (200, poll(tasks=[a_task(keys)])),
               ("POST", "/tasks/tk_2/attempts/1/decision"): (204, None)}
    step = poller(engine, keys, answers)
    step.tick(NOW)
    with db.writing(engine) as session:
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED)
        held = repo.get_request(session, "req_1").raw
    replay = a_task(keys, task_id="tk_2", datasets=("EGAD1", "EGAD2"))
    answers[("POST", "/poll")] = (200, poll(tasks=[replay]))
    answers[("POST", "/tasks/tk_1/attempts/1/decision")] = (204, None)
    again(step)
    sent = {path: body for _, path, body in step.fake.calls if path.endswith("/decision")}
    assert sent["/tasks/tk_1/attempts/1/decision"] == {"verdict": "accepted"}
    refusal = sent["/tasks/tk_2/attempts/1/decision"]
    assert refusal["verdict"] == "refused" and refusal["refusal"]["decision"]["reason"] == "replay"
    with db.reading(engine) as session:
        request = repo.get_request(session, "req_1")
        assert (request.raw, request.verdict) == (held, "accepted")
    assert [entry["task_id"] for entry in active(step)] == ["tk_1"]


def test_an_attempt_delivered_again_renews_its_lease_and_keeps_its_request(node):
    engine, keys = node
    task = a_task(keys)
    answers = {("POST", "/poll"): (200, poll(tasks=[task]))}
    step = poller(engine, keys, answers)
    step.tick(NOW)
    answers[("POST", "/poll")] = (200, poll(tasks=[task | {"lease_id": "ls_renewed"}]))
    again(step)
    assert [entry["lease_id"] for entry in active(step)] == ["ls_renewed"]
    other = a_task(keys, request_id="req_2") | {"lease_id": "ls_other"}
    answers[("POST", "/poll")] = (200, poll(tasks=[other]))
    again(step)
    assert (task_row(engine).request_id, task_row(engine).lease_id) == ("req_1", "ls_renewed")


def test_a_forgery_under_a_request_id_held_here_signs_nothing_and_is_let_go(node, tmp_path):
    engine, keys = node
    _a_study_this_member_runs(engine)
    answers = {("POST", "/poll"): (200, poll(tasks=[a_task(keys)])),
               ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None)}
    step = poller(engine, keys, answers)
    step.tick(NOW)
    with db.writing(engine) as session:
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED)
    forged = json.loads(signed_request(RequestSigner(), age.recipient(keys), now=NOW,
                                       node=NODE))
    answers[("POST", "/poll")] = (200, poll(tasks=[
        {"task_id": "tk_2", "attempt": 1, "lease_id": "ls_2", **forged}]))
    again(step)
    again(step)
    assert task_row(engine, "tk_2").lost_reason == "not_answered:bad_signature"
    assert not any("tk_2" in path for path in step.fake.paths())
    assert [entry["task_id"] for entry in active(step)] == ["tk_1"]
    with db.reading(engine) as session:
        assert repo.decisions_about(session, SubjectType.REQUEST, "req_1") == []
    assert (tmp_path / "audit.jsonl").read_text().count('"reason":"not_answered:') == 1


def test_a_refused_request_answers_with_its_own_refusal_not_a_later_replays(node):
    engine, keys = node
    _a_study_this_member_runs(engine)
    task = a_task(keys)
    answers = {("POST", "/poll"): (200, poll(tasks=[task]))}
    for name, attempt in (("tk_1", 1), ("tk_2", 1), ("tk_1", 2)):
        answers[("POST", f"/tasks/{name}/attempts/{attempt}/decision")] = (204, None)
    step = poller(engine, keys, answers)
    step.tick(NOW)
    _refuse(engine, keys)
    answers[("POST", "/poll")] = (200, poll(tasks=[
        a_task(keys, task_id="tk_2", datasets=("EGAD1", "EGAD2"))]))
    again(step)
    answers[("POST", "/poll")] = (200, poll(tasks=[next_attempt(task)]))
    again(step)
    reasons = {path: body["refusal"]["decision"]["reason"]
               for _, path, body in step.fake.calls if path.endswith("/decision")}
    assert reasons == {"/tasks/tk_1/attempts/1/decision": "visa_missing",
                       "/tasks/tk_2/attempts/1/decision": "replay",
                       "/tasks/tk_1/attempts/2/decision": "visa_missing"}


@pytest.mark.parametrize("status", [404, 409])
def test_a_verdict_the_coordinator_will_not_take_lets_the_task_go(node, status):
    engine, keys = node
    answers = {("POST", "/poll"): (200, poll(tasks=[a_task(keys)])),
               ("POST", "/tasks/tk_1/attempts/1/decision"): (status, {})}
    step = poller(engine, keys, answers)
    step.tick(NOW)
    with db.writing(engine) as session:
        repo.set_verdict(session, "req_1", Verdict.ACCEPTED)
    again(step)
    again(step)
    assert len(decided(step)) == 1
    assert task_row(engine).lost_reason == f"decision_{status}" and active(step) == []


# Leases and what the poll says of each task


def _run(engine, state, egress="not_ready", request_id="req_1", run_id="run_1"):
    with db.writing(engine) as session:
        if session.get(RunSummary, run_id) is None:
            repo.save_run(session, run_id, state=state, request_id=request_id)
        run = session.get(RunSummary, run_id)
        run.state, run.egress_state = state, egress
        request = repo.get_request(session, request_id)
        if request.verdict is None:
            repo.set_verdict(session, request_id, Verdict.ACCEPTED, run_id=run_id)


def _held_task(engine, keys, answers=None):
    step = poller(engine, keys, {("POST", "/poll"): (200, poll(tasks=[a_task(keys)])),
                                 ("POST", "/tasks/tk_1/attempts/1/decision"): (204, None),
                                 ("POST", "/tasks/tk_1/attempts/1/events"): (204, None)}
                  | (answers or {}))
    step.tick(NOW)
    return step


def states(step):
    return [entry["state"] for entry in active(step)]


def _expired_list(engine):
    with db.writing(engine) as session:
        repo.store_federation_list(session, version=1, raw=b"{}", signature="s", nodes=[],
                                   expires_at=NOW - timedelta(hours=1), now=NOW)


def test_a_task_waiting_for_its_checks_is_queued_or_held_while_the_list_has_expired(node):
    engine, keys = node
    step = _held_task(engine, keys)
    assert states(step) == ["queued"]
    _expired_list(engine)
    assert states(step) == ["held"]


@pytest.mark.parametrize(("verdict", "state"), [("accepted", "running"), ("refused", "queued")])
def test_a_checked_task_whose_answer_has_not_left_is_not_held(node, verdict, state):
    engine, keys = node
    step = _held_task(engine, keys, {("POST", "/tasks/tk_1/attempts/1/decision"): (503, {})})
    if verdict == "accepted":
        _run(engine, "RUNNING")
    else:
        _refuse(engine, keys)
    _expired_list(engine)
    again(step)
    assert task_row(engine).answered_at is None and states(step) == [state]


@pytest.mark.parametrize(("run", "egress", "state"), [
    ("QUEUED", "not_ready", "queued"), ("RUNNING", "not_ready", "running"),
    ("COMPLETE", "awaiting_review", "barrier_1"), ("COMPLETE", "awaiting_airlock", "barrier_1"),
    ("COMPLETE", "released", "barrier_1"), ("COMPLETE", "sent", None),
    ("COMPLETE", "undelivered", None)])
def test_the_lease_is_kept_until_the_result_has_left(node, run, egress, state):
    engine, keys = node
    step = _held_task(engine, keys)
    _run(engine, run, egress)
    again(step)
    assert states(step) == ([state] if state else [])
    listed = step.fake.calls[-1 if state is None else 0]
    assert listed[1] == "/poll" or state is None


def test_a_withheld_result_keeps_its_lease_until_its_notice_has_left(node):
    from store.states import MessageKind
    engine, keys = node
    step = _held_task(engine, keys)
    _run(engine, "COMPLETE", "withheld")
    again(step)
    assert states(step) == ["barrier_1"]
    with db.writing(engine) as session:
        repo.add_message(session, "run_1", MessageKind.WITHHELD_RESULT, b"{}", NOW)
    assert states(step) == ["barrier_1"]
    with db.writing(engine) as session:
        repo.message_of(session, "run_1", MessageKind.WITHHELD_RESULT).sent_at = NOW
    assert states(step) == []


def test_a_withheld_result_whose_notice_was_given_up_keeps_no_lease(node):
    from store.states import MessageKind
    engine, keys = node
    step = _held_task(engine, keys)
    _run(engine, "COMPLETE", "withheld")
    with db.writing(engine) as session:
        message = repo.add_message(session, "run_1", MessageKind.WITHHELD_RESULT, b"{}", NOW)
        repo.abandon_message(session, message.id, "result_409", NOW)
    assert task_row(engine).lost_at is None and states(step) == []


@pytest.mark.parametrize(("run", "event"), [
    ("EXECUTOR_ERROR", {"state": "failed", "reason": "executor_error"}),
    ("SYSTEM_ERROR", {"state": "failed", "reason": "system_error"}),
    ("CANCELED", {"state": "canceled"})])
def test_a_run_that_ends_without_a_result_is_reported_once(node, run, event):
    engine, keys = node
    step = _held_task(engine, keys)
    _run(engine, run)
    again(step)
    events = [body for _, path, body in step.fake.calls if path.endswith("/events")]
    assert [{k: v for k, v in e.items() if k != "at"} for e in events] == [{"seq": 1, **event}]
    assert states(step) == []
    again(step)
    assert len([p for p in step.fake.paths() if p.endswith("/events")]) == 1


def test_an_end_is_listed_until_the_coordinator_has_had_it(node):
    engine, keys = node
    step = _held_task(engine, keys, {("POST", "/tasks/tk_1/attempts/1/events"): (503, {})})
    _run(engine, "EXECUTOR_ERROR")
    again(step)
    assert states(step) == ["failed"] and task_row(engine).ended is None


@pytest.mark.parametrize("how", ["lease", "control"])
def test_an_attempt_the_coordinator_takes_back_is_let_go_and_its_run_canceled(node, how):
    engine, keys = node
    step = _held_task(engine, keys)
    _run(engine, "RUNNING")
    again(step)
    if how == "lease":
        taken = poll(leases=[{"lease_id": "ls_tk_1_1", "expires_at": "2026-11-29T10:01:30Z",
                              "valid": False}])
    else:
        taken = poll(control=[{"type": "cancel", "task_id": "tk_1", "attempt": 1}])
    step.fake.answers[("POST", "/poll")] = (200, taken)
    again(step)
    assert task_row(engine).lost_reason == ("lease_not_valid" if how == "lease" else "canceled")
    with db.reading(engine) as session:
        assert session.get(RunSummary, "run_1").cancel_requested is True
    assert active(step) == []


def test_a_control_of_a_type_the_node_does_not_know_changes_nothing(node):
    engine, keys = node
    step = _held_task(engine, keys)
    step.fake.answers[("POST", "/poll")] = (200, poll(
        control=[{"type": "pause", "task_id": "tk_1", "attempt": 1}]))
    again(step)
    assert task_row(engine).lost_at is None and states(step) == ["queued"]


def test_a_task_whose_run_can_no_longer_be_canceled_is_still_let_go(node):
    engine, keys = node
    step = _held_task(engine, keys)
    _run(engine, "COMPLETE", "awaiting_review")
    step.fake.answers[("POST", "/poll")] = (200, poll(
        control=[{"type": "cancel", "task_id": "tk_1", "attempt": 1}]))
    again(step)
    assert task_row(engine).lost_reason == "canceled" and active(step) == []
    with db.reading(engine) as session:
        assert session.get(RunSummary, "run_1").cancel_requested is not True


def test_an_end_the_coordinator_does_not_know_the_task_of_lets_it_go(node):
    engine, keys = node
    step = _held_task(engine, keys, {("POST", "/tasks/tk_1/attempts/1/events"): (404, {})})
    _run(engine, "SYSTEM_ERROR")
    again(step)
    again(step)
    assert len([p for p in step.fake.paths() if p.endswith("/events")]) == 1
    assert task_row(engine).lost_reason == "event_404" and active(step) == []


@pytest.mark.parametrize("valid", [{"valid": True}, {}, {"valid": None}, {"valid": "false"}],
                         ids=["valid", "no valid", "null", "a string"])
def test_only_a_lease_said_not_valid_lets_a_task_go(node, valid):
    engine, keys = node
    step = _held_task(engine, keys)
    step.fake.answers[("POST", "/poll")] = (200, poll(leases=[
        {"lease_id": "ls_tk_1_1", "expires_at": "2026-11-29T10:01:30Z"} | valid]))
    again(step)
    assert task_row(engine).lost_at is None and states(step) == ["queued"]


def test_a_run_another_attempt_still_holds_is_not_canceled(node):
    engine, keys = node
    step = _held_task(engine, keys)
    _run(engine, "RUNNING")
    first = step.fake.answers[("POST", "/poll")][1]["tasks"][0]
    step.fake.answers[("POST", "/poll")] = (200, poll(tasks=[next_attempt(first)]))
    step.fake.answers[("POST", "/tasks/tk_1/attempts/2/decision")] = (204, None)
    again(step)
    step.fake.answers[("POST", "/poll")] = (200, poll(
        control=[{"type": "cancel", "task_id": "tk_1", "attempt": 1}]))
    again(step)
    with db.reading(engine) as session:
        assert session.get(RunSummary, "run_1").cancel_requested is not True
    assert [(t["attempt"], t["state"]) for t in active(step)] == [(2, "running")]


# Results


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


@pytest.mark.parametrize("attempt", ["1/../../approvals", "one", None])
def test_an_attempt_that_is_not_a_number_sends_nothing(attempt):
    partial = {"node": NODE, "attempt": 1, "signature": "s", "ciphertext": None,
               "statement": {"predicate": {"task_id": "tk_1", "attempt": attempt}}}
    fake = FakeCoordinator({})
    with pytest.raises((TypeError, ValueError)):
        coordinator.Results(coordinator.Client("https://coordinator.test", send=fake)).post_result(
            partial)
    assert fake.calls == []


def test_a_task_id_cannot_leave_its_path():
    partial = {"node": NODE, "attempt": 1, "signature": "s", "ciphertext": None,
               "statement": {"predicate": {"task_id": "../approvals", "attempt": 1}}}
    fake = FakeCoordinator({("POST", "/tasks/..%2Fapprovals/attempts/1/commit"): (200, {})})
    coordinator.Results(coordinator.Client("https://coordinator.test", send=fake)).post_result(
        partial)
    assert fake.paths() == ["/tasks/..%2Fapprovals/attempts/1/commit"]
