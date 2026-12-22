"""Adversarial-pass regression tests.

Angles NOT covered by the other suites: raw signature
attacks at the HTTP layer (duplicate form keys, query strings, JSON
bodies), transfer-encoding bypass of the body-size cap, HTTP-level
replay storms (the loop's storms were helper-level / sequential),
Hypothesis fuzzing of handler inputs, and follow-up sweep failure
isolation when the Twilio API itself errors per-send.
"""

import asyncio
import hashlib
import os
import threading
import time
import types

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
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
SELF = "+15551234567"  # the service's own Twilio number
CALLER = "+15550001122"


def signed(path, params, base="https://test.example.com"):
    return validator.compute_signature(base + path, params)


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


# --- Signature attacks at the raw HTTP layer ---------------------------------


def test_signature_for_other_host_rejected(sent):
    p = {"From": CALLER, "CallSid": "CAA1", "To": SELF}
    r = client.post(
        "/voice",
        data=p,
        headers={
            "X-Twilio-Signature": signed("/voice", p, base="https://evil.example.com")
        },
    )
    assert r.status_code == 403
    assert sent == []


def test_param_added_or_removed_after_signing_rejected(sent):
    p = {"From": CALLER, "CallSid": "CAA2", "To": SELF}
    grown = dict(p, Extra="x")
    r = client.post(
        "/voice", data=grown, headers={"X-Twilio-Signature": signed("/voice", p)}
    )
    assert r.status_code == 403
    r = client.post(
        "/voice", data=p, headers={"X-Twilio-Signature": signed("/voice", grown)}
    )
    assert r.status_code == 403
    assert sent == []


def test_json_body_never_processed(sent):
    r = client.post(
        "/voice",
        content=b'{"From": "+15550001122", "CallSid": "CAA3"}',
        headers={"Content-Type": "application/json", "X-Twilio-Signature": "AAAA"},
    )
    assert r.status_code == 403
    assert sent == []


def test_empty_body_with_valid_empty_signature_is_a_noop(sent):
    r = client.post(
        "/voice",
        content=b"",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": signed("/voice", {}),
        },
    )
    assert r.status_code == 200
    assert sent == []


def test_duplicate_form_keys_only_the_signed_value_is_processed(sent):
    # Raw body carries From twice. dict(form) keeps the LAST value, so a
    # signature over the last value validates and exactly that value is
    # processed; a signature over the first (shadowed) value fails.
    raw = "From=%2B19998887777&From=%2B15550001122&CallSid=CAA4&To=%2B15551234567"
    r = client.post(
        "/voice",
        content=raw,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": signed(
                "/voice", {"From": CALLER, "CallSid": "CAA4", "To": SELF}
            ),
        },
    )
    assert r.status_code == 200
    assert [to for to, _ in sent].count(CALLER) == 1
    assert "+19998887777" not in [to for to, _ in sent]
    main._hits.clear()
    main._seen_sids.clear()
    sent.clear()
    r = client.post(
        "/voice",
        content=raw,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": signed(
                "/voice", {"From": "+19998887777", "CallSid": "CAA4", "To": SELF}
            ),
        },
    )
    assert r.status_code == 403
    assert sent == []


def test_query_string_never_reaches_the_handler(sent):
    # Query params are not part of the signed form and are never read:
    # with a valid form signature the request processes the FORM only.
    p = {"From": CALLER, "CallSid": "CAA5", "To": SELF}
    r = client.post(
        "/voice?From=%2B19998887777&Admin=1",
        data=p,
        headers={"X-Twilio-Signature": signed("/voice", p)},
    )
    assert r.status_code == 200
    assert "+19998887777" not in [to for to, _ in sent]


# --- Body-size cap: transfer-encoding bypass (finding A-1) -------------------


def _chunked(payload_parts):
    yield from payload_parts


