"""Tests for the missed-call text-back service. Run: python -m pytest test_main.py -q"""

import os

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

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app)
validator = RequestValidator("test_auth_token_12345")

sent = []


def fake_send(to, body):
    sent.append((to, body))
    return True  # honor _send_sms's contract: True on successful send


@pytest.fixture(autouse=True)
def _install_fake_send(monkeypatch):
    # Per-test install (not a bare module-level assignment): import
    # order between test modules must never decide which fake is live.
    monkeypatch.setattr(main, "_send_sms", fake_send)


def signed(path, params):
    url = "https://test.example.com" + path
    return validator.compute_signature(url, params)


def setup_function(_):
    sent.clear()
    main._hits.clear()


def test_health():
    r = client.get("/")
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_voice_bad_signature_rejected():
    r = client.post(
        "/voice",
        data={"From": "+15550100199", "CallSid": "CA1"},
        headers={"X-Twilio-Signature": "bogus"},
    )
    assert r.status_code == 403
    assert sent == []


def test_voice_text_back_and_hangup():
    params = {"From": "+15550100199", "CallSid": "CA2", "To": "+15551234567"}
    r = client.post(
        "/voice", data=params, headers={"X-Twilio-Signature": signed("/voice", params)}
    )
    assert r.status_code == 200
    assert "<Hangup" in r.text
    to_numbers = [t for t, _ in sent]
    assert "+15550100199" in to_numbers  # caller got text-back
    assert "+15557654321" in to_numbers  # owner notified
    assert any("Sorry I missed your call" in b for _, b in sent)


def test_voice_rate_limited_second_call():
    params = {"From": "+15550100198", "CallSid": "CA3", "To": "+15551234567"}
    sig = signed("/voice", params)
    client.post("/voice", data=params, headers={"X-Twilio-Signature": sig})
    n_first = len(sent)
    assert n_first == 2
    params2 = dict(params, CallSid="CA4")
    client.post(
        "/voice",
        data=params2,
        headers={"X-Twilio-Signature": signed("/voice", params2)},
    )
    assert len(sent) == n_first  # no second text-back within 30 min


def test_voice_invalid_caller_number_ignored():
    params = {"From": "not-a-number", "CallSid": "CA5", "To": "+15551234567"}
    r = client.post(
        "/voice", data=params, headers={"X-Twilio-Signature": signed("/voice", params)}
    )
    assert r.status_code == 200
    assert sent == []


def test_sms_forwards_to_owner_and_acks():
    params = {
        "From": "+15550100197",
        "To": "+15551234567",
        "Body": "I need TV mounting",
    }
    r = client.post(
        "/sms", data=params, headers={"X-Twilio-Signature": signed("/sms", params)}
    )
    assert r.status_code == 200
    assert any(t == "+15557654321" and "I need TV mounting" in b for t, b in sent)
    assert any(t == "+15550100197" and "get back to you" in b for t, b in sent)


def test_sms_from_owner_ignored():
    params = {"From": "+15557654321", "To": "+15551234567", "Body": "hello"}
    r = client.post(
        "/sms", data=params, headers={"X-Twilio-Signature": signed("/sms", params)}
    )
    assert r.status_code == 200
    assert sent == []


def test_sms_bad_signature_rejected():
    r = client.post(
        "/sms",
        data={"From": "+15550100197", "Body": "hi"},
        headers={"X-Twilio-Signature": "bogus"},
    )
    assert r.status_code == 403
