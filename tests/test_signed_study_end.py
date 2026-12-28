"""A study that whoever proposed it ends early, with a signed end (node/intake.py).

The end reaches the version it names and every older one. A newer version brings
its own date, and approving it opens the study again.
"""

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from node import coordinator, intake, requests
from node.decisions import canonical
from node.verify import Outcome
from store import db, repo
from store.errors import Conflict
from store.states import RefusalCode as Code
from tests.fixtures.federation import Member, signed_request
from tests.store_support import NOW
from ui import views
from tests.test_node_verify import (KEYS, MEMBER, NO_VISA, NODE, RECIPIENT, LS_AAI,  # noqa: F401
                                    engine, run, run_at, stored)

FAR = NOW + timedelta(days=365)


def end(signer=MEMBER, *, study_id="st", version=1, ends_at=NOW, at=NOW, **extra):
    document = {"schema": "biochef.study-end.v1", "study_id": study_id, "version": version,
                "ends_at": f"{ends_at:%Y-%m-%dT%H:%M:%SZ}", "at": f"{at:%Y-%m-%dT%H:%M:%SZ}"}
    document |= extra
    return document | {"signature": {"alg": "ES256", "sig": signer.sign(document)}}


def receive(engine, document, now=NOW):
    with db.writing(engine) as session:
        row = intake.receive_end(session, canonical(document), now=now)
        return row and (row.study_id, row.version, row.ends_at)


def held(engine, study_id="st"):
    with db.reading(engine) as session:
        version = repo.study_version_named(session, study_id, 1)
        return repo.study_ends_at(session, version)


def events(tmp_path, name):
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    return [entry for entry in map(json.loads, lines) if entry.get("event") == name]


def version_ends(engine, at, version=1):
    with db.writing(engine) as session:
        repo.study_version_named(session, "st", version).ends_at = at


def add_version_two(engine, ends_at):
    """v2 of the same study, same member and key, waiting to be approved."""
    with db.writing(engine) as session:
        row = repo.add_study_version(
            session, study_id="st", version=2, digest="sha256:st2", raw=b"{}", goal="g",
            proposer="m-01", members=[{"member": "m-01"}], nodes=[],
            datasets=["EGAD1", "EGAD2"], output_rules={}, ends_at=ends_at, now=NOW)
        repo.add_member_key(session, study_version_id=row.id, member="m-01",
                            ls_aai_id=LS_AAI, signing_key=MEMBER.jwk(),
                            result_key="age1", binding_token="t")
        session.flush()
        repo.mark_identity_verified(session, row.id, "m-01", {"sub": LS_AAI})
        return row.id


def test_a_well_signed_end_is_kept_and_audited(engine, tmp_path):
    assert receive(engine, end(ends_at=NOW + timedelta(hours=1))) == (
        "st", 1, NOW + timedelta(hours=1))
    assert held(engine) == NOW + timedelta(hours=1)
    [event] = events(tmp_path, "node.study.ended_early")
    assert (event["study_id"], event["version"], event["ends_at"]) == (
        "st", 1, f"{NOW + timedelta(hours=1):%Y-%m-%dT%H:%M:%SZ}")


def test_from_the_end_check_3_refuses_with_study_ended(engine):
    receive(engine, end(ends_at=NOW + timedelta(hours=1)))
    assert run(engine).outcome is Outcome.ACCEPTED
    late = run_at(engine, NOW + timedelta(hours=1), request_id="req_2")
    assert late.failed_check is Code.STUDY_ENDED
    assert stored(engine, "req_2").failed_check == "study_ended"


def test_a_request_that_arrived_before_the_end_and_is_checked_after_is_refused(engine):
    raw = signed_request(MEMBER, RECIPIENT, now=NOW, not_after=NOW + timedelta(hours=2))
    with db.writing(engine) as session:
        requests.receive(session, raw, now=NOW)
    receive(engine, end(ends_at=NOW + timedelta(minutes=1)))
    with db.writing(engine) as session:
        result = requests.check(session, KEYS, "req_1", node=NODE, visas=NO_VISA,
                                now=NOW + timedelta(minutes=2))
    assert result.failed_check is Code.STUDY_ENDED


@pytest.mark.parametrize(("document", "message"), [
    (lambda: end(Member()), "signature"),
    (lambda: end(study_id="st-other"), "does not hold"),
    (lambda: end(schema="biochef.study-end.v2"), "biochef.study-end.v1"),
    (lambda: end(version=0), "names no version"),
    (lambda: end(version=True), "names no version"),
    (lambda: end(ends_at=NOW) | {"ends_at": "tomorrow"}, "ends_at"),
    (lambda: {key: value for key, value in end().items() if key != "signature"},
     "signature"),
])
def test_an_end_that_fails_a_check_is_not_kept(engine, document, message):
    with pytest.raises(intake.IntakeError, match=message):
        receive(engine, document())
    assert held(engine) is None


