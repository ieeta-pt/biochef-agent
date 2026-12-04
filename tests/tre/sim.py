"""Where the TRE under test is. Nothing here names a real installation.

Each address comes from the environment and is read inside the test that needs
it, never at import: CI collects these modules while it deselects them.
"""

import os

import pytest


def setting(name):
    """The value of `name`, or a failure that says which variable to set."""
    value = (os.getenv(name) or "").strip()
    if not value:
        pytest.fail(f"{name} is required for the tre tests: set it to the TRE's address "
                    f"(tre-simulation's docker-compose.agent.yml sets it)", pytrace=False)
    return value


def sim():
    """The tre-simulation checkout (its scripts/ and local-agent/)."""
    return setting("BIOCHEF_TRE_SIM")


def issuer():
    """The TRE's LS Login issuer (the mock, in tre-simulation)."""
    return setting("BIOCHEF_TRE_LS_LOGIN")


def node_client():
    """(client id, secret file) of the node's own LS Login client, for `own` mode."""
    return (setting("BIOCHEF_TRE_NODE_CLIENT_ID"),
            setting("BIOCHEF_TRE_NODE_CLIENT_SECRET_FILE"))
