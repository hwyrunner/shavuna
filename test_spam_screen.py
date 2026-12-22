"""Spam/scam caller screen tests.

The main test is the first one: a real client calling once in working
hours gets exactly the registered text-back, byte for byte. Everything
else proves robots, toll-free call centers, spoofed and night callers
do not — and cannot burn the caps real clients need.
"""

import os
from datetime import datetime

for _k, _v in {
    "TWILIO_ACCOUNT_SID": "ACtest123",
    "TWILIO_AUTH_TOKEN": "test_auth_token_12345",
    "TWILIO_NUMBER": "+15551234567",
    "OWNER_NUMBER": "+15557654321",
    "PUBLIC_BASE_URL": "https://test.example.com",
    "REQUIRE_SIGNATURE": "1",
}.items():
    os.environ[_k] = _v

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
SELF = "+15551234567"
REAL = "+13475550142"  # ordinary NYC mobile


@pytest.fixture()
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(
        main, "_send_sms", lambda to, body: out.append((to, body)) or True
    )
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    main._opted_out.clear()
    yield out
    main._hits.clear()
    main._seen_sids.clear()
    main._opted_out.clear()


def post(path, params):
    sig = validator.compute_signature("https://test.example.com" + path, params)
    return client.post(path, data=params, headers={"X-Twilio-Signature": sig})


def voice(caller, sid, **extra):
    return post("/voice", {"From": caller, "CallSid": sid, "To": SELF, **extra})


def test_real_client_working_hours_gets_registered_text_byte_for_byte(sent):
    r = voice(REAL, "CASP01", StirVerstat="TN-Validation-Passed-A-Diverted")
    assert r.status_code == 200
    assert (REAL, main.TEXT_BACK) in sent  # A2P text untouched
    assert any(t == OWNER and "text-back sent" in b for t, b in sent)


def test_real_client_without_stir_or_c_level_still_served(sent):
    # Forwarded calls may carry no PASSporT at all, or C attestation.
    # Blocking those would lose real clients — only explicit failure blocks.
    voice(REAL, "CASP02")
    voice("+19175550143", "CASP03", StirVerstat="TN-Validation-Passed-C")
    assert (REAL, main.TEXT_BACK) in sent
    assert ("+19175550143", main.TEXT_BACK) in sent


@pytest.mark.parametrize(
    "caller,reason",
    [
        ("+18005550100", "toll-free"),
        ("+18885550100", "toll-free"),
        ("+18335550100", "toll-free"),
        ("+19005550100", "premium-or-service"),
        ("+19115550100", "premium-or-service"),
        ("+266696687", "non-us"),  # Twilio's anonymous caller
        ("+442079460958", "non-us"),
        ("+79165550100", "non-us"),
        ("+1347555014", "malformed"),  # +1 but 9 digits
        ("+10345550100", "malformed"),  # area code starts with 0
    ],
)
def test_screened_callers_never_get_text_back(sent, caller, reason):
    assert main._caller_block_reason(caller) == reason
    r = voice(caller, "CASP10")
    assert r.status_code == 200
    assert not any(t == caller for t, _ in sent)
    assert any(t == OWNER and "likely spam" in b for t, b in sent)


def test_stir_failed_spoof_never_texted(sent):
    voice(REAL, "CASP11", StirVerstat="TN-Validation-Failed-B")
    assert not any(t == REAL for t, _ in sent)
    assert any("stir-failed" in b for _, b in sent)


def test_robocall_flood_cannot_eat_real_cap_or_owner_phone(sent):
    for i in range(60):  # 60 distinct toll-free robots
        voice(f"+1800555{i:04d}", f"CASP2{i}")
    assert not any(b == main.TEXT_BACK for _, b in sent)
    assert len(sent) == main.SPAM_NOTE_GLOBAL_DAY_LIMIT[0]  # 3 notes, not 60
    sent.clear()
    voice(REAL, "CASPREAL")  # the real cap is untouched
    assert (REAL, main.TEXT_BACK) in sent


def test_same_robot_ten_calls_a_day_one_text_max(sent):
    # Ordinary-looking number (screen cannot know): 1 per 6h, 2/day.
    for i in range(10):
        voice(REAL, f"CASP3{i}")
    assert [b for t, b in sent if t == REAL] == [main.TEXT_BACK]
    # Owner: the one missed-call note, plus exactly ONE recording-cap
    # summary (recording caps) when the robot exhausts its 3/day
    # recording allowance — the cap alert never repeats per call.
    owner_notes = [b for t, b in sent if t == OWNER]
    assert len(owner_notes) == 2
    assert sum("recording cap" in b for b in owner_notes) == 1


def test_quiet_hours_no_night_text_owner_note_morning_slot_kept(sent, monkeypatch):
    monkeypatch.setattr(main, "QUIET_HOURS", (22, 7))
    monkeypatch.setattr(main, "_in_quiet_hours", lambda now=None: True)
    voice(REAL, "CASP40")
    assert not any(t == REAL for t, _ in sent)
    assert any(t == OWNER and "quiet hours" in b for t, b in sent)
    # Morning: the night call did not consume the text-back slot.
    monkeypatch.setattr(main, "_in_quiet_hours", lambda now=None: False)
    sent.clear()
    voice(REAL, "CASP41")
    assert (REAL, main.TEXT_BACK) in sent


def test_quiet_window_wraps_midnight(monkeypatch):
    monkeypatch.setattr(main, "QUIET_HOURS", (22, 7))
    at = lambda h: datetime(2026, 12, 10, h, 0, tzinfo=main.BUSINESS_TZ)  # noqa: E731
    assert main._in_quiet_hours(at(2)) and main._in_quiet_hours(at(23))
    assert not main._in_quiet_hours(at(7)) and not main._in_quiet_hours(at(13))
    assert not main._in_quiet_hours(at(21))


def test_quiet_hours_parse():
    assert main._parse_quiet_hours("22-7") == (22, 7)
    assert main._parse_quiet_hours("off") is None
    with pytest.raises(RuntimeError):
        main._parse_quiet_hours("night")


def test_global_cap_alerts_owner_exactly_once(sent, monkeypatch):
    monkeypatch.setattr(main, "GLOBAL_TEXTBACK_DAY_LIMIT", 2)
    for i in range(6):
        voice(f"+134755501{i:02d}", f"CASP5{i}")
    assert len([b for _, b in sent if b == main.TEXT_BACK]) == 2
    assert len([b for _, b in sent if "daily cap" in b]) == 1


def test_inbound_sms_robot_capped_but_stop_still_recorded(sent):
    for i in range(30):
        post(
            "/sms",
            {"From": REAL, "To": SELF, "Body": f"spam {i}", "MessageSid": f"SMSP{i}"},
        )
    forwards = [b for t, b in sent if t == OWNER]
    assert len(forwards) == main.FORWARD_LIMIT[0]  # 20, not 30, not unbounded
    post("/sms", {"From": REAL, "To": SELF, "Body": "STOP", "MessageSid": "SMSPX"})
    assert main._is_opted_out(REAL)  # cap never swallows an opt-out


def test_international_opt_in_env(monkeypatch):
    monkeypatch.setattr(main, "ALLOW_INTERNATIONAL_TEXTBACK", True)
    assert main._caller_block_reason("+442079460958") is None
    assert main._caller_block_reason("+18005550100") == "toll-free"
