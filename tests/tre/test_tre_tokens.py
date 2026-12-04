"""Against the mock LS Login: a request's token is exchanged, and a copy kills the node's."""

from datetime import timedelta

import pytest

from node import age, keys, lslogin, tokens
from store import db, repo
from tests.store_support import NOW, add_version, fresh_database
from tests.tre.sim import issuer, node_client

pytestmark = pytest.mark.tre


def test_the_node_exchanges_renews_and_a_copy_renewed_elsewhere_rejects_it(mock_login, tmp_path):
    _, engine = fresh_database(tmp_path)
    with db.writing(engine) as session:
        version = add_version(session, members=("ana",)).id
    node = keys.generate()
    client_id, secret_file = node_client()
    client = lslogin.Client(issuer(), client_id, lslogin.read_secret(secret_file))
    vault = tokens.Vault(engine, node, client)

    def request(request_id, at):
        return vault.exchange_for(
            version, "ana", ls_aai_id="ana@example.org", request_id=request_id,
            access_token=mock_login.login("ana@example.org")["access_token"],
            ends_at=NOW + timedelta(days=30), now=at)

    assert request("rq-1", NOW)
    vault._access.clear()
    assert vault.access_for(version, "ana", NOW)            # renewed with the node's secret
    with db.reading(engine) as session:
        token_id = repo.current_token(session, version, "ana").id
        held = age.decrypt(node, repo.get_member_token(session, token_id).token).decode()
    client.refresh(held)                                    # a copy renewed elsewhere
    vault._access.clear()
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "ana", NOW + timedelta(minutes=1))
    assert request("rq-2", NOW + timedelta(minutes=2))      # the next request exchanges again
    with db.reading(engine) as session:
        assert repo.current_token(session, version, "ana").request_id == "rq-2"
