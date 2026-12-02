"""python -m node.deliver: documents from files, stored and nothing more."""

import base64
import json
import urllib.request

import pytest

from node import age, deliver, tokens
from store import db, repo
from tests.store_support import fresh_database
from tests.test_node_intake import ANA, BRUNO, NODE, study

import node.keys as node_keys


@pytest.fixture
def setup(tmp_path, monkeypatch):
    url, engine = fresh_database(tmp_path)
    made = node_keys.init(tmp_path / "keys")
    monkeypatch.setenv("BIOCHEF_DB_URL", url)
    monkeypatch.setenv("BIOCHEF_NODE_SIGNING_KEY", str(tmp_path / "keys" / node_keys.SIGNING_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_ENCRYPTION_KEY",
                       str(tmp_path / "keys" / node_keys.ENCRYPTION_FILE))
    monkeypatch.setenv("BIOCHEF_NODE_NAME", NODE)

    def no_http(*args, **kwargs):
        raise AssertionError("node.deliver made an HTTP call")

    monkeypatch.setattr(urllib.request, "urlopen", no_http)
    return engine, made, tmp_path


def write(folder, name, document, indent=None):
    path = folder / name
    path.write_text(json.dumps(document, indent=indent))
    return str(path)


def test_a_study_delivered_twice_is_stored_once_whatever_its_formatting(setup):
    engine, made, folder = setup
    document = ANA.sign(study(made))
    assert deliver.main(["study", write(folder, "a.json", document)]) == 0
    assert deliver.main(["study", write(folder, "b.json", document, indent=2)]) == 0
    with db.reading(engine) as session:
        assert len(repo.study_versions(session, "st-01")) == 1


def test_different_bytes_under_the_same_version_exit_1(setup, capsys):
    engine, made, folder = setup
    deliver.main(["study", write(folder, "a.json", ANA.sign(study(made)))])
    other = ANA.sign(study(made, goal="Something else"))
    assert deliver.main(["study", write(folder, "b.json", other)]) == 1
    assert "refused" in capsys.readouterr().err


def test_an_acceptance_stores_the_sealed_token_for_the_tick(setup):
    engine, made, folder = setup
    deliver.main(["study", write(folder, "s.json", ANA.sign(study(made)))])
    with db.reading(engine) as session:
        version = repo.study_version_named(session, "st-01", 1)
    sealed = age.encrypt(age.recipient(made), b"rt-SECRET")
    accepted = BRUNO.sign({"study_id": "st-01", "version": 1, "digest": version.digest,
                           "member": "m-02", "at": "2026-11-29T10:00:00Z",
                           "sealed_tokens": {NODE: tokens.sealed_hash(sealed)}})
    item = {"acceptance": accepted,
            "sealed_token": {"enc": "age-x25519",
                             "ciphertext": base64.b64encode(sealed).decode()}}
    assert deliver.main(["acceptance", write(folder, "acc.json", item)]) == 0
    with db.reading(engine) as session:
        token = repo.current_token(session, version.id, "m-02")
    assert token.state == "new" and token.ls_aai_id == "bruno@example.org"


def test_a_request_is_kept_unchecked_and_a_repeat_must_be_the_same(setup, capsys):
    engine, made, folder = setup
    request = {"job_request": {
        "request_id": "rq_1", "study_id": "st-01", "study_version": 1,
        "study_digest": "sha256:x", "workflow_digest": "sha256:y", "member": "m-01",
        "node": NODE, "datasets": ["demo-reads"], "not_after": "2027-01-01T00:00:00Z",
        "payload_digest": "sha256:z"},
        "signature": {"alg": "ES256", "sig": "A" * 86},
        "payload": {"enc": "age-x25519", "ciphertext": "YWdl"}}
    path = write(folder, "rq.json", request)
    assert deliver.main(["request", path]) == 0
    assert "stored, checked on the next tick" in capsys.readouterr().out
    assert deliver.main(["request", write(folder, "again.json", request, indent=2)]) == 0
    assert "already stored" in capsys.readouterr().out
    with db.reading(engine) as session:
        assert repo.get_request(session, "rq_1").verdict is None
    other = json.loads(json.dumps(request))
    other["job_request"]["datasets"] = ["other-reads"]
    assert deliver.main(["request", write(folder, "other.json", other)]) == 1
    assert "refused" in capsys.readouterr().err
    with db.reading(engine) as session:
        assert repo.get_request(session, "rq_1").datasets == ["demo-reads"]


def test_a_workflow_needs_its_study_version(setup):
    engine, made, folder = setup
    path = write(folder, "w.json", {"nodes": [], "edges": []})
    assert deliver.main(["workflow", "st-01", "1", path]) == 1
    deliver.main(["study", write(folder, "s.json", ANA.sign(study(made)))])
    assert deliver.main(["workflow", "st-01", "1", path]) == 0


def _partial(request_id, ciphertext="x"):
    return {"statement": {"predicate": {"request_id": request_id}}, "ciphertext": ciphertext}


def test_the_folder_coordinator_writes_one_file_per_request(tmp_path):
    outbox = deliver.FolderCoordinator(tmp_path)
    outbox.post_result(_partial("rq_1"))
    assert json.loads((tmp_path / "rq_1.json").read_text())["ciphertext"] == "x"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["rq_1.json"]


@pytest.mark.parametrize("request_id", ["a/b", ".x", "", None],
                         ids=["a slash", "a leading dot", "empty", "not text"])
def test_a_request_id_that_cannot_name_a_file_is_refused(tmp_path, request_id):
    with pytest.raises(ValueError, match="cannot name a file"):
        deliver.FolderCoordinator(tmp_path).post_result(_partial(request_id))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("planted", ["rq_1.part", "rq_1.json"])
def test_a_link_planted_in_the_outbox_is_never_followed(tmp_path, planted):
    outbox, elsewhere = tmp_path / "outbox", tmp_path / "elsewhere"
    outbox.mkdir()
    elsewhere.write_text("precious")
    (outbox / planted).symlink_to(elsewhere)
    deliver.FolderCoordinator(outbox).post_result(_partial("rq_1"))
    assert elsewhere.read_text() == "precious"
    written = outbox / "rq_1.json"
    assert not written.is_symlink()
    assert json.loads(written.read_text())["ciphertext"] == "x"
