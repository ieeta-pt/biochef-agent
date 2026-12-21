"""The node's certificate, the file it enters the site list with, and real mTLS."""

import hashlib
import http.server
import ipaddress
import json
import os
import re
import ssl
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from node import coordinator, keys as node_keys
from node.keys import NodeKeyError
from tests.store_support import REPO_ROOT
from tests.ui_support import client_for, dev_settings

BINDINGS = """
EGAD1:
  type: localpath
  location: cardio
  visa_value: https://dac.example.org/private-value
  title: Cardiology cohort
  description: >
    Whole genomes, as FASTQ.
EGAD2:
  type: localpath
  location: cardio
"""


@pytest.fixture
def made(tmp_path):
    directory = tmp_path / "keys"
    return directory, node_keys.make_certificate(directory)


@pytest.fixture
def node(tmp_path, monkeypatch, made):
    """A node's settings, with both keys, the certificate and one data folder."""
    directory, _ = made
    node_keys.init(directory)
    (tmp_path / "data" / "cardio").mkdir(parents=True)
    (tmp_path / "datasets.yaml").write_text(BINDINGS)
    for name, value in {
            "BIOCHEF_NODE_NAME": "silo-a", "BIOCHEF_MEMBER_TOKEN": "request",
            "BIOCHEF_NODE_SIGNING_KEY": directory / node_keys.SIGNING_FILE,
            "BIOCHEF_NODE_ENCRYPTION_KEY": directory / node_keys.ENCRYPTION_FILE,
            "BIOCHEF_COORDINATOR_CLIENT_CERT": directory / node_keys.CERTIFICATE_FILE,
            "BIOCHEF_COORDINATOR_CLIENT_KEY": directory / node_keys.CERTIFICATE_KEY_FILE,
            "BIOCHEF_LOCAL_ROOT": tmp_path / "data",
            "BIOCHEF_DATASET_BINDINGS_FILE": tmp_path / "datasets.yaml"}.items():
        monkeypatch.setenv(name, str(value))
    return tmp_path


# Making it


def test_both_files_are_the_owners_only_and_the_key_is_not_printed(tmp_path, capsys):
    directory = tmp_path / "keys"
    assert node_keys.main(["certificate", "--out", str(directory)]) == 0
    for name in (node_keys.CERTIFICATE_FILE, node_keys.CERTIFICATE_KEY_FILE):
        assert (directory / name).stat().st_mode & 0o777 == 0o600
    said = capsys.readouterr()
    assert re.fullmatch(r"sha256:[0-9a-f]{64}\n", said.out) and said.err == ""


def test_the_fingerprint_is_of_the_certificate_in_der(made):
    directory, about = made
    der = ssl.PEM_cert_to_DER_cert((directory / node_keys.CERTIFICATE_FILE).read_text())
    assert about.sha256 == "sha256:" + hashlib.sha256(der).hexdigest()
    assert node_keys.read_certificate(directory / node_keys.CERTIFICATE_FILE) == about


def test_it_lasts_two_years_or_as_asked(made, tmp_path):
    now = datetime.now(timezone.utc)
    assert timedelta(days=729) < made[1].expires_at - now <= timedelta(days=730)
    short = node_keys.make_certificate(tmp_path / "short", days=30)
    assert timedelta(days=29) < short.expires_at - now <= timedelta(days=30, minutes=1)
    with pytest.raises(NodeKeyError, match="at least one day"):
        node_keys.make_certificate(tmp_path / "none", days=0)


@pytest.mark.parametrize("existing", [node_keys.CERTIFICATE_FILE,
                                      node_keys.CERTIFICATE_KEY_FILE])
def test_neither_file_is_ever_replaced(tmp_path, existing):
    (tmp_path / existing).write_bytes(b"precious")
    with pytest.raises(NodeKeyError, match="not replacing"):
        node_keys.make_certificate(tmp_path)
    assert (tmp_path / existing).read_bytes() == b"precious"
    assert os.listdir(tmp_path) == [existing]


