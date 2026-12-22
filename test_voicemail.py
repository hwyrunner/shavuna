"""Voicemail tests: a screened-in caller can
SAY a few words instead of the call just ending.

Covered: the <Record> TwiML on the normal and rate-limited paths, the
skip paths staying silent-hangup, the recording/transcription owner
callbacks, and the /vm/{sid} listen proxy. Run: python -m pytest -q
"""

import os
import time

# Force-set (not setdefault): the suite must be hermetic.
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
SILENT = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'


def signed(path, params):
    return validator.compute_signature("https://test.example.com" + path, params)


def post(path, params):
    return client.post(
        path, data=params, headers={"X-Twilio-Signature": signed(path, params)}
    )


def voice(caller, sid):
    return post("/voice", {"From": caller, "CallSid": sid, "To": SELF})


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
    main._opted_out.clear()  # the opt-out test above fills this cache
    yield
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    main._call_callers.clear()
    main._opted_out.clear()


# --- TwiML: the two paths that offer the recorder -------------------------


def test_normal_path_greeting_prompt_record_and_textback(sent):
    r = voice(CALLER, "CAVM01")
    assert r.status_code == 200
    # Text-back flow untouched: caller text + owner note, exact text.
    assert (CALLER, main.TEXT_BACK) in sent
    assert any(t == OWNER and "auto text-back sent" in b for t, b in sent)
    # TwiML: greeting, then the voicemail prompt, then the recorder.
    assert f"<Say {main.SAY_VOICE}>{main.GREETING_TEXT}</Say>" in r.text
    assert f"<Say {main.SAY_VOICE}>{main.VOICEMAIL_PROMPT}</Say>" in r.text
    assert r.text.index(main.GREETING_TEXT) < r.text.index(main.VOICEMAIL_PROMPT)
    assert '<Record maxLength="120" timeout="5" playBeep="true"' in r.text
    assert 'transcribe="true"' in r.text
    assert (
        'recordingStatusCallback="https://test.example.com/voice/recording"' in r.text
    )
    assert 'recordingStatusCallbackEvent="completed"' in r.text
    assert 'transcribeCallback="https://test.example.com/voice/transcription"' in r.text
    assert r.text.index("<Record ") < r.text.index("<Hangup/>")


def test_every_spoken_line_uses_the_warm_female_voice(sent, monkeypatch):
    # Polly.Aria-Neural (en-US) on EVERY
    # <Say> a caller can hear — greeting, voicemail prompt, and the
    # rate-limited repeat prompt. Pinned exactly, so the voice can
    # never silently regress to Twilio's default robot.
    assert main.SAY_VOICE == 'voice="Polly.Aria-Neural" language="en-US"'
    attr = 'voice="Polly.Aria-Neural" language="en-US"'

    def assert_all_voiced(twiml):
        assert "<Say>" not in twiml  # no bare, unvoiced <Say> anywhere
        assert twiml.count("<Say ") == twiml.count("</Say>") > 0
        assert twiml.count(attr) == twiml.count("</Say>")

    r = voice(CALLER, "CAVV01")  # normal path: greeting + prompt
    assert_all_voiced(r.text)
    r = voice(CALLER, "CAVV02")  # rate-limited path: again-prompt
    assert_all_voiced(r.text)
    monkeypatch.setattr(main, "VOICEMAIL_ENABLED", False)
    r = voice("+19175550199", "CAVV03")  # plain greeting hangup
    assert_all_voiced(r.text)


def test_rate_limited_repeat_gets_recorder_no_second_textback(sent):
    voice(CALLER, "CAVM02")
    n = len(sent)
    r = voice(CALLER, "CAVM03")  # inside the 6h window: rate-limited
    assert len(sent) == n  # NO second text-back, NO second owner note
    assert main.GREETING_TEXT not in r.text  # greeting was on call #1
    assert f"<Say {main.SAY_VOICE}>{main.VOICEMAIL_AGAIN_PROMPT}</Say>" in r.text
    assert "<Record " in r.text and "<Hangup/>" in r.text


