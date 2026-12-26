"""Why a result was withheld, as its signed notice tells the coordinator (SPEC.md 6.5)."""

import base64
import io
import json

import pytest
from cryptography.exceptions import InvalidSignature

from node import decisions, egress
from node.policy import FakePolicyEngine
from store import db
from tests.store_support import NOW
from tests.test_node_egress import (  # noqa: F401
    KEYS, NODE, SAME, Refusing, Workspace, answered, engine, engine_b, newer, notice,
    review, send)


def because(engine):
    return json.loads(notice(engine).document)["statement"]["predicate"]["withheld_because"]


def test_no_file_that_passes_says_output_rules(engine):
    class SaysNothing(FakePolicyEngine):
        def check(self, run, rules):
            return []
    with db.writing(engine) as session:
        egress.start(session, "run_1", SaysNothing(), None, mode=egress.MANUAL, now=NOW,
                     keep_seconds=3600, keys=KEYS, node=NODE)
    assert because(engine) == "output_rules"


def test_a_manager_who_withholds_says_manager(engine):
    review(engine, egress.withhold, keep_seconds=3600)
    assert because(engine) == "manager"


def test_the_airlock_withholding_says_airlock(engine):
    answered(engine, "withheld")
    assert because(engine) == "airlock"


def test_keys_a_newer_version_no_longer_lists_say_keys_not_listed(engine_b):
    review(engine_b, egress.release)
    newer(engine_b, {"p": (SAME, "age1p")})
    send(engine_b)
    assert because(engine_b) == "keys_not_listed"


def test_keys_gone_between_sealing_and_posting_say_keys_not_listed(engine_b):
    review(engine_b, egress.release)
    send(engine_b, Refusing(503))
    newer(engine_b, {"p": (SAME, "age1p")})
    send(engine_b)
    assert because(engine_b) == "keys_not_listed"


def test_a_released_file_that_changed_says_unreadable(engine):
    class Changed(Workspace):
        def open_read(self, name, regular_only=False):
            return io.BytesIO(b"not what was released")
    review(engine, egress.release)
    send(engine, workspace=Changed())
    assert because(engine) == "unreadable"


def test_a_released_result_has_no_reason(engine):
    review(engine, egress.release)
    posted = send(engine).posted[0]
    assert "withheld_because" not in posted["statement"]["predicate"]


def test_the_signature_covers_the_reason(engine):
    review(engine, egress.withhold, keep_seconds=3600)
    document = json.loads(notice(engine).document)
    signature = base64.urlsafe_b64decode(document["signature"] + "==")
    public = KEYS.signing.public_key()
    public.verify(signature, decisions.canonical(document["statement"]))
    document["statement"]["predicate"]["withheld_because"] = "output_rules"
    with pytest.raises(InvalidSignature):
        public.verify(signature, decisions.canonical(document["statement"]))