def test_it_is_not_made_inside_the_repository():
    with pytest.raises(NodeKeyError, match="inside the repository"):
        node_keys.make_certificate(REPO_ROOT / "keys")
    assert not (REPO_ROOT / "keys").exists()


# The file for the site list


def export(capsys):
    code = node_keys.main(["export"])
    said = capsys.readouterr()
    return code, said.out, said.err


def test_the_export_has_the_keys_the_certificate_and_the_titled_datasets(node, capsys):
    code, out, err = export(capsys)
    document = json.loads(out)
    assert code == 0 and document["v"] == "biochef.node.v1" and document["node"] == "silo-a"
    assert document["certificate"] == node_keys.read_certificate().sha256
    assert document["member_token"] == "request" and document["member_token_scope"]
    assert document["datasets"] == [{"id": "EGAD1", "title": "Cardiology cohort",
                                     "description": "Whole genomes, as FASTQ."}]
    assert "EGAD2 has no title" in err


def test_nothing_private_is_exported(node, capsys):
    _, out, _ = export(capsys)
    for private in ("cardio", "private-value", "EGAD2", "PRIVATE", str(node)):
        assert private not in out


def test_a_node_with_no_bindings_file_exports_no_datasets(node, capsys, monkeypatch):
    monkeypatch.delenv("BIOCHEF_DATASET_BINDINGS_FILE")
    code, out, err = export(capsys)
    assert code == 0 and json.loads(out)["datasets"] == [] and err == ""


@pytest.mark.parametrize("title", ["[a, list]", '""', "3", '"two\\nlines"', "x" * 201])
def test_a_title_that_is_not_one_line_of_text_is_refused(node, capsys, title):
    (node / "datasets.yaml").write_text(
        f"EGAD1: {{type: localpath, location: cardio, title: {title}}}")
    code, out, err = export(capsys)
    assert code == 1 and out == "" and "EGAD1: the title is" in err


def test_a_folder_needs_the_data_root(node, capsys, monkeypatch):
    monkeypatch.delenv("BIOCHEF_LOCAL_ROOT")
    code, out, err = export(capsys)
    assert code == 1 and out == "" and err.count("\n") == 1
    assert "BIOCHEF_LOCAL_ROOT is not set" in err


def test_no_certificate_says_how_to_make_one(node, capsys, monkeypatch):
    monkeypatch.delenv("BIOCHEF_COORDINATOR_CLIENT_CERT")
    code, out, err = export(capsys)
    assert code == 1 and out == "" and "python -m node.keys certificate" in err


def test_a_file_that_is_no_certificate_is_refused(node, capsys, monkeypatch):
    monkeypatch.setenv("BIOCHEF_COORDINATOR_CLIENT_CERT",
                       os.environ["BIOCHEF_COORDINATOR_CLIENT_KEY"])
    code, out, err = export(capsys)
    assert code == 1 and out == "" and "is not a PEM certificate" in err


def test_an_expired_certificate_is_not_exported(node, capsys, monkeypatch):
    node_keys.make_certificate(node / "old", days=1,
                               now=datetime.now(timezone.utc) - timedelta(days=2))
    monkeypatch.setenv("BIOCHEF_COORDINATOR_CLIENT_CERT",
                       str(node / "old" / node_keys.CERTIFICATE_FILE))
    code, out, err = export(capsys)
    assert code == 1 and out == "" and "expired" in err


# Renewing it


CERT, KEY = node_keys.CERTIFICATE_SETTINGS


def renew(capsys):
    code = node_keys.main(["renew"])
    said = capsys.readouterr()
    return code, said.out, said.err


def on_disk():
    """What a start would load: the certificate's fingerprint, if its key is the one there."""
    ssl.create_default_context().load_cert_chain(os.environ[CERT], os.environ[KEY])
    return node_keys.read_certificate().sha256


def waits():
    found = node_keys.next_certificate(os.environ[CERT])
    return found and found.sha256


