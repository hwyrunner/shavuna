"""Adversarial round C — exhaustive final pass.

New angles over rounds A and B: Hypothesis fuzzing of the FULL form
of both webhooks (all Twilio fields plus foreign fields, values
signed exactly as submitted so requests pass signature validation
and reach handler logic), From/NumMedia field fuzz, raw-ASGI byte
fuzz with random chunk splits, duplicate Content-Length headers,
receive() raising mid-body (torn stream), a body chunk of the wrong
type (ASGI-spec-violating input, probed and classified), and a
randomized concurrent storm asserting the global invariants.
"""

import asyncio
import os
import threading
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
from hypothesis import HealthCheck, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
SELF = "+15551234567"  # the service's own Twilio number
BASE = "https://test.example.com"

FUZZ = settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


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
    with main._state_lock:
        main._hits.clear()
        main._seen_sids.clear()
        main._followups.clear()
    yield


def signed(path, params):
    return validator.compute_signature(BASE + path, params)


def post(path, params):
    return client.post(
        path,
        data=params,
        headers={"X-Twilio-Signature": signed(path, params)},
    )


def _assert_send_invariants(box):
    for to, body in box:
        # Sends only ever go to syntactically valid E.164 numbers.
        assert main.PHONE_RE.match(to), f"send to invalid number {to!r}"
        # A forwarded caller message is one flat line, length-capped.
        if body.startswith("SMS from "):
            assert "\n" not in body
            assert len(body) <= len("SMS from ") + 16 + 2 + main.MAX_FORWARD_LEN


KNOWN_FIELDS = [
    "From",
    "To",
    "Body",
    "CallSid",
    "MessageSid",
    "NumMedia",
    "AccountSid",
    "FromCity",
    "FromState",
    "FromZip",
    "FromCountry",
    "CallStatus",
    "Direction",
    "ApiVersion",
    "SmsStatus",
    "MediaUrl0",
    "MediaContentType0",
    "NumSegments",
    "MessagingServiceSid",
]
FOREIGN_FIELDS = ["Evil", "admin", "__proto__", "Signature", "x" * 40]

_field_text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)),
    min_size=0,
    max_size=60,
)


@st.composite
def webhook_form(draw, sid_field):
    n_known = draw(st.integers(min_value=0, max_value=len(KNOWN_FIELDS)))
    keys = draw(
        st.lists(
            st.sampled_from(KNOWN_FIELDS + FOREIGN_FIELDS),
            min_size=n_known,
            max_size=n_known + 2,
            unique=True,
        )
    )
    form = {k: draw(_field_text) for k in keys}
    # Unique SID per example: dedup must never mask a fuzz crash, and
    # a fresh caller keeps the rate-limit invariants per-example true.
    form[sid_field] = draw(st.from_regex(r"(CA|SM)[0-9a-f]{32}", fullmatch=True))
    return form


@FUZZ
@given(form=webhook_form("MessageSid"))
def test_fuzz_sms_full_form_signed(sent, form):
    r = post("/sms", form)
    assert r.status_code == 200, f"{r.status_code} for {form!r}"
    _assert_send_invariants(sent)


@FUZZ
@given(form=webhook_form("CallSid"))
def test_fuzz_voice_full_form_signed(sent, form):
    r = post("/voice", form)
    assert r.status_code == 200, f"{r.status_code} for {form!r}"
    _assert_send_invariants(sent)


@FUZZ
@given(frm=_field_text)
def test_fuzz_from_field_sms(sent, frm):
    form = {"From": frm, "Body": "hello", "MessageSid": "SM" + "ab" * 16}
    r = post("/sms", form)
    assert r.status_code == 200
    _assert_send_invariants(sent)


@FUZZ
@given(num_media=_field_text)
def test_fuzz_num_media_never_500(sent, num_media):
    form = {
        "From": "+15550001122",
        "Body": "",
        "MessageSid": "SM" + "cd" * 16,
        "NumMedia": num_media,
    }
    r = post("/sms", form)
    assert r.status_code == 200
    _assert_send_invariants(sent)


# --- Raw ASGI fuzz -------------------------------------------------------


def _asgi_scope(path, headers=()):
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": list(headers),
        "client": ("203.0.113.7", 44321),
        "server": ("test.example.com", 443),
    }


async def _drive_asgi(scope, incoming):
    """Feed `incoming` (list of ASGI messages or exceptions) to the
    real app; return the list of sent messages. Bounded by wait_for
    at the call site so a hang is a test failure, not a stuck suite."""
    out = []
    it = iter(incoming)

    async def receive():
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item

    async def send(message):
        out.append(message)

    await main.app(scope, receive, send)
    return out


def _status(out):
    for m in out:
        if m["type"] == "http.response.start":
            return m["status"]
    return None


