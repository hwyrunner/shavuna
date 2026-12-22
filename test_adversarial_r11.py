"""Adversarial round B — second independent pass (post round A).

New angles over round A: slow-trickle (slow-loris style) delivery of
the webhook body at the ASGI level, cap crossings at exact chunk
boundaries, middleware state isolation between sequential requests on
one instance, lying Content-Length headers in both directions,
duplicate / case-variant / whitespace-padded signature headers,
signature binding of DECODED form values (raw-layer encodings),
PUBLIC_BASE_URL with an explicit port, clock moving BACKWARD across
the dedup window, exact prune thresholds, a hands-on re-verification
of eight "equivalent" mutation survivors from round A, 24-thread
HTTP storms (incl. a mixed voice+SMS storm), and the HEAD health
check (finding B-1).
"""

import asyncio
import os
import threading
import time
import types
import urllib.parse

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
CALLER = "+15550001122"
CAP = main.MAX_WEBHOOK_BYTES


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


def post_voice(params, **kw):
    return client.post(
        "/voice",
        data=params,
        headers={"X-Twilio-Signature": signed("/voice", params)},
        **kw,
    )


def post_sms(params, **kw):
    return client.post(
        "/sms",
        data=params,
        headers={"X-Twilio-Signature": signed("/sms", params)},
        **kw,
    )


# --- Finding B-1: the health route must answer HEAD ---------------------------


def test_health_head_and_get_both_ok():
    r = client.get("/")
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    # Pre-fix this was 405: this FastAPI version does not add HEAD to
    # @app.get routes automatically, and HEAD is the canonical
    # lightweight probe monitors / load balancers use.
    r = client.request("HEAD", "/")
    assert r.status_code == 200


# --- Middleware round B: trickle, chunk edges, isolation ---------------------


def _drive(scope, incoming, greedy_reads=None):
    """Drive the middleware by hand; return (app_bodies, sent, receive_calls,
    unconsumed). app_bodies collects what the stub app actually read."""
    app_bodies = []
    sent_msgs = []
    queue = list(incoming)
    calls = {"n": 0}

    async def stub_app(scope_, receive, send):
        while True:
            message = await receive()
            app_bodies.append(message.get("body", b""))
            if greedy_reads is not None:
                if len(app_bodies) >= greedy_reads:
                    break
            elif not message.get("more_body"):
                break

    async def receive():
        calls["n"] += 1
        return queue.pop(0)

    async def send(message):
        sent_msgs.append(message)

    asyncio.run(main._BodySizeLimitMiddleware(stub_app)(scope, receive, send))
    return app_bodies, sent_msgs, calls["n"], len(queue)


def _chunk(body, more):
    return {"type": "http.request", "body": body, "more_body": more}


def _statuses(sent_msgs):
    return [m.get("status") for m in sent_msgs if m["type"] == "http.response.start"]


SMS_SCOPE = {"type": "http", "method": "POST", "path": "/sms", "headers": []}


def test_middleware_byte_by_byte_trickle_replayed_intact():
    # Slow-loris style delivery, 1 byte per chunk, under the cap:
    # the middleware must accumulate patiently and replay it whole.
    incoming = [_chunk(b"x", True) for _ in range(2000)]
    incoming.append(_chunk(b"", False))
    bodies, _, _, _ = _drive(dict(SMS_SCOPE), incoming)
    assert bodies[0] == b"x" * 2000


def test_middleware_slow_trickle_crossing_cap_stops_consuming():
    # 100 chunks x 20 KB trickle: the cap is crossed by chunk 51
    # (51 * 20000 > 1_000_000 >= 50 * 20000). The middleware must
    # answer 413 at the crossing chunk and STOP reading — it must
    # not drain the remaining 49 chunks off the wire.
    incoming = [_chunk(b"x" * 20_000, True) for _ in range(100)]
    bodies, sent_msgs, receive_calls, unconsumed = _drive(dict(SMS_SCOPE), incoming)
    assert bodies == []  # app never called
    assert _statuses(sent_msgs) == [413]
    assert receive_calls == 51
    assert unconsumed == 49


def test_middleware_cap_crossed_exactly_at_chunk_end():
    # First chunk lands EXACTLY on the cap with more_body=True (still
    # legal), then a single extra byte crosses it.
    incoming = [_chunk(b"x" * CAP, True), _chunk(b"y", False)]
    bodies, sent_msgs, _, _ = _drive(dict(SMS_SCOPE), incoming)
    assert bodies == []
    assert _statuses(sent_msgs) == [413]


