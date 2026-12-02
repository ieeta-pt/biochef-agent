"""Against the mock LS Login: rotation, revocation and the Passport."""

import pytest

from node import lslogin
from tests.tre.sim import issuer

pytestmark = pytest.mark.tre


def test_renewal_rotates_and_revocation_ends_the_token(mock_login):
    client = lslogin.Client(issuer(), mock_login.CLIENT_ID)
    first = mock_login.login("ana@example.org")["refresh_token"]
    grant = client.refresh(first)
    assert grant.sub == "ana@example.org" and grant.refresh_token != first
    with pytest.raises(lslogin.TokenRejected):
        client.refresh(first)
    assert isinstance(client.passport(grant.access_token), list)
    client.revoke(grant.refresh_token)
    with pytest.raises(lslogin.TokenRejected):
        client.refresh(grant.refresh_token)
