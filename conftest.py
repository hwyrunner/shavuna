"""Suite-wide hermetic defaults, applied before any test module imports main.

Quiet hours default ON in production (22-7) — without this the suite
would pass at noon and fail at 2 a.m. Tests for the night path set
main.QUIET_HOURS explicitly via monkeypatch.
"""

import os

os.environ["QUIET_HOURS"] = "off"
# Same reasoning for recipient-local quiet hours (default 21-8 in the
# recipient's timezone): off suite-wide, the dedicated tests set
# main.RECIPIENT_QUIET_HOURS explicitly via monkeypatch.
os.environ["RECIPIENT_QUIET_HOURS"] = "off"
os.environ["LINE_TYPE_SCREEN"] = "0"  # paid Lookup: tests opt in with a mock

import sys  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_consent_store():
    """Consent/opt-out records must not leak between tests (the store
    outlives the in-process caches the old fixtures clear)."""
    m = sys.modules.get("main")
    if m is not None and hasattr(m, "_consent"):
        m._consent.reset()
    yield
    m = sys.modules.get("main")
    if m is not None and hasattr(m, "_consent"):
        m._consent.reset()
