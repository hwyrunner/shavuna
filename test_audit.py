"""Regression tests: one test per fixed defect.

Each test fails against the defective main.py. Uses its own fakes via
monkeypatch so it is independent of test_main.py import order.
Run together: python -m pytest -q
"""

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

import pytest  # noqa: E402

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"


def signed(path, params):
    return validator.compute_signature("https://test.example.com" + path, params)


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
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    yield
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()


def post_voice(params):
    return client.post(
        "/voice", data=params, headers={"X-Twilio-Signature": signed("/voice", params)}
    )


def post_sms(params):
    return client.post(
        "/sms", data=params, headers={"X-Twilio-Signature": signed("/sms", params)}
    )


# --- Security surface -------------------------------------------------------


def test_docs_and_openapi_disabled(sent):
    for path in ("/docs", "/redoc", "/openapi.json"):
        r = client.get(path)
        assert r.status_code == 404, path


def test_missing_signature_header_rejected(sent):
    r = client.post("/voice", data={"From": "+15550100199", "CallSid": "CAA1"})
    assert r.status_code == 403
    r = client.post(
        "/sms", data={"From": "+15550100199", "Body": "hi", "MessageSid": "SMA1"}
    )
    assert r.status_code == 403
    assert sent == []


# --- Failure handling / idempotency -----------------------------------------


def test_caller_sms_failure_still_200_and_owner_notified(monkeypatch):
    box = []

    def flaky(to, body):
        box.append((to, body))
        if to == "+15550100199":
            raise RuntimeError("21614: landline cannot receive SMS")
        return True

    monkeypatch.setattr(main, "_send_sms", flaky)
    params = {"From": "+15550100199", "CallSid": "CAA2", "To": "+15551234567"}
    r = post_voice(params)
    assert r.status_code == 200  # pre-fix: 500
    assert "<Hangup" in r.text
    owner_msgs = [b for t, b in box if t == OWNER]
    assert owner_msgs and "could NOT be delivered" in owner_msgs[0]

    # Twilio retries the same webhook -> dedup: nothing more is sent.
    n = len(box)
    r2 = post_voice(params)
    assert r2.status_code == 200
    assert len(box) == n


def test_voice_replay_same_callsid_no_duplicate(sent):
    params = {"From": "+15550100199", "CallSid": "CAA3", "To": "+15551234567"}
    post_voice(params)
    assert len(sent) == 2
    post_voice(params)
    assert len(sent) == 2  # pre-fix: rate-limit masked it only after success


def test_sms_replay_same_messagesid_forwarded_once(sent):
    params = {
        "From": "+15550100197",
        "To": "+15551234567",
        "Body": "Need a quote",
        "MessageSid": "SMA2",
    }
    post_sms(params)
    post_sms(params)
    forwards = [b for t, b in sent if t == OWNER]
    assert len(forwards) == 1  # pre-fix: 2


# --- Owner reply routing ------------------------------------------------------


def test_owner_reply_routed_to_customer(sent):
    params = {
        "From": OWNER,
        "To": "+15551234567",
        "Body": "+15550100199 Running 10 minutes late",
        "MessageSid": "SMA3",
    }
    r = post_sms(params)
    assert r.status_code == 200
    assert (
        "+15550100199",
        "Running 10 minutes late",
    ) in sent  # pre-fix: dropped silently


def test_owner_unformatted_message_dropped(sent):
    params = {
        "From": OWNER,
        "To": "+15551234567",
        "Body": "hello",
        "MessageSid": "SMA4",
    }
    post_sms(params)
    assert sent == []


# --- Opt-out / MMS ------------------------------------------------------------


