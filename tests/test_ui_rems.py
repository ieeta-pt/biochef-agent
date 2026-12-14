"""With REMS, the DAC's decision comes from the proposer's application, not a tick (6.2.4),
and in `own` mode a node's token LS Login refused is an alert on the Inbox (6.8)."""

from datetime import timedelta

from node import decisions
from node.policy import FakePolicyEngine
from store import db, repo
from store.fixtures import mock
from store.states import SubjectType
from tests.test_ui_screens import engine, post, settings, state_of, trail, v3  # noqa: F401
from tests.ui_support import KEYS, client_for


def rems_client(bind):
    return client_for(settings(rems=True), bind=bind, policy=FakePolicyEngine())


def rems_state(bind, version_id, state):
    with db.writing(bind) as session:
        version = repo.get_study_version(session, version_id)
        row = repo.put_acceptance(session, study_version_id=version_id,
                                  member=version.proposer, at=repo.utcnow(), raw=b"{}")
        row.rems_application_id, row.rems_state = 7, state


def test_without_the_dacs_approval_in_rems_approve_is_refused(engine, v3):  # noqa: F811
    client = rems_client(engine)
    rems_state(engine, v3, "application.state/submitted")
    text = client.get(f"/ui/inbox/study/{v3}").text
    assert 'name="dac_confirmed"' not in text
    assert "waiting for the DAC in REMS" in text
    response = post(client, f"/ui/_/inbox/study/{v3}/approve", dac_confirmed="on")
    assert response.status_code == 409
    assert state_of(engine, mock.CARDIO, 3) == "pending"


def test_once_rems_approves_the_approval_says_the_dac_confirmed(engine, v3):  # noqa: F811
    client = rems_client(engine)
    rems_state(engine, v3, "application.state/approved")
    response = post(client, f"/ui/_/inbox/study/{v3}/approve")
    assert response.status_code == 200, response.text
    with db.reading(engine) as session:
        row = repo.decisions_about(session, SubjectType.STUDY_VERSION, v3)[0]
    signed = decisions.verify(row.object_raw, row.signature, KEYS.signing.public_key())
    assert signed["dac_confirmed"] is True


def node_token(session, version_id, member, request_id, state):
    token = repo.add_member_token(session, study_version_id=version_id, member=member,
                                  ls_aai_id="x@example.org", request_id=request_id,
                                  token=b"x", ends_at=repo.utcnow() + timedelta(days=1))
    token.state, token.error = state, "invalid_token" if state == "rejected" else None


def test_a_rejected_token_is_an_alert_on_the_inbox(engine, v3):  # noqa: F811
    with db.writing(engine) as session:
        node_token(session, v3, repo.get_study_version(session, v3).proposer, "rq-1",
                   "rejected")
    text = rems_client(engine).get("/ui/inbox").text
    assert "a copy was renewed elsewhere" in text and "next request is exchanged" in text


def test_the_alert_goes_once_a_later_request_is_exchanged(engine, v3):  # noqa: F811
    with db.writing(engine) as session:
        proposer = repo.get_study_version(session, v3).proposer
        node_token(session, v3, proposer, "rq-1", "rejected")
        node_token(session, v3, proposer, "rq-2", "active")
    assert "next request is exchanged" not in rems_client(engine).get("/ui/inbox").text


def test_an_expired_binding_token_asks_for_the_keys_again(engine, v3):  # noqa: F811
    from node import identity
    with db.writing(engine) as session:
        version = repo.get_study_version(session, v3)
        repo.mark_identity_failed(session, v3, version.proposer, identity.EXPIRED)
    text = rems_client(engine).get(f"/ui/inbox/study/{v3}").text
    assert "Ask the proposer to register these keys again" in text
    assert "renewal" not in text and "sealed token" not in text


def test_a_member_whose_binding_token_expired_holds_up_the_approval(engine, v3):  # noqa: F811
    from node import identity
    with db.writing(engine) as session:
        version = repo.get_study_version(session, v3)
        others = [k.member for k in repo.member_keys(session, v3) if k.member != version.proposer]
        for member in others:
            repo.mark_identity_failed(session, v3, member, identity.EXPIRED)
    text = client_for(settings(), bind=engine, policy=FakePolicyEngine()).get(
        f"/ui/inbox/study/{v3}").text
    assert others and "✗ identity not verified" in text
    assert "This version cannot be approved" in text