def test_chunked_oversized_body_rejected_413(sent):
    # No Content-Length (generator body => chunked): the header-based
    # cap in _check_body_size cannot see this. Pre-fix the whole body
    # was buffered and parsed before the signature check (403 after
    # the fact); the stream-counting middleware must cut it at 413.
    parts = [
        b"From=%2B15550001122&MessageSid=SMA1&To=%2B15551234567&Body=",
        b"z" * 700_000,
        b"&Junk=",
        b"z" * 700_000,
    ]
    r = client.post(
        "/sms",
        content=_chunked(parts),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": "zzz",
        },
    )
    assert r.status_code == 413
    assert sent == []


def test_chunked_signed_body_processed_normally(sent):
    body = b"From=%2B15550001122&MessageSid=SMA2&To=%2B15551234567&Body=hi+there"
    params = {"From": CALLER, "MessageSid": "SMA2", "To": SELF, "Body": "hi there"}
    r = client.post(
        "/sms",
        content=_chunked([body[:20], body[20:]]),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": signed("/sms", params),
        },
    )
    assert r.status_code == 200
    assert any(to == OWNER and "hi there" in text for to, text in sent)


def test_check_body_size_header_path_still_raises():
    # The middleware normally rejects oversized bodies first; the
    # handler-level Content-Length check remains as defense in depth
    # and must still fire when the handler path is reached directly.
    from fastapi import HTTPException, Request

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/voice",
            "headers": [(b"content-length", b"2000000")],
        }
    )
    with pytest.raises(HTTPException) as exc_info:
        main._check_body_size(request)
    assert exc_info.value.status_code == 413


def test_body_size_middleware_disconnect_replays_what_arrived():
    received = []

    async def stub_app(scope, receive, send):
        received.append(await receive())
        received.append(await receive())

    middleware = main._BodySizeLimitMiddleware(stub_app)
    incoming = [{"type": "http.disconnect"}]

    async def receive():
        return incoming.pop(0)

    async def send(_message):
        pass

    scope = {"type": "http", "method": "POST", "path": "/voice", "headers": []}
    asyncio.run(middleware(scope, receive, send))
    assert received[0]["body"] == b""
    assert received[1]["body"] == b""


# --- HTTP-level replay storms -------------------------------------------------


@pytest.fixture()
def slow_sent(monkeypatch):
    box = []
    lock = threading.Lock()

    def fake_send(to, body):
        time.sleep(0.01)  # widen any race window between claim and send
        with lock:
            box.append((to, body))
        return True

    monkeypatch.setattr(main, "_send_sms", fake_send)
    return box


