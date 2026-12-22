"""Exclusion list (EXCLUDE_NUMBERS env): numbers that must NEVER
receive the auto text-back or the follow-up — the owner's own circle
(family, friends, personal contacts) who also call the business line.

Owner's requirements:
  - the check lives in the program: every caller is compared against
    the list automatically, on the voice path AND in the follow-up
    sweep;
  - every decision is monitored: send / skip decisions land in the app
    log in a greppable form (decision=skip reason=excluded /
    reason=optout; sends log as "sms sent"), so any call can be
    audited afterwards;
  - the numbers themselves live only in env; the shipped default is
    empty (feature off, behavior unchanged);
  - a malformed entry fails startup loudly, naming the bad entry
    (same fail-fast style as the required-env checks).
"""

import io
import logging
import os
import time

# Force-set (not setdefault): the suite must be hermetic — a shell
# with real Twilio vars exported must not change test behavior.
for _k, _v in {
    "TWILIO_ACCOUNT_SID": "ACtest123",
    "TWILIO_AUTH_TOKEN": "test_auth_token_12345",
    "TWILIO_NUMBER": "+15551234567",
    "OWNER_NUMBER": "+15557654321",
    "PUBLIC_BASE_URL": "https://test.example.com",
    "REQUIRE_SIGNATURE": "1",
}.items():
    os.environ[_k] = _v
# Optional config must be ABSENT (module defaults), not ambient:
for _k in (
    "VOICE_GREETING",
    "FOLLOWUP_ENABLED",
    "FOLLOWUP_DELAY_SECONDS",
    "GLOBAL_TEXTBACK_DAY_LIMIT",
    "TWILIO_HTTP_TIMEOUT",
    "BUSINESS_NAME",
    "OWNER_NAME",
    "SERVICES_LINE",
    "TEXT_BACK_MESSAGE",
    "ACK_MESSAGE",
    "GREETING_MESSAGE",
    "FOLLOWUP_MESSAGE",
    "EXCLUDE_NUMBERS",
):
    os.environ.pop(_k, None)

import pytest  # noqa: E402

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
BASE = "https://test.example.com"
FRIEND = "+15550201401"  # on the exclusion list in the fixtures below


@pytest.fixture()
def sent(monkeypatch):
    box = []

    def fake_send(to, body):
        box.append((to, body))
        return True

    monkeypatch.setattr(main, "_send_sms", fake_send)
    return box


@pytest.fixture(autouse=True)
def clean_state():
    with main._state_lock:
        main._hits.clear()
        main._seen_sids.clear()
        main._followups.clear()
        main._opted_out.clear()
    yield
    with main._state_lock:
        main._hits.clear()
        main._seen_sids.clear()
        main._followups.clear()
        main._opted_out.clear()


@pytest.fixture()
def excluded(monkeypatch):
    """Feature ON with one excluded number, canonical form."""
    monkeypatch.setattr(main, "EXCLUDED_NUMBERS", frozenset({FRIEND}))


def signed(path, params):
    return validator.compute_signature(BASE + path, params)


def post(path, params):
    return client.post(
        path, data=params, headers={"X-Twilio-Signature": signed(path, params)}
    )


def voice(caller, sid):
    return post("/voice", {"From": caller, "CallSid": sid})


def _capture_logs():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    main.log.addHandler(handler)
    main.log.setLevel(logging.INFO)
    return stream, handler


# --- canonicalization ------------------------------------------------------


def test_canonical_phone_format_variants_all_match():
    variants = [
        "+15550201401",
        "+1 555 020 1401",
        "+1 (555) 020-1401",
        "1-555-020-1401",
        "15550201401",
        "(555) 020-1401",
        "555.020.1401",
        "5550201401",
        "  +1 555 020 1401  ",
    ]
    for raw in variants:
        assert main._canonical_phone(raw) == FRIEND, raw


def test_canonical_phone_keeps_explicit_international():
    assert main._canonical_phone("+44 20 7946 0958") == "+442079460958"


def test_canonical_phone_rejects_garbage():
    for raw in ("", "+", "not a number", "+123", "25550201401", "442079460958"):
        assert main._canonical_phone(raw) is None, raw


def test_parse_exclude_numbers_builds_canonical_set():
    parsed = main._parse_exclude_numbers("+1 (555) 020-1401, 555.020.1402")
    assert parsed == frozenset({"+15550201401", "+15550201402"})