def test_voicemail_disabled_restores_plain_hangup(sent, monkeypatch):
    monkeypatch.setattr(main, "VOICEMAIL_ENABLED", False)
    r = voice(CALLER, "CAVM04")
    assert "<Record" not in r.text
    assert r.text == (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        f"<Say {main.SAY_VOICE}>{main.GREETING_TEXT}</Say><Hangup/></Response>"
    )
    r2 = voice(CALLER, "CAVM05")  # rate-limited + disabled: fully silent
    assert r2.text == SILENT


# --- Skip paths keep the silent hangup -------------------------------------


def test_owner_caller_silent_hangup_no_record(sent):
    r = voice(OWNER, "CAVM06")
    assert r.text == SILENT
    assert sent == []


def test_spam_caller_no_record(sent):
    r = voice("+18005550199", "CAVM07")  # toll-free: screened out
    assert "<Record" not in r.text and "<Say>" not in r.text
    assert not any(t == "+18005550199" for t, _ in sent)


def test_quiet_hours_offers_voicemail_no_text(sent, monkeypatch):
    # A night caller gets the recorder instead of the
    # old silent hangup — but still NO text-back at night, and the
    # owner still gets the quiet-hours note.
    monkeypatch.setattr(main, "_in_quiet_hours", lambda now=None: True)
    r = voice(CALLER, "CAVM08")
    assert f"<Say {main.SAY_VOICE}>{main.VOICEMAIL_PROMPT}</Say>" in r.text
    assert "<Record " in r.text
    assert not any(t == CALLER for t, _ in sent)
    assert any(t == OWNER and "quiet hours" in b for t, b in sent)


def test_excluded_caller_no_record_even_on_repeat(sent, monkeypatch):
    monkeypatch.setattr(main, "EXCLUDED_NUMBERS", frozenset({CALLER}))
    r1 = voice(CALLER, "CAVM09")
    assert r1.text == SILENT
    r2 = voice(CALLER, "CAVM10")  # repeat: rate-limited branch must not offer
    assert "<Record" not in r2.text
    assert not any(t == CALLER for t, _ in sent)


def test_opted_out_caller_no_record(sent):
    main._record_opt_out(CALLER)
    r = voice(CALLER, "CAVM11")
    assert r.text == SILENT
    assert not any(t == CALLER for t, _ in sent)


def test_landline_caller_no_record(sent, monkeypatch):
    async def fake_line_type(_caller):
        return "landline"

    monkeypatch.setattr(main, "LINE_TYPE_SCREEN", True)
    monkeypatch.setattr(main, "_line_type", fake_line_type)
    r = voice(CALLER, "CAVM12")
    assert "<Record" not in r.text and "<Say>" not in r.text
    # The lead is not lost: owner gets the callback note, as before.
    assert any(t == OWNER and "call back" in b for t, b in sent)


# --- Recording callback ------------------------------------------------------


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


def test_recording_callback_texts_owner_link(sent):
    r = post("/voice/recording", rec_params())
    assert r.status_code == 200
    owner = [b for t, b in sent if t == OWNER]
    assert len(owner) == 1
    assert CALLER in owner[0]
    assert "47 sec" in owner[0]
    assert f"https://test.example.com/vm/{REC_SID}" in owner[0]


def test_recording_callback_duration_format(sent):
    post("/voice/recording", rec_params(RecordingDuration="75"))
    assert any("1 min 15 sec" in b for _, b in sent)


def test_recording_callback_dedup(sent):
    post("/voice/recording", rec_params())
    post("/voice/recording", rec_params())
    assert len([b for t, b in sent if t == OWNER]) == 1


def test_recording_callback_not_completed_no_sms(sent):
    post("/voice/recording", rec_params(RecordingStatus="in-progress"))
    assert sent == []


def test_recording_callback_bad_signature_rejected(sent):
    r = client.post(
        "/voice/recording",
        data=rec_params(),
        headers={"X-Twilio-Signature": "bogus"},
    )
    assert r.status_code == 403
    assert sent == []


