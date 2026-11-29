"""A member whose binding token only expired waits for their sealed token (SPEC 6.2.3, 7.3.5).

They don't hold up the approval, and check 1 refuses their requests until the first
renewal of their token has verified them. The proposer, and any real failure, still block.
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


def test_a_member_waiting_for_their_token_does_not_hold_up_the_approval(two):
    bind, version = two
    with db.writing(bind) as session:
        repo.mark_identity_failed(session, version, "m-02", identity.EXPIRED)
    approve(bind, version)


@pytest.mark.parametrize(("member", "error"), [
    ("m-01", identity.EXPIRED), ("m-02", identity.WRONG_NONCE), ("m-02", identity.NOT_VALID)],
    ids=["expired proposer", "wrong nonce", "not valid"])
def test_the_proposer_and_a_real_failure_still_block(two, member, error):
    bind, version = two
    with db.writing(bind) as session:
        repo.mark_identity_failed(session, version, member, error)
    with pytest.raises(IdentityNotVerified):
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