def test_an_end_signed_by_another_member_is_not_kept(engine):
    other = Member()
    with db.writing(engine) as session:
        version = repo.study_version_named(session, "st", 1)
        repo.add_member_key(session, study_version_id=version.id, member="m-02",
                            ls_aai_id="m-02@example.org", signing_key=other.jwk(),
                            result_key="age1", binding_token="t")
    with pytest.raises(intake.IntakeError, match="proposer's signature"):
        receive(engine, end(other))
    assert held(engine) is None


def test_an_end_later_than_its_version_is_not_kept(engine):
    version_ends(engine, NOW + timedelta(days=10))
    with pytest.raises(intake.IntakeError, match="later than the version"):
        receive(engine, end(ends_at=NOW + timedelta(days=11)))
    assert held(engine) == NOW + timedelta(days=10)


def test_the_same_end_twice_changes_nothing_and_is_audited_once(engine, tmp_path):
    document = end(ends_at=NOW + timedelta(hours=1))
    assert receive(engine, document) is not None
    assert receive(engine, document) is None
    assert len(events(tmp_path, "node.study.ended_early")) == 1


def test_for_one_version_the_earlier_end_is_kept(engine):
    receive(engine, end(ends_at=NOW + timedelta(hours=2)))
    assert receive(engine, end(ends_at=NOW + timedelta(hours=1))) is not None
    with pytest.raises(intake.IntakeError, match="later end"):
        receive(engine, end(ends_at=NOW + timedelta(hours=3)))
    assert held(engine) == NOW + timedelta(hours=1)


def test_the_earlier_of_the_two_dates_is_the_end(engine):
    version_ends(engine, NOW + timedelta(hours=1))
    receive(engine, end(ends_at=NOW + timedelta(hours=1)))
    assert held(engine) == NOW + timedelta(hours=1)
    version_ends(engine, NOW + timedelta(minutes=30))
    assert held(engine) == NOW + timedelta(minutes=30)


def test_an_end_that_came_before_the_approval_stops_the_approval(engine):
    version_two = add_version_two(engine, FAR)
    receive(engine, end(version=2, ends_at=NOW))
    with db.writing(engine) as session:
        with pytest.raises(Conflict, match="cannot be approved"):
            repo.approve_study_version(session, version_two, now=NOW)
    with db.reading(engine) as session:
        assert repo.get_study_version(session, version_two).state == "pending"
        assert repo.study_version_named(session, "st", 1).state == "approved"


def test_a_scheduled_end_does_not_stop_an_approval_before_it(engine):
    version_two = add_version_two(engine, FAR)
    receive(engine, end(version=2, ends_at=NOW + timedelta(hours=1)))
    with db.writing(engine) as session:
        repo.approve_study_version(session, version_two, now=NOW)
        assert repo.get_study_version(session, version_two).state == "approved"


def test_an_end_of_v1_then_v2_with_its_own_date_opens_the_study_again(engine):
    receive(engine, end(ends_at=NOW))
    assert run(engine).failed_check is Code.STUDY_ENDED
    version_two = add_version_two(engine, FAR)
    with db.writing(engine) as session:
        repo.approve_study_version(session, version_two, now=NOW)
    reopened = run_at(engine, NOW + timedelta(minutes=1), request_id="req_2",
                      study_version=2, study_digest="sha256:st2")
    # Past check 3: v2 has no workflow approved yet.
    assert reopened.failed_check is Code.WORKFLOW_NOT_APPROVED


def test_a_node_that_holds_only_v1_ends_it_on_an_end_that_names_v2(engine):
    assert receive(engine, end(version=2, ends_at=NOW)) == ("st", 2, NOW)
    assert held(engine) == NOW
    assert run(engine).failed_check is Code.STUDY_ENDED


def test_an_end_of_v1_does_not_end_v2(engine):
    add_version_two(engine, FAR)
    receive(engine, end(version=1, ends_at=NOW))
    with db.reading(engine) as session:
        assert repo.study_ends_at(session, repo.study_version_named(session, "st", 2)) == FAR


# The end of the shared test documents, with the version it names.