# --- Caller resolution: the real callbacks carry CallSid but no From --------
# The recording-status callback has no From param, so without the
# CallSid -> caller map the owner SMS would say "unknown caller".
# /voice remembers CallSid -> caller; the callbacks resolve through it.


def rec_params_no_from(call_sid):
    params = rec_params(CallSid=call_sid)
    del params["From"]
    return params


def voicemail_notes(sent):
    return [b for t, b in sent if t == OWNER and b.startswith("Voicemail from")]


def test_recording_callback_resolves_caller_from_callsid(sent):
    voice(CALLER, "CAVM30")  # normal path offers the recorder
    r = post("/voice/recording", rec_params_no_from("CAVM30"))
    assert r.status_code == 200
    notes = voicemail_notes(sent)
    assert len(notes) == 1
    assert CALLER in notes[0]
    assert "unknown caller" not in notes[0]


def test_recording_callback_resolves_caller_on_repeat_path(sent):
    voice(CALLER, "CAVM31")
    voice(CALLER, "CAVM32")  # rate-limited repeat: recorder, no text-back
    r = post("/voice/recording", rec_params_no_from("CAVM32"))
    assert r.status_code == 200
    notes = voicemail_notes(sent)
    assert len(notes) == 1
    assert CALLER in notes[0]


def test_recording_callback_unknown_callsid_falls_back(sent):
    # No /voice call remembered this CallSid (e.g. a restart between
    # the call and the callback): graceful "unknown caller", no error.
    r = post("/voice/recording", rec_params_no_from("CAVMZZ"))
    assert r.status_code == 200
    notes = voicemail_notes(sent)
    assert len(notes) == 1
    assert "unknown caller" in notes[0]
    assert f"https://test.example.com/vm/{REC_SID}" in notes[0]


def test_caller_map_remember_recall_and_expiry():
    assert main._recall_caller("") == ""
    assert main._recall_caller("CAVM50") == ""
    main._remember_caller("CAVM50", CALLER)
    assert main._recall_caller("CAVM50") == CALLER
    main._remember_caller("", CALLER)  # no sid: nothing stored
    main._remember_caller("CAVM51", "")  # no caller: nothing stored
    assert main._recall_caller("CAVM51") == ""
    stale = time.time() - main.CALLER_MAP_TTL - 1
    main._call_callers["CAVM50"] = (CALLER, stale)
    assert main._recall_caller("CAVM50") == ""


# --- Transcription callback ---------------------------------------------------


def tr_params(**over):
    params = {
        "TranscriptionSid": "TR0123456789abcdef0123456789abcdef",
        "TranscriptionStatus": "completed",
        "TranscriptionText": "Hi, I need my TV mounted on Saturday please.",
        "RecordingSid": REC_SID,
        "CallSid": "CAVM20",
        "From": CALLER,
    }
    params.update(over)
    return params


def test_transcription_callback_texts_owner(sent):
    r = post("/voice/transcription", tr_params())
    assert r.status_code == 200
    owner = [b for t, b in sent if t == OWNER]
    assert len(owner) == 1
    assert "need my TV mounted" in owner[0]
    assert f"https://test.example.com/vm/{REC_SID}" in owner[0]


def test_transcription_failed_or_empty_no_sms(sent):
    post("/voice/transcription", tr_params(TranscriptionStatus="failed"))
    post(
        "/voice/transcription",
        tr_params(
            TranscriptionSid="TRfedcba9876543210fedcba9876543210", TranscriptionText=""
        ),
    )
    assert sent == []


def test_transcription_truncated_for_sms(sent):
    post("/voice/transcription", tr_params(TranscriptionText="word " * 400))
    owner = [b for t, b in sent if t == OWNER]
    assert len(owner) == 1
    assert owner[0].endswith(main._vm_link(REC_SID))
    assert "..." in owner[0]
    assert len(owner[0]) <= 1000  # _send_sms hard cap territory