@FUZZ
@given(
    payload=st.binary(min_size=0, max_size=3000),
    splits=st.lists(st.integers(min_value=0, max_value=400), max_size=6),
)
def test_fuzz_asgi_random_bytes_random_chunks(payload, splits):
    chunks = []
    pos = 0
    for s in splits:
        chunks.append(payload[pos : pos + s])
        pos += s
    chunks.append(payload[pos:])
    incoming = [
        {"type": "http.request", "body": c, "more_body": i < len(chunks) - 1}
        for i, c in enumerate(chunks)
    ]
    scope = _asgi_scope(
        "/sms",
        headers=[
            (b"host", b"test.example.com"),
            (b"content-type", b"application/x-www-form-urlencoded"),
        ],
    )
    out = asyncio.run(asyncio.wait_for(_drive_asgi(scope, incoming), timeout=10))
    # Unsigned garbage: rejected (403/422) or processed-empty (200);
    # never a 500, never a hang, never an exception escaping the app.
    assert _status(out) in (200, 403, 413, 422), _status(out)


def test_asgi_duplicate_content_length_headers_fail_closed(sent):
    body = urllib.parse.urlencode(
        {"From": "+15550001122", "Body": "hi", "MessageSid": "SM" + "ef" * 16}
    ).encode()
    sig = signed("/sms", dict(urllib.parse.parse_qsl(body.decode())))
    # First Content-Length huge, real body small: the handler's
    # header check must fail closed with 413.
    scope = _asgi_scope(
        "/sms",
        headers=[
            (b"host", b"test.example.com"),
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(main.MAX_WEBHOOK_BYTES + 1).encode()),
            (b"content-length", str(len(body)).encode()),
            (b"x-twilio-signature", sig.encode()),
        ],
    )
    incoming = [{"type": "http.request", "body": body, "more_body": False}]
    out = asyncio.run(asyncio.wait_for(_drive_asgi(scope, incoming), timeout=10))
    assert _status(out) == 413
    # First Content-Length small and truthful, duplicate junk second:
    # headers.get reads the first; the request processes normally.
    scope["headers"] = [
        (b"host", b"test.example.com"),
        (b"content-type", b"application/x-www-form-urlencoded"),
        (b"content-length", str(len(body)).encode()),
        (b"content-length", b"999999999"),
        (b"x-twilio-signature", sig.encode()),
    ]
    out = asyncio.run(asyncio.wait_for(_drive_asgi(scope, incoming), timeout=10))
    assert _status(out) == 200


def test_asgi_receive_raising_mid_body_does_not_hang_or_500():
    scope = _asgi_scope(
        "/voice",
        headers=[(b"content-type", b"application/x-www-form-urlencoded")],
    )
    incoming = [
        {"type": "http.request", "body": b"From=%2B1", "more_body": True},
        ConnectionResetError("client went away"),
    ]
    with pytest.raises(ConnectionResetError):
        # The disconnect propagates (the ASGI server owns it); the
        # middleware must not swallow it into a fake response or hang.
        asyncio.run(asyncio.wait_for(_drive_asgi(scope, incoming), timeout=10))


def test_asgi_wrong_type_body_chunk_is_spec_violation():
    # ASGI guarantees bytes bodies; a str chunk is a spec-violating
    # server. Probed and classified: the middleware raises TypeError
    # from b"".join — unreachable behind any compliant ASGI server
    # (uvicorn always delivers bytes), so this is documented, not
    # defended in app code.
    scope = _asgi_scope(
        "/sms",
        headers=[(b"content-type", b"application/x-www-form-urlencoded")],
    )
    incoming = [{"type": "http.request", "body": "not-bytes", "more_body": False}]
    with pytest.raises(TypeError):
        asyncio.run(asyncio.wait_for(_drive_asgi(scope, incoming), timeout=10))


# --- Randomized concurrent storm ----------------------------------------


def test_randomized_storm_global_invariants(sent):
    import random

    rng = random.Random(20261114)
    callers = [f"+155500011{i:02d}" for i in range(6)]
    errors = []

    def worker(n):
        try:
            caller = rng.choice(callers)
            if rng.random() < 0.5:
                r = post(
                    "/voice",
                    {"From": caller, "CallSid": f"CA{n:032x}"},
                )
            else:
                r = post(
                    "/sms",
                    {
                        "From": caller,
                        "Body": f"msg {n}",
                        "MessageSid": f"SM{n:032x}",
                    },
                )
            assert r.status_code == 200
        except Exception as exc:  # noqa: BLE001 — collected, asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(48)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    _assert_send_invariants(sent)
    # Per-caller text-back cap (1 per 30 min) held under the storm:
    # text-backs are the sends whose body is exactly TEXT_BACK.
    per_caller = {}
    for to, body in sent:
        if body == main.TEXT_BACK:
            per_caller[to] = per_caller.get(to, 0) + 1
    assert all(v == 1 for v in per_caller.values()), per_caller
