"""Coverage-push tests: the code paths the example/property suites do
not reach — import-time config validation and clamps, the low-level
Twilio send path (every other suite fakes it away), the lazy client
singleton, the follow-up loop/lifespan wiring, and the state-store
pruning branches that only trigger past 1 000 / 5 000 entries.

Import-time behavior is tested by loading main.py fresh under a
scratch module name (the same top-level code a subprocess import runs —
the subprocess tests in test_loop.py prove it end-to-end; loading it
in-process additionally asserts on the loaded module's values and
keeps the execution visible to the coverage gate). The shared `main`
module is never touched: the scratch module gets its own namespace,
its own app and its own state.

Run together: python -m pytest -q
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

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import importlib.util  # noqa: E402
import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

import main  # noqa: E402
from starlette.requests import Request  # noqa: E402


@pytest.fixture(autouse=True)
def clean_state():
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()
    yield
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()


# --- Env parsing fallbacks -----------------------------------------------------


def test_env_int_bad_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("COV_BAD_INT", "not-a-number")
    assert main._env_int("COV_BAD_INT", 42) == 42
    monkeypatch.setenv("COV_BAD_INT", "17")
    assert main._env_int("COV_BAD_INT", 42) == 17  # valid values still parse


def test_env_float_bad_value_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("COV_BAD_FLOAT", "1.2.3")
    assert main._env_float("COV_BAD_FLOAT", 2.5) == 2.5
    monkeypatch.setenv("COV_BAD_FLOAT", "3.25")
    assert main._env_float("COV_BAD_FLOAT", 2.5) == 3.25


# --- Import-time config (fresh module load under a scratch name) ----------------


def _load_fresh():
    """Execute main.py top-to-bottom in a scratch module namespace,
    under whatever environment the test arranged via monkeypatch."""
    spec = importlib.util.spec_from_file_location("main_fresh_cov", main.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_import_missing_required_env_raises(monkeypatch):
    # Contract: a deploy without credentials starts
    # DORMANT (webhooks 503, no sends, /health names the missing var)
    # instead of crash-looping.
    # Full dormant behaviour: test_tcpa_consent.py.
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    module = _load_fresh()
    assert module.DORMANT is True
    assert module.MISSING_CONFIG == ["TWILIO_AUTH_TOKEN"]


def test_import_bad_numeric_env_values_clamped(monkeypatch):
    # Same values as the subprocess clamp test in test_loop.py, here
    # asserted on the loaded module itself: negative delay -> 0,
    # zero global cap -> 1, negative HTTP timeout -> 8.0.
    monkeypatch.setenv("FOLLOWUP_DELAY_SECONDS", "-5")
    monkeypatch.setenv("GLOBAL_TEXTBACK_DAY_LIMIT", "0")
    monkeypatch.setenv("TWILIO_HTTP_TIMEOUT", "-1")
    module = _load_fresh()
    assert module.FOLLOWUP_DELAY_SECONDS == 0
    assert module.GLOBAL_TEXTBACK_DAY_LIMIT == 1
    assert module.TWILIO_HTTP_TIMEOUT == 8.0


def test_import_signature_without_base_url_raises(monkeypatch):
    # Signature validation needs the public URL; without it the service
    # is dormant, never live-with-broken-signatures.
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    module = _load_fresh()
    assert module.DORMANT is True
    assert "PUBLIC_BASE_URL" in module.MISSING_CONFIG


def test_import_signature_disabled_loads_without_base_url(monkeypatch):
    # Local-dev escape hatch: REQUIRE_SIGNATURE=0 boots (loudly) with
    # no PUBLIC_BASE_URL. This is the ONLY sanctioned no-signature mode.
    monkeypatch.setenv("REQUIRE_SIGNATURE", "0")
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    module = _load_fresh()
    assert module.REQUIRE_SIGNATURE is False


# --- State-store pruning (only reachable past the size thresholds) --------------


def test_prune_hits_drops_stale_buckets_over_threshold():
    now = time.time()
    for i in range(main.HITS_PRUNE_THRESHOLD + 1):
        main._hits[f"fresh:{i}"] = [now]
    main._hits["stale:old"] = [now - 25 * 3600]  # newest hit > 24 h old
    main._hits["stale:empty"] = []  # bucket with no hits at all
    main._hits["mixed"] = [now - 25 * 3600, now]  # newest hit is fresh
    main._prune_hits(now)
    assert "stale:old" not in main._hits
    assert "stale:empty" not in main._hits
    assert "mixed" in main._hits  # pruning keys on the NEWEST hit
    assert len(main._hits) == main.HITS_PRUNE_THRESHOLD + 2


def test_already_seen_prunes_expired_entries_over_threshold():
    now = time.time()
    for i in range(main.SEEN_PRUNE_THRESHOLD + 1):
        main._seen_sids[f"ca:FRESH{i}"] = now
    main._seen_sids["ca:EXPIRED"] = now - main.SEEN_TTL - 60
    assert main._already_seen("ca:BRANDNEW") is False
    assert "ca:EXPIRED" not in main._seen_sids  # pruned during the call
    assert main._already_seen("ca:FRESH0") is True  # fresh entries survive


# --- Follow-up loop and lifespan wiring ------------------------------------------


def test_followup_loop_sweeps_repeatedly(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "FOLLOWUP_SWEEP_SECONDS", 0.01)
    monkeypatch.setattr(main, "_followup_sweep", lambda: calls.append(1))

    async def run():
        task = asyncio.create_task(main._followup_loop())
        await asyncio.sleep(0.12)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(calls) >= 2  # it is a loop, not a one-shot


def test_followup_loop_survives_a_failing_sweep(monkeypatch):
    # One bad sweep must not kill the loop: follow-ups would silently
    # stop for the rest of the process lifetime, with no restart and
    # nothing in the logs pointing at the cause.
    calls = []

    def flaky_sweep():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("simulated sweep fault")

    monkeypatch.setattr(main, "FOLLOWUP_SWEEP_SECONDS", 0.01)
    monkeypatch.setattr(main, "_followup_sweep", flaky_sweep)

    async def run():
        task = asyncio.create_task(main._followup_loop())
        await asyncio.sleep(0.12)
        assert not task.done()  # still alive after the fault
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(calls) >= 2  # it kept sweeping after the failure


def test_lifespan_starts_and_cancels_followup_task(monkeypatch):
    monkeypatch.setattr(main, "FOLLOWUP_ENABLED", True)
    monkeypatch.setattr(main, "FOLLOWUP_SWEEP_SECONDS", 3600)
    spawned = []

    async def run():
        async with main.lifespan(main.app):
            spawned.extend(
                t for t in asyncio.all_tasks() if t is not asyncio.current_task()
            )
            assert len(spawned) == 1  # exactly the follow-up loop task
            assert not spawned[0].done()
        await asyncio.sleep(0.05)  # let the cancellation land

    asyncio.run(run())
    assert spawned[0].cancelled()  # shutdown really stops the loop


# --- Twilio client singleton and the real low-level send -------------------------


def test_twilio_client_created_lazily_and_cached(monkeypatch):
    created = []

    class FakeClient:
        def __init__(self, sid, token, http_client=None):
            created.append((sid, token, http_client))

    monkeypatch.setattr(main, "Client", FakeClient)
    monkeypatch.setattr(main, "_client", None)
    first = main._twilio()
    second = main._twilio()
    assert first is second  # one client for the life of the process
    assert len(created) == 1
    sid, token, http_client = created[0]
    assert sid == main.TWILIO_ACCOUNT_SID and token == main.TWILIO_AUTH_TOKEN
    assert http_client is not None  # built with the configured timeout


class _FakeMessages:
    def __init__(self, box):
        self.box = box

    def create(self, to, from_, body):
        self.box.append((to, from_, body))


@pytest.fixture()
def twilio_stub(monkeypatch):
    """Replace the Twilio client factory so the REAL _send_sms runs."""
    box = []
    stub = SimpleNamespace(messages=_FakeMessages(box))
    monkeypatch.setattr(main, "_twilio", lambda: stub)
    return box


def test_send_sms_refuses_invalid_numbers(twilio_stub):
    assert main._send_sms("not-a-number", "hi") is False
    assert main._send_sms("", "hi") is False
    assert main._send_sms("+123", "hi") is False  # too short for E.164
    assert twilio_stub == []  # nothing reached the Twilio API


def test_send_sms_delivers_from_service_number_and_truncates(twilio_stub):
    assert main._send_sms("+15550100199", "x" * 1500) is True
    # Twilio's SMS body cap is applied before the API call.
    assert twilio_stub == [("+15550100199", main.TWILIO_NUMBER, "x" * 1000)]


def test_send_sms_safe_uses_real_send_path(twilio_stub):
    # The other suites only ever run _send_sms_safe against fakes of
    # _send_sms; here the safe wrapper wraps the real send.
    assert main._send_sms_safe("+15550100199", "hello") is True
    assert main._send_sms_safe("bogus", "hello") is False
    assert [t for t, _, _ in twilio_stub] == ["+15550100199"]


# --- Small guards -----------------------------------------------------------------


def test_check_body_size_ignores_malformed_content_length():
    # A garbage Content-Length must not crash the gate: parser and
    # signature checks downstream deal with the actual body.
    bad = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/voice",
            "headers": [(b"content-length", b"not-a-number")],
        }
    )
    main._check_body_size(bad)  # must not raise
    missing = Request(
        {"type": "http", "method": "POST", "path": "/voice", "headers": []}
    )
    main._check_body_size(missing)  # absent header: also ignored


def test_verify_signature_noop_when_checks_disabled(monkeypatch):
    # REQUIRE_SIGNATURE=0 (local dev only): validation is a no-op and
    # even a garbage signature passes. Pins the documented behavior.
    monkeypatch.setattr(main, "REQUIRE_SIGNATURE", False)
    assert main._verify_signature("/voice", {"From": "+1"}, "bogus") is None


def test_num_media_garbage_counts_as_zero():
    assert main._num_media({"NumMedia": "abc"}) == 0
    assert main._num_media({"NumMedia": "1.5"}) == 0
    assert main._num_media({"NumMedia": "2"}) == 2
    assert main._num_media({}) == 0
