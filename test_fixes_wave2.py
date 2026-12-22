"""Regression tests: (a) GSM-7 sanitizer for owner-alert SMS,
(b) /vm/ signed-link TTL 30 days -> 48 hours, (c) recipient-local
quiet hours for initiated messages (the follow-up).

(a) is proven at the real Twilio boundary (fake client, real
_send_sms): owner-bound bodies arrive pure GSM-7 with phones and
meaning intact, customer-bound bodies are byte-identical.
(c) is proven with injected clocks: the same UTC instant is night
for one recipient and daytime for another, the follow-up defers to
the end of the RECIPIENT's window, and a text-back (a response) is
never held by the recipient window.
"""

import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace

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

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
SELF = "+15551234567"
NYC = "+13475550142"
LA = "+14155550199"
REC_SID = "RE0123456789abcdef0123456789abcdef"


@pytest.fixture()
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(
        main, "_send_sms", lambda to, body: out.append((to, body)) or True
    )
    for d in (main._hits, main._seen_sids, main._followups, main._line_cache):
        d.clear()
    main._opted_out.clear()
    main._call_callers.clear()
    yield out
    for d in (main._hits, main._seen_sids, main._followups, main._line_cache):
        d.clear()
    main._opted_out.clear()
    main._call_callers.clear()


class _FakeMessages:
    def __init__(self, box):
        self.box = box

    def create(self, to, from_, body):
        self.box.append((to, from_, body))


@pytest.fixture()
def twilio_stub(monkeypatch):
    """Real _send_sms against a fake Twilio client (test_coverage
    pattern): what lands in `box` is exactly what Twilio would get."""
    box = []
    stub = SimpleNamespace(messages=_FakeMessages(box))
    monkeypatch.setattr(main, "_twilio", lambda: stub)
    main._hits.clear()
    yield box
    main._hits.clear()


def post(path, params):
    sig = validator.compute_signature("https://test.example.com" + path, params)
    return client.post(path, data=params, headers={"X-Twilio-Signature": sig})


# --- (a) GSM-7 sanitizer ------------------------------------------------------


def test_sanitize_cyrillic_transliterated_phones_and_meaning_kept():
    raw = "SMS from +13475550142: Привет! Это Иван — «перезвоните, срочно»…"
    out = main._sanitize_gsm7(raw)
    assert main._is_gsm7(out)
    assert "+13475550142" in out  # the phone number survives verbatim
    assert "Privet" in out and "Ivan" in out and "perezvonite" in out
    assert " - " in out  # em dash -> hyphen
    assert '"perezvonite, srochno"' in out  # guillemets -> plain quotes
    assert out.endswith("...")  # ellipsis -> three dots


@pytest.mark.parametrize(
    "raw",
    [
        "Ёлка и ёж — «тест» №5, 100₽…",
        "Voicemail transcript: Здравствуйте, меня зовут Анна Щербакова",
        "Łukasz Żółwik — naïve café ☕ +442079460958",
        "Emoji 😀 and — dashes – and “quotes” and bullet • here",
        "Юрий: +79165550100, ящик 12, подъезд 3",
    ],
)
def test_sanitize_output_is_always_pure_gsm7(raw):
    out = main._sanitize_gsm7(raw)
    assert main._is_gsm7(out)
    assert all(ord(c) < 0x2500 or c in "€" for c in out)


def test_sanitize_leaves_genuine_gsm7_text_untouched():
    text = "Missed call from +13475550142 - café £5, €10, señor: ü ä ö à."
    # é/£/€/ñ/ü/ä/ö/à are GSM-7 (basic + extension): nothing may change.
    assert main._is_gsm7(text)
    assert main._sanitize_gsm7(text) == text
    # …but ï is NOT in GSM-7 (the set has ì, not ï): it degrades to i.
    assert main._sanitize_gsm7("naïve") == "naive"


def test_sanitize_yo_and_hard_signs_do_not_vanish():
    out = main._sanitize_gsm7("Ёжик в тумане, объём работ")
    assert main._is_gsm7(out)
    assert out.startswith("Ezhik")  # Ё -> E, ж -> zh
    assert "ob" in out and "em" in out  # объём -> ob"em, nothing dropped