def test_middleware_single_chunk_cap_plus_one_rejected():
    bodies, sent_msgs, _, _ = _drive(dict(SMS_SCOPE), [_chunk(b"x" * (CAP + 1), False)])
    assert bodies == []
    assert _statuses(sent_msgs) == [413]


def test_middleware_empty_chunks_do_not_corrupt_body():
    incoming = [
        _chunk(b"", True),
        _chunk(b"ab", True),
        _chunk(b"", True),
        _chunk(b"cd", False),
    ]
    bodies, _, _, _ = _drive(dict(SMS_SCOPE), incoming)
    assert bodies[0] == b"abcd"


def test_middleware_disconnect_after_partial_body_replays_partial():
    # Client vanishes mid-body: what arrived is replayed (the form
    # parse + signature check downstream will reject it); no crash,
    # no hang waiting for the rest of the body.
    incoming = [_chunk(b"partial-", True), {"type": "http.disconnect"}]
    bodies, _, _, _ = _drive(dict(SMS_SCOPE), incoming)
    assert bodies[0] == b"partial-"


def test_middleware_instance_isolated_between_sequential_requests():
    # Two sequential requests through ONE middleware instance (the
    # keep-alive / one-connection case): per-request state must not
    # leak — the first passes, the second is judged on its own bytes.
    app_hits = []

    async def stub_app(scope_, receive, send):
        app_hits.append(scope_)
        await receive()

    async def run():
        mw = main._BodySizeLimitMiddleware(stub_app)

        async def send_ok(_m):
            pass

        q1 = [_chunk(b"a" * 100, False)]

        async def r1():
            return q1.pop(0)

        await mw(dict(SMS_SCOPE), r1, send_ok)
        sent2 = []

        async def s2(m):
            sent2.append(m)

        q2 = [_chunk(b"b" * (CAP + 5), False)]

        async def r2():
            return q2.pop(0)

        await mw(dict(SMS_SCOPE), r2, s2)
        return _statuses(sent2)

    statuses2 = asyncio.run(run())
    assert len(app_hits) == 1  # only the first request reached the app
    assert statuses2 == [413]


def test_middleware_replay_tolerates_greedy_extra_reads():
    # Round A survivor re-verified by execution: the replay index
    # arithmetic was classified "unreachable" — a greedy app that
    # keeps calling receive() past more_body=False gets the empty
    # terminator forever, never an IndexError.
    bodies, _, _, _ = _drive(dict(SMS_SCOPE), [_chunk(b"hello", False)], greedy_reads=4)
    assert bodies == [b"hello", b"", b"", b""]


def test_chunked_body_with_lying_low_content_length_still_capped(sent):
    # Content-Length claims 10 bytes; the streamed body is 1.4 MB.
    # The middleware counts ACTUAL bytes, so the lie buys nothing.
    def gen():
        yield b"z" * 700_000
        yield b"z" * 700_000

    r = client.post(
        "/sms",
        content=gen(),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": "10",
            "X-Twilio-Signature": "zzz",
        },
    )
    assert r.status_code == 413
    assert sent == []


def test_lying_high_content_length_fails_closed(sent):
    # Content-Length claims 2 MB; the actual body is tiny. The
    # handler-level header check (defense in depth) rejects it: a
    # client whose length header lies is broken anyway, and failing
    # closed costs no legitimate Twilio request anything.
    r = client.post(
        "/sms",
        content=b"From=%2B15550001122",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": "2000000",
            "X-Twilio-Signature": "zzz",
        },
    )
    assert r.status_code == 413
    assert sent == []


def test_get_on_webhook_paths_is_405_with_or_without_body(sent):
    assert client.request("GET", "/voice", content=b"From=x" * 1000).status_code == 405
    assert client.request("GET", "/sms", content=b"From=x").status_code == 405
    assert sent == []


def test_oversized_chunked_post_to_non_webhook_path_is_405(sent):
    # The middleware guards ONLY /voice + /sms (the paths that parse
    # bodies). POST / is a 405 from routing; its body is never read
    # or parsed by anything, so there is nothing for a cap to protect.
    def gen():
        yield b"x" * 700_000
        yield b"x" * 700_000

    r = client.post("/", content=gen())
    assert r.status_code == 405
    assert sent == []


