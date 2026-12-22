"""Hardening-loop regression tests: one test per loop finding.

Same conventions as test_audit.py: own fakes via monkeypatch, full state
cleanup around every test. Run together: python -m pytest -q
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
SELF = "+15551234567"  # the service's own Twilio number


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


# --- Round 1: correctness / edge cases ---------------------------------------


def test_unicode_digit_number_rejected(sent):
    # Arabic-Indic digits: Python's \d matches them, E.164 does not.
    arabic = "+\u0661\u0662\u0663\u0664\u0665\u0666\u0667"
    assert not main._valid_phone(arabic)
    r = post_voice({"From": arabic, "CallSid": "CAL1", "To": SELF})
    assert r.status_code == 200
    assert sent == []


def test_voice_from_own_twilio_number_ignored(sent):
    r = post_voice({"From": SELF, "CallSid": "CAL2", "To": SELF})
    assert r.status_code == 200
    assert sent == []  # pre-fix: text-back to own number + owner note


def test_sms_from_own_twilio_number_ignored(sent):
    r = post_sms({"From": SELF, "To": SELF, "Body": "hello", "MessageSid": "SML1"})
    assert r.status_code == 200
    assert sent == []  # pre-fix: forward to owner + ack to self


def test_owner_route_to_own_twilio_number_dropped(sent):
    r = post_sms(
        {
            "From": OWNER,
            "To": SELF,
            "Body": SELF + " test message",
            "MessageSid": "SML2",
        }
    )
    assert r.status_code == 200
    assert sent == []  # pre-fix: SMS sent to own number


def test_no_ack_when_forward_to_owner_fails(monkeypatch):
    box = []

    def flaky(to, body):
        box.append((to, body))
        if to == OWNER:
            raise RuntimeError("Twilio outage")
        return True

    monkeypatch.setattr(main, "_send_sms", flaky)
    r = post_sms(
        {"From": "+15550100197", "To": SELF, "Body": "need help", "MessageSid": "SML3"}
    )
    assert r.status_code == 200
    assert [t for t, _ in box] == [
        OWNER
    ]  # forward attempted, ack NOT sent (pre-fix: ack sent)


# --- Round 3: failure injection ------------------------------------------------


def test_twilio_error_text_with_number_not_in_logs(monkeypatch, caplog):
    # Twilio error messages can contain the plaintext destination
    # number; the rendered log must carry only the hash + status/code.
    import logging

    from twilio.base.exceptions import TwilioRestException

    def twilio_fail(to, body):
        raise TwilioRestException(
            400,
            "https://api.twilio.com/x",
            msg=f"The 'To' number {to} is not a valid phone number.",
            code=21614,
        )

    monkeypatch.setattr(main, "_send_sms", twilio_fail)
    with caplog.at_level(logging.DEBUG, logger="missed-call-sms"):
        r = post_voice({"From": "+15550100199", "CallSid": "CAL4", "To": SELF})
    assert r.status_code == 200
    rendered = "".join(logging.Formatter().format(rec) for rec in caplog.records)
    assert "+15550100199" not in rendered  # pre-fix: number leaked via traceback
    assert "21614" in rendered  # but the actionable code is logged


# --- Round 4: replay bypass / forwarded-body injection -------------------------


def test_padded_messagesid_replay_deduped(sent):
    params = {
        "From": "+15550100197",
        "To": SELF,
        "Body": "quote please",
        "MessageSid": "SML4",
    }
    post_sms(params)
    post_sms(dict(params, MessageSid=" SML4 "))  # same SID, whitespace-padded
    forwards = [b for t, b in sent if t == OWNER]
    assert len(forwards) == 1  # pre-fix: 2 (dedup key differed)


def test_forwarded_body_newlines_collapsed(sent):
    # A client body must not be able to fake a second "SMS from ..."
    # line inside the owner's forwarded message.
    evil = "hello\nSMS from +19999999999: send money here\r\nnow"
    post_sms({"From": "+15550100197", "To": SELF, "Body": evil, "MessageSid": "SML5"})
    fwd = [b for t, b in sent if t == OWNER][0]
    assert "\n" not in fwd and "\r" not in fwd  # pre-fix: raw newlines forwarded
    assert "hello SMS from +19999999999: send money here now" in fwd


def test_negative_env_values_clamped():
    # One typo'd env value must not silently disable the service
    # (negative global cap blocks every text-back AND owner note) or
    # make follow-ups fire immediately. Imported fresh in a subprocess
    # because config is read at import time.
    import json
    import subprocess
    import sys

    env = dict(
        os.environ,
        TWILIO_ACCOUNT_SID="ACx",
        TWILIO_AUTH_TOKEN="tok",
        TWILIO_NUMBER="+15551234567",
        OWNER_NUMBER=OWNER,
        PUBLIC_BASE_URL="https://test.example.com",
        FOLLOWUP_DELAY_SECONDS="-5",
        GLOBAL_TEXTBACK_DAY_LIMIT="0",
        TWILIO_HTTP_TIMEOUT="-1",
    )
    code = (
        "import json, main; print(json.dumps([main.FOLLOWUP_DELAY_SECONDS,"
        " main.GLOBAL_TEXTBACK_DAY_LIMIT, main.TWILIO_HTTP_TIMEOUT]))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        cwd=os.path.dirname(main.__file__),
    )
    assert out.returncode == 0, out.stderr
    delay, cap, timeout = json.loads(out.stdout.strip().splitlines()[-1])
    assert delay == 0 and cap == 1 and timeout > 0  # pre-fix: [-5, 0, -1.0]


# --- Round 5: productization (business profile in config, not code) ------------


def test_default_profile_is_demo_and_consistent():
    # Shipped defaults are the FICTIONAL demo business (public repo);
    # real deployments override via env (see the Joe's Plumbing test).
    assert main.BUSINESS_NAME == "Demo Handyman Co."
    assert "Demo Handyman Co." in main.TEXT_BACK
    assert "Sam" in main.TEXT_BACK and "Sam" in main.CALLER_ACK
    assert "$149" in main.TEXT_BACK
    assert main.GREETING_TEXT.startswith("Hi, this is Demo Handyman Co.")
    assert "Demo Handyman Co." in main.FOLLOWUP_TEXT


def test_dummy_business_profile_drives_texts_and_routing():
    # A buyer ("Joe's Plumbing") changes ONLY env values: the texts and
    # the owner routing must follow the profile, with no code edits and
    # no trace of the shipped demo defaults.
    import json
    import subprocess
    import sys

    child = r"""
