"""API transcription tests: with
GROQ_API_KEY set, voicemail transcription moves from Twilio's
English-only engine to whisper-large-v3 at an OpenAI-compatible
host (STT_BASE_URL / STT_MODEL, Groq by default) — language
auto-detected (~99 languages), ~27x cheaper. Without the key,
behaviour is exactly the Twilio path.

Covered: the <Record> transcribe flip by mode, the recording callback
launching the Groq flow with the parsed duration, the Groq request
shape (endpoint, model, NO language parameter), a Russian transcript
landing verbatim in the owner SMS, one retry on a transient API
failure before the failure note, and the sub-second hallucination
guard (no API call, no transcript SMS). Run: python -m pytest -q
"""

import asyncio
import logging
import os

# Force-set (not setdefault): the suite must be hermetic. GROQ_API_KEY
# is deliberately ABSENT: TRANSCRIPTION_MODE computes at import time,
# and the default must stay "twilio" for the whole suite — Groq mode
# is entered per-test by monkeypatching main.TRANSCRIPTION_MODE.
for _k, _v in {
    "TWILIO_ACCOUNT_SID": "ACtest123",
    "TWILIO_AUTH_TOKEN": "test_auth_token_12345",
    "TWILIO_NUMBER": "+15551234567",
    "OWNER_NUMBER": "+15557654321",
    "PUBLIC_BASE_URL": "https://test.example.com",
    "REQUIRE_SIGNATURE": "1",
}.items():
    os.environ[_k] = _v
for _k in (
    "GROQ_API_KEY",
    "STT_BASE_URL",
    "STT_MODEL",
    "VOICE_GREETING",
    "VOICEMAIL_ENABLED",
    "VOICEMAIL_MAX_SECONDS",
    "VOICEMAIL_PROMPT_MESSAGE",
    "VOICEMAIL_AGAIN_MESSAGE",
    "FOLLOWUP_ENABLED",
    "BUSINESS_NAME",
    "OWNER_NAME",
    "SERVICES_LINE",
    "TEXT_BACK_MESSAGE",
    "GREETING_MESSAGE",
    "EXCLUDE_NUMBERS",
):
    os.environ.pop(_k, None)

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

import main  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
SELF = "+15551234567"
CALLER = "+15550100155"
REC_SID = "RE0123456789abcdef0123456789abcdef"
RUSSIAN = "Привет, мне нужно повесить телевизор в субботу."


def signed(path, params):
    return validator.compute_signature("https://test.example.com" + path, params)


def post(path, params):
    return client.post(
        path, data=params, headers={"X-Twilio-Signature": signed(path, params)}
    )


def voice(caller, sid):
    return post("/voice", {"From": caller, "CallSid": sid, "To": SELF})


def rec_params(**over):
    params = {
        "RecordingSid": REC_SID,
        "RecordingStatus": "completed",
        "RecordingDuration": "47",
        "RecordingUrl": "https://api.twilio.com/rec",
        "CallSid": "CAVM20",
        "From": CALLER,
        "To": SELF,
    }
    params.update(over)
    return params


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
    main._call_callers.clear()
    main._opted_out.clear()
    yield
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    main._call_callers.clear()
    main._opted_out.clear()


# --- Fake Groq endpoint (httpx.Client stand-in) ------------------------------


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeGroqClient:
    """Records every POST and replays the queued responses."""

    calls: list = []
    responses: list = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, files=None, data=None):
        type(self).calls.append(
            {"url": url, "headers": headers, "files": files, "data": data}
        )
        return type(self).responses.pop(0)


@pytest.fixture()
def groq_http(monkeypatch):
    _FakeGroqClient.calls = []
    _FakeGroqClient.responses = []
    monkeypatch.setattr(httpx, "Client", _FakeGroqClient)
    monkeypatch.setattr(main, "GROQ_API_KEY", "gsk_test_key")
    return _FakeGroqClient


def _fetch_ok(monkeypatch):
    monkeypatch.setattr(
        main, "_fetch_recording_media", lambda sid: (b"mp3-bytes", "audio/mpeg")
    )


# --- Mode wiring ---------------------------------------------------------------


def test_default_mode_is_twilio_and_health_reports_it(sent):
    # No GROQ_API_KEY in the environment at import: Twilio mode, and
    # /health says so (the owner's key step flips exactly this field).
    assert main.TRANSCRIPTION_MODE == "twilio"
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["transcription_mode"] == "twilio"
    # STT host defaults: Groq's endpoint, whisper-large-v3.
    assert main.STT_BASE_URL == "https://api.groq.com/openai/v1"
    assert main.STT_MODEL == "whisper-large-v3"


def test_twilio_mode_record_twiml_transcribe_on(sent):
    r = voice(CALLER, "CAGQ01")
    assert 'transcribe="true"' in r.text
    assert 'transcribeCallback="https://test.example.com/voice/transcription"' in r.text


def test_groq_mode_record_twiml_transcribe_off(sent, monkeypatch):
    monkeypatch.setattr(main, "TRANSCRIPTION_MODE", "groq")
    r = voice(CALLER, "CAGQ02")
    # Twilio's engine is OFF and gets no callback — Groq transcribes
    # from the recording-status callback instead. The recorder and
    # the text-back flow are untouched.
    assert 'transcribe="false"' in r.text
    assert "transcribeCallback" not in r.text
    assert (
        'recordingStatusCallback="https://test.example.com/voice/recording"' in r.text
    )
    assert (CALLER, main.TEXT_BACK) in sent


# --- Recording callback: launch behaviour -------------------------------------


