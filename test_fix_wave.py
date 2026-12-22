"""Regression tests: recording caps, diverted-unverified
downgrade + anchor tripwire, night voicemail, signed /vm links,
balance guard, durable follow-up queue, lookup-cap accounting,
opt-out parsing, excluded-before-claim, and code readiness.
"""

import logging
import os
import time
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
from consent import FOLLOWUP_SCOPE, MemoryConsentStore, SQLiteConsentStore  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
SELF = "+15551234567"
REAL = "+13475550142"
REAL2 = "+19175550143"
REC_SID = "RE0123456789abcdef0123456789abcdef"
FAILED_DIVERTED = "TN-Validation-Failed-A-Diverted"
FOREIGN = "+12125550199"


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


def sms(sender, body, sid):
    return post("/sms", {"From": sender, "To": SELF, "Body": body, "MessageSid": sid})


# --- B2: recording caps ------------------------------------------------------


def test_recording_cap_per_caller_storm(sent):
    records = 0
    for i in range(12):
        r = voice(REAL, f"CAB2-{i}")
        records += r.text.count("<Record ")
    # 1 (normal path) + 2 (repeat path) = the per-caller cap of 3;
    # calls 4-12 get NO recorder — the old code offered it 12/12.
    assert records == 3
    # Exactly one owner summary for the cap, not one per capped call.
    alerts = [b for t, b in sent if t == OWNER and "recording cap" in b]
    assert len(alerts) == 1 and "per-caller" in alerts[0]
    # The text-back itself is untouched: exactly one went out.
    assert [b for t, b in sent if t == REAL] == [main.TEXT_BACK]


def test_recording_cap_global_overflow(sent, monkeypatch):
    monkeypatch.setattr(main, "VOICEMAIL_DAY_LIMIT", 2)
    r1 = voice(REAL, "CAB2G1")
    r2 = voice(REAL2, "CAB2G2")
    r3 = voice("+16465550144", "CAB2G3")
    assert "<Record " in r1.text and "<Record " in r2.text
    # Global cap exhausted: the third caller still gets the text-back
    # (that cap is separate) but NO recorder.
    assert "<Record " not in r3.text
    assert ("+16465550144", main.TEXT_BACK) in sent
    alerts = [b for t, b in sent if t == OWNER and "recording cap" in b]
    assert len(alerts) == 1 and "global" in alerts[0]


def test_recording_cap_logged_distinctly(sent, caplog):
    with caplog.at_level(logging.INFO, logger="missed-call-sms"):
        for i in range(5):
            voice(REAL, f"CAB2L{i}")
    assert "reason=recording-capped" in caplog.text


# --- B3: diverted-unverified downgrade + anchor tripwire ---------------------


def test_diverted_unverified_mobile_line_still_limited(sent, monkeypatch):
    # Even a clean mobile line-type verdict does NOT promote an
    # unverified diversion to full service.
    monkeypatch.setattr(main, "LINE_TYPE_SCREEN", True)
    monkeypatch.setattr(main, "_lookup_line_type_api", lambda caller: "mobile")
    r = voice(REAL, "CAB3U1", StirVerstat=FAILED_DIVERTED)  # no ForwardedFrom
    assert not any(t == REAL for t, _ in sent)
    assert "<Record " not in r.text
    assert any("could not be verified" in b for t, b in sent if t == OWNER)


def test_diverted_foreign_tripwire_alerts_owner_once_a_day(sent, caplog):
    with caplog.at_level(logging.WARNING, logger="missed-call-sms"):
        voice(REAL, "CAB3F1", StirVerstat=FAILED_DIVERTED, ForwardedFrom=FOREIGN)
        voice(REAL2, "CAB3F2", StirVerstat=FAILED_DIVERTED, ForwardedFrom=FOREIGN)
    # A loud WARNING on EACH such call...
    assert caplog.text.count("misconfigured") >= 2
    # ...but only ONE owner alert SMS per day.
    alerts = [b for t, b in sent if "may be misconfigured" in b]
    assert len(alerts) == 1
    # And the callers still get nothing.
    assert not any(t in (REAL, REAL2) for t, _ in sent)