# --- Signature round B: headers, encodings, ports ------------------------------


def test_signature_first_duplicate_header_wins_fail_closed(sent):
    p = {"From": CALLER, "CallSid": "CAB1", "To": SELF}
    r = client.post(
        "/voice",
        data=p,
        headers=[
            ("X-Twilio-Signature", "garbage"),
            ("X-Twilio-Signature", signed("/voice", p)),
        ],
    )
    assert r.status_code == 403  # the FIRST header is the one read
    assert sent == []
    r = client.post(
        "/voice",
        data=p,
        headers=[
            ("X-Twilio-Signature", signed("/voice", p)),
            ("X-Twilio-Signature", "garbage"),
        ],
    )
    assert r.status_code == 200


def test_signature_header_name_is_case_insensitive(sent):
    p = {"From": CALLER, "CallSid": "CAB2", "To": SELF}
    r = client.post(
        "/voice", data=p, headers={"X-TWILIO-SIGNATURE": signed("/voice", p)}
    )
    assert r.status_code == 200


def test_signature_whitespace_padded_value_rejected(sent):
    p = {"From": CALLER, "CallSid": "CAB3", "To": SELF}
    r = client.post(
        "/voice",
        data=p,
        headers={"X-Twilio-Signature": "  " + signed("/voice", p) + "  "},
    )
    assert r.status_code == 403  # no trimming: fail-closed
    assert sent == []


def _post_raw_sms(raw_body, signature):
    return client.post(
        "/sms",
        content=raw_body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": signature,
        },
    )


def test_signature_binds_decoded_values_not_raw_encodings(sent):
    # "a b" sent as a+b and as a%20b parses to the same value, and the
    # signature over the DECODED value validates for both encodings.
    params = {"From": CALLER, "To": SELF, "Body": "a b", "MessageSid": "SMB4"}
    for raw in ("Body=a+b", "Body=a%20b"):
        body = f"From=%2B15550001122&To=%2B15551234567&{raw}&MessageSid=SMB4"
        r = _post_raw_sms(body, signed("/sms", params))
        assert r.status_code == 200
        main._hits.clear()
        main._seen_sids.clear()
        sent.clear()
    # But a signature over "a+b" does NOT cover a body that parses to
    # "a b": the plus is data, not an encoding detail.
    other = dict(params, Body="a+b")
    body = "From=%2B15550001122&To=%2B15551234567&Body=a+b&MessageSid=SMB4"
    r = _post_raw_sms(body, signed("/sms", other))
    assert r.status_code == 403


def test_signature_unicode_body_validates_and_forwards_intact(sent):
    params = {"From": CALLER, "To": SELF, "Body": "привет 📷", "MessageSid": "SMB5"}
    r = _post_raw_sms(urllib.parse.urlencode(params), signed("/sms", params))
    assert r.status_code == 200
    forwards = [text for to, text in sent if to == OWNER]
    assert len(forwards) == 1
    assert "привет 📷" in forwards[0]


def test_signature_param_order_in_raw_body_is_irrelevant(sent):
    params = {"From": CALLER, "To": SELF, "CallSid": "CAB6", "A": "1", "B": "2"}
    for raw in ("B=2&A=1", "A=1&B=2"):
        body = f"From=%2B15550001122&To=%2B15551234567&CallSid=CAB6&{raw}"
        r = client.post(
            "/voice",
            content=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Twilio-Signature": signed("/voice", params),
            },
        )
        assert r.status_code == 200
        main._hits.clear()
        main._seen_sids.clear()
        sent.clear()


def test_signature_base_url_with_explicit_port(sent, monkeypatch):
    # Deployments behind a port-bearing PUBLIC_BASE_URL: a signature
    # over the exact URL (port included) validates. NOTE the second
    # half pins VENDOR semantics, not our code: twilio's
    # RequestValidator deliberately also accepts the port-less variant
    # (proxies strip ports), so both signatures validate. That is
    # Twilio's documented behavior — do not "fix" it here.
    monkeypatch.setattr(main, "PUBLIC_BASE_URL", "https://test.example.com:8443")
    p = {"From": CALLER, "CallSid": "CAB7", "To": SELF}
    r = client.post(
        "/voice",
        data=p,
        headers={
            "X-Twilio-Signature": signed(
                "/voice", p, base="https://test.example.com:8443"
            )
        },
    )
    assert r.status_code == 200
    main._hits.clear()
    main._seen_sids.clear()
    sent.clear()
    p2 = {"From": CALLER, "CallSid": "CAB8", "To": SELF}
    r = client.post(
        "/voice",
        data=p2,
        headers={"X-Twilio-Signature": signed("/voice", p2)},
    )
    assert r.status_code == 200


