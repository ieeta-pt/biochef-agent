"""A result with no file that passes is withheld when it is judged, in either mode,
and a release of nothing is refused (SPEC.md 6.5)."""

import pytest

from node import egress
from node.policy import FakePolicyEngine
from store import db, repo
from store.errors import Conflict
from store.states import EgressState, MessageKind
from tests.test_node_egress import FILES, KEEP, KEYS, NODE, NOW, engine, run_of  # noqa: F401

HELD = [entry for entry in FILES if entry["file"] != "summary.tsv"]
"""The files of test_node_egress that the study's rules hold back."""


def listed(engine, files):  # noqa: F811
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE", egress_files=files)


def judged(engine, mode, airlock=None):  # noqa: F811
    with db.writing(engine) as session:
        egress.start(session, "run_1", FakePolicyEngine(), airlock, mode=mode, now=NOW,
                     keep_seconds=KEEP, keys=KEYS, node=NODE)
    return run_of(engine)


@pytest.mark.parametrize("files", [HELD, []], ids=["nothing passes", "no output block"])
@pytest.mark.parametrize("mode", [egress.MANUAL, egress.AIRLOCK])
def test_a_result_with_nothing_to_release_is_withheld_with_its_notice(engine, mode,  # noqa: F811
                                                                     files):
    listed(engine, files)
    airlock = egress.FakeAirlock()
    run = judged(engine, mode, airlock)
    assert run.egress_state == EgressState.WITHHELD.value
    assert run.retain_until is not None
    assert airlock.submitted == {}
    with db.reading(engine) as session:
        notice = repo.last_message_of(session, "run_1", MessageKind.WITHHELD_RESULT)
    assert notice is not None


def test_nothing_to_release_without_the_nodes_keys_is_an_error(engine):  # noqa: F811
    listed(engine, HELD)
    with db.writing(engine) as session, pytest.raises(ValueError, match="keys"):
        egress.start(session, "run_1", FakePolicyEngine(), None, mode=egress.MANUAL,
                     now=NOW, keep_seconds=KEEP)


@pytest.mark.parametrize("waiting", [EgressState.AWAITING_REVIEW,
                                     EgressState.AWAITING_AIRLOCK])
def test_a_release_of_no_file_is_refused(engine, waiting):  # noqa: F811
    listed(engine, [{**entry, "verdict": "held_back", "reason": "x"} for entry in HELD])
    with db.writing(engine) as session:
        for state in (EgressState.RULES_PENDING, waiting):
            repo.set_egress_state(session, "run_1", state, NOW)
    with db.writing(engine) as session, pytest.raises(Conflict, match="nothing to release"):
        egress.release(session, KEYS, node=NODE, run_id="run_1", user="j.silva")
    assert run_of(engine).egress_state == waiting.value
