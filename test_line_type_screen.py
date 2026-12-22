"""Line-type screen: VoIP call centers behind ordinary
numbers. Lookup is mocked — no test ever pays Twilio $0.008."""

import os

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
OWNER, SELF = "+15557654321", "+15551234567"


@pytest.fixture()
def env(monkeypatch):
    out, calls = [], []
    monkeypatch.setattr(
        main, "_send_sms", lambda to, body: out.append((to, body)) or True
    )
    monkeypatch.setattr(main, "LINE_TYPE_SCREEN", True)
    for d in (main._hits, main._seen_sids, main._followups, main._line_cache):
        d.clear()
    main._opted_out.clear()

    def set_line(line):
        def fake(caller):
            calls.append(caller)
            if isinstance(line, Exception):
                raise line
            return line(caller) if callable(line) else line

        monkeypatch.setattr(main, "_lookup_line_type_api", fake)

    return out, calls, set_line


def voice(caller, sid, **extra):
    params = {"From": caller, "CallSid": sid, "To": SELF, **extra}
    sig = validator.compute_signature("https://test.example.com/voice", params)
    return client.post("/voice", data=params, headers={"X-Twilio-Signature": sig})


def test_mobile_gets_registered_text_and_cache_pays_once(env):
    out, calls, set_line = env
    set_line("mobile")
    voice("+13475550142", "CALT01")
    assert ("+13475550142", main.TEXT_BACK) in out
    main._hits.clear()  # next day: same caller, cache must answer
    voice("+13475550142", "CALT02")
    assert calls == ["+13475550142"]  # one paid lookup, not two


@pytest.mark.parametrize(
    "line",
    [
        "nonFixedVoip",
        "voip",
        "tollFree",
        "premium",
        "sharedCost",
        "uan",
        "voicemail",
        "pager",
        "personal",
        "invalid",
    ],
)
def test_spam_lines_never_texted_even_with_stir_a(env, line):
    out, _, set_line = env
    set_line(line)
    voice("+19175550124", "CALT10", StirVerstat="TN-Validation-Passed-A")
    assert all(t == OWNER for t, _ in out)
    assert any("likely spam" in b for _, b in out)


@pytest.mark.parametrize("line", ["landline", "fixedVoip", "unknown"])
def test_callback_lines_no_sms_but_owner_told_to_call_back(env, line):
    out, _, set_line = env
    set_line(line)
    voice("+12125550199", "CALT20")
    assert all(t == OWNER for t, _ in out)
    assert any("Please call back" in b for _, b in out)


def test_voip_flood_cannot_eat_textback_cap_or_owner_phone(env):
    out, calls, set_line = env
    set_line("nonFixedVoip")
    for i in range(60):
        voice(f"+1917203{i:04d}", f"CALTF{i}")
    assert len(out) == main.SPAM_NOTE_GLOBAL_DAY_LIMIT[0]
    set_line("mobile")
    voice("+13475550142", "CALTREAL")
    assert ("+13475550142", main.TEXT_BACK) in out


def test_lookup_outage_fails_open_and_alerts_once(env):
    out, _, set_line = env
    set_line(RuntimeError("twilio down"))
    voice("+13475550142", "CALT30")
    voice("+19175550143", "CALT31")
    assert ("+13475550142", main.TEXT_BACK) in out  # client not lost
    assert len([b for _, b in out if "unavailable" in b]) == 1


def test_lookup_outage_fail_closed_when_configured(env, monkeypatch):
    out, _, set_line = env
    set_line(RuntimeError("down"))
    monkeypatch.setattr(main, "LINE_TYPE_FAIL_OPEN", False)
    voice("+13475550142", "CALT32")
    assert all(t == OWNER for t, _ in out)


def test_daily_lookup_cap_processes_without_screening(env, monkeypatch):
    # The cap must not fail CLOSED — $4 of attacker lookups
    # would switch the product off for real clients all day.
    # An exhausted cap means "process without the screen".
    out, calls, set_line = env
    set_line("mobile")
    monkeypatch.setattr(main, "LINE_TYPE_DAY_LIMIT", 2)
    for i in range(3):
        voice(f"+1347555014{i}", f"CALTC{i}")
    assert len(calls) == 2  # no third paid lookup happened
    assert ("+13475550142", main.TEXT_BACK) in out  # ...but the client is served
    assert any("daily cap" in b for _, b in out)


def test_free_screen_and_excluded_never_pay_for_lookup(env, monkeypatch):
    out, calls, set_line = env
    set_line("mobile")
    voice("+18005550100", "CALT40")  # toll-free: free screen first
    voice("+13475550142", "CALT41", StirVerstat="TN-Validation-Failed-B")
    monkeypatch.setattr(main, "EXCLUDED_NUMBERS", frozenset({"+19175550143"}))
    voice("+19175550143", "CALT42")
    assert calls == []
