"""The `tre` marker and the tests/tre/ folder must agree (tests/conftest.py)."""

from pathlib import Path

import pytest

from tests.conftest import TRE_TESTS, misplaced_tre_tests


class _Item:
    def __init__(self, path, marked):
        self.path, self.nodeid, self._marked = Path(path), str(path), marked

    def get_closest_marker(self, name):
        return object() if self._marked and name == "tre" else None


UNIT = Path(__file__)
TRE = TRE_TESTS / "test_tre_visa_jwks.py"


@pytest.mark.parametrize("item, wrong", [
    (_Item(UNIT, marked=False), False),
    (_Item(TRE, marked=True), False),
    (_Item(UNIT, marked=True), True),       # a stray marker would drop it from CI
    (_Item(TRE, marked=False), True),       # it would reach for a TRE in CI
])
def test_the_marker_and_the_folder_agree(item, wrong):
    assert misplaced_tre_tests([item]) == ([item.nodeid] if wrong else [])
