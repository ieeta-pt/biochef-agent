"""The node's two keys, and the certificate it shows the coordinator.

Ed25519 signs every decision and every result, so whoever holds it can approve
in this node's name. X25519 decrypts request payloads. Neither is something to
find out about later, so a key that is missing, unreadable or exposed stops the
service at start rather than at the first signature.

Readable by group or others counts as exposed, the same rule ssh applies, and a
key inside this repository counts too: one `git add .` away from being public.

`python -m node.keys init --out <dir>` makes both and prints their public
fingerprints, for registering the node with the federation. It never prints a
private key and never overwrites one, because a node that replaces its key
silently stops matching what the federation knows about it.

`python -m node.keys certificate --out <dir>` makes the TLS certificate and its
key. No authority signs it: the site list holds its SHA-256, and the coordinator
finds the node by it. So a new certificate is a new entry in the list.

`python -m node.keys export` prints the file a node sends to enter the site list
(biochef.node.v1): its public keys, the SHA-256 of its certificate, its member
token mode, and the datasets its operator wrote a public title for.
"""

import argparse
import base64
import hashlib
import json
import os
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SIGNING_FILE = "node-signing.pem"
ENCRYPTION_FILE = "node-encryption.pem"
CERTIFICATE_FILE = "node-certificate.pem"
CERTIFICATE_KEY_FILE = "node-certificate-key.pem"

CERTIFICATE_DAYS = 730
"""How long a certificate lasts. Replacing one takes a new site list, so not short."""

REPO_ROOT = Path(__file__).resolve().parent.parent


class NodeKeyError(Exception):
    """A key could not be used. Never carries any of the key's content."""


def _public_bytes(private_key):
    return private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def fingerprint(kind, private_key):
    """`ed25519:<sha256 of the raw public key>`, for registration."""
    return f"{kind}:{hashlib.sha256(_public_bytes(private_key)).hexdigest()}"


def short_fingerprint(full):
    """The form the page shows: first and last 4 hex characters."""
    kind, _, digest = full.partition(":")
    return f"{kind}:{digest[:4]}…{digest[-4:]}"


@dataclass(frozen=True)
class NodeKeys:
    signing: Ed25519PrivateKey
    encryption: X25519PrivateKey

    @property
    def signing_fingerprint(self):
        return fingerprint("ed25519", self.signing)

    @property
    def encryption_fingerprint(self):
        return fingerprint("x25519", self.encryption)

    def __repr__(self):
        return (f"NodeKeys({short_fingerprint(self.signing_fingerprint)}, "
                f"{short_fingerprint(self.encryption_fingerprint)})")


def generate():
    return NodeKeys(Ed25519PrivateKey.generate(), X25519PrivateKey.generate())


def _refuse_inside_the_repo(path, what):
    resolved = Path(os.path.realpath(path))
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise NodeKeyError(f"{what} is inside the repository ({resolved}); "
                           f"keys live outside it")


def _read(path, what):
    # Everything is checked on the open descriptor, so that the file checked is
    # the file read.
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError as failure:
        raise NodeKeyError(f"{what} at {path} cannot be read: "
                           f"{failure.strerror}") from None
    try:
        details = os.fstat(descriptor)
        if not stat.S_ISREG(details.st_mode):
            raise NodeKeyError(f"{what} at {path} is not a file")
        if details.st_mode & 0o077:
            raise NodeKeyError(
                f"{what} at {path} has mode "
                f"{stat.S_IMODE(details.st_mode):04o}; it must be readable by "
                f"its owner only (chmod 600)")
        with os.fdopen(os.dup(descriptor), "rb") as handle:
            return handle.read()
    finally:
        os.close(descriptor)


def _load(path, setting, expected):
    what = f"the key in {setting}"
    if not path:
        raise NodeKeyError(f"{setting} is not set. Create the keys with: "
                           f"python -m node.keys init --out <dir>")
    _refuse_inside_the_repo(path, what)
    data = _read(path, what)
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        # `from None`, and the library's message left out: what a parser says
        # about a key file has no business in a log.
        raise NodeKeyError(f"{what} at {path} is not an unencrypted PEM "
                           f"private key") from None
    if not isinstance(key, expected):
        raise NodeKeyError(f"{what} at {path} is the wrong type of key")
    return key


def load(signing_path=None, encryption_path=None):
    """Both keys, from the settings or the given paths, or a refusal."""
    return NodeKeys(
        _load(signing_path or os.getenv("BIOCHEF_NODE_SIGNING_KEY"),
              "BIOCHEF_NODE_SIGNING_KEY", Ed25519PrivateKey),
        _load(encryption_path or os.getenv("BIOCHEF_NODE_ENCRYPTION_KEY"),
              "BIOCHEF_NODE_ENCRYPTION_KEY", X25519PrivateKey),
    )


def _pem(private_key):
    return private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())