def test_owner_alert_sanitized_at_twilio_boundary(twilio_stub):
    body = "Voicemail transcript: Привет — «срочно» перезвоните +13475550142"
    assert main._send_sms(OWNER, body) is True
    assert len(twilio_stub) == 1
    to, _from, sent_body = twilio_stub[0]
    assert to == OWNER
    assert main._is_gsm7(sent_body)
    assert "+13475550142" in sent_body and "Privet" in sent_body


def test_customer_bound_sms_is_never_sanitized(twilio_stub):
    # Customer texts are the registered campaign surface: even a
    # non-GSM body to a CUSTOMER passes through byte-identical —
    # the sanitizer is owner-alerts only.
    body = "Hi! Привет from the shop — «open»…"
    assert main._send_sms(NYC, body) is True
    assert twilio_stub[0][2] == body


# --- (b) /vm/ link TTL: 48 hours ----------------------------------------------


def test_vm_token_ttl_is_48_hours():
    assert main.VM_TOKEN_TTL_SECONDS == 48 * 3600


def test_vm_new_token_expires_48h_from_now():
    before = int(time.time())
    exp_text, _sig = main._vm_token(REC_SID).split(".", 1)
    exp = int(exp_text)
    assert before + 48 * 3600 - 5 <= exp <= int(time.time()) + 48 * 3600 + 5


def test_vm_token_valid_within_48h_and_rejected_after():
    now = int(time.time())
    fresh = main._vm_token(REC_SID, expiry=now + 47 * 3600)
    assert main._vm_token_valid(REC_SID, fresh)
    stale = main._vm_token(REC_SID, expiry=now - 49 * 3600)
    assert not main._vm_token_valid(REC_SID, stale)
    just_expired = main._vm_token(REC_SID, expiry=now - 1)
    assert not main._vm_token_valid(REC_SID, just_expired)


def test_vm_expired_link_rejected_by_endpoint(sent):
    expired = main._vm_token(REC_SID, expiry=int(time.time()) - 3600)
    r = client.get(f"/vm/{REC_SID}?t={expired}")
    assert r.status_code == 403


# --- (c) recipient-local quiet hours ------------------------------------------


def test_recipient_tz_from_area_code():
    assert str(main._recipient_tz("+12125550199")) == "America/New_York"
    assert str(main._recipient_tz("+13125550199")) == "America/Chicago"
    assert str(main._recipient_tz("+13035550199")) == "America/Denver"
    assert str(main._recipient_tz("+14155550199")) == "America/Los_Angeles"
    assert str(main._recipient_tz("+16025550199")) == "America/Phoenix"
    assert str(main._recipient_tz("+19075550199")) == "America/Anchorage"
    assert str(main._recipient_tz("+18085550199")) == "Pacific/Honolulu"
    # Unknown NANP code and non-NANP numbers fall back to the business tz.
    assert main._recipient_tz("+15550100199") is main.BUSINESS_TZ
    assert main._recipient_tz("+442079460958") is main.BUSINESS_TZ


def test_recipient_quiet_until_uses_recipient_clock(monkeypatch):
    monkeypatch.setattr(main, "RECIPIENT_QUIET_HOURS", (21, 8))
    # 02:00 UTC = 21:00 in New York (night starts) but 18:00 in LA (day).
    instant = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)
    until_ny = main._recipient_quiet_until(NYC, instant)
    assert until_ny == datetime(2026, 12, 21, 13, 0, tzinfo=UTC)  # 08:00 EST
    assert main._recipient_quiet_until(LA, instant) is None
    # 05:00 UTC = 21:00 in LA (night starts), 00:00 in New York (night too,
    # until its own 08:00 = 13:00 UTC).
    instant2 = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    until_la = main._recipient_quiet_until(LA, instant2)
    assert until_la == datetime(2026, 12, 21, 16, 0, tzinfo=UTC)  # 08:00 PST
    # Midday for the recipient: no window, whatever the server clock says.
    midday_la = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)  # 12:00 PST
    assert main._recipient_quiet_until(LA, midday_la) is None
    # Window disabled -> never quiet.
    monkeypatch.setattr(main, "RECIPIENT_QUIET_HOURS", None)
    assert main._recipient_quiet_until(LA, instant2) is None


