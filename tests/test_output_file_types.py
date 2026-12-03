"""A run's outputs are read as regular files when the run ends.

Collecting the results and recording the manifest both read every output. A
tool decides what its outputs are, and one that is not a regular file must not
keep the run from ending: the run ends with the reason, as it does for a link,
and the manifest records the file as unreadable.

The reads run in a thread with a time limit, so a regression fails here rather
than holding the suite.
"""

import os
import sys
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tests.test_async_runs import WORKFLOW, service   # noqa: E402,F401

import main   # noqa: E402
from workspace import UnsafeName   # noqa: E402

LIMIT = 5


def _irregular_output(monkeypatch, exit_code, made):
    def run(ws, timeout_s=None, **kwargs):
        path = os.path.join(ws.path, "tool-1-out")
        os.mkfifo(path)
        made.append(path)
        return exit_code, "", ""
    monkeypatch.setattr(main, "run_snakemake", run)


def _release(made):
    """Lets a read that is still waiting finish, so no thread outlives the test."""
    for path in made:
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass


def _run_with_limit(**options):
    outcome = {}

    def target():
        try:
            outcome["value"] = main.perform_run(
                WORKFLOW, [("upload", "input-1-out", b"in")], **options)
        except BaseException as failure:              # noqa: BLE001
            outcome["error"] = failure

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(LIMIT)
    return worker.is_alive(), outcome


def test_a_run_that_ended_well_does_not_wait_on_an_irregular_output(service,
                                                                   monkeypatch):
    made = []
    _irregular_output(monkeypatch, 0, made)
    manifests = []
    try:
        waiting, outcome = _run_with_limit(on_manifest=manifests.append)
    finally:
        _release(made)
    assert not waiting, "collecting the results waited on an output"
    assert isinstance(outcome.get("error"), UnsafeName)
    assert "not a regular file" in str(outcome["error"])


def test_a_failed_run_records_its_manifest_despite_an_irregular_output(service,
                                                                      monkeypatch):
    made = []
    _irregular_output(monkeypatch, 2, made)
    manifests = []
    try:
        waiting, outcome = _run_with_limit(on_manifest=manifests.append)
    finally:
        _release(made)
    assert not waiting, "recording the manifest waited on an output"
    assert isinstance(outcome.get("error"), HTTPException)
    assert len(manifests) == 1
    assert manifests[0]["outputs"]["tool-1"] == {"tool-1-out": None}


@pytest.mark.parametrize("exit_code", [0, 2])
def test_a_regular_output_is_still_read(service, exit_code, monkeypatch):
    def run(ws, timeout_s=None, **kwargs):
        with open(os.path.join(ws.path, "tool-1-out"), "wb") as handle:
            handle.write(b"the output")
        return exit_code, "", ""
    monkeypatch.setattr(main, "run_snakemake", run)
    manifests = []
    waiting, outcome = _run_with_limit(on_manifest=manifests.append)
    assert not waiting
    assert manifests[0]["outputs"]["tool-1"]["tool-1-out"].startswith("sha256:")