# --- F1: quiet hours offer voicemail -----------------------------------------


def test_night_voicemail_offer_and_morning_slot_kept(sent, monkeypatch):
    monkeypatch.setattr(main, "_in_quiet_hours", lambda now=None: True)
    r = voice(REAL, "CAF1N1")
    assert "<Record " in r.text
    assert not any(t == REAL for t, _ in sent)  # no night text-back
    # Morning: the night call did not consume the text-back slot.
    monkeypatch.setattr(main, "_in_quiet_hours", lambda now=None: False)
    sent.clear()
    main._hits.clear()
    r = voice(REAL, "CAF1N2")
    assert (REAL, main.TEXT_BACK) in sent


def test_night_recording_cap_applies(sent, monkeypatch):
    monkeypatch.setattr(main, "_in_quiet_hours", lambda now=None: True)
    monkeypatch.setattr(main, "VOICEMAIL_PER_CALLER_DAY_LIMIT", 1)
    r1 = voice(REAL, "CAF1C1")
    r2 = voice(REAL, "CAF1C2")
    assert "<Record " in r1.text
    assert "<Record " not in r2.text  # B2 caps bind at night too


def test_night_opted_out_caller_stays_silent(sent, monkeypatch):
    monkeypatch.setattr(main, "_in_quiet_hours", lambda now=None: True)
    main._record_opt_out(REAL)
    r = voice(REAL, "CAF1O1")
    assert "<Record " not in r.text and "<Say" not in r.text


# --- F3: signed expiring /vm links --------------------------------------------


@pytest.fixture()
def media(monkeypatch):
    monkeypatch.setattr(
        main, "_fetch_recording_media", lambda sid: (b"AUDIO", "audio/mpeg")
    )


def test_vm_link_valid_token_plays(media):
    r = client.get(f"/vm/{REC_SID}?t={main._vm_token(REC_SID)}")
    assert r.status_code == 200 and r.content == b"AUDIO"


def test_vm_link_unsigned_rejected(media):
    # Old-style bare-SID links stop working — intended.
    r = client.get(f"/vm/{REC_SID}")
    assert r.status_code == 403


def test_vm_link_expired_rejected(media):
    expired = main._vm_token(REC_SID, expiry=int(time.time()) - 60)
    r = client.get(f"/vm/{REC_SID}?t={expired}")
    assert r.status_code == 403


def test_vm_link_forged_rejected(media):
    good = main._vm_token(REC_SID)
    forged = good[:-1] + ("0" if good[-1] != "0" else "1")
    r = client.get(f"/vm/{REC_SID}?t={forged}")
    assert r.status_code == 403
    # A token minted for a DIFFERENT recording opens nothing here.
    other = "REfedcba9876543210fedcba9876543210"
    r = client.get(f"/vm/{REC_SID}?t={main._vm_token(other)}")
    assert r.status_code == 403


def test_vm_owner_sms_carries_signed_link(sent):
    post(
        "/voice/recording",
        {
            "RecordingSid": REC_SID,
            "RecordingStatus": "completed",
            "RecordingDuration": "30",
            "CallSid": "CAF3V1",
            "From": REAL,
            "To": SELF,
        },
    )
    notes = [b for t, b in sent if t == OWNER and "Voicemail from" in b]
    assert len(notes) == 1
    assert f"https://test.example.com/vm/{REC_SID}?t=" in notes[0]


# --- F4: Twilio balance guard ---------------------------------------------------


def _balance_env(sent, monkeypatch, balance):
    fetches = []

    def fake_fetch():
        fetches.append(1)
        if isinstance(balance, Exception):
            raise balance
        return balance

    monkeypatch.setattr(main, "_fetch_account_balance", fake_fetch)
    return fetches