def _storm(path, params_for, n=16):
    codes = []

    def worker(i):
        c = TestClient(main.app, raise_server_exceptions=False)
        params = params_for(i)
        r = c.post(
            path,
            data=params,
            headers={"X-Twilio-Signature": signed(path, params)},
        )
        codes.append(r.status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return codes


def test_storm_same_callsid_exactly_one_textback(slow_sent):
    params = {"From": CALLER, "CallSid": "CAS1", "To": SELF}
    codes = _storm("/voice", lambda _i: params)
    assert all(c == 200 for c in codes)
    assert [to for to, _ in slow_sent].count(CALLER) == 1
    assert [to for to, _ in slow_sent].count(OWNER) == 1


def test_storm_distinct_callsids_same_caller_one_textback(slow_sent):
    codes = _storm(
        "/voice", lambda i: {"From": CALLER, "CallSid": f"CAS2-{i}", "To": SELF}
    )
    assert all(c == 200 for c in codes)
    assert [to for to, _ in slow_sent].count(CALLER) == 1
    # Owner: the missed-call note, plus exactly ONE recording-cap
    # summary (recording caps) once the storm exhausts the per-caller
    # recording cap — never one alert per capped call.
    assert [to for to, _ in slow_sent].count(OWNER) == 2
    assert sum("recording cap" in b for _, b in slow_sent) == 1


def test_storm_same_messagesid_exactly_one_forward(slow_sent):
    params = {"From": CALLER, "To": SELF, "Body": "storm hello", "MessageSid": "SMS1"}
    codes = _storm("/sms", lambda _i: params)
    assert all(c == 200 for c in codes)
    forwards = [1 for to, text in slow_sent if to == OWNER and "storm hello" in text]
    acks = [1 for to, _ in slow_sent if to == CALLER]
    assert len(forwards) == 1
    assert len(acks) == 1


# --- Handler fuzzing (Hypothesis) ---------------------------------------------
# No fixture arguments on @given tests (Hypothesis health check); each
# example installs its own fake and resets shared state itself, the
# same pattern as test_properties.py.

_no_surrogates = st.characters(exclude_categories=("Cs",))
_example_counter = [0]


def _fresh_fake():
    _example_counter[0] += 1
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    box = []
    original = main._send_sms
    main._send_sms = lambda to, body: (box.append((to, body)), True)[1]
    return box, original, f"SMF{_example_counter[0]}"


@settings(max_examples=30, deadline=None)
@given(body=st.text(alphabet=_no_surrogates, max_size=800))
def test_fuzz_sms_body_never_500_and_forward_capped(body):
    box, original, sid = _fresh_fake()
    try:
        r = post_sms({"From": CALLER, "To": SELF, "Body": body, "MessageSid": sid})
        assert r.status_code == 200
        for to, text in box:
            if to == OWNER:
                assert len(text) <= len("SMS from ") + 15 + 2 + main.MAX_FORWARD_LEN
    finally:
        main._send_sms = original


@settings(max_examples=30, deadline=None)
@given(sender=st.text(alphabet=_no_surrogates, max_size=25))
def test_fuzz_sms_sender_never_500(sender):
    box, original, sid = _fresh_fake()
    try:
        r = post_sms({"From": sender, "To": SELF, "Body": "hello", "MessageSid": sid})
        assert r.status_code in (200, 403)  # 403 only if the fuzz breaks signing
        if r.status_code == 200 and sender not in (OWNER, SELF):
            assert all(to != sender for to, _ in box if to != OWNER)
    finally:
        main._send_sms = original


# --- Follow-up sweep failure isolation ----------------------------------------


def test_followup_sweep_isolates_a_failing_send(monkeypatch):
    # Twilio API errors out (500-class) for one caller mid-sweep: the
    # sweep must not raise, and the next due caller is still served.
    from twilio.base.exceptions import TwilioRestException

    bad, good = "+15550003333", "+15550004444"
    attempts = []

    def flaky_send(to, body):
        attempts.append(to)
        if to == bad:
            raise TwilioRestException(500, "https://api.twilio.com", "boom", 30001)
        return True

    monkeypatch.setattr(main, "_send_sms", flaky_send)
    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(bad, main.FOLLOWUP_SCOPE, "test: signed form")
    main._consent.record_consent(good, main.FOLLOWUP_SCOPE, "test: signed form")
    now = main.time.time()
    main._followups[bad] = now - 1
    main._followups[good] = now - 1
    main._followup_sweep()  # must not raise
    assert attempts.count(good) == 1


# --- Mutation-pass killers -----------------------------------------------------
# mutmut run (433 mutants, 151 survived) triage: the tests below pin the
# behaviors the surviving MEANINGFUL mutants changed. Pure log-string /
# log-argument mutants and provably equivalent mutants are not
# chased here.


def _freeze_time(monkeypatch, t):
    monkeypatch.setattr(main, "time", types.SimpleNamespace(time=lambda: t))


def test_claim_exact_window_boundary_releases(monkeypatch):
    # A hit exactly `window` seconds old no longer counts (<, not <=).
    t = 1_000_000.0
    _freeze_time(monkeypatch, t)
    main._hits["ack:+15550001122"] = [t - 3600]
    assert main._claim("ack:+15550001122", 1, 3600) is True


def test_claim_text_back_exact_window_boundary_releases(monkeypatch):
    t = 1_000_000.0
    _freeze_time(monkeypatch, t)
    # Window read from the constant, not hardcoded: the per-caller
    # window is 6h (spam screen), and this test is about the
    # boundary, not the number.
    main._hits[f"textback:{CALLER}"] = [t - main.TEXT_BACK_LIMIT[1]]
    assert main._claim_text_back(CALLER) is True


def test_dedup_exact_ttl_boundary_is_new(monkeypatch):
    t = 1_000_000.0
    _freeze_time(monkeypatch, t)
    main._seen_sids["sm:EDGE"] = t - main.SEEN_TTL
    assert main._already_seen("sm:EDGE") is False


def test_dedup_prune_keeps_exactly_ttl_old_entry(monkeypatch):
    t = 1_000_000.0
    _freeze_time(monkeypatch, t)
    for i in range(5000):
        main._seen_sids[f"sm:F{i}"] = t
    main._seen_sids["sm:OLD"] = t - main.SEEN_TTL
    assert main._already_seen("sm:NEW") is False
    # Pruning removes entries OLDER than the TTL; exactly-TTL stays.
    assert "sm:OLD" in main._seen_sids


def test_prune_hits_threshold_and_stale_edges(monkeypatch):
    t = 1_000_000.0
    # Exactly at the threshold: no pruning at all.
    for i in range(1000):
        main._hits[f"k{i}"] = [t - 90_000]
    main._prune_hits(t)
    assert len(main._hits) == 1000
    # Above the threshold: >24h-old buckets go; a 1h-old bucket stays;
    # a bucket 86420s old goes (window is 24*3600, not a second more).
    main._hits["fresh"] = [t - 3600]
    main._hits["edge-kept"] = [t - 86_400]
    main._hits["mid"] = [t - 86_420]
    main._prune_hits(t)
    assert "fresh" in main._hits
    assert "edge-kept" in main._hits
    assert "mid" not in main._hits
    assert "k0" not in main._hits


def test_claims_survive_pruning_pressure(monkeypatch):
    # >1000 buckets force _prune_hits to run INSIDE the claims; it must
    # receive the real timestamp (a None there crashes with TypeError).
    t = 1_000_000.0
    _freeze_time(monkeypatch, t)
    for i in range(1001):
        main._hits[f"junk{i}"] = [t - 90_000]
    assert main._claim("ack:+15550009999", 1, 60) is True
    for i in range(1001):
        main._hits[f"junk2-{i}"] = [t - 90_000]
    assert main._claim_text_back("+15550009999") is True


def test_env_helpers_return_defaults_for_missing_vars():
    assert main._env("MISSING_VAR_XYZ_1") == ""
    assert main._env("MISSING_VAR_XYZ_1", "dflt") == "dflt"
    assert main._env_int("MISSING_VAR_XYZ_1", 42) == 42
    assert main._env_float("MISSING_VAR_XYZ_1", 1.5) == 1.5


def test_hash_is_sha256_prefix_12():
    expected = hashlib.sha256(CALLER.encode()).hexdigest()[:12]
    assert main._hash(CALLER) == expected
    assert len(main._hash(CALLER)) == 12


def test_generic_send_failure_marks_textback_undelivered(sent, monkeypatch):
    # A NON-Twilio exception (network stack, bug) must behave exactly
    # like a TwilioRestException: _send_sms_safe returns False, so the
    # owner note says the text-back could NOT be delivered.
    def flaky(to, body):
        if to == CALLER:
            raise RuntimeError("network exploded")
        sent.append((to, body))
        return True

    monkeypatch.setattr(main, "_send_sms", flaky)
    r = post_voice({"From": CALLER, "CallSid": "CAM1", "To": SELF})
    assert r.status_code == 200
    notes = [text for to, text in sent if to == OWNER]
    assert len(notes) == 1
    assert "could NOT be delivered" in notes[0]


def test_generic_forward_failure_suppresses_ack(monkeypatch):
    acked = []

    def flaky(to, body):
        if to == OWNER:
            raise RuntimeError("network exploded")
        acked.append((to, body))
        return True

    monkeypatch.setattr(main, "_send_sms", flaky)
    r = post_sms({"From": CALLER, "To": SELF, "Body": "hello", "MessageSid": "SMM2"})
    assert r.status_code == 200
    assert acked == []  # no false promise to the caller


def test_verify_signature_with_trailing_slash_base(monkeypatch):
    # PUBLIC_BASE_URL is often pasted with a trailing slash; the signed
    # URL must still be built without a double slash.
    monkeypatch.setattr(main, "PUBLIC_BASE_URL", "https://test.example.com/")
    signature = validator.compute_signature("https://test.example.com/voice", {})
    main._verify_signature("/voice", {}, signature)  # must not raise


def test_error_details_are_pinned(sent):
    r = client.post("/voice", data={"From": CALLER}, headers={})
    assert r.status_code == 403
    assert r.json() == {"detail": "invalid signature"}


def test_check_body_size_exact_cap_and_detail():
    from fastapi import HTTPException, Request

    def req(size):
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/voice",
                "headers": [(b"content-length", str(size).encode())],
            }
        )

    main._check_body_size(req(main.MAX_WEBHOOK_BYTES))  # exactly at cap: OK
    with pytest.raises(HTTPException) as exc_info:
        main._check_body_size(req(main.MAX_WEBHOOK_BYTES + 1))
    assert exc_info.value.status_code == 413
    assert exc_info.value.detail == "payload too large"


