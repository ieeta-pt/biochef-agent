"""Inside the sim's network (make agent-test): Ana, once approved, reads the demo dataset.

The download service is plain http on the sim's internal network, so this needs
BIOCHEF_SDA_INSECURE_HTTP there and cannot run from the host.
"""

import os
import secrets

import pytest

from node import rems
from node.sda import SdaSource
from tests.tre.sim import SIM
from workspace import Workspace

pytestmark = pytest.mark.tre

DATASET = "urn:biochef:demo-reads"
ANA = "ana@example.org"


def _key(name):
    with open(os.path.join(SIM, "local-agent", name)) as handle:
        return handle.read().strip()


def test_an_approved_member_stages_the_demo_reads(mock_login, tmp_path):
    url = os.getenv("BIOCHEF_TRE_REMS_URL", "https://rems.adele.test")
    # A test setup: the sim's workflow has a license, which nobody shows Ana here.
    bot = rems.Client(url, _key("rems-api-key"), "bot-biochef-agent", accept_licenses=True)
    dac = rems.Client(url, _key("dac-api-key"), "dac@example.org")
    app_id = bot.apply(ANA, [DATASET], "sha256:" + secrets.token_hex(32), "tre sda", b"{}")
    dac._call("POST", "/applications/approve", "dac@example.org",
              {"application-id": app_id, "comment": "tre test"})
    try:
        token = mock_login.login(ANA)["access_token"]
        source = SdaSource(os.getenv("BIOCHEF_TRE_SDA_URL", "http://download:8443"),
                           insecure_http=True)
        assert source.stage(Workspace(str(tmp_path)), DATASET, token) == ["demo-reads.fastq"]
        assert (tmp_path / "demo-reads.fastq").read_text().startswith("@read0\n")
    finally:
        dac._call("POST", "/applications/close", "dac@example.org",
                  {"application-id": app_id, "comment": "tre test done"})