VECTOR_STUDY = "sha256:cf60705b38cc6ff3b2be5edc530111985d72658472573986a8c8eba6fefa4e61"
VECTOR_KEY = {"crv": "P-256", "kty": "EC", "x": "TDYkbDdmrN8dVGq-05tmyy1CFLOea4m90BTOCvQXY4U",
              "y": "8hTUUHdFFadsn3zjZnVv4MhH16nRo6f8GOisdK4ZzO0"}
VECTOR_OTHER_KEY = {"crv": "P-256", "kty": "EC",
                    "x": "iUzxk6_veg35znRAG_lTLd9GmlHMrN1ps_B2wC19XXc",
                    "y": "NpFEO-o1-zz1jc_fNGdcCuGSEKWjiELpwXV1Jtn2V5o"}
VECTOR_END = {"schema": "biochef.study-end.v1", "study_id": VECTOR_STUDY, "version": 1,
              "ends_at": "2027-01-15T18:00:00Z", "at": "2027-01-15T18:00:00Z",
              "signature": {"alg": "ES256", "sig": "Ak0Hj76Aab2aWmTuAOp7WayD5sNKaApkCUl2O"
                                                   "KlM9Esr2zpc--gbMS2QYwsaQPVldYNqYNrC"
                                                   "mCXdluve2emIbQ"}}


def vector_version(engine, proposer_key):
    with db.writing(engine) as session:
        row = repo.add_study_version(
            session, study_id=VECTOR_STUDY, version=1, digest="sha256:5652c10a",
            raw=b"{}", goal="Read statistics of the reads of two nodes", proposer="m-01",
            members=[{"member": "m-01"}, {"member": "m-02"}], nodes=[], datasets=[],
            output_rules={}, ends_at=datetime(2027, 6, 30, 23, 59, 59, tzinfo=timezone.utc),
            now=NOW)
        repo.add_member_key(session, study_version_id=row.id, member="m-01",
                            ls_aai_id="a@example.org", signing_key=proposer_key,
                            result_key="age1", binding_token="t")


def test_the_shared_end_is_taken_with_the_proposers_key(engine):
    vector_version(engine, VECTOR_KEY)
    with db.writing(engine) as session:
        row = intake.receive_end(session, canonical(VECTOR_END), now=NOW)
        assert (row.study_id, row.version) == (VECTOR_STUDY, 1)


def test_the_shared_end_is_refused_with_the_other_members_key(engine):
    vector_version(engine, VECTOR_OTHER_KEY)
    with db.writing(engine) as session, pytest.raises(intake.IntakeError):
        intake.receive_end(session, canonical(VECTOR_END), now=NOW)


# From the poll

AGENT = {"version": "0.1.0", "profile": "tre", "runner": "subprocess",
         "signing_mode": "off", "state": "alive"}


class Coordinator:
    def __init__(self, answer):
        self.answer = answer

    def __call__(self, method, url, headers, data):
        if url.endswith("/poll"):
            return 200, {}, json.dumps(self.answer).encode()
        return 404, {}, b"{}"


def poller(engine, answer):
    client = coordinator.Client("https://coordinator.test", send=Coordinator(answer))
    return coordinator.Poller(engine, KEYS, client, node=NODE, agent=AGENT)


def poll(**fields):
    return {"next_poll_after_s": 30, "leases": [], "tasks": [], "pending_approvals": [],
            "acceptances": [], "control": []} | fields


def tick(step, now=NOW):
    step._due = 0
    step.tick(now)


def test_the_poll_hands_each_end_to_the_intake(engine):
    tick(poller(engine, poll(study_ends=[end(ends_at=NOW + timedelta(hours=1))])))
    assert held(engine) == NOW + timedelta(hours=1)


def test_a_poll_without_ends_still_works(engine):
    tick(poller(engine, poll()))
    assert held(engine) is None


def test_a_refused_end_is_logged_once_however_often_it_comes(engine, caplog):
    step = poller(engine, poll(study_ends=[end(Member()), "not an end"]))
    with caplog.at_level(logging.WARNING, logger="node.coordinator"):
        for _ in range(3):
            tick(step)
    refused = [r for r in caplog.records if "study end of st v1 refused" in r.getMessage()]
    assert len(refused) == 1
    assert held(engine) is None


def test_a_bad_end_does_not_keep_the_good_one_out(engine):
    tick(poller(engine, poll(study_ends=[end(Member()), end(ends_at=NOW)])))
    assert held(engine) == NOW


def test_the_audit_says_it_in_words():
    entry = {"event": "node.study.ended_early", "study_id": "st", "version": 1,
             "ends_at": "2026-11-05T12:00:00Z"}
    label = views.EVENT_LABELS["node.study.ended_early"](entry)
    assert label == "Study st v1 ended early by who proposed it, at 2026-11-05T12:00:00Z"