def test_recipient_quiet_window_is_configurable(monkeypatch):
    monkeypatch.setattr(main, "RECIPIENT_QUIET_HOURS", (13, 15))
    midday_la = datetime(2026, 12, 21, 21, 30, tzinfo=UTC)  # 13:30 PST
    until = main._recipient_quiet_until(LA, midday_la)
    assert until == datetime(2026, 12, 21, 23, 0, tzinfo=UTC)  # 15:00 PST
    assert main._parse_quiet_hours("21-8") == (21, 8)


def _arm(sent_box_caller):
    main._consent.record_consent(
        sent_box_caller, main.FOLLOWUP_SCOPE, "test: signed form"
    )
    main._followups[sent_box_caller] = 0  # due now


def test_followup_deferred_until_recipient_quiet_hours_end(sent, monkeypatch):
    monkeypatch.setattr(main, "RECIPIENT_QUIET_HOURS", (21, 8))
    until = datetime(2026, 12, 21, 16, 0, tzinfo=UTC)  # LA 08:00 local
    monkeypatch.setattr(main, "_recipient_quiet_until", lambda phone, now=None: until)
    _arm(LA)
    main._followup_sweep()
    assert not any(t == LA for t, _ in sent)  # nothing sent at their 3 a.m.
    # The entry is NOT dropped: it is re-armed for the window's end,
    # in-process and in the durable store.
    assert main._followups[LA] == until.timestamp()
    assert main._consent.get_followups()[LA] == until.timestamp()
    # Window over: the next sweep after the due time sends it.
    monkeypatch.setattr(main, "_recipient_quiet_until", lambda phone, now=None: None)
    main._followups[LA] = 0
    main._followup_sweep()
    assert (LA, main.FOLLOWUP_TEXT) in sent
    assert LA not in main._followups


def test_followup_to_daytime_recipient_goes_immediately(sent, monkeypatch):
    monkeypatch.setattr(main, "RECIPIENT_QUIET_HOURS", (21, 8))
    monkeypatch.setattr(main, "_recipient_quiet_until", lambda phone, now=None: None)
    _arm(NYC)
    main._followup_sweep()
    assert (NYC, main.FOLLOWUP_TEXT) in sent


def test_textback_is_a_response_never_held_by_recipient_quiet_hours(sent, monkeypatch):
    # The recipient is deep in THEIR quiet window; the text-back
    # answers the call THEY just placed, so it goes out at once.
    # (The business-side QUIET_HOURS window is off suite-wide — see
    # conftest — and is not what this window governs.)
    monkeypatch.setattr(main, "RECIPIENT_QUIET_HOURS", (21, 8))
    monkeypatch.setattr(
        main,
        "_recipient_quiet_until",
        lambda phone, now=None: datetime(2026, 12, 21, 16, 0, tzinfo=UTC),
    )
    r = post("/voice", {"From": LA, "CallSid": "CAW2TB", "To": SELF})
    assert r.status_code == 200
    assert (LA, main.TEXT_BACK) in sent


def test_production_defaults_recipient_quiet_21_8_and_vm_ttl_48h():
    # Config is read at import: prove the shipped defaults in a fresh
    # interpreter WITHOUT the suite's hermetic env overrides.
    import json
    import subprocess
    import sys

    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("RECIPIENT_QUIET_HOURS", "QUIET_HOURS")
    }
    env.update(
        TWILIO_ACCOUNT_SID="ACx",
        TWILIO_AUTH_TOKEN="tok",
        TWILIO_NUMBER="+15551234567",
        OWNER_NUMBER=OWNER,
        PUBLIC_BASE_URL="https://test.example.com",
    )
    code = (
        "import json, main; print(json.dumps("
        "[main.RECIPIENT_QUIET_HOURS, main.VM_TOKEN_TTL_SECONDS]))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        cwd=os.path.dirname(main.__file__),
    )
    assert out.returncode == 0, out.stderr
    quiet, ttl = json.loads(out.stdout.strip().splitlines()[-1])
    assert quiet == [21, 8]
    assert ttl == 48 * 3600
