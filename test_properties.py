"""Property-based tests (Hypothesis): invariants that must hold for
ANY sequence of inputs, not just the examples a human thought of.

- Dedup: for any stream of signed /sms webhooks whose MessageSids
  repeat and vary only by surrounding whitespace, the owner receives
  exactly one forward per distinct canonical SID.
- Rate limits: for any interleaving of text-back claims across
  callers, each caller wins at most once inside the window.
- Robustness: for any junk fields / body text added to a signed /sms
  webhook, the response is 200 (never a 500).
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
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from twilio.request_validator import RequestValidator  # noqa: E402

client = TestClient(main.app, raise_server_exceptions=False)
validator = RequestValidator("test_auth_token_12345")
OWNER = "+15557654321"
SELF = "+15551234567"
CALLER = "+15550100197"

sent = []


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    # Per-test fake install: a bare module-level assignment would make
    # the suite depend on test-module import order (it broke test_main
    # the day this file was added).
    monkeypatch.setattr(
        main, "_send_sms", lambda to, body: sent.append((to, body)) or True
    )
    reset()
    yield
    reset()


def reset():
    sent.clear()
    main._hits.clear()
    main._seen_sids.clear()
    main._followups.clear()


def signed(path, params):
    return validator.compute_signature("https://test.example.com" + path, params)


def post_sms(params):
    return client.post(
        "/sms", data=params, headers={"X-Twilio-Signature": signed("/sms", params)}
    )


_SID_VARIANTS = [
    "SMH1",
    " SMH1",
    "SMH1 ",
    "  SMH1  ",
    "SMH2",
    " SMH2 ",
    "SMH3",
    "\tSMH3",
]


@given(sids=st.lists(st.sampled_from(_SID_VARIANTS), min_size=1, max_size=12))
@settings(max_examples=30, deadline=None)
def test_prop_dedup_forwards_equal_distinct_canonical_sids(sids):
    reset()
    for sid in sids:
        r = post_sms({"From": CALLER, "To": SELF, "Body": "ping", "MessageSid": sid})
        assert r.status_code == 200
    forwards = [b for t, b in sent if t == OWNER]
    assert len(forwards) == len({s.strip() for s in sids})


@given(
    attempts=st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=64)
)
@settings(max_examples=30, deadline=None)
def test_prop_textback_claim_at_most_once_per_caller(attempts):
    reset()
    callers = [f"+1555010019{i}" for i in range(4)]
    wins = {c: 0 for c in callers}
    for idx in attempts:
        if main._claim_text_back(callers[idx]):
            wins[callers[idx]] += 1
    assert all(w <= 1 for w in wins.values())


@given(
    junk=st.dictionaries(
        st.text(alphabet="abcdefgh_ ", min_size=1, max_size=10),
        st.text(max_size=40),
        max_size=4,
    ),
    body=st.text(max_size=120),
)
@settings(max_examples=25, deadline=None)
def test_prop_signed_sms_with_junk_never_500(junk, body):
    reset()
    params = {
        "From": CALLER,
        "To": SELF,
        "Body": body,
        "MessageSid": "SMHJUNK",
        **junk,
    }
    r = post_sms(params)
    assert r.status_code == 200
