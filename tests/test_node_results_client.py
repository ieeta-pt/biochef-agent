"""Where a node's results go is decided at start: the coordinator's client, or a folder."""

import pytest

import main
from node import coordinator, deliver
from tests.test_node_workspaces_api import _start_a_node

PARTIAL = {"statement": {"predicate": {"task_id": "task_1", "attempt": 1}},
           "signature": {"sig": "s"}}


class Recorder:
    """Stands for the coordinator's client: keeps what it was asked to send."""

    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None, **kwargs):
        self.calls.append((method, path))


class LsLogin:
    """Stands for the LS Login client, which sends nothing to the coordinator."""


def _mode(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("BIOCHEF_MEMBER_TOKEN", mode)
    if mode == "none":
        return
    monkeypatch.setenv("BIOCHEF_LS_LOGIN_ISSUER", "https://login.example.org/oidc/")
    monkeypatch.setenv("BIOCHEF_EDITOR_CLIENT_ID", "biochef-editor")
    monkeypatch.setattr(main.node_lslogin.Client, "from_settings", classmethod(
        lambda cls: LsLogin()))
    monkeypatch.setattr(main.VisaCheck, "from_settings", classmethod(lambda cls: object()))
    if mode == "own":
        secret = tmp_path / "client-secret"
        secret.write_text("SECRET\n")
        secret.chmod(0o600)
        monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_ID", "biochef-node")
        monkeypatch.setenv("BIOCHEF_LS_LOGIN_CLIENT_SECRET_FILE", str(secret))

        class Vault:
            client = LsLogin()
        monkeypatch.setattr(main.node_tokens.Vault, "from_settings", classmethod(
            lambda cls, *args, **kwargs: Vault()))


def _started(tmp_path, monkeypatch, mode, coordinator_client):
    _start_a_node(tmp_path, monkeypatch, None)
    monkeypatch.setattr(main.RUNNER, "name", "podman", raising=False)   # the heartbeat names it
    _mode(tmp_path, monkeypatch, mode)
    monkeypatch.setattr(main.node_coordinator.Client, "from_settings", classmethod(
        lambda cls: coordinator_client))
    return main.start_node_worker()


@pytest.mark.parametrize("mode", ["none", "request", "own"])
def test_with_a_coordinator_results_go_through_its_client(tmp_path, monkeypatch, mode):
    sent = Recorder()
    loop = _started(tmp_path, monkeypatch, mode, sent)
    try:
        results = loop._worker.coordinator
        assert isinstance(results, coordinator.Results) and results.client is sent
        results.post_result(PARTIAL)
        assert sent.calls == [("POST", "/tasks/task_1/attempts/1/commit")]
    finally:
        loop.stop()


@pytest.mark.parametrize("mode", ["none", "request", "own"])
def test_without_a_coordinator_results_go_to_the_folder(tmp_path, monkeypatch, mode):
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    monkeypatch.setenv("BIOCHEF_COORDINATOR_OUTBOX_DIR", str(outbox))
    loop = _started(tmp_path, monkeypatch, mode, None)
    try:
        assert isinstance(loop._worker.coordinator, deliver.FolderCoordinator)
    finally:
        loop.stop()
