"""Shared test setup. Older blur tests assume every locked row hides its name; the "first 5 show name and
photo" teaser (owner, 2026-12-10) is switched off here and switched back on in test_unblur_some.py."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _no_name_teaser(monkeypatch):
    import creators_v2
    monkeypatch.setattr(creators_v2, "FREE_NAME_VISIBLE", 0)
    yield
