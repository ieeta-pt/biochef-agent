"""A release of nothing is refused (SPEC.md 6.5)."""

import pytest

from node import egress
from store import db, repo
from store.errors import Conflict
from store.states import EgressState
from tests.test_node_egress import FILES, KEYS, NODE, NOW, engine, run_of  # noqa: F401

HELD = [entry for entry in FILES if entry["file"] != "summary.tsv"]
"""The files of test_node_egress that the study's rules hold back."""


def listed(engine, files):  # noqa: F811
    with db.writing(engine) as session:
        repo.save_run(session, "run_1", state="COMPLETE", egress_files=files)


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