def _write_new(path, data):
    # O_EXCL so that a key already there is never replaced, and the mode given
    # at creation so that there is no moment when the file is wider than this.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def _new_files(out, *names):
    """The paths of `names` in `out`, which is made if needed. None may exist."""
    directory = Path(out)
    _refuse_inside_the_repo(directory, "the output directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = [directory / name for name in names]
    for path in paths:
        if os.path.lexists(path):
            raise NodeKeyError(f"{path} already exists; not replacing a key")
    return paths


def init(out):
    """Create both keys in `out`. Refuses to touch an existing key."""
    signing_path, encryption_path = _new_files(out, SIGNING_FILE, ENCRYPTION_FILE)
    keys = generate()
    _write_new(signing_path, _pem(keys.signing))
    _write_new(encryption_path, _pem(keys.encryption))
    return keys


@dataclass(frozen=True)
class Certificate:
    sha256: str
    """`sha256:<hex>` of the certificate in DER, the form the site list has."""
    expires_at: datetime


def _about(certificate):
    digest = hashlib.sha256(certificate.public_bytes(serialization.Encoding.DER))
    return Certificate(f"sha256:{digest.hexdigest()}", certificate.not_valid_after_utc)


def make_certificate(out, days=CERTIFICATE_DAYS, now=None):
    """Create the node's certificate and its key in `out`. Replaces neither.

    P-256, because every TLS server takes it. The subject says nothing about the
    node: the site list is what says whose certificate this is.
    """
    if days < 1:
        raise NodeKeyError("a certificate lasts at least one day")
    path, key_path = _new_files(out, CERTIFICATE_FILE, CERTIFICATE_KEY_FILE)
    now = now or datetime.now(timezone.utc)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "BioChef node")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        # A server whose clock is a little behind would refuse one from now.
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                       critical=False)
        .sign(key, hashes.SHA256()))
    _write_new(key_path, _pem(key))
    _write_new(path, certificate.public_bytes(serialization.Encoding.PEM))
    return _about(certificate)


def read_certificate(path=None):
    """The node's certificate, from the setting or the given path. Public: it has
    no mode to check."""
    path = path or (os.getenv("BIOCHEF_COORDINATOR_CLIENT_CERT") or "").strip()
    if not path:
        raise NodeKeyError("BIOCHEF_COORDINATOR_CLIENT_CERT is not set. Create the "
                           "certificate with: python -m node.keys certificate --out <dir>")
    what = f"the certificate in BIOCHEF_COORDINATOR_CLIENT_CERT at {path}"
    try:
        with open(path, "rb") as handle:
            return _about(x509.load_pem_x509_certificate(handle.read()))
    except OSError as failure:
        raise NodeKeyError(f"{what} cannot be read: {failure.strerror}") from None
    except ValueError:
        raise NodeKeyError(f"{what} is not a PEM certificate") from None


NODE_DOCUMENT = "biochef.node.v1"


def node_document(keys, node, member_token, certificate, datasets=()):
    """What a node sends to enter the site list: nothing private, in the list's forms.

    `member_token` is the node's mode (node/member_token.py). Outside `none` the
    document also names the scope a member's token needs, so the editor knows
    whether to seal one into each request for this node, and with what scope.
    `datasets` is what node/datasets.py's `published` says about them.
    """
    from node import age
    from node import member_token as modes

    if not node:
        raise NodeKeyError("BIOCHEF_NODE_NAME is not set: it names this node")
    spki = keys.signing.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    recipient = age.recipient(keys)
    document = {"v": NODE_DOCUMENT, "node": node, "encryption_key": recipient,
                "encryption_key_fingerprint": age.fingerprint(recipient),
                "signing_key": base64.b64encode(spki).decode(),
                "certificate": certificate.sha256,
                "member_token": member_token, "datasets": list(datasets)}
    if modes.scope(member_token):
        document["member_token_scope"] = modes.scope(member_token)
    return document


def _export():
    """The document, from the settings. What is left out of it goes to stderr."""
    from node import datasets, member_token

    node = (os.getenv("BIOCHEF_NODE_NAME") or "").strip()
    certificate = read_certificate()
    if certificate.expires_at <= datetime.now(timezone.utc):
        raise NodeKeyError(f"the certificate expired at {certificate.expires_at.isoformat()}. "
                           f"Create another in a new directory")
    bindings = (os.getenv("BIOCHEF_DATASET_BINDINGS_FILE") or "").strip()
    listed, untitled = [], []
    if bindings:
        try:
            listed, untitled = datasets.published(bindings, os.getenv("BIOCHEF_LOCAL_ROOT"))
        except datasets.BindingError as refused:
            raise NodeKeyError(str(refused)) from None
    document = node_document(load(), node, member_token.mode(), certificate, listed)
    for dataset_id in untitled:
        print(f"{dataset_id} has no title in {bindings}, so it is left out",
              file=sys.stderr)
    return document


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m node.keys")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("init", help="create the node's two keys")
    create.add_argument("--out", required=True, help="directory for the key files")
    tls = commands.add_parser("certificate",
                              help="create the certificate the coordinator knows the node by")
    tls.add_argument("--out", required=True, help="directory for the certificate and its key")
    tls.add_argument("--days", type=int, default=CERTIFICATE_DAYS,
                     help="how long it lasts (default: %(default)s)")
    commands.add_parser("export",
                        help="print the file to enter the site list with (biochef.node.v1)")
    args = parser.parse_args(argv)

    try:
        if args.command == "export":
            print(json.dumps(_export(), indent=2, sort_keys=True, ensure_ascii=False))
            return 0
        if args.command == "certificate":
            print(make_certificate(args.out, args.days).sha256)
            return 0
        keys = init(args.out)
    except (NodeKeyError, OSError, ValueError) as refused:
        print(refused, file=sys.stderr)
        return 1
    print(keys.signing_fingerprint)
    print(keys.encryption_fingerprint)
    return 0


if __name__ == "__main__":
    sys.exit(main())