def tr_params_no_from(call_sid):
    params = tr_params(CallSid=call_sid)
    del params["From"]
    return params


def test_transcription_callback_resolves_caller_from_callsid(sent):
    # The transcribe callback has no From either: the resolved caller
    # keys the per-caller note cap, same as when From is present.
    voice(CALLER, "CAVM40")
    r = post("/voice/transcription", tr_params_no_from("CAVM40"))
    assert r.status_code == 200
    assert any("need my TV mounted" in b for t, b in sent if t == OWNER)
    assert f"tr-note:{CALLER}" in main._hits


def test_transcription_callback_unknown_callsid_still_sends(sent):
    r = post("/voice/transcription", tr_params_no_from("CAVMZZ"))
    assert r.status_code == 200
    assert any("need my TV mounted" in b for t, b in sent if t == OWNER)
    assert f"tr-note:{REC_SID}" in main._hits  # fell back to the rec sid key


# --- Listen proxy -------------------------------------------------------------


@pytest.fixture()
def media(monkeypatch):
    box = {"result": (b"FAKEAUDIO", "audio/mpeg"), "calls": []}

    def fake_fetch(sid):
        box["calls"].append(sid)
        if isinstance(box["result"], Exception):
            raise box["result"]
        return box["result"]

    monkeypatch.setattr(main, "_fetch_recording_media", fake_fetch)
    return box


def vm_url():
    """Signed listen URL: the bare SID path is dead."""
    return f"/vm/{REC_SID}?t={main._vm_token(REC_SID)}"


def test_proxy_streams_audio(media):
    r = client.get(vm_url())
    assert r.status_code == 200
    assert r.content == b"FAKEAUDIO"
    assert r.headers["content-type"].startswith("audio/mpeg")
    assert media["calls"] == [REC_SID]


def test_proxy_range_request(media):
    r = client.get(vm_url(), headers={"Range": "bytes=0-3"})
    assert r.status_code == 206
    assert r.content == b"FAKE"
    assert r.headers["content-range"] == "bytes 0-3/9"
    r = client.get(vm_url(), headers={"Range": "bytes=-4"})
    assert r.status_code == 206
    assert r.content == b"UDIO"
    r = client.get(vm_url(), headers={"Range": "bytes=100-200"})
    assert r.status_code == 416


def test_proxy_bad_sid_404_without_fetch(media):
    for bad in ("RE123", "RE" + "z" * 32, "CA" + "0" * 32, "RE" + "A" * 32):
        r = client.get(f"/vm/{bad}")
        assert r.status_code == 404, bad
    assert media["calls"] == []  # never reached Twilio


def test_proxy_unknown_recording_404(media):
    media["result"] = None
    r = client.get(vm_url())
    assert r.status_code == 404


def test_proxy_twilio_failure_502(media):
    media["result"] = RuntimeError("boom")
    r = client.get(vm_url())
    assert r.status_code == 502


def test_proxy_dormant_503(media, monkeypatch):
    monkeypatch.setattr(main, "DORMANT", True)
    r = client.get(f"/vm/{REC_SID}")
    assert r.status_code == 503


def test_fetch_recording_media_builds_authed_url(monkeypatch):
    seen = {}

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "audio/mpeg"}
        content = b"DATA"

        def raise_for_status(self):
            pass

    class FakeClient:
        def __init__(self, **kwargs):
            seen["client_kwargs"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, auth=None):
            seen["url"] = url
            seen["auth"] = auth
            return FakeResponse()

    monkeypatch.setattr(main.httpx, "Client", FakeClient)
    out = main._fetch_recording_media(REC_SID)
    assert out == (b"DATA", "audio/mpeg")
    assert seen["url"] == (
        f"https://api.twilio.com/2010-04-01/Accounts/ACtest123/Recordings/{REC_SID}.mp3"
    )
    assert seen["auth"] == ("ACtest123", "test_auth_token_12345")
    assert seen["client_kwargs"].get("follow_redirects") is True
