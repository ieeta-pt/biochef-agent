"""The node's public document, and age encryption to a recipient."""

import hashlib
import json

from cryptography.hazmat.primitives import serialization

from node import age, keys


def test_export_prints_public_keys_only(tmp_path, monkeypatch, capsys):
    made = keys.init(tmp_path / "keys")
    monkeypatch.setenv("BIOCHEF_NODE_SIGNING_KEY", str(tmp_path / "keys" / keys.SIGNING_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_ENCRYPTION_KEY",
                       str(tmp_path / "keys" / keys.ENCRYPTION_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_NAME", "biodata-pt")
    assert keys.main(["export"]) == 0
    printed = capsys.readouterr().out
    document = json.loads(printed)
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
    assert keys.main(["export"]) == 1
    assert "BIOCHEF_NODE_NAME" in capsys.readouterr().err


def test_what_is_sealed_to_the_recipient_opens_with_the_node_key():
    node = keys.generate()
    sealed = age.encrypt(age.recipient(node), b"refresh-token")
    assert sealed.startswith(b"age-encryption.org/v1")
    assert age.decrypt(node, sealed) == b"refresh-token"


def test_the_fingerprint_is_the_coordinators():
    # coordinator models.Fingerprint: sha256: and the SHA-256 of the recipient string.
    recipient = "age1vpw3jerf7764tnxv0jvwg9umcmstqf2zxwvezp4xpeetjxwsgsdsesfryj"
    assert age.fingerprint(recipient) == (
        "sha256:" + hashlib.sha256(recipient.encode()).hexdigest())