def test_the_next_one_waits_beside_the_current_one(node, capsys):
    before = on_disk()
    code, out, err = renew(capsys)
    document = json.loads(out)
    assert code == 0 and document["certificate"] == waits() != before
    assert "PRIVATE" not in out + err and "waits until a site list has it" in err
    assert os.stat(node_keys.next_path(os.environ[CERT])).st_mode & 0o777 == 0o600
    assert on_disk() == before
    # The rest is what the export says, and the same file comes out again.
    assert document | {"certificate": before} == json.loads(export(capsys)[1])
    assert renew(capsys)[1] == out


def test_one_that_waited_until_it_expired_is_not_replaced(node, capsys):
    long_ago = datetime.now(timezone.utc) - timedelta(days=3)
    made = node_keys.renew(days=1, now=long_ago)
    code, out, err = renew(capsys)
    assert code == 1 and out == "" and "Delete" in err and waits() == made.sha256


@pytest.mark.parametrize("same_file", [True, False])
def test_renewing_needs_the_key_in_a_file_of_its_own(node, capsys, monkeypatch, same_file):
    monkeypatch.setenv(KEY, os.environ[CERT] if same_file else "")
    code, out, err = renew(capsys)
    assert code == 1 and out == "" and KEY in err and waits() is None


def test_a_key_others_can_read_is_refused(node, capsys, monkeypatch):
    monkeypatch.setenv("BIOCHEF_COORDINATOR_URL", "https://127.0.0.1:1")
    os.chmod(os.environ[KEY], 0o640)
    with pytest.raises(NodeKeyError, match=f"{KEY} .*mode 0640"):
        coordinator.Client.from_settings()
    assert renew(capsys)[0] == 1 and waits() is None


# The Node screen


def test_the_node_screen_shows_it(made):
    directory, about = made
    path = str(directory / node_keys.CERTIFICATE_FILE)
    text = client_for(dev_settings(certificate=path)).get("/ui/node").text
    assert about.sha256 in text and f"{about.sha256[:11]}…{about.sha256[-4:]}" in text
    # With its year: it is years away, and a day alone would read as one just gone.
    assert re.search(rf"Certificate valid until \d+ \w+ {about.expires_at.year}<", text)
    assert "PRIVATE" not in text


def test_the_node_screen_says_when_there_is_none_or_it_is_over(tmp_path):
    assert "No certificate for the coordinator yet" in client_for(
        dev_settings()).get("/ui/node").text
    missing = client_for(dev_settings(certificate=str(tmp_path / "gone.pem")))
    assert "cannot be read" in missing.get("/ui/node").text
    node_keys.make_certificate(tmp_path, days=1,
                               now=datetime.now(timezone.utc) - timedelta(days=2))
    over = client_for(dev_settings(certificate=str(tmp_path / node_keys.CERTIFICATE_FILE)))
    text = over.get("/ui/node").text
    assert "Certificate expired" in text and "the coordinator refuses this node" in text


@pytest.mark.parametrize("days, asked", [(31, False), (29, True)])
def test_the_node_screen_asks_for_the_next_one_in_time(node, days, asked):
    node_keys.make_certificate(node / "short", days=days)
    path = str(node / "short" / node_keys.CERTIFICATE_FILE)
    text = client_for(dev_settings(certificate=path)).get("/ui/node").text
    assert ("python -m node.keys renew" in text) == asked
    assert "Certificate valid until" in text


def test_the_node_screen_says_that_the_next_one_waits(node, capsys):
    renew(capsys)
    page = client_for(dev_settings(certificate=os.environ[CERT]))
    text = page.get("/ui/node").text
    assert f"The next one, {node_keys.short_fingerprint(waits())}, waits" in text
    os.chmod(node_keys.next_path(os.environ[CERT]), 0o644)
    assert "the next certificate at" in page.get("/ui/node").text


# Over real mTLS


