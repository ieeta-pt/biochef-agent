"""Against the mock LS Login: a sealed token goes through the vault, and a copy kills it."""

from datetime import timedelta

import pytest

from node import age, identity, keys, lslogin, tokens
from store import db, repo
from tests.fixtures.federation import Member
from tests.store_support import NOW, add_version, fresh_database
from tests.tre.sim import issuer

pytestmark = pytest.mark.tre


def test_the_vault_renews_and_a_copy_renewed_elsewhere_rejects_it(mock_login, tmp_path):
    _, engine = fresh_database(tmp_path)
    with db.writing(engine) as session:
        version = add_version(session, members=("ana",)).id
    node = keys.generate()
    client = lslogin.Client(issuer(), mock_login.CLIENT_ID)
    vault = tokens.Vault(engine, node, client)
    copy = mock_login.login("ana@example.org")["refresh_token"]
    sealed = age.encrypt(age.recipient(node), copy.encode())
    with db.writing(engine) as session:
        token_id = vault.store_sealed(
            session, study_version_id=version, member="ana", ls_aai_id="ana@example.org",
            sealed=sealed, expected_hash=tokens.sealed_hash(sealed),
            ends_at=NOW + timedelta(days=30), now=NOW).id
    assert vault.access_for(version, "ana", NOW)
    with pytest.raises(lslogin.TokenRejected):
        client.refresh(copy)                # the sealed original no longer works
    with db.reading(engine) as session:
        held = age.decrypt(node, repo.get_member_token(session, token_id).token).decode()
    client.refresh(held)                   # a copy of the node's token renewed elsewhere
    vault._access.clear()
    with pytest.raises(tokens.NoToken):
        vault.access_for(version, "ana", NOW + timedelta(minutes=1))



def test_a_token_got_with_the_keys_nonce_verifies_the_member(mock_login, tmp_path):
    """The binding token has expired; the first renewal's ID token stands in for it."""
    _, engine = fresh_database(tmp_path)
    signing_key, result_key = Member().jwk(), age.recipient(keys.generate())
    with db.writing(engine) as session:
        version = repo.add_study_version(
            session, study_id="st-tre", version=1, digest="sha256:st-tre", raw=b"{}",
            goal="g", proposer="ana", members=[{"member": "ana"}], nodes=[],
            datasets=["d"], output_rules={}, now=NOW).id
        repo.add_member_key(session, study_version_id=version, member="ana",
                            ls_aai_id="ana@example.org", signing_key=signing_key,
                            result_key=result_key, binding_token="expired")
        session.flush()
        repo.mark_identity_failed(session, version, "ana", identity.EXPIRED)
    node = keys.generate()
    vault = tokens.Vault(engine, node, lslogin.Client(issuer(), mock_login.CLIENT_ID))
    nonce = identity.member_keys_nonce(signing_key, result_key)
    sealed = age.encrypt(age.recipient(node),
                         mock_login.login("ana@example.org", nonce)["refresh_token"].encode())
    with db.writing(engine) as session:
        vault.store_sealed(session, study_version_id=version, member="ana",
                           ls_aai_id="ana@example.org", sealed=sealed,
                           expected_hash=tokens.sealed_hash(sealed),
                           ends_at=NOW + timedelta(days=30), now=NOW)
    vault.access_for(version, "ana", NOW)
    with db.reading(engine) as session:
        key = repo.member_keys(session, version)[0]
    assert key.identity_verified and key.identity_error is None
