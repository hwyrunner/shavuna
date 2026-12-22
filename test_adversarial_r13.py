"""Improvement round (post-Round-C) — two defects found by re-probing
the current tree from fresh angles:

R13-1 (opt-out was not sticky): a STOP-family keyword suppressed the
ack for THAT message and cancelled a pending follow-up, but nothing
remembered the opt-out — a later missed call from the same number
still attempted a text-back, and a later ordinary text still got an
ack. Fix: an app-level opt-out set; STOP-family records the number,
START/UNSTOP/YES clears it; voice text-back, SMS ack and the
follow-up sweep all consult it. The owner is still notified about a
missed call from an opted-out number (could-not-deliver note).

R13-2 (SID log forging): CallSid / MessageSid are written to the log
verbatim and were only .strip()-ed — a validly-signed webhook whose
SID contains CR/LF injected forged lines into the rendered log.
Fix: SIDs are canonicalized (whitespace/control characters removed)
at parse time; the canonical form keys dedup AND appears in logs.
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


def signed(path, params):
    return validator.compute_signature(BASE + path, params)


def post(path, params):
    return client.post(
        path, data=params, headers={"X-Twilio-Signature": signed(path, params)}
    )


def sms(caller, body, sid):
    return post("/sms", {"From": caller, "Body": body, "MessageSid": sid})


def voice(caller, sid):
    return post("/voice", {"From": caller, "CallSid": sid})


# --- R13-1: sticky opt-out -----------------------------------------------


def test_opt_out_suppresses_later_text_back_but_owner_still_notified(sent):
    caller = "+15550201301"
    sms(caller, "STOP", "SMr1301a")
    sent.clear()
    r = voice(caller, "CAr1301a")
    assert r.status_code == 200
    # No send to the opted-out caller at all (pre-fix: text-back sent).
    assert not any(t == caller for t, _ in sent)
    # The missed call is NOT lost: owner gets the could-not-deliver note.
    assert any(t == OWNER and "could NOT be delivered" in b for t, b in sent)


def test_opted_out_voice_calls_still_rate_limit_owner_notes(sent):
    caller = "+15550201302"
    sms(caller, "STOP", "SMr1302a")
    sent.clear()
    voice(caller, "CAr1302a")
    voice(caller, "CAr1302b")
    # Exactly one owner note: the opt-out path still goes through the
    # atomic text-back claim, so repeat calls cannot flood the owner.
    assert len(sent) == 1 and sent[0][0] == OWNER


def test_opt_out_suppresses_ack_for_later_texts_but_still_forwards(sent):
    caller = "+15550201303"
    sms(caller, "STOP", "SMr1303a")
    sent.clear()
    r = sms(caller, "actually I do need help", "SMr1303b")
    assert r.status_code == 200
    # The owner still sees the text (they must know), but the caller
    # gets NO ack (pre-fix: ack was sent).
    assert any(t == OWNER and "actually I do need help" in b for t, b in sent)
    assert not any(t == caller for t, _ in sent)


def test_opt_out_keywords_all_sticky(sent):
    variants = ["stopall", "Unsubscribe", " cancel ", "END", "quit"]
    for i, word in enumerate(variants):
        caller = f"+1555020131{i}"
        sms(caller, word, f"SMr131{i}a")
        sent.clear()
        sms(caller, "hello again", f"SMr131{i}b")
        assert not any(t == caller for t, _ in sent), word
        assert any(t == OWNER for t, _ in sent), word


def test_opt_in_keyword_restores_sends(sent):
    caller = "+15550201320"
    sms(caller, "STOP", "SMr1320a")
    sent.clear()
    voice(caller, "CAr1320a")
    assert not any(t == caller for t, _ in sent)  # still opted out
    sent.clear()
    r = sms(caller, "START", "SMr1320b")
    assert r.status_code == 200
    # START itself is forwarded, and the ack flows again (opted back in).
    assert any(t == OWNER and "START" in b for t, b in sent)
    assert any(t == caller for t, _ in sent)
    # A later missed call text-backs again (clear the rate-limit hits
    # to simulate the 30-minute window having passed).
    main._hits.clear()
    sent.clear()
    voice(caller, "CAr1320b")
    assert any(t == caller and b == main.TEXT_BACK for t, b in sent)


def test_followup_sweep_never_sends_to_opted_out(sent):
    caller = "+15550201321"
    with main._state_lock:
        main._followups[caller] = time.time() - 1  # due now
        main._opted_out.add(caller)  # opted out after arming
    main._followup_sweep()
    assert sent == []
    assert caller not in main._followups  # entry consumed, no retry loop


# --- R13-2: SID canonicalization / log forging ----------------------------


def _capture_logs():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    main.log.addHandler(handler)
    main.log.setLevel(logging.INFO)
    return stream, handler


def test_sid_newlines_cannot_forge_log_lines(sent):
    stream, handler = _capture_logs()
    try:
        caller = "+15550201330"
        evil = "SMr1330\nCRITICAL forged sms line"
        r = sms(caller, "hi", evil)
        assert r.status_code == 200
        assert any(t == OWNER for t, _ in sent)  # processed normally
        # Replay of the same crafted SID is still deduped (the
        # canonical form is the dedup key): no second forward.
        n = len(sent)
        sms(caller, "hi", evil)
        assert len(sent) == n
        evil_ca = "CAr1330\r\nCRITICAL forged voice line"
        voice("+15550201331", evil_ca)
    finally:
        main.log.removeHandler(handler)
    rendered = stream.getvalue()
    assert "\nCRITICAL" not in rendered
    assert not any(line.startswith("CRITICAL") for line in rendered.splitlines())