def test_parse_exclude_numbers_empty_is_feature_off():
    assert main._parse_exclude_numbers("") == frozenset()
    assert main._parse_exclude_numbers(" , ,") == frozenset()
    # And the shipped default in this (hermetic) test process is off.
    assert not main.EXCLUDED_NUMBERS


def test_parse_exclude_numbers_malformed_names_the_entry():
    with pytest.raises(RuntimeError, match="banana"):
        main._parse_exclude_numbers("+15550201401, banana")


# --- startup (real import in a subprocess, config is read at import) -------


def _import_in_subprocess(exclude_value):
    import subprocess
    import sys

    env = dict(os.environ, EXCLUDE_NUMBERS=exclude_value)
    code = "import json, main; print(json.dumps(sorted(main.EXCLUDED_NUMBERS)))"
    return subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        cwd=os.path.dirname(main.__file__),
    )


def test_startup_fails_loudly_on_malformed_exclude_numbers():
    out = _import_in_subprocess("+15550201401, oops")
    assert out.returncode != 0
    assert "EXCLUDE_NUMBERS" in out.stderr
    assert "oops" in out.stderr  # the bad entry is named


def test_startup_parses_valid_exclude_numbers():
    import json

    out = _import_in_subprocess("+1 (555) 020-1401, 5550201402")
    assert out.returncode == 0, out.stderr
    parsed = json.loads(out.stdout.strip().splitlines()[-1])
    assert parsed == ["+15550201401", "+15550201402"]


# --- voice path --------------------------------------------------------------


def test_excluded_caller_gets_no_text_back_but_owner_notified(sent, excluded):
    r = voice(FRIEND, "CAex01a")
    assert r.status_code == 200
    # No SMS to the excluded caller at all (pre-fix: text-back sent).
    assert not any(t == FRIEND for t, _ in sent)
    # The missed call is NOT lost: the owner gets a note that says why.
    assert any(t == OWNER and "exclusion" in b for t, b in sent)
    # No greeting either: the greeting only plays when a text-back went out.
    assert "<Say>" not in r.text


def test_excluded_decision_is_logged(sent, excluded):
    stream, handler = _capture_logs()
    try:
        voice(FRIEND, "CAex02a")
    finally:
        main.log.removeHandler(handler)
    rendered = stream.getvalue()
    assert "decision=skip" in rendered and "reason=excluded" in rendered
    assert main._hash(FRIEND) in rendered  # auditable, number itself hashed


def test_excluded_caller_repeat_calls_do_not_flood_owner(sent, excluded):
    voice(FRIEND, "CAex03a")
    voice(FRIEND, "CAex03b")
    # The exclusion path goes through the same atomic claim as every
    # other text-back decision: exactly one owner note, no caller sends.
    assert len(sent) == 1 and sent[0][0] == OWNER


def test_non_excluded_caller_still_gets_text_back(sent, excluded):
    caller = "+15550201499"
    r = voice(caller, "CAex04a")
    assert r.status_code == 200
    assert any(t == caller and b == main.TEXT_BACK for t, b in sent)
    assert any(t == OWNER and "text-back sent" in b for t, b in sent)


def test_feature_off_by_default_behavior_unchanged(sent):
    # No `excluded` fixture: EXCLUDED_NUMBERS is the shipped empty set.
    assert main._is_excluded(FRIEND) is False
    r = voice(FRIEND, "CAex05a")
    assert r.status_code == 200
    assert any(t == FRIEND and b == main.TEXT_BACK for t, b in sent)


def test_is_excluded_canonicalizes_and_rejects_garbage(excluded):
    assert main._is_excluded(FRIEND) is True
    assert main._is_excluded("+15550201499") is False
    assert main._is_excluded("not-a-number") is False


# --- follow-up sweep ---------------------------------------------------------


def test_followup_sweep_skips_excluded(sent, excluded):
    with main._state_lock:
        main._followups[FRIEND] = time.time() - 1  # due now
    main._followup_sweep()
    assert sent == []
    assert FRIEND not in main._followups  # entry consumed, no retry loop


def test_followup_sweep_excluded_decision_is_logged(sent, excluded):
    stream, handler = _capture_logs()
    try:
        with main._state_lock:
            main._followups[FRIEND] = time.time() - 1
        main._followup_sweep()
    finally:
        main.log.removeHandler(handler)
    rendered = stream.getvalue()
    assert "decision=skip" in rendered and "reason=excluded" in rendered
    assert sent == []