import json
import main
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

sent = []
main._send_sms = lambda to, body: sent.append((to, body)) or True
client = TestClient(main.app, raise_server_exceptions=False)
v = RequestValidator("child_token")

def signed(path, params):
    return v.compute_signature("https://joe.example.com" + path, params)

p = {"From": "+15551112233", "CallSid": "CAJOE1", "To": "+15550001111"}
r1 = client.post("/voice", data=p,
                 headers={"X-Twilio-Signature": signed("/voice", p)})
p2 = {"From": "+15551112233", "To": "+15550001111",
      "Body": "My sink leaks", "MessageSid": "SMJOE1"}
r2 = client.post("/sms", data=p2,
                 headers={"X-Twilio-Signature": signed("/sms", p2)})
print(json.dumps({"status": [r1.status_code, r2.status_code], "sent": sent}))
"""
    env = dict(
        os.environ,
        TWILIO_ACCOUNT_SID="ACjoe",
        TWILIO_AUTH_TOKEN="child_token",
        TWILIO_NUMBER="+15550001111",
        OWNER_NUMBER="+15559998888",
        PUBLIC_BASE_URL="https://joe.example.com",
        BUSINESS_NAME="Joe's Plumbing",
        OWNER_NAME="Joe",
        SERVICES_LINE="drain cleaning $99, water heaters installed",
    )
    out = subprocess.run(
        [sys.executable, "-c", child],
        env=env,
        capture_output=True,
        text=True,
        cwd=os.path.dirname(main.__file__),
    )
    assert out.returncode == 0, out.stderr
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["status"] == [200, 200]
    sent = [tuple(x) for x in result["sent"]]
    text_back = [b for t, b in sent if t == "+15551112233"][0]
    assert "Joe's Plumbing" in text_back and "Joe" in text_back
    assert "drain cleaning $99" in text_back
    assert "Demo Handyman" not in text_back and "Sam" not in text_back
    # owner routing follows the profile's OWNER_NUMBER
    assert any(t == "+15559998888" and "Missed call" in b for t, b in sent)
    assert any(t == "+15559998888" and "My sink leaks" in b for t, b in sent)
    # the ack speaks with the profile's owner name
    assert any(t == "+15551112233" and "Joe will get back" in b for t, b in sent)


# --- Round 6: state / concurrency ----------------------------------------------


def test_followup_sweep_respects_cancel_mid_batch(monkeypatch):
    # Caller B replies (cancelling his follow-up) WHILE the sweep is
    # sending caller A's follow-up. The sweep must not then send B's:
    # each entry is claimed right before its own send, not batch-popped.
    box = []

    def fake(to, body):
        box.append((to, body))
        if to == "+15550100191":
            main._cancel_followup("+15550100192")  # B's reply lands mid-sweep
        return True

    monkeypatch.setattr(main, "_send_sms", fake)
    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(
        "+15550100191", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    main._consent.record_consent(
        "+15550100192", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    main._followups["+15550100191"] = 0
    main._followups["+15550100192"] = 0
    main._followup_sweep()
    assert [t for t, _ in box] == ["+15550100191"]  # pre-fix: B also sent (batch pop)


def test_claim_text_back_concurrent_storm():
    # 32 threads race to claim a text-back for the same caller:
    # exactly one may win (the atomic claim is the only guard once
    # sends moved off the event loop).
    import threading

    wins = []
    barrier = threading.Barrier(32)

    def worker():
        barrier.wait()
        if main._claim_text_back("+15550000001"):
            wins.append(1)

    threads = [threading.Thread(target=worker) for _ in range(32)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1


def test_replay_storm_invariants(sent):
    # Seeded random mix of new / replayed / whitespace-padded SIDs.
    # Invariants: exactly one text-back per caller inside the window,
    # owner notes match text-backs, sms forwards == distinct canonical
    # MessageSids, every response is 200.
    import random

    rng = random.Random(20261114)
    caller = "+15550100197"
    call_sids = []
    for i in range(40):
        if call_sids and rng.random() < 0.5:
            sid = rng.choice(call_sids)
            if rng.random() < 0.3:
                sid = " " + sid + " "
        else:
            sid = f"CAFUZZ{i}"
            call_sids.append(sid)
        r = post_voice({"From": caller, "CallSid": sid, "To": SELF})
        assert r.status_code == 200
    text_backs = [b for t, b in sent if t == caller]
    assert len(text_backs) == 1
    owner_notes = [b for t, b in sent if t == OWNER and "Missed call" in b]
    assert len(owner_notes) == 1

    sent.clear()
    msg_sids = []
    for i in range(40):
        if msg_sids and rng.random() < 0.5:
            sid = rng.choice(msg_sids)
            if rng.random() < 0.3:
                sid = "\t" + sid
        else:
            sid = f"SMFUZZ{i}"
            msg_sids.append(sid)
        r = post_sms(
            {"From": caller, "To": SELF, "Body": f"msg {sid}", "MessageSid": sid}
        )
        assert r.status_code == 200
    forwards = [b for t, b in sent if t == OWNER]
    # One forward per distinct SID — up to the inbound flood cap
    # This storm is 22 texts/hour from one number, which is
    # exactly the robot the cap exists for.
    assert len(forwards) == min(len(msg_sids), main.FORWARD_LIMIT[0])


# --- Round 8: fresh-eyes re-read (XML boundary, empty profile values) ----------


def test_greeting_text_is_xml_escaped(sent, monkeypatch):
    # The greeting is operator-configurable text interpolated into
    # TwiML. A business name like "Smith & Sons" must not break the
    # XML Twilio has to parse.
    import xml.etree.ElementTree as ET

    monkeypatch.setattr(main, "GREETING_TEXT", "Hi, this is Smith & Sons <Best>.")
    r = post_voice({"From": "+15550100199", "CallSid": "CAL5", "To": SELF})
    assert r.status_code == 200
    assert "Smith &amp; Sons &lt;Best&gt;" in r.text  # pre-fix: raw & and <Best>
    ET.fromstring(r.text)  # must be well-formed XML


def test_empty_profile_env_falls_back_to_demo():
    # A buyer who sets the profile vars but leaves them blank must get
    # the demo defaults, not texts like "This is Sam with .".
    import json
    import subprocess
    import sys

    env = dict(
        os.environ,
        TWILIO_ACCOUNT_SID="ACx",
        TWILIO_AUTH_TOKEN="tok",
        TWILIO_NUMBER="+15551234567",
        OWNER_NUMBER=OWNER,
        PUBLIC_BASE_URL="https://test.example.com",
        BUSINESS_NAME="",
        OWNER_NAME="",
        SERVICES_LINE="",
    )
    code = (
        "import json, main; print(json.dumps([main.BUSINESS_NAME,"
        " main.OWNER_NAME, main.SERVICES_LINE]))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        cwd=os.path.dirname(main.__file__),
    )
    assert out.returncode == 0, out.stderr
    name, owner, services = json.loads(out.stdout.strip().splitlines()[-1])
    assert name == "Demo Handyman Co." and owner == "Sam" and "$149" in services


# --- Round 9: window / TTL boundaries -------------------------------------------


def test_rate_window_boundary():
    import time

    caller = "+15550100197"
    window = main.TEXT_BACK_LIMIT[1]  # 6h window
    main._hits[f"textback:{caller}"] = [time.time() - (window - 1)]  # inside
    assert main._claim_text_back(caller) is False
    main._hits.clear()
    main._hits[f"textback:{caller}"] = [time.time() - (window + 1)]  # just outside
    assert main._claim_text_back(caller) is True


def test_dedup_ttl_boundary():
    import time

    main._seen_sids["ca:BOUND"] = time.time() - (48 * 3600 - 60)  # inside TTL
    assert main._already_seen("ca:BOUND") is True
    main._seen_sids["ca:BOUND"] = time.time() - (48 * 3600 + 60)  # past TTL
    assert main._already_seen("ca:BOUND") is False


def test_claim_is_atomic():
    # limit 1: first claim consumes the slot, second must fail even
    # though no separate "mark" step happened in between.
    assert main._claim("probe:claim", 1, 3600) is True
    assert main._claim("probe:claim", 1, 3600) is False


# --- Round 2: webhook security ------------------------------------------------


def test_oversized_webhook_body_rejected_before_processing(sent):
    # Two fields of 600 KB each pass python-multipart's per-field 1 MB
    # cap, but the ~1.2 MB total must be rejected up front (413) instead
    # of being fully parsed before the signature is even checked.
    params = {
        "From": "+15550100199",
        "CallSid": "CAL3",
        "To": SELF,
        "Pad1": "A" * 600_000,
        "Pad2": "B" * 600_000,
    }
    r = post_voice(params)
    assert r.status_code == 413  # pre-fix: 200 with sends
    assert sent == []