def test_twiml_bodies_and_content_type_pinned(sent):
    r = post_sms({"From": CALLER, "To": SELF, "Body": "hi", "MessageSid": "SMM3"})
    assert r.headers["content-type"].startswith("text/xml")
    assert r.text == '<?xml version="1.0" encoding="UTF-8"?><Response/>'
    # Voice, no greeting (owner caller): exact hangup TwiML, no <Say>.
    r = post_voice({"From": OWNER, "CallSid": "CAM4", "To": SELF})
    assert r.headers["content-type"].startswith("text/xml")
    assert r.text == (
        '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'
    )
    # Voice with greeting: the <Say> carries the configured text,
    # then the voicemail prompt + recorder, then hangup.
    r = post_voice({"From": CALLER, "CallSid": "CAM5", "To": SELF})
    assert f"<Say {main.SAY_VOICE}>{main.GREETING_TEXT}</Say>" in r.text
    assert "<Record " in r.text and "<Hangup/>" in r.text


def test_twilio_client_built_with_configured_timeout(monkeypatch):
    captured = {}

    class FakeHttpClient:
        def __init__(self, timeout=None):
            captured["timeout"] = timeout

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured["http_client"] = kwargs.get("http_client")

    monkeypatch.setattr(main, "TwilioHttpClient", FakeHttpClient)
    monkeypatch.setattr(main, "Client", FakeClient)
    monkeypatch.setattr(main, "_client", None)
    main._twilio()
    assert captured["timeout"] == main.TWILIO_HTTP_TIMEOUT
    assert isinstance(captured["http_client"], FakeHttpClient)


