"""TCPA consent/opt-out tests.

Pins three behaviours: STOP survives a process restart when the store
does (and the store that cannot says so), follow-up SMS is locked
behind recorded prior express written consent + a durable store, and
STOP revokes everything while START resurrects nothing.
"""

import os
import subprocess
import sys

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
    "FOLLOWUP_ENABLED",
    "DATABASE_URL",
    "CONSENT_DB_PATH",
    "REQUIRE_DURABLE_CONSENT",
):
    os.environ.pop(_k, None)

import pytest  # noqa: E402

import consent as consent_mod  # noqa: E402
import main  # noqa: E402
from consent import FOLLOWUP_SCOPE, MemoryConsentStore, SQLiteConsentStore  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
CALLER = "+15550100777"


def signed(path, params):
    return validator.compute_signature("https://test.example.com" + path, params)


@pytest.fixture()
def sent(monkeypatch):
    box = []
    monkeypatch.setattr(
        main, "_send_sms", lambda to, body: (box.append((to, body)), True)[1]
    )
    return box


@pytest.fixture(autouse=True)
def clean_state():
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    main._opted_out.clear()
    yield
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    main._opted_out.clear()


def post(path, params):
    return client.post(
        path, data=params, headers={"X-Twilio-Signature": signed(path, params)}
    )


# --- Store contract (both local backends) ------------------------------------


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        return MemoryConsentStore()
    return SQLiteConsentStore(str(tmp_path / "consent.db"))


def test_stop_revokes_consent_and_start_does_not_resurrect(store):
    assert store.record_consent(CALLER, FOLLOWUP_SCOPE, "web form", "form-42")
    assert store.has_consent(CALLER, FOLLOWUP_SCOPE)
    store.record_opt_out(CALLER)
    assert store.is_opted_out(CALLER)
    assert not store.has_consent(CALLER, FOLLOWUP_SCOPE)
    # A consent claimed while opted out is refused, not queued.
    assert store.record_consent(CALLER, FOLLOWUP_SCOPE, "web form") is False
    store.record_opt_in(CALLER)
    assert not store.is_opted_out(CALLER)
    assert not store.has_consent(CALLER, FOLLOWUP_SCOPE)  # must re-consent


def test_record_carries_who_when_what_source(store):
    store.record_consent(CALLER, FOLLOWUP_SCOPE, "signed estimate", "est-7", at=123.0)
    rec = store.get_record(CALLER)
    assert rec["phone"] == CALLER and rec["opted_out"] is False
    assert rec["consents"] == [
        {
            "scope": FOLLOWUP_SCOPE,
            "at": 123.0,
            "source": "signed estimate",
            "evidence": "est-7",
        }
    ]


def test_sqlite_survives_new_instance_but_is_not_called_durable(tmp_path):
    path = str(tmp_path / "c.db")
    SQLiteConsentStore(path).record_opt_out(CALLER)
    reopened = SQLiteConsentStore(path)  # a "restart" on a real disk
    assert reopened.is_opted_out(CALLER)
    assert reopened.durable is False  # Render free disk is ephemeral
    assert MemoryConsentStore().durable is False
    assert consent_mod.PostgresConsentStore.durable is True


# --- main.py integration -------------------------------------------------------


def test_stop_survives_restart_cache_wipe(sent):
    post(
        "/sms",
        {"From": CALLER, "To": "+15551234567", "Body": "STOP", "MessageSid": "SMtcpa1"},
    )
    main._opted_out.clear()  # simulate the Render restart that used to forget
    main._hits.clear()
    sent.clear()
    post("/voice", {"From": CALLER, "CallSid": "CAtcpa1", "To": "+15551234567"})
    assert not any(t == CALLER for t, _ in sent)  # no text-back to a STOP
    assert any(t == OWNER for t, _ in sent)  # owner still learns of the call


