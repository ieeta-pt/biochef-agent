"""A member whose binding token expired is not verified, so the version waits (SPEC 6.2.3).

Every member who runs jobs is verified before approval. The first renewal of their sealed
token can verify them where LS Login keeps the nonce (seen on the mock only, 7.3.5), and
check 1 refuses the requests of anyone not verified.
"""

import pytest

from node import identity, requests
from node.verify import Outcome
from store import db, repo
from store.errors import IdentityNotVerified
from store.states import RefusalCode
from tests.fixtures.federation import signed_request
from tests.store_support import NOW, add_version, fresh_database
from tests.test_node_verify import KEYS, MEMBER, NODE, NO_VISA, RECIPIENT, engine  # noqa: F401


@pytest.fixture
def two(tmp_path):
    _, bind = fresh_database(tmp_path)
    with db.writing(bind) as session:
        version = add_version(session, members=("m-01", "m-02")).id
    return bind, version


def approve(bind, version):
    with db.writing(bind) as session:
        repo.approve_study_version(session, version, now=NOW)


@pytest.mark.parametrize(("member", "error"), [
    ("m-02", identity.EXPIRED), ("m-01", identity.EXPIRED), ("m-02", identity.WRONG_NONCE),
    ("m-02", identity.NOT_VALID)],
    ids=["expired member", "expired proposer", "wrong nonce", "not valid"])
def test_every_member_who_runs_jobs_is_verified_before_approval(two, member, error):
    bind, version = two
    with db.writing(bind) as session:
        repo.mark_identity_failed(session, version, member, error)
    with pytest.raises(IdentityNotVerified):
        approve(bind, version)


def test_a_member_verified_from_their_token_no_longer_holds_up_the_approval(two):
    bind, version = two
    with db.writing(bind) as session:
        repo.mark_identity_failed(session, version, "m-02", identity.EXPIRED)
        repo.mark_identity_verified(session, version, "m-02", {"sub": "m-02@example.org"})
    approve(bind, version)


def run(bind, request_id):
    raw = signed_request(MEMBER, RECIPIENT, now=NOW, request_id=request_id)
    with db.writing(bind) as session:
        row = requests.receive(session, raw, now=NOW)
        return requests.check(session, KEYS, row.request_id, node=NODE, visas=NO_VISA, now=NOW)


def test_check_1_refuses_a_member_until_their_token_has_verified_them(engine):  # noqa: F811
    with db.writing(engine) as session:
        version = repo.study_version_named(session, "st", 1)
        repo.mark_identity_failed(session, version.id, "m-01", identity.EXPIRED)
    assert run(engine, "req_wait").failed_check is RefusalCode.BAD_SIGNATURE
    with db.writing(engine) as session:
        repo.mark_identity_verified(session, version.id, "m-01",
                                    {"sub": "m-01@lifescience-ri.eu"})
    assert run(engine, "req_after").outcome is Outcome.ACCEPTED


def test_the_inbox_card_follows_the_same_rule(two):
    from ui import views
    bind, version_id = two
    with db.writing(bind) as session:
        version = repo.get_study_version(session, version_id)
        # A result-only member has no keys, and holds nothing up.
        version.members = [*version.members, {"member": "m-03", "runs_jobs": False}]
        assert views._study_item(session, version, None)["pill"][0] != "bad"
        repo.mark_identity_failed(session, version_id, "m-02", identity.EXPIRED)
        assert views._study_item(session, version, None)["pill"] == (
            "bad", "Check failed · cannot be approved")
