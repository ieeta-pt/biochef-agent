"""Against the sim's REMS: Ana applies through the bot key, the DAC approves, she is entitled.

The DAC's own key (local-agent/dac-api-key, made by make rems-biochef) stands in for
the DAC's click in the REMS UI, and closes the application afterwards.
"""

import os
import secrets

import pytest

from node import rems
from tests.tre.sim import SIM

pytestmark = pytest.mark.tre

DATASET = "urn:biochef:demo-reads"
ANA = "ana@example.org"


def _key(name):
    with open(os.path.join(SIM, "local-agent", name)) as handle:
        return handle.read().strip()


def test_apply_approve_entitled_and_the_bot_cannot_approve():
    url = os.getenv("BIOCHEF_TRE_REMS_URL", "https://rems.adele.test")
    bot = rems.Client(url, _key("rems-api-key"), "bot-biochef-agent")
    dac = rems.Client(url, _key("dac-api-key"), "dac@example.org")
    digest = "sha256:" + secrets.token_hex(32)
    bot.ensure_user(ANA, "Ana", ANA)
    # The sim's workflow has a license: by default it is left to Ana, as a draft.
    app_id = bot.apply(ANA, [DATASET], digest, "tre test", b'{"tre": "test"}')
    assert bot.state(ANA, app_id) == rems.DRAFT
    # Ana's acceptance would name it; here a test setup accepts it for her.
    bot.accept_licenses = True
    try:
        assert bot.apply(ANA, [DATASET], digest, "tre test", b"{}") == app_id
        assert bot.state(ANA, app_id) == "application.state/submitted"
        with pytest.raises(rems.RemsError):
            bot._call("POST", "/applications/approve", "dac@example.org",
                      {"application-id": app_id, "comment": "bot"})
        dac._call("POST", "/applications/approve", "dac@example.org",
                  {"application-id": app_id, "comment": "tre test"})
        assert bot.state(ANA, app_id) == rems.APPROVED
        assert bot.entitled(ANA, DATASET)
    finally:
        dac._call("POST", "/applications/close", "dac@example.org",
                  {"application-id": app_id, "comment": "tre test done"})
    # Closing ends this application's entitlement. Ana may hold others in the sim.
    held = bot._call("GET", f"/entitlements?resource={DATASET}&expired=false", ANA)
    assert all(entry.get("application-id") != app_id for entry in held)
