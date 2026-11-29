"""Fixtures for the `tre` tests, which run against tre-simulation.

BIOCHEF_TRE_SIM is the path of the tre-simulation checkout. Its scripts/mock_login.py
logs in headlessly to the mock LS Login, as the editor would.
"""

import os
import sys

import pytest

from tests.tre.sim import SIM


@pytest.fixture
def mock_login():
    if not SIM:
        pytest.fail("set BIOCHEF_TRE_SIM to the tre-simulation checkout")
    sys.path.insert(0, os.path.join(SIM, "scripts"))
    import mock_login

    return mock_login