def _authority_and_server(directory):
    """A certificate authority's file, and a certificate it signed for 127.0.0.1."""
    now = datetime.now(timezone.utc)
    ca_key, key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "authority")])
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "coordinator")])

    def sign(subject, public_key, *extensions):
        made = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
                .public_key(public_key).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=1)))
        # From 3.13 Python takes an authority only if it is as RFC 5280 says.
        for extension in (x509.SubjectKeyIdentifier.from_public_key(public_key),
                          x509.AuthorityKeyIdentifier.from_issuer_public_key(
                              ca_key.public_key()), *extensions):
            made = made.add_extension(
                extension, critical=isinstance(extension, x509.BasicConstraints))
        return made.sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    usage = dict.fromkeys(("digital_signature", "content_commitment", "key_encipherment",
                           "data_encipherment", "key_agreement", "encipher_only",
                           "decipher_only", "crl_sign"), False)
    (directory / "ca.pem").write_bytes(sign(
        ca_name, ca_key.public_key(), x509.BasicConstraints(True, None),
        x509.KeyUsage(key_cert_sign=True, **usage)))
    (directory / "server.pem").write_bytes(node_keys._pem(key) + sign(
        name, key.public_key(), x509.SubjectAlternativeName(
            [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])))
    return directory / "ca.pem", directory / "server.pem"