def test_balance_guard_alerts_once_a_day_below_threshold(sent, monkeypatch):
    fetches = _balance_env(sent, monkeypatch, 2.50)
    main._check_balance_guard()
    main._check_balance_guard()
    main._check_balance_guard()
    assert len(fetches) == 1  # at most one check per day
    alerts = [b for t, b in sent if t == OWNER and "balance is low" in b]
    assert len(alerts) == 1 and "$2.50" in alerts[0]


def test_balance_guard_quiet_at_or_above_threshold(sent, monkeypatch):
    _balance_env(sent, monkeypatch, 3.00)  # threshold is strictly below $3
    main._check_balance_guard()
    assert not any("balance is low" in b for _, b in sent)
    main._hits.clear()
    _balance_env(sent, monkeypatch, 25.0)
    main._check_balance_guard()
    assert not any("balance is low" in b for _, b in sent)


def test_balance_guard_failure_never_breaks_anything(sent, monkeypatch):
    _balance_env(sent, monkeypatch, RuntimeError("twilio down"))
    main._check_balance_guard()  # must not raise
    assert sent == []


def test_balance_guard_piggybacks_on_first_send(monkeypatch):
    # The first successful SMS send of the day triggers the check.
    # (No `sent` fixture here: it replaces _send_sms, which is the
    # very function under test — this test drives the REAL send path
    # against a fake Twilio client.)
    for d in (main._hits, main._seen_sids, main._followups, main._line_cache):
        d.clear()
    main._opted_out.clear()
    creates = []
    fetches = []

    class FakeMessages:
        def create(self, **kw):
            creates.append(kw)
            return SimpleNamespace(sid="SMx")

    fake_client = SimpleNamespace(
        messages=FakeMessages(),
        balance=SimpleNamespace(
            fetch=lambda: fetches.append(1) or SimpleNamespace(balance="1.25")
        ),
    )
    monkeypatch.setattr(main, "_client", fake_client)
    assert main._send_sms(OWNER, "hello") is True
    assert len(fetches) == 1
    assert any("balance is low" in kw["body"] for kw in creates)
    n = len(creates)
    assert main._send_sms(OWNER, "again") is True
    assert len(fetches) == 1  # still one check that day
    assert len(creates) == n + 1  # and no second alert


# --- F5 + defect-1 readiness: durable follow-up queue --------------------------


def test_followup_survives_simulated_restart(sent, tmp_path, monkeypatch):
    path = str(tmp_path / "consent.db")
    store = SQLiteConsentStore(path)
    monkeypatch.setattr(main, "_consent", store)
    monkeypatch.setattr(main, "FOLLOWUP_DELAY_SECONDS", 0)
    store.record_consent(REAL, FOLLOWUP_SCOPE, "web form")
    assert main._arm_followup(REAL) is True
    # Simulated restart: the in-process queue is wiped; a NEW store
    # instance on the same durable file is what the new process sees.
    main._followups.clear()
    store2 = SQLiteConsentStore(path)
    monkeypatch.setattr(main, "_consent", store2)
    main._followup_sweep()
    assert (REAL, main.FOLLOWUP_TEXT) in sent
    assert store2.get_followups() == {}  # consumed exactly once


def test_followup_uses_same_store_as_consent(sent, tmp_path, monkeypatch):
    store = SQLiteConsentStore(str(tmp_path / "c.db"))
    monkeypatch.setattr(main, "_consent", store)
    store.record_consent(REAL, FOLLOWUP_SCOPE, "web form")
    assert main._arm_followup(REAL) is True
    assert REAL in store.get_followups()
    main._cancel_followup(REAL)
    assert store.get_followups() == {}


def test_health_reports_durable_with_durable_store(monkeypatch):
    # Defect-1 code readiness: when the store IS durable (the
    # Postgres backend, provisioned separately), /health says so.
    # The class flag itself is the production contract.
    import consent as consent_mod

    assert consent_mod.PostgresConsentStore.durable is True

    class DurableDouble(MemoryConsentStore):
        backend = "postgres"
        durable = True

    monkeypatch.setattr(main, "_consent", DurableDouble())
    body = client.get("/health").json()
    assert body["consent_store"] == "postgres"
    assert body["consent_durable"] is True
    assert body["ok"] is True


