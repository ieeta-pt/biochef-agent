"""UPGRADING.md on BIOCHEF_MEMBER_TOKEN says what a node without it shows at start."""

import re
from pathlib import Path

import pytest

import main
from tests.test_node_workspaces_api import _a_run_root, _start_the_service

NOTE = Path(__file__).resolve().parent.parent / "UPGRADING.md"
SECTION = "## A node needs `BIOCHEF_MEMBER_TOKEN`"


def _quoted():
    note = NOTE.read_text()
    return re.search(r"```\n(.+?) \.\.\.\n```", note[note.index(SECTION):]).group(1)


def test_the_upgrade_note_quotes_the_message_a_node_without_a_member_token_mode_gives(
        tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    _start_the_service(tmp_path, monkeypatch, _a_run_root(tmp_path))
    monkeypatch.delenv("BIOCHEF_MEMBER_TOKEN")
    with pytest.raises(ValueError) as refused:
        with TestClient(main.app):
            pass
    assert str(refused.value).startswith(_quoted())


def test_an_agent_that_is_not_a_node_starts_without_a_member_token_mode(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    _start_the_service(tmp_path, monkeypatch, _a_run_root(tmp_path))
    monkeypatch.delenv("BIOCHEF_MEMBER_TOKEN")
    monkeypatch.delenv("BIOCHEF_EGRESS_MODE")
    with TestClient(main.app):
        pass