@pytest.fixture
def server(tmp_path, node, monkeypatch):
    """A coordinator that wants a client certificate, and notes whose it got. It answers
    `others` to one that is not in `listed`."""
    ca, server_file = _authority_and_server(tmp_path)
    seen = []
    state = SimpleNamespace(ca=ca, seen=seen, listed={on_disk()}, others=403)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            der = self.connection.getpeercert(binary_form=True)
            seen.append("sha256:" + hashlib.sha256(der).hexdigest())
            self.send_response(200 if seen[-1] in state.listed else
                               state.others.pop(0) if isinstance(state.others, list)
                               else state.others)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(server_file)
    context.verify_mode = ssl.CERT_REQUIRED
    # Each certificate it is given is trusted as it is, whatever its name.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    context.load_verify_locations(os.environ["BIOCHEF_COORDINATOR_CLIENT_CERT"])
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *args: None
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("BIOCHEF_COORDINATOR_URL", f"https://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.delenv("BIOCHEF_COORDINATOR_CA", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    state.takes = context.load_verify_locations
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def mtls(server):
    return server.ca, server.seen


def test_the_coordinator_sees_the_certificate_the_export_names(mtls, capsys, monkeypatch):
    ca, seen = mtls
    monkeypatch.setenv("BIOCHEF_COORDINATOR_CA", str(ca))
    assert coordinator.Client.from_settings().json("GET", "/poll") == {}
    _, out, _ = export(capsys)
    assert seen == [json.loads(out)["certificate"]]


def test_without_a_ca_file_a_public_authority_is_enough(mtls, monkeypatch):
    """SSL_CERT_FILE stands in for this machine's public authorities."""
    ca, seen = mtls
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    assert coordinator.Client.from_settings().json("GET", "/poll") == {}
    assert len(seen) == 1


def test_without_a_ca_file_any_other_coordinator_is_refused(mtls):
    _, seen = mtls
    with pytest.raises(coordinator.CoordinatorError, match="SSLCertVerificationError"):
        coordinator.Client.from_settings().json("GET", "/poll")
    assert seen == []


def test_a_ca_file_is_trusted_in_place_of_the_public_ones(mtls, node, monkeypatch):
    ca, seen = mtls
    (node / "other").mkdir()
    other, _ = _authority_and_server(node / "other")
    monkeypatch.setenv("SSL_CERT_FILE", str(ca))
    monkeypatch.setenv("BIOCHEF_COORDINATOR_CA", str(other))
    with pytest.raises(coordinator.CoordinatorError, match="SSLCertVerificationError"):
        coordinator.Client.from_settings().json("GET", "/poll")
    assert seen == []


@pytest.fixture
def renewed(server, capsys, monkeypatch, tmp_path):
    """A node in contact, whose next certificate waits: (server, client, old, new)."""
    monkeypatch.setenv("BIOCHEF_COORDINATOR_CA", str(server.ca))
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    client, old = coordinator.Client.from_settings(), on_disk()
    renew(capsys)
    server.takes(node_keys.next_path(os.environ[CERT]))
    client.json("GET", "/poll")
    assert server.seen == [old]
    server.seen.clear()
    return server, client, old, waits()


def switches(tmp_path):
    trail = tmp_path / "audit.jsonl"
    events = map(json.loads, trail.read_text().splitlines()) if trail.exists() else ()
    return [(event["previous"], event["certificate"]) for event in events
            if event["event"] == coordinator.EVENT_CERTIFICATE_RENEWED]


def test_the_next_one_takes_over_once_the_coordinator_wants_it(renewed, tmp_path):
    server, client, old, new = renewed
    server.listed = {new}
    assert client.json("GET", "/poll") == {}
    assert server.seen == [old, new] and switches(tmp_path) == [(old, new)]
    assert on_disk() == new and waits() is None
    for name in (CERT, KEY):
        assert os.stat(os.environ[name]).st_mode & 0o777 == 0o600
    client.json("GET", "/poll")
    coordinator.Client.from_settings().json("GET", "/poll")
    assert server.seen == [old, new, new, new] and len(switches(tmp_path)) == 1


@pytest.mark.parametrize("second", [403, 503, 404])
def test_the_first_refusal_stands_when_the_next_one_is_not_taken(renewed, tmp_path, second):
    server, client, old, new = renewed
    server.listed, server.others = set(), [403, second]
    with pytest.raises(coordinator.CoordinatorError, match="403"):
        client.json("GET", "/poll")
    assert server.seen == [old, new] and switches(tmp_path) == []
    assert on_disk() == old and waits() == new


@pytest.mark.parametrize("status", [401, 404, 409, 503])
def test_only_a_403_is_asked_again(renewed, status):
    server, client, old, new = renewed
    server.listed, server.others = {new}, status
    with pytest.raises(coordinator.CoordinatorError, match=str(status)):
        client.json("GET", "/poll")
    assert server.seen == [old] and on_disk() == old


@pytest.mark.parametrize("stopped_at, seen", [(KEY, "old new"), (CERT, "new"), (None, "new")])
def test_a_replacement_that_stopped_half_way_is_finished_at_the_next_start(
        renewed, monkeypatch, stopped_at, seen):
    """Stopped before the key, before the certificate, or with the waiting file still there."""
    server, client, old, new = renewed
    server.listed = {new}
    path = os.environ[stopped_at] if stopped_at else node_keys.next_path(os.environ[CERT])
    real = {name: getattr(os, name) for name in ("replace", "unlink")}

    def stops(name):
        def call(*args):
            if args[-1] == path:
                raise KeyboardInterrupt
            real[name](*args)
        return call

    with monkeypatch.context() as patched:
        for name in real:
            patched.setattr(node_keys.os, name, stops(name))
        with pytest.raises(KeyboardInterrupt):
            client.json("GET", "/poll")
    assert waits() == new
    server.seen.clear()
    coordinator.Client.from_settings().json("GET", "/poll")
    assert server.seen == [{"old": old, "new": new}[name] for name in seen.split()]
    assert on_disk() == new and waits() is None
    assert not list(node_keys.Path(os.environ[CERT]).parent.glob("*.partial"))


def test_another_process_may_have_replaced_it(renewed, tmp_path):
    server, client, old, new = renewed
    server.listed = {new}
    coordinator.Client.from_settings().json("GET", "/poll")
    server.seen.clear()
    client.json("GET", "/poll")
    client.json("GET", "/poll")
    assert server.seen == [old, new, new] and switches(tmp_path) == [(old, new)]


def test_files_that_cannot_be_replaced_do_not_stop_the_node(renewed, monkeypatch, caplog):
    server, client, old, new = renewed
    server.listed = {new}

    def refused(*args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(node_keys, "_put", refused)
    client.json("GET", "/poll")
    client.json("GET", "/poll")
    assert server.seen == [old, new, new] and "is in use" in caplog.text
    assert on_disk() == old and waits() == new
    coordinator.Client.from_settings().json("GET", "/poll")


def test_no_switch_without_its_record(renewed, monkeypatch, tmp_path):
    server, client, old, new = renewed
    server.listed = {new}
    monkeypatch.setenv("BIOCHEF_AUDIT_LOG", str(tmp_path))
    with pytest.raises(coordinator.CoordinatorError, match="403"):
        client.json("GET", "/poll")
    assert on_disk() == old and waits() == new