# --- F6: lookup-cap accounting ---------------------------------------------------


def test_failed_lookups_not_counted_and_cap_processes(sent, monkeypatch, caplog):
    monkeypatch.setattr(main, "LINE_TYPE_SCREEN", True)
    monkeypatch.setattr(main, "LINE_TYPE_DAY_LIMIT", 1)
    calls = []

    def fake_lookup(caller):
        calls.append(caller)
        if caller == REAL:
            raise RuntimeError("lookup down")
        return "mobile"

    monkeypatch.setattr(main, "_lookup_line_type_api", fake_lookup)
    # 1) Errored lookup: processed fail-open, cap NOT consumed.
    voice(REAL, "CAF6E1")
    assert (REAL, main.TEXT_BACK) in sent
    assert main._hits_count("line-lookup-global", 24 * 3600) == 0
    # 2) First COMPLETED lookup consumes the single slot.
    voice(REAL2, "CAF6E2")
    assert (REAL2, main.TEXT_BACK) in sent
    assert main._hits_count("line-lookup-global", 24 * 3600) == 1
    # 3) Cap exhausted: no paid lookup, but the caller is PROCESSED
    #    (previously: silent hangup for every new client all day).
    with caplog.at_level(logging.INFO, logger="missed-call-sms"):
        voice("+16465550144", "CAF6E3")
    assert ("+16465550144", main.TEXT_BACK) in sent
    assert calls == [REAL, REAL2]  # no third lookup was paid for
    assert "reason=lookup-unavailable" in caplog.text


# --- F7: opt-out parsing ---------------------------------------------------------


@pytest.mark.parametrize(
    "body", ["STOP!", "stop please", "STOP ALL", "Stop.", "QUIT NOW"]
)
def test_stop_punctuation_variants_recognised(sent, body):
    assert main._is_opt_out(body)
    sms(REAL, body, f"SMF7-{abs(hash(body)) % 99999}")
    assert main._is_opted_out(REAL)


def test_non_stop_text_is_not_an_opt_out(sent):
    assert not main._is_opt_out("please stop by on Tuesday")
    assert not main._is_opt_out("I said stop the leak under my sink")
    assert main._is_opt_in("START")
    assert main._is_opt_in("unstop")
    assert not main._is_opt_in("YES")


def test_yes_after_stop_does_not_reopt_in(sent):
    sms(REAL, "STOP", "SMF7Y1")
    assert main._is_opted_out(REAL)
    sms(REAL, "YES", "SMF7Y2")
    assert main._is_opted_out(REAL)  # YES is just a customer text now
    voice(REAL, "CAF7Y1")
    assert not any(t == REAL for t, _ in sent)  # still no text-back
    sms(REAL, "START", "SMF7Y3")
    assert not main._is_opted_out(REAL)  # the real resume keyword works


def test_owner_route_refuses_opted_out_target(sent):
    main._record_opt_out(REAL)
    sms(OWNER, f"{REAL} Running 10 minutes late", "SMF7O1")
    assert not any(t == REAL for t, _ in sent)
    assert any(t == OWNER and "opted out" in b for t, b in sent)


def test_owner_route_still_works_for_normal_target(sent):
    sms(OWNER, f"{REAL} Running 10 minutes late", "SMF7O2")
    assert (REAL, "Running 10 minutes late") in sent


# --- N1: excluded callers do not consume the global cap --------------------------


def test_excluded_caller_does_not_consume_global_slot(sent, monkeypatch):
    monkeypatch.setattr(main, "GLOBAL_TEXTBACK_DAY_LIMIT", 1)
    monkeypatch.setattr(main, "EXCLUDED_NUMBERS", frozenset({REAL2}))
    voice(REAL2, "CAN1E1")  # excluded: owner note only
    assert any("exclusion list" in b for t, b in sent if t == OWNER)
    assert main._hits_count("textback-global", 24 * 3600) == 0
    voice(REAL, "CAN1E2")  # the single global slot is still there
    assert (REAL, main.TEXT_BACK) in sent