def test_followup_not_armed_without_written_consent(sent, monkeypatch):
    monkeypatch.setattr(main, "FOLLOWUP_ENABLED", True)
    post("/voice", {"From": CALLER, "CallSid": "CAtcpa2", "To": "+15551234567"})
    assert main._followups == {}  # a missed call is not written consent


def test_followup_sweep_refuses_entry_without_consent(sent):
    main._followups[CALLER] = 0  # stale/injected entry
    main._followup_sweep()
    assert sent == [] and main._followups == {}


def test_owner_consent_command_records_evidence(sent):
    post(
        "/sms",
        {
            "From": OWNER,
            "To": "+15551234567",
            "Body": f"CONSENT {CALLER} web form checkbox",
            "MessageSid": "SMtcpa2",
        },
    )
    rec = main._consent.get_record(CALLER)
    assert rec["consents"][0]["scope"] == FOLLOWUP_SCOPE
    assert "web form" in rec["consents"][0]["source"]
    assert any(t == OWNER and "recorded" in b for t, b in sent)
    assert not any(t == CALLER for t, _ in sent)  # recording sends nothing


def test_owner_consent_command_refused_for_opted_out(sent):
    main._record_opt_out(CALLER)
    post(
        "/sms",
        {
            "From": OWNER,
            "To": "+15551234567",
            "Body": f"CONSENT {CALLER} web form",
            "MessageSid": "SMtcpa3",
        },
    )
    assert not main._consent.has_consent(CALLER, FOLLOWUP_SCOPE)
    assert any("NOT recorded" in b for _, b in sent)


def test_health_reports_store_honestly():
    body = client.get("/health").json()
    assert body["ok"] is True
    assert body["consent_store"] == "memory"
    assert body["consent_durable"] is False
    assert body["followup_enabled"] is False


# --- Startup gates (real subprocess, real import) -----------------------------


def _import_main(extra_env):
    env = dict(os.environ)
    env.update(extra_env)
    env.pop("DATABASE_URL", None)
    return subprocess.run(
        [sys.executable, "-c", "import main"],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_followup_enabled_without_durable_store_refuses_startup():
    r = _import_main({"FOLLOWUP_ENABLED": "1"})
    assert r.returncode != 0
    assert "durable consent store" in r.stderr


def test_require_durable_consent_refuses_startup_without_database():
    r = _import_main({"REQUIRE_DURABLE_CONSENT": "1"})
    assert r.returncode != 0
    assert "REQUIRE_DURABLE_CONSENT" in r.stderr


def test_dormant_without_twilio_token_starts_but_sends_nothing():
    # A missing TWILIO_AUTH_TOKEN must not crash the deploy:
    # process up, /health names the missing var,
    # webhooks 503 (Twilio sees an ERROR, never a handled call).
    env = dict(os.environ)
    env.pop("TWILIO_AUTH_TOKEN", None)
    env.pop("DATABASE_URL", None)
    code = (
        "from fastapi.testclient import TestClient; import main, json;"
        "c = TestClient(main.app, raise_server_exceptions=False);"
        "print(json.dumps({'root': c.get('/').json(),"
        " 'health': c.get('/health').json(),"
        " 'voice': c.post('/voice', data={'From': '+15550100777'}).status_code,"
        " 'sms': c.post('/sms', data={'From': '+15550100777', 'Body': 'hi'})"
        ".status_code,"
        " 'send': main._send_sms('+15550100777', 'x')}))"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=os.path.dirname(os.path.abspath(__file__)),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    import json as _json

    out = _json.loads(r.stdout.strip().splitlines()[-1])
    assert out["root"] == {"ok": False, "dormant": True}
    assert out["health"]["dormant"] is True
    assert out["health"]["missing_config"] == ["TWILIO_AUTH_TOKEN"]
    assert out["health"]["consent_durable"] is False  # no DATABASE_URL != crash
    assert out["voice"] == 503 and out["sms"] == 503 and out["send"] is False