def test_stop_forwarded_but_no_ack_and_cancels_followup(sent, monkeypatch):
    monkeypatch.setattr(main, "FOLLOWUP_ENABLED", True)
    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(
        "+15550100196", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    # arm a follow-up via a real missed call first
    post_voice({"From": "+15550100196", "CallSid": "CAA4", "To": "+15551234567"})
    assert "+15550100196" in main._followups
    sent.clear()
    params = {
        "From": "+15550100196",
        "To": "+15551234567",
        "Body": "STOP",
        "MessageSid": "SMA5",
    }
    post_sms(params)
    assert any(t == OWNER and "STOP" in b for t, b in sent)  # owner informed
    assert not any(t == "+15550100196" for t, _ in sent)  # pre-fix: ack was sent
    assert "+15550100196" not in main._followups  # follow-up cancelled


def test_mms_empty_body_forwarded_as_media_note(sent):
    params = {
        "From": "+15550100197",
        "To": "+15551234567",
        "Body": "",
        "NumMedia": "1",
        "MessageSid": "SMA6",
    }
    post_sms(params)
    assert any(
        t == OWNER and "media" in b for t, b in sent
    )  # pre-fix: silently dropped
    assert any(t == "+15550100197" for t, _ in sent)  # caller acked


# --- Anti-abuse -----------------------------------------------------------------


def test_global_daily_cap(monkeypatch, sent):
    monkeypatch.setattr(main, "GLOBAL_TEXTBACK_DAY_LIMIT", 1)
    post_voice({"From": "+15550100191", "CallSid": "CAA5", "To": "+15551234567"})
    assert len(sent) == 2
    post_voice({"From": "+15550100192", "CallSid": "CAA6", "To": "+15551234567"})
    # Second distinct caller blocked by the global cap — the cap
    # is not silent: exactly one alert to the owner.
    assert not any(t == "+15550100192" for t, _ in sent)
    assert len(sent) == 3 and "daily cap" in sent[2][1]


# --- Voice greeting / follow-up ---------------------------------------------------


def test_greeting_only_when_textback_sent(sent):
    params = {"From": "+15550100199", "CallSid": "CAA7", "To": "+15551234567"}
    r1 = post_voice(params)
    assert f"<Say {main.SAY_VOICE}>{main.GREETING_TEXT}</Say>" in r1.text
    assert "<Record " in r1.text
    params2 = {"From": "+15550100199", "CallSid": "CAA8", "To": "+15551234567"}
    r2 = post_voice(params2)  # rate-limited: no text-back, no greeting —
    # but the repeat caller may still leave a voicemail.
    assert main.GREETING_TEXT not in r2.text
    assert f"<Say {main.SAY_VOICE}>{main.VOICEMAIL_AGAIN_PROMPT}</Say>" in r2.text
    assert "<Record " in r2.text and "<Hangup" in r2.text


def test_followup_disabled_by_default(sent):
    post_voice({"From": "+15550100199", "CallSid": "CAA9", "To": "+15551234567"})
    assert main._followups == {}


def test_followup_sweep_sends_exactly_once(sent, monkeypatch):
    monkeypatch.setattr(main, "FOLLOWUP_ENABLED", True)
    monkeypatch.setattr(main, "FOLLOWUP_DELAY_SECONDS", 3600)
    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(
        "+15550100199", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    post_voice({"From": "+15550100199", "CallSid": "CAA10", "To": "+15551234567"})
    assert "+15550100199" in main._followups
    sent.clear()
    main._followup_sweep()  # not due yet
    assert sent == []
    main._followups["+15550100199"] = 0  # force due
    main._followup_sweep()
    assert [t for t, _ in sent] == ["+15550100199"]
    assert "following up" in sent[0][1]
    main._followup_sweep()  # already consumed
    assert len(sent) == 1


def test_followup_cancelled_by_normal_reply(sent, monkeypatch):
    monkeypatch.setattr(main, "FOLLOWUP_ENABLED", True)
    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(
        "+15550100199", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    post_voice({"From": "+15550100199", "CallSid": "CAA11", "To": "+15551234567"})
    assert "+15550100199" in main._followups
    post_sms(
        {
            "From": "+15550100199",
            "To": "+15551234567",
            "Body": "Hi, need TV mounting",
            "MessageSid": "SMA7",
        }
    )
    assert "+15550100199" not in main._followups