def test_recording_callback_launches_groq_flow_with_duration(sent, monkeypatch):
    monkeypatch.setattr(main, "TRANSCRIPTION_MODE", "groq")
    launched = []
    monkeypatch.setattr(main, "_launch_groq_flow", lambda *a: launched.append(a))
    r = post("/voice/recording", rec_params())
    assert r.status_code == 200
    # The listen-link SMS went out (it always precedes transcription)…
    assert any(t == OWNER and b.startswith("Voicemail from") for t, b in sent)
    # …and the flow was launched with the parsed whole-second duration.
    assert launched == [(REC_SID, CALLER, 47)]


def test_recording_callback_twilio_mode_launches_no_flow(sent, monkeypatch):
    def boom(*a):
        raise AssertionError("Groq flow must not launch in Twilio mode")

    monkeypatch.setattr(main, "_launch_groq_flow", boom)
    r = post("/voice/recording", rec_params())
    assert r.status_code == 200
    assert any(t == OWNER and b.startswith("Voicemail from") for t, b in sent)


# --- Groq API: request shape and parsing ---------------------------------------


def test_groq_attempt_request_shape_and_language(groq_http):
    groq_http.responses = [_FakeResp(200, {"text": RUSSIAN, "language": "russian"})]
    result, retryable = main._groq_attempt(b"mp3-bytes")
    assert result == (RUSSIAN, "russian")
    assert retryable is False
    (call,) = groq_http.calls
    assert call["url"] == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert call["headers"] == {"Authorization": "Bearer gsk_test_key"}
    assert call["data"]["model"] == "whisper-large-v3"
    # NO language parameter: auto-detection is the point of the mode.
    assert "language" not in call["data"]


def test_stt_attempt_honours_configured_host(groq_http, monkeypatch):
    # The provider is a CONFIG choice: the same model weights
    # are sold by several
    # OpenAI-compatible hosts, so pointing STT_BASE_URL at DeepInfra
    # must move the request there with the same key and shape — no
    # code change.
    monkeypatch.setattr(main, "STT_BASE_URL", "https://api.deepinfra.com/v1/openai")
    monkeypatch.setattr(main, "STT_MODEL", "whisper-large-v3")
    groq_http.responses = [_FakeResp(200, {"text": RUSSIAN, "language": "russian"})]
    result, retryable = main._groq_attempt(b"mp3-bytes")
    assert result == (RUSSIAN, "russian")
    assert retryable is False
    (call,) = groq_http.calls
    assert call["url"] == "https://api.deepinfra.com/v1/openai/audio/transcriptions"
    assert call["headers"] == {"Authorization": "Bearer gsk_test_key"}
    assert call["data"]["model"] == "whisper-large-v3"
    assert "language" not in call["data"]


def test_groq_attempt_permanent_failure_not_retried(groq_http):
    groq_http.responses = [_FakeResp(400, {"error": {"message": "bad request"}})]
    assert main._groq_transcribe(b"mp3-bytes") is None
    assert len(groq_http.calls) == 1  # a 4xx is not worth a second call


# --- The flow end to end (mocked fetch + mocked endpoint) ----------------------


def test_groq_flow_russian_transcript_verbatim(sent, monkeypatch, caplog):
    _fetch_ok(monkeypatch)
    monkeypatch.setattr(
        main, "_groq_attempt", lambda audio: ((RUSSIAN, "russian"), False)
    )
    with caplog.at_level(logging.INFO, logger="missed-call-sms"):
        asyncio.run(main._groq_transcription_flow(REC_SID, CALLER, 47))
    owner = [b for t, b in sent if t == OWNER]
    assert len(owner) == 1
    assert owner[0].startswith(f"Voicemail transcript: {RUSSIAN}")
    assert f"https://test.example.com/vm/{REC_SID}" in owner[0]
    # The mode + detected language are observable in the logs.
    assert "mode=groq" in caplog.text and "lang=russian" in caplog.text
    assert "duration=47s" in caplog.text


def test_groq_flow_api_500_retries_once_then_failure_note(sent, monkeypatch):
    _fetch_ok(monkeypatch)
    attempts = []

    def fail(audio):
        attempts.append(1)
        return None, True  # transient: worth exactly one retry

    monkeypatch.setattr(main, "_groq_attempt", fail)
    asyncio.run(main._groq_transcription_flow(REC_SID, CALLER, 47))
    assert len(attempts) == 2  # initial call + one retry, then give up
    owner = [b for t, b in sent if t == OWNER]
    assert len(owner) == 1
    # The voicemail is NOT lost: the failure note carries the link.
    assert owner[0].startswith("Voicemail transcript unavailable for")
    assert CALLER in owner[0]
    assert f"https://test.example.com/vm/{REC_SID}" in owner[0]
    assert not any(b.startswith("Voicemail transcript:") for b in owner)


def test_groq_flow_fetch_failure_still_notes_owner(sent, monkeypatch):
    def no_fetch(sid):
        raise RuntimeError("twilio down")

    monkeypatch.setattr(main, "_fetch_recording_media", no_fetch)
    asyncio.run(main._groq_transcription_flow(REC_SID, CALLER, 47))
    owner = [b for t, b in sent if t == OWNER]
    assert len(owner) == 1
    assert owner[0].startswith("Voicemail transcript unavailable for")


# --- Sub-second hallucination guard --------------------------------------------


def test_groq_flow_subsecond_recording_skips_api(sent, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("API must not be called for a <1s recording")

    monkeypatch.setattr(main, "_fetch_recording_media", boom)
    monkeypatch.setattr(main, "_groq_attempt", boom)
    asyncio.run(main._groq_transcription_flow(REC_SID, CALLER, 0))
    # No transcript SMS and no failure note: the link SMS (sent by the
    # recording callback, before the flow) is the whole story.
    assert sent == []