def test_signature_base_url_double_trailing_slash(monkeypatch):
    # rstrip("/") eats BOTH slashes, so a base pasted as
    # "https://host//" still signs as "https://host/voice" — the
    # round-A "rstrip variant is equivalent" claim, verified.
    monkeypatch.setattr(main, "PUBLIC_BASE_URL", "https://test.example.com//")
    signature = validator.compute_signature("https://test.example.com/voice", {})
    main._verify_signature("/voice", {}, signature)  # must not raise


def test_verify_signature_none_signature_rejected():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        main._verify_signature("/voice", {}, None)
    assert exc_info.value.status_code == 403


def test_nummedia_oversized_digit_string_degrades_to_zero(sent):
    # int() on a >4300-digit string raises ValueError (CPython's
    # conversion limit); _num_media must funnel it to 0, not 500.
    assert main._num_media({"NumMedia": "9" * 6000}) == 0
    p = {
        "From": CALLER,
        "To": SELF,
        "Body": "",
        "MessageSid": "SMB9",
        "NumMedia": "9" * 6000,
    }
    r = post_sms(p)
    assert r.status_code == 200
    assert sent == []  # media counted as 0 and body empty: nothing to send


# --- State / clock round B ------------------------------------------------------


def _freeze_clock(monkeypatch, holder):
    monkeypatch.setattr(main, "time", types.SimpleNamespace(time=lambda: holder["now"]))


def test_clock_moving_backward_keeps_dedup_and_limits_fail_closed(monkeypatch):
    # NTP correction / VM time step BACKWARD between a webhook and
    # its retry: the stored timestamps lie in the "future". Both the
    # dedup check and the rate limiter must treat them as still
    # fresh (fail-closed), never as long-expired.
    holder = {"now": 2_000_000.0}
    _freeze_clock(monkeypatch, holder)
    holder["now"] += 100
    assert main._already_seen("sm:FUT") is False  # stamped at t+100
    holder["now"] -= 100  # clock jumps back
    assert main._already_seen("sm:FUT") is True
    main._hits["ack:+15550001122"] = [holder["now"] + 100]
    assert main._claim("ack:+15550001122", 1, 3600) is False


def test_dedup_prune_threshold_is_exactly_5000(monkeypatch):
    # The prune runs only when the store EXCEEDS the threshold at
    # check time — the round-A "threshold ±1" survivor, pinned exact.
    t = time.time()
    for i in range(4999):
        main._seen_sids[f"sm:F{i}"] = t
    main._seen_sids["sm:ANCIENT"] = t - main.SEEN_TTL - 10
    assert len(main._seen_sids) == main.SEEN_PRUNE_THRESHOLD
    assert main._already_seen("sm:PROBE1") is False
    assert "sm:ANCIENT" in main._seen_sids  # 5000 is not > 5000: no prune
    assert main._already_seen("sm:PROBE2") is False
    assert "sm:ANCIENT" not in main._seen_sids  # 5001 > 5000: prune fired


def test_prune_hits_drops_empty_buckets_keeps_all_fresh(monkeypatch):
    t = time.time()
    main._hits["empty-bucket"] = []
    for i in range(1001):
        main._hits[f"fresh{i}"] = [t]
    main._prune_hits(t)
    assert "empty-bucket" not in main._hits
    # Nothing fresh is pruned even under pressure: the store grows
    # past the threshold within a window by design (bounded by real
    # webhook volume and the global caps; documented limitation).
    assert sum(1 for k in main._hits if k.startswith("fresh")) == 1001


