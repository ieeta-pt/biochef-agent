"""The node's public document, and age encryption to a recipient."""

import json
from types import SimpleNamespace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from node import age, keys


def test_export_prints_public_keys_only(tmp_path, monkeypatch, capsys):
    made = keys.init(tmp_path / "keys")
    monkeypatch.setenv("BIOCHEF_NODE_SIGNING_KEY", str(tmp_path / "keys" / keys.SIGNING_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_ENCRYPTION_KEY",
                       str(tmp_path / "keys" / keys.ENCRYPTION_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_NAME", "biodata-pt")
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "request")
    assert keys.main(["export"]) == 0
    printed = capsys.readouterr().out
    document = json.loads(printed)
    # Exactly these: a new field could carry key material in a form the checks
    # below do not look for.
    assert set(document) == {"v", "node", "encryption_key", "encryption_key_fingerprint",
                             "signing_key", "member_token", "member_token_scope"}
    assert (document["member_token"], document["member_token_scope"]) == (
        "request", "openid ga4gh_passport_v1")
    assert document["v"] == "biochef.node.v1" and document["node"] == "biodata-pt"
    assert document["encryption_key"] == age.recipient(made)
    assert document["encryption_key_fingerprint"] == age.fingerprint(document["encryption_key"])
    for pem in (keys._pem(made.signing), keys._pem(made.encryption)):
        body = b"".join(pem.splitlines()[1:-1]).decode()
        assert body not in printed
    raw = made.encryption.private_bytes(serialization.Encoding.Raw,
                                        serialization.PrivateFormat.Raw,
                                        serialization.NoEncryption())
    assert age._bech32("age-secret-key-", raw).upper() not in printed.upper()


def test_export_needs_the_node_name(tmp_path, monkeypatch, capsys):
    keys.init(tmp_path / "keys")
    monkeypatch.setenv("BIOCHEF_NODE_SIGNING_KEY", str(tmp_path / "keys" / keys.SIGNING_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_ENCRYPTION_KEY",
                       str(tmp_path / "keys" / keys.ENCRYPTION_FILE))
    monkeypatch.delenv("BIOCHEF_NODE_NAME", raising=False)
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "request")
    assert keys.main(["export"]) == 1
    assert "BIOCHEF_NODE_NAME" in capsys.readouterr().err


def _keys_in_env(tmp_path, monkeypatch):
    made = keys.init(tmp_path / "keys")
    monkeypatch.setenv("BIOCHEF_NODE_SIGNING_KEY", str(tmp_path / "keys" / keys.SIGNING_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_ENCRYPTION_KEY",
                       str(tmp_path / "keys" / keys.ENCRYPTION_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_NAME", "biodata-pt")
    return made


def test_export_needs_the_member_token_mode(tmp_path, monkeypatch, capsys):
    _keys_in_env(tmp_path, monkeypatch)
    monkeypatch.delenv("BIOCHEF_MEMBER_TOKEN", raising=False)
    assert keys.main(["export"]) == 1
    assert "BIOCHEF_MEMBER_TOKEN" in capsys.readouterr().err


def test_a_node_in_none_names_no_scope(tmp_path, monkeypatch, capsys):
    _keys_in_env(tmp_path, monkeypatch)
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "none")
    assert keys.main(["export"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["member_token"] == "none" and "member_token_scope" not in document


def test_a_node_in_own_asks_for_offline_access(tmp_path, monkeypatch, capsys):
    _keys_in_env(tmp_path, monkeypatch)
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", "own")
    assert keys.main(["export"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["member_token_scope"] == "openid offline_access ga4gh_passport_v1"


def test_what_is_sealed_to_the_recipient_opens_with_the_node_key():
    node = keys.generate()
    sealed = age.encrypt(age.recipient(node), b"refresh-token")
    assert sealed.startswith(b"age-encryption.org/v1")
    assert age.decrypt(node, sealed) == b"refresh-token"


def test_the_fingerprint_is_the_coordinators():
    # coordinator models.Fingerprint: sha256: and the SHA-256 of the recipient string,
    # worked out once with sha256sum.
    recipient = "age1vpw3jerf7764tnxv0jvwg9umcmstqf2zxwvezp4xpeetjxwsgsdsesfryj"
    assert age.fingerprint(recipient) == (
        "sha256:38525fc13d909b3a9de9b91edfd0bde9014f0466d3f9b458d35e0da4d17ee379")


def test_the_recipient_is_ages_own():
    # age's testkit pair: the X25519 key of 32 bytes 0x42, and its recipient.
    node = SimpleNamespace(encryption=X25519PrivateKey.from_private_bytes(b"\x42" * 32))
    assert age.recipient(node) == (
        "age1zvkyg2lqzraa2lnjvqej32nkuu0ues2s82hzrye869xeexvn73equnujwj")