def test_followup_due_exactly_now_is_sent(sent, monkeypatch):
    t = 1_000_000.0
    _freeze_time(monkeypatch, t)
    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(CALLER, main.FOLLOWUP_SCOPE, "test: signed form")
    main._followups[CALLER] = t  # due AT this instant, not a second past
    main._followup_sweep()
    assert [to for to, _ in sent].count(CALLER) == 1


def test_followup_sweep_skip_does_not_stop_batch(monkeypatch):
    # Caller A's entry is re-armed to the future between the due-scan
    # and its claim: A is skipped, but caller B (later in the batch)
    # must still be served — the skip is a `continue`, not a `break`.
    class RearmDict(dict):
        def get(self, key, default=None):
            if key == "+15550005555":
                return main.time.time() + 3600
            return super().get(key, default)

    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(
        "+15550005555", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    main._consent.record_consent(
        "+15550006666", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    now = main.time.time()
    monkeypatch.setattr(
        main,
        "_followups",
        RearmDict({"+15550005555": now - 1, "+15550006666": now - 1}),
    )
    served = []
    monkeypatch.setattr(
        main, "_send_sms", lambda to, body: (served.append(to), True)[1]
    )
    main._followup_sweep()
    assert served == ["+15550006666"]


# --- Middleware: direct ASGI tests (chunk granularity is not
# guaranteed through the HTTP test client, so drive receive() by hand)


def _drive_middleware(scope, incoming):
    app_calls = []
    app_received = []
    sent_msgs = []

    async def stub_app(scope_, receive, send):
        app_calls.append(scope_)
        while True:
            message = await receive()
            app_received.append(message)
            if not message.get("more_body"):
                break

    queue = list(incoming)

    async def receive():
        return queue.pop(0)

    async def send(message):
        sent_msgs.append(message)

    asyncio.run(main._BodySizeLimitMiddleware(stub_app)(scope, receive, send))
    return app_calls, app_received, sent_msgs


def _req_chunk(body, more):
    return {"type": "http.request", "body": body, "more_body": more}


def test_middleware_multi_chunk_body_replayed_intact():
    scope = {"type": "http", "method": "POST", "path": "/sms", "headers": []}
    parts = [b"a" * 100_000, b"b" * 100_000, b"c" * 100_000]
    incoming = [
        _req_chunk(parts[0], True),
        _req_chunk(parts[1], True),
        _req_chunk(parts[2], False),
    ]
    app_calls, app_received, _ = _drive_middleware(scope, incoming)
    assert len(app_calls) == 1
    assert app_received[0]["body"] == b"".join(parts)
    assert app_received[0]["more_body"] is False


def test_middleware_multi_chunk_over_cap_rejected():
    scope = {"type": "http", "method": "POST", "path": "/sms", "headers": []}
    incoming = [
        _req_chunk(b"x" * 600_000, True),
        _req_chunk(b"x" * 600_000, True),
        _req_chunk(b"x" * 600_000, False),
    ]
    app_calls, _, sent_msgs = _drive_middleware(scope, incoming)
    assert app_calls == []  # app never sees the oversized body
    statuses = [
        m.get("status") for m in sent_msgs if m["type"] == "http.response.start"
    ]
    assert statuses == [413]
    bodies = b"".join(m.get("body", b"") for m in sent_msgs)
    assert bodies == b"payload too large"


def test_middleware_exactly_at_cap_passes():
    scope = {"type": "http", "method": "POST", "path": "/voice", "headers": []}
    half = main.MAX_WEBHOOK_BYTES // 2
    incoming = [
        _req_chunk(b"x" * half, True),
        _req_chunk(b"x" * (main.MAX_WEBHOOK_BYTES - half), False),
    ]
    app_calls, app_received, _ = _drive_middleware(scope, incoming)
    assert len(app_calls) == 1
    assert len(app_received[0]["body"]) == main.MAX_WEBHOOK_BYTES


def test_middleware_get_on_webhook_path_passes_through():
    # A GET (or any non-POST) is never buffered/capped by the
    # middleware, and the app receives the ORIGINAL receive callable.
    scope = {"type": "http", "method": "GET", "path": "/voice", "headers": []}
    incoming = [_req_chunk(b"x" * 1_400_000, False)]
    app_calls, app_received, _ = _drive_middleware(scope, incoming)
    assert len(app_calls) == 1
    assert app_received[0]["body"] == b"x" * 1_400_000


def test_send_sms_safe_false_on_twilio_rest_exception(monkeypatch):
    # Direct pin of the Twilio-error branch's return value: the /voice
    # owner note and the follow-up arming both read it.
    from twilio.base.exceptions import TwilioRestException

    def boom(to, body):
        raise TwilioRestException(500, "https://api.twilio.com", "boom", 30001)

    monkeypatch.setattr(main, "_send_sms", boom)
    assert main._send_sms_safe(CALLER, "x") is False


def test_global_day_cap_window_is_exactly_24h(monkeypatch):
    # Hits older than 24h stop counting toward the global cap —
    # the window is 24*3600, not a second (or hour) longer.
    t = 1_000_000.0
    _freeze_time(monkeypatch, t)
    main._hits["textback-global"] = [t - 86_401] * main.GLOBAL_TEXTBACK_DAY_LIMIT
    assert main._claim_text_back("+15550007777") is True


def test_owner_route_cancels_target_followup(sent):
    main._followups[CALLER] = main.time.time() + 3600
    r = post_sms(
        {
            "From": OWNER,
            "To": SELF,
            "Body": f"{CALLER} on my way",
            "MessageSid": "SMM5",
        }
    )
    assert r.status_code == 200
    assert CALLER not in main._followups
    assert [to for to, _ in sent].count(CALLER) == 1
