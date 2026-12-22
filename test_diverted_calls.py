"""Diverted-call STIR exception.

Every call forwarded
from the business line arrived with verstat
"TN-Validation-Failed-...-Diverted" — STIR validation fails BY
DESIGN when a call is diverted — and the spam screen silently hung
up on 100% of real traffic. The wife's one DIRECT call to the Twilio
number (no forwarding) was processed normally.

These tests pin the fix: a diverted failure is adjudicated by the
forwarding source (ForwardedFrom), never by the broken attestation;
a non-diverted failure is still a hard spam skip.
"""

import logging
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
OWNER = "+15557654321"  # == OWNER_NUMBER == FORWARDED_FROM (default)
SELF = "+15551234567"
REAL = "+13475550142"  # ordinary NYC mobile
FOREIGN = "+12125550199"  # some other line, not the served one
FAILED_DIVERTED = "TN-Validation-Failed-A-Diverted"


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


def post(path, params):
    sig = validator.compute_signature("https://test.example.com" + path, params)
    return client.post(path, data=params, headers={"X-Twilio-Signature": sig})


def voice(caller, sid, **extra):
    return post("/voice", {"From": caller, "CallSid": sid, "To": SELF, **extra})


# --- (a) diverted + ForwardedFrom == served line -> full normal flow


def test_diverted_from_served_line_gets_textback_and_voicemail(sent, caplog):
    with caplog.at_level(logging.INFO, logger="missed-call-sms"):
        r = voice(
            REAL,
            "CADV01",
            StirVerstat=FAILED_DIVERTED,
            ForwardedFrom=OWNER,
        )
    assert r.status_code == 200
    assert (REAL, main.TEXT_BACK) in sent  # A2P text untouched
    assert any(t == OWNER and "text-back sent" in b for t, b in sent)
    # Voicemail offered, exactly as on the plain normal path.
    assert f"<Say {main.SAY_VOICE}>{main.VOICEMAIL_PROMPT}</Say>" in r.text
    assert "<Record " in r.text
    assert "decision=process reason=diverted-trusted " in caplog.text
    assert "decision=skip" not in caplog.text


# --- (b) diverted + no ForwardedFrom -> LIMITED path:
# the word "Diverted" alone no longer earns full service. The caller
# gets at most the line-type screen and then an owner callback note —
# no text-back, no recorder.


def test_diverted_without_forwarded_from_gets_limited_path(sent, caplog):
    with caplog.at_level(logging.INFO, logger="missed-call-sms"):
        r = voice(REAL, "CADV02", StirVerstat="TN-Validation-Failed-C-Diverted")
    assert r.status_code == 200
    assert not any(t == REAL for t, _ in sent)  # NO text-back
    assert "<Record " not in r.text  # NO recorder
    assert any(
        t == OWNER and "could not be verified" in b and "call back" in b
        for t, b in sent
    )
    assert "reason=diverted-unverified" in caplog.text


def test_diverted_unverified_line_type_screen_still_applies(sent, monkeypatch):
    monkeypatch.setattr(main, "LINE_TYPE_SCREEN", True)
    monkeypatch.setattr(main, "_lookup_line_type_api", lambda caller: "nonFixedVoip")
    r = voice(REAL, "CADV03", StirVerstat=FAILED_DIVERTED)
    assert r.status_code == 200
    assert not any(t == REAL for t, _ in sent)  # VoIP junk still blocked
    assert any(t == OWNER and "likely spam" in b for t, b in sent)
    assert "<Record " not in r.text


def test_diverted_trusted_line_type_mobile_passes(sent, monkeypatch):
    monkeypatch.setattr(main, "LINE_TYPE_SCREEN", True)
    monkeypatch.setattr(main, "_lookup_line_type_api", lambda caller: "mobile")
    voice(REAL, "CADV04", StirVerstat=FAILED_DIVERTED, ForwardedFrom=OWNER)
    assert (REAL, main.TEXT_BACK) in sent


# --- (c) diverted + ForwardedFrom == foreign line -> skipped


def test_diverted_from_foreign_line_still_skipped(sent, caplog):
    with caplog.at_level(logging.INFO, logger="missed-call-sms"):
        r = voice(
            REAL,
            "CADV05",
            StirVerstat=FAILED_DIVERTED,
            ForwardedFrom=FOREIGN,
        )
    assert r.status_code == 200
    assert not any(t == REAL for t, _ in sent)
    assert any(t == OWNER and "diverted-foreign" in b for t, b in sent)
    assert "<Record " not in r.text and "<Say>" not in r.text
    assert "decision=skip reason=diverted-foreign " in caplog.text


# --- (d) failed WITHOUT diversion -> unchanged hard skip


def test_failed_not_diverted_still_skipped_even_with_forwarded_from(sent):
    # ForwardedFrom alone must not rescue a plain spoof-suspect call:
    # without the Diverted marker this is the old stir-failed skip.
    r = voice(
        REAL,
        "CADV06",
        StirVerstat="TN-Validation-Failed-B",
        ForwardedFrom=OWNER,
    )
    assert r.status_code == 200
    assert not any(t == REAL for t, _ in sent)
    assert any("stir-failed" in b for _, b in sent)
    assert "<Record " not in r.text


def test_diverted_number_rules_still_apply(sent):
    # Neutralizing the stir input must not neutralize the number
    # rules: a diverted failure from a toll-free number still skips.
    r = voice(
        "+18005550100",
        "CADV07",
        StirVerstat=FAILED_DIVERTED,
        ForwardedFrom=OWNER,
    )
    assert r.status_code == 200
    assert not any(t == "+18005550100" for t, _ in sent)
    assert any("toll-free" in b for _, b in sent)


# --- helpers -----------------------------------------------------------


def test_forwarded_from_plain_param():
    assert main._forwarded_from({"ForwardedFrom": OWNER}) == OWNER
    assert main._forwarded_from({}) == ""
    assert main._forwarded_from({"ForwardedFrom": "garbage"}) == ""


def test_forwarded_from_sip_diversion_header():
    form = {"SipHeader_Diversion": f"<sip:{OWNER}@example.com>;reason=no-answer"}
    assert main._forwarded_from(form) == OWNER
    form = {"SipHeader_X-Diverted-From": f"sip:{FOREIGN}@example.com"}
    assert main._forwarded_from(form) == FOREIGN


def test_disposition_matrix(monkeypatch):
    d = main._diverted_stir_disposition
    assert d(FAILED_DIVERTED, OWNER) == "diverted-trusted"
    assert d(FAILED_DIVERTED, "") == "diverted-unverified"
    assert d(FAILED_DIVERTED, FOREIGN) == "diverted-foreign"
    # Not a diverted failure -> not this function's call to make.
    assert d("TN-Validation-Failed-B", OWNER) is None
    assert d("TN-Validation-Passed-A-Diverted", OWNER) is None
    assert d("", "") is None
    # The dedicated env wins over the OWNER_NUMBER default.
    monkeypatch.setattr(main, "FORWARDED_FROM", FOREIGN)
    assert d(FAILED_DIVERTED, FOREIGN) == "diverted-trusted"
    assert d(FAILED_DIVERTED, OWNER) == "diverted-foreign"