def test_followup_sweep_survives_false_send_and_serves_next(monkeypatch):
    # A send that FAILS CLEANLY (returns False — landline, carrier
    # block) is a different branch from round A's raising send: the
    # entry is still consumed (exactly one attempt), the sweep does
    # not raise, and the next due caller is still served.
    attempts = []

    def false_for_first(to, body):
        attempts.append(to)
        return to != "+15550003333"

    monkeypatch.setattr(main, "_send_sms", false_for_first)
    # TCPA lock: follow-up needs recorded written consent.
    main._consent.record_consent(
        "+15550003333", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    main._consent.record_consent(
        "+15550004444", main.FOLLOWUP_SCOPE, "test: signed form"
    )
    now = time.time()
    main._followups["+15550003333"] = now - 1
    main._followups["+15550004444"] = now - 1
    main._followup_sweep()  # must not raise
    assert attempts == ["+15550003333", "+15550004444"]
    assert main._followups == {}


# --- Round A "equivalent" survivors, re-verified by execution -------------------


def test_num_media_fallback_table_all_roads_lead_where_documented():
    table = {
        "": 0,
        "abc": 0,
        "1.5": 0,
        "2.0": 0,
        "-3": -3,
        " 2 ": 2,
        "+3": 3,
        "0": 0,
        "007": 7,
    }
    for raw, want in table.items():
        assert main._num_media({"NumMedia": raw}) == want, raw
    assert main._num_media({}) == 0
    assert main._num_media({"NumMedia": None}) == 0


def test_valid_phone_fallbacks_fail_like_empty():
    # The "XXXX" fallback mutant from round A claimed equivalence
    # because every fallback fails the same regex — verified here
    # directly, including the None the handlers can hand in.
    assert main._valid_phone("") is False
    assert main._valid_phone(None) is False
    assert main._valid_phone("XXXX") is False
    assert main._valid_phone("+1234567") is True  # 7 digits: minimum
    assert main._valid_phone("+123456") is False
    assert main._valid_phone("+" + "1" * 15) is True  # 15: maximum
    assert main._valid_phone("+" + "1" * 16) is False


# --- HTTP storms round B: 24 threads + a mixed storm ----------------------------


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


def _storm(jobs):
    """jobs: list of (path, params). One thread each, own TestClient."""
    codes = []
    lock = threading.Lock()

    def worker(path, params):
        c = TestClient(main.app, raise_server_exceptions=False)
        r = c.post(
            path,
            data=params,
            headers={"X-Twilio-Signature": signed(path, params)},
        )
        with lock:
            codes.append(r.status_code)

    threads = [threading.Thread(target=worker, args=job) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return codes


def test_storm_24_threads_same_callsid_exactly_one_textback(slow_sent):
    params = {"From": CALLER, "CallSid": "CAB24", "To": SELF}
    codes = _storm([("/voice", params)] * 24)
    assert all(c == 200 for c in codes)
    assert [to for to, _ in slow_sent].count(CALLER) == 1
    assert [to for to, _ in slow_sent].count(OWNER) == 1


def test_storm_24_threads_same_messagesid_exactly_one_forward(slow_sent):
    params = {"From": CALLER, "To": SELF, "Body": "storm b", "MessageSid": "SMB24"}
    codes = _storm([("/sms", params)] * 24)
    assert all(c == 200 for c in codes)
    forwards = [1 for to, text in slow_sent if to == OWNER and "storm b" in text]
    acks = [1 for to, _ in slow_sent if to == CALLER]
    assert len(forwards) == 1
    assert len(acks) == 1


def test_storm_mixed_voice_and_sms_simultaneous(slow_sent):
    # Both endpoints hammered at once over the shared state lock:
    # each side must still produce exactly its one text-back / note
    # and one forward / ack.
    voice = {"From": CALLER, "CallSid": "CABMIX", "To": SELF}
    sms = {"From": CALLER, "To": SELF, "Body": "mixed storm", "MessageSid": "SMBMIX"}
    jobs = [("/voice", voice)] * 12 + [("/sms", sms)] * 12
    codes = _storm(jobs)
    assert all(c == 200 for c in codes)
    textbacks = [1 for to, text in slow_sent if to == CALLER and "missed" in text]
    notes = [1 for to, text in slow_sent if to == OWNER and "Missed call" in text]
    forwards = [1 for to, text in slow_sent if to == OWNER and "mixed storm" in text]
    acks = [1 for to, text in slow_sent if to == CALLER and "get back" in text]
    assert len(notes) == 1
    assert len(forwards) == 1
    assert len(textbacks) == 1
    assert len(acks) == 1
