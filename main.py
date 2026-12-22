"""
Missed-call text-back service for small service businesses.

Everything business-specific (business name, owner name, services and
prices in the texts) lives in ONE place: the business-profile env vars
below (BUSINESS_NAME / OWNER_NAME / SERVICES_LINE, plus optional full
message overrides). A buyer deploys with their own profile values and
never edits this file. The shipped defaults are a FICTIONAL demo
profile ("Demo Handyman Co."); real deployments inject their real
profile through private env (never committed). With a profile whose
services line matches the registered campaign text, the rendered
text-back is exactly what that business registered in its own
A2P 10DLC campaign.

Flow:
  1. Owner's main line forwards unanswered calls to the Twilio number.
  2. POST /voice  — Twilio voice webhook: sends an auto SMS to the caller,
     notifies the owner, optionally plays a short greeting, hangs up.
  3. POST /sms    — Twilio SMS webhook: forwards the caller's reply text
     to the owner and acks the caller. The owner can also reply THROUGH
     the service: text "+1<customer number> <message>" to the Twilio
     number and it is routed to that customer.
  4. Voicemail (VOICEMAIL_ENABLED=1, default): a caller who passes the
     screens hears the greeting plus a short prompt and can leave a
     voice message (<Record>, max VOICEMAIL_MAX_SECONDS, transcribed).
     A rate-limited repeat caller gets the prompt and the recorder too
     (no second text-back). Screened-out callers (spam, landline,
     excluded, opted-out, the owner's own number) still get the
     plain silent hangup — no recorder. Quiet-hours callers DO get
     the recorder: no text is sent at night, but a
     night caller with an emergency job can leave a message.
     POST /voice/recording     — recording-completed callback: texts
       the owner the caller, the duration and a listen link.
     POST /voice/transcription — transcription callback: texts the
       owner the transcript (when Twilio produced one).
     Transcription engine: Twilio's built-in by default (English
     only); with GROQ_API_KEY set, <Record> transcription is off
     and the recording callback drives whisper-large-v3 at an
     OpenAI-compatible host instead (STT_BASE_URL / STT_MODEL,
     Groq by default) — any language, auto-detected (see
     TRANSCRIPTION_MODE).
     GET  /vm/{recording_sid}  — listen proxy: fetches the recording
       from Twilio server-side with the account credentials and
       streams it back, so the owner just taps the SMS link (Twilio's
       own media URLs demand account auth). The link carries an
       HMAC-signed expiring token (lifetime 48 hours, keyed on the
       Twilio auth token — a server-side secret this service
       already requires, so no new env is
       needed): an unsigned, forged or expired link gets a 403, and
       SIDs are format-checked. Links sent before this fix (SID only)
       stop working — intended.

Security:
  - X-Twilio-Signature validation on every webhook (twilio RequestValidator).
    Startup refuses to run with signature checks on but no PUBLIC_BASE_URL.
  - FastAPI docs / OpenAPI schema are DISABLED (webhook-only service —
    no public API surface beyond the two signed webhooks and a minimal
    health check).
  - All secrets from env only; caller numbers are hashed in logs; SMS
    bodies are never logged.
  - Idempotency: webhooks are deduplicated by CallSid / MessageSid, so a
    Twilio retry or replay never sends a duplicate SMS.
  - Opt-out is sticky: after a STOP-family keyword, no further sends go
    to that number (ack, text-back or follow-up) until a START-family
    opt-in keyword arrives.
  - Exclusion list (EXCLUDE_NUMBERS env): numbers that never receive
    the auto text-back or follow-up — the owner's own circle (family,
    friends) who call the same line. Every caller is checked against
    the list automatically, and every skip decision is logged in a
    greppable form (decision=skip reason=excluded / reason=optout)
    so any call can be audited afterwards.
  - Per-caller rate limits plus a global daily text-back cap (anti loop /
    anti abuse / cost bound). Hitting the global cap texts the owner
    once a day instead of failing silently.
  - Spam/scam caller screen:
    the auto text-back goes ONLY to an ordinary US/CA number. Toll-free
    (800/833/844/855/866/877/888), premium (900), N11, anonymous,
    malformed and — unless ALLOW_INTERNATIONAL_TEXTBACK=1 — non-+1
    callers never receive it, and neither does a call whose STIR/SHAKEN
    verification explicitly FAILED (Twilio's StirVerstat webhook
    parameter: the caller ID could not be verified — texting it risks
    texting an innocent person whose number was spoofed, and the spam
    complaints that follow can kill the A2P campaign). Blocked callers
    do not consume the real text-back cap; the owner gets at most a
    few "likely spam" notes a day, not one per robocall. Absent or
    C-level attestation is NOT blocked: forwarded calls may arrive
    without a PASSporT, and losing real clients is worse.
    DIVERTED exception: a call that reaches us through carrier
    call-forwarding
    — i.e. ALL real traffic of this product — carries a verstat ending
    in "-Diverted", and its STIR validation FAILS by design (the
    attestation does not survive diversion). Treating that failure as
    spoofing silently hung up on every forwarded client. So a failed
    verstat WITH diversion is adjudicated by the forwarding source
    instead (the webhook's ForwardedFrom): our own served line
    (FORWARDED_FROM) -> process normally ("diverted-trusted"; the
    line-type screen still applies). Anything else is NOT trusted
    a diverted failure with a DIFFERENT
    forwarding line, or with NO ForwardedFrom at all, never earns
    full service on the strength of the word "Diverted" alone — a
    foreign line keeps the spam skip ("diverted-foreign", plus a
    daily owner alert that FORWARDED_FROM may be misconfigured),
    and a source-less diversion gets at most the line-type screen
    and, if that says mobile, the LIMITED path ("diverted-
    unverified": an owner callback note like the landline bucket —
    no text-back, no recorder). A failed verstat WITHOUT diversion
    stays a hard spam skip, unchanged.
  - Line-type screen: the free
    screen above cannot see that a normal-looking +1 number is
    internet telephony, so a caller who passes it is checked once
    through Twilio Lookup Line Type Intelligence ($0.008 per request,
    Twilio list price; cached per number, so a
    repeat caller costs nothing). Only "mobile" gets the auto SMS.
    nonFixedVoip / voip / tollFree / premium / sharedCost / uan /
    voicemail / pager / personal / invalid = spam bucket (capped
    owner notes). landline / fixedVoip / unknown = NO SMS (a landline
    cannot receive one; office/home VoIP is not a texting client) but
    the owner gets a "please call back" note on a much higher budget:
    those can be real customers, and the lead must not vanish behind
    a 3-a-day spam cap. A Lookup OUTAGE fails OPEN by default (free
    screen + STIR + caps still bound the damage to the daily text-back
    cap, owner alerted once a day): a vendor outage must not switch
    the whole product off. The daily Lookup cap no longer fails
    closed either: only COMPLETED lookups
    count toward it, and when it is exhausted — or a lookup errors —
    a call that already passed the STIR/diverted screen is PROCESSED
    without line-type screening (reason=lookup-unavailable; the
    text-back and recording caps still bound the cost), because the
    old fail-closed cap let $4 of attacker lookups switch the whole
    product off for real clients for a day. STIR A-attestation does NOT override
    a VoIP verdict — a call center signing its own calls is still a
    call center. Cache is in-process (a restart re-pays $0.008 per
    returning number; durable cache is not worth a schema at this price).
  - Quiet hours (QUIET_HOURS, default 22-7 in BUSINESS_TIMEZONE): no
    auto text to the caller at night — a 2 a.m. text to a spoofed
    number is exactly what generates spam reports. Separately
    INITIATED messages (the follow-up) obey
    RECIPIENT_QUIET_HOURS (default 21-8) in the RECIPIENT's own
    timezone, derived from their NANP area code: a due follow-up is
    deferred, not dropped, until the recipient's window ends.
    Responses (text-back, ack) are never held by the recipient
    window. The owner still gets a note with the number, and the
    night call does not consume
    the caller's morning text-back. A night caller is offered
    the voicemail recorder
    instead of a silent hangup (no SMS is sent at night, so the TCPA
    concern does not apply; the recording caps still apply).
  - Inbound SMS flood bound: forwards to the owner and caller acks
    have per-sender and global caps, so a texting robot cannot burn
    the balance or bury the owner's phone (STOP is still recorded
    before any cap).
  - E.164 validation on phone numbers; 500-char cap on forwarded text.
  - Downstream Twilio API errors are caught per-send: a failed send never
    turns into a 500 (which would make Twilio retry and duplicate), and
    the owner is still notified about the missed call.

Optional (env-gated):
  - VOICE_GREETING=1 (default): short <Say> greeting when a text-back
    was actually sent.
  - FOLLOWUP_ENABLED=0 (default OFF): one follow-up SMS to a caller who
    never replied, after FOLLOWUP_DELAY_SECONDS. Any reply (incl. STOP)
    cancels it. TCPA LOCK: enabling it requires a DURABLE
    consent store (DATABASE_URL) or the service refuses to start, and
    a follow-up is armed/sent ONLY for a number with a recorded prior
    express written consent (scope "followup_sms", see consent.py).
    A missed call alone is NOT that consent. The owner records a real
    consent by texting the Twilio number:
    "CONSENT +1<number> <where the written consent was given>".

Consent / opt-out memory (consent.py): DATABASE_URL (Postgres) is the
only durable store; SQLite/memory forget STOPs on Render restarts and
say so in the log and on /health. REQUIRE_DURABLE_CONSENT=1 refuses
startup without DATABASE_URL. STOP revokes every consent scope.
"""

import asyncio
import hashlib
import hmac
import logging
import os
import re
import threading
import time
import unicodedata
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from xml.sax.saxutils import escape as _xml_escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from twilio.base.exceptions import TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.request_validator import RequestValidator
from twilio.rest import Client

from consent import FOLLOWUP_SCOPE, build_store_from_env

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("missed-call-sms")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        log.warning("bad int in env %s, using default %d", name, default)
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        log.warning("bad float in env %s, using default %s", name, default)
        return default


TWILIO_ACCOUNT_SID = _env("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = _env("TWILIO_AUTH_TOKEN")
TWILIO_NUMBER = _env("TWILIO_NUMBER")  # Twilio number, E.164 e.g. +15551234567
OWNER_NUMBER = _env("OWNER_NUMBER")  # owner's mobile, E.164 e.g. +15557654321
# The business line whose carrier call-forwarding delivers missed
# calls to TWILIO_NUMBER. In this deployment the owner's mobile IS
# that line, so the default is OWNER_NUMBER; FORWARDED_FROM exists
# for deployments where the forwarding line is a different number
# (e.g. a landline or a separate business line). Used only to trust
# diverted calls whose STIR/SHAKEN attestation broke in forwarding
# (see _diverted_stir_disposition).
FORWARDED_FROM = _env("FORWARDED_FROM") or OWNER_NUMBER
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL")  # e.g. https://your-service.onrender.com
REQUIRE_SIGNATURE = _env("REQUIRE_SIGNATURE", "1") == "1"
VOICE_GREETING = _env("VOICE_GREETING", "1") == "1"
# Voicemail: a screened-in caller can SAY a
# few words instead of the call just ending. On by default; the prompt
# wording is NOT part of the A2P SMS registration (it is spoken, never
# texted), so plain code defaults + env overrides are fine here.
VOICEMAIL_ENABLED = _env("VOICEMAIL_ENABLED", "1") == "1"
VOICEMAIL_MAX_SECONDS = _env_int("VOICEMAIL_MAX_SECONDS", 120)
# Recording caps: the recorder was the one
# uncapped cost path in the product — a troll could drain the Twilio
# balance on 120-second voicemails while every SMS path was capped.
# Claimed in /voice BEFORE <Record> is emitted; a capped caller gets
# the plain greeting/hangup path and the owner one summary note a day
# per cap type.
VOICEMAIL_PER_CALLER_DAY_LIMIT = _env_int("VOICEMAIL_PER_CALLER_DAY_LIMIT", 3)
VOICEMAIL_DAY_LIMIT = _env_int("VOICEMAIL_DAY_LIMIT", 30)
# Twilio balance guard: at $0 Twilio
# suspends sends and the product dies silently. The balance is
# checked at most once a day (piggybacked on the first successful
# SMS send of the day — no cron/infra) and the owner gets one alert
# SMS a day while it sits below the threshold.
TWILIO_BALANCE_ALERT_USD = _env_float("TWILIO_BALANCE_ALERT_USD", 3.0)
# Voicemail transcription engine. Default ("twilio"): Twilio's
# built-in transcription — ENGLISH ONLY (a non-English voicemail
# comes back as English gibberish) and $0.05/min. When GROQ_API_KEY is
# set ("groq"): the finished recording is transcribed by Groq's
# whisper-large-v3 instead — language auto-detected (~99 languages),
# ~$0.00185/min (27x cheaper than Twilio), no audio retention or
# training by default — and Twilio's own transcription is switched
# OFF on <Record>, so the two engines never bill for the same
# message. Groq is the default host on price, language coverage
# and API simplicity.
# The HOST is a config choice, not code: the same
# whisper-large-v3 weights are sold by
# several OpenAI-compatible hosts at different prices — Groq
# $0.00185/min, Together $0.0015/min, DeepInfra $0.00045/min — so
# switching hosts is an env change (STT_BASE_URL / STT_MODEL),
# never a code change. GROQ_API_KEY is simply the bearer key for
# whichever host STT_BASE_URL points at; the env name and the
# "groq" mode label predate the seam and are kept so existing
# deployments (and the /health contract) do not change.
GROQ_API_KEY = _env("GROQ_API_KEY")
STT_BASE_URL = _env("STT_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
STT_MODEL = _env("STT_MODEL", "whisper-large-v3")
GROQ_HTTP_TIMEOUT = _env_float("GROQ_HTTP_TIMEOUT", 30.0)
TRANSCRIPTION_MODE = "groq" if GROQ_API_KEY else "twilio"
FOLLOWUP_ENABLED = _env("FOLLOWUP_ENABLED", "0") == "1"
FOLLOWUP_DELAY_SECONDS = _env_int("FOLLOWUP_DELAY_SECONDS", 24 * 3600)
# 50/day, not 200: a solo service business misses a handful of real
# calls a day; 200 was a cap in name only (a robocall flood could send
# 200 text-backs + 200 owner notes before anything stopped it).
GLOBAL_TEXTBACK_DAY_LIMIT = _env_int("GLOBAL_TEXTBACK_DAY_LIMIT", 50)
TWILIO_HTTP_TIMEOUT = _env_float("TWILIO_HTTP_TIMEOUT", 8.0)
ALLOW_INTERNATIONAL_TEXTBACK = _env("ALLOW_INTERNATIONAL_TEXTBACK", "0") == "1"
REQUIRE_DURABLE_CONSENT = _env("REQUIRE_DURABLE_CONSENT", "0") == "1"
# Line-type screen (Twilio Lookup, $0.008/new number). Default ON: it is
# the layer that sees VoIP call centers behind ordinary-looking numbers.
LINE_TYPE_SCREEN = _env("LINE_TYPE_SCREEN", "1") == "1"
LINE_TYPE_CACHE_TTL = _env_int("LINE_TYPE_CACHE_TTL_DAYS", 30) * 24 * 3600
LINE_TYPE_DAY_LIMIT = _env_int("LINE_TYPE_DAY_LIMIT", 500)  # $4/day ceiling
LINE_TYPE_TIMEOUT = _env_float("LINE_TYPE_TIMEOUT", 3.0)
LINE_TYPE_FAIL_OPEN = _env("LINE_TYPE_FAIL_OPEN", "1") == "1"


def _parse_quiet_hours(raw: str) -> tuple[int, int] | None:
    """QUIET_HOURS="22-7" -> (22, 7); "off"/"" -> None. Fail fast on
    garbage: a silently ignored quiet window texts people at 2 a.m."""
    text = raw.strip().lower()
    if text in ("", "off", "none", "0"):
        return None
    m = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", text)
    if not m or not all(0 <= int(h) <= 23 for h in m.groups()):
        raise RuntimeError(
            f'QUIET_HOURS must look like "22-7" (hours 0-23) or "off": {raw!r}'
        )
    start, end = int(m.group(1)), int(m.group(2))
    return None if start == end else (start, end)


QUIET_HOURS = _parse_quiet_hours(_env("QUIET_HOURS", "22-7"))
# Recipient-local quiet hours for messages THIS service initiates
# (the follow-up SMS): a follow-up
# must not land on the recipient's phone during THEIR night, judged
# in the recipient's own timezone (derived from their NANP area
# code), not the server's / business's. Default 21:00-08:00 local.
# Responses are NOT initiated messages and are never held by this
# window: the text-back answering the recipient's own incoming call
# and the ack answering their own text always go out immediately
# (the pre-existing QUIET_HOURS business window above still governs
# the text-back, unchanged). Same "start-end" / "off" syntax.
RECIPIENT_QUIET_HOURS = _parse_quiet_hours(_env("RECIPIENT_QUIET_HOURS", "21-8"))
try:
    BUSINESS_TZ = ZoneInfo(_env("BUSINESS_TIMEZONE") or "America/New_York")
except (ZoneInfoNotFoundError, ValueError) as exc:
    raise RuntimeError(f"unknown BUSINESS_TIMEZONE: {exc}") from exc

# Dormant mode: missing Twilio config no longer crashes the
# process. The service starts, /health says exactly what is missing
# (names only), and the webhooks answer 503 — deliberately NOT a 200
# with empty TwiML: a 200 would tell Twilio the call was handled and
# the lead would vanish silently, while a 503 is a visible webhook
# error in Twilio's log, exactly like the dead instance it replaces.
# No SMS can be sent dormant (guarded in _send_sms), the follow-up loop
# does not run, and the moment the env is complete the same code is
# the full service — no flag to flip. DANGEROUS misconfiguration
# (follow-up without a durable consent store, broken DATABASE_URL,
# garbage EXCLUDE_NUMBERS/QUIET_HOURS) still refuses to start: dormant
# is for "not set up yet", never for "set up wrong".
MISSING_CONFIG = [
    _var
    for _var in (
        "TWILIO_ACCOUNT_SID",
        "TWILIO_AUTH_TOKEN",
        "TWILIO_NUMBER",
        "OWNER_NUMBER",
    )
    if not globals()[_var]
]
if REQUIRE_SIGNATURE and not PUBLIC_BASE_URL:
    MISSING_CONFIG.append("PUBLIC_BASE_URL")
DORMANT = bool(MISSING_CONFIG)
if DORMANT:
    log.warning(
        "DORMANT: missing config %s — webhooks answer 503, no SMS will "
        "be sent. Set the env vars and redeploy to go live.",
        ", ".join(MISSING_CONFIG),
    )

# A typo'd numeric env must not silently break the service: a negative
# global cap would block every text-back AND owner notification, a
# negative follow-up delay would fire immediately, a non-positive HTTP
# timeout makes every Twilio call fail or hang.
if FOLLOWUP_DELAY_SECONDS < 0:
    log.warning(
        "FOLLOWUP_DELAY_SECONDS=%d is negative — clamped to 0", FOLLOWUP_DELAY_SECONDS
    )
    FOLLOWUP_DELAY_SECONDS = 0
if GLOBAL_TEXTBACK_DAY_LIMIT < 1:
    log.warning(
        "GLOBAL_TEXTBACK_DAY_LIMIT=%d < 1 — clamped to 1", GLOBAL_TEXTBACK_DAY_LIMIT
    )
    GLOBAL_TEXTBACK_DAY_LIMIT = 1
if TWILIO_HTTP_TIMEOUT <= 0:
    log.warning("TWILIO_HTTP_TIMEOUT=%s <= 0 — reset to 8.0", TWILIO_HTTP_TIMEOUT)
    TWILIO_HTTP_TIMEOUT = 8.0
if not 10 <= VOICEMAIL_MAX_SECONDS <= 600:
    log.warning(
        "VOICEMAIL_MAX_SECONDS=%d outside 10..600 — clamped", VOICEMAIL_MAX_SECONDS
    )
    VOICEMAIL_MAX_SECONDS = min(600, max(10, VOICEMAIL_MAX_SECONDS))
if VOICEMAIL_PER_CALLER_DAY_LIMIT < 1:
    log.warning(
        "VOICEMAIL_PER_CALLER_DAY_LIMIT=%d < 1 — clamped to 1",
        VOICEMAIL_PER_CALLER_DAY_LIMIT,
    )
    VOICEMAIL_PER_CALLER_DAY_LIMIT = 1
if VOICEMAIL_DAY_LIMIT < 1:
    log.warning("VOICEMAIL_DAY_LIMIT=%d < 1 — clamped to 1", VOICEMAIL_DAY_LIMIT)
    VOICEMAIL_DAY_LIMIT = 1

if not REQUIRE_SIGNATURE:
    log.warning(
        "REQUIRE_SIGNATURE=0: Twilio signature checks are DISABLED. "
        "Anyone who learns the webhook URLs can then trigger SMS sends "
        "at the owner's expense. Local development ONLY."
    )

# TCPA memory. Built once at startup; a configured-but-unreachable
# DATABASE_URL is a hard failure inside build_store_from_env (never a
# silent fall-back to forgetting STOPs).
_consent = build_store_from_env()
if FOLLOWUP_ENABLED and not _consent.durable:
    raise RuntimeError(
        "FOLLOWUP_ENABLED=1 requires a durable consent store: set "
        "DATABASE_URL (Postgres). Follow-up SMS without persistent "
        "opt-out/consent records is a TCPA liability, so this service "
        "refuses to start in that configuration."
    )
if REQUIRE_DURABLE_CONSENT and not _consent.durable:
    raise RuntimeError(
        "REQUIRE_DURABLE_CONSENT=1 but no DATABASE_URL: STOP opt-outs "
        "would be forgotten on restart — refusing to start."
    )

PHONE_RE = re.compile(r"^\+[0-9]{7,15}$")
OWNER_ROUTE_RE = re.compile(r"^(\+[0-9]{7,15})\s+(.+)$", re.DOTALL)


def _canonical_phone(raw: str) -> str | None:
    """Canonical E.164 form of a human-typed phone number, or None.

    Accepts the formats people actually write: "+1 (555) 020-1401",
    "1-555-020-1401", "(555) 020-1401", "5550201401". A bare 10-digit
    number is read as a US number (+1); 11 digits starting with 1 get
    the "+"; an explicit "+" keeps its country code. Everything else
    (too short, a non-US local number with no country code, garbage)
    returns None so the caller can fail loudly instead of guessing.
    """
    text = (raw or "").strip()
    digits = re.sub(r"\D", "", text)
    if text.startswith("+") or (len(digits) == 11 and digits.startswith("1")):
        candidate = "+" + digits
    elif len(digits) == 10:
        candidate = "+1" + digits
    else:
        return None
    return candidate if PHONE_RE.match(candidate) else None


def _parse_exclude_numbers(raw: str) -> frozenset[str]:
    """Parse EXCLUDE_NUMBERS (comma-separated, any common format).

    Fail-fast like the required-env checks: one malformed entry stops
    startup and names the entry — a silently dropped exclusion would
    text exactly the person the owner asked never to text.
    """
    numbers = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        canonical = _canonical_phone(entry)
        if canonical is None:
            raise RuntimeError(
                f"EXCLUDE_NUMBERS contains an invalid phone number: {entry!r}"
            )
        numbers.add(canonical)
    return frozenset(numbers)


# Numbers that must never receive the auto text-back or follow-up
# (the owner's family / friends / personal contacts). Env-only: the
# shipped default is empty = feature off, behavior unchanged. Real
# numbers never live in code.
EXCLUDED_NUMBERS = _parse_exclude_numbers(_env("EXCLUDE_NUMBERS"))
log.info("exclusion list: %d number(s) configured", len(EXCLUDED_NUMBERS))

# --- Business profile ---------------------------------------------------
# The sellable-product knob set: all business-specific wording comes
# from these env vars. Shipped defaults are a FICTIONAL demo business;
# a real deployment sets its own values privately (see README).
BUSINESS_NAME = _env("BUSINESS_NAME") or "Demo Handyman Co."
OWNER_NAME = _env("OWNER_NAME") or "Sam"
SERVICES_LINE = _env("SERVICES_LINE") or (
    "TV mounting $149, furniture assembly from $59, picture hanging $85/hr, "
    "fan installation $139"
)

# Canned messages. Each can be replaced wholesale with the matching
# *_MESSAGE env var; otherwise it is built from the profile above.
TEXT_BACK = _env("TEXT_BACK_MESSAGE") or (
    f"Sorry I missed your call! This is {OWNER_NAME} with {BUSINESS_NAME}. "
    f"Text me what you need - {SERVICES_LINE} - and I'll reply shortly."
)
CALLER_ACK = _env("ACK_MESSAGE") or (
    f"Thanks! {OWNER_NAME} will get back to you shortly."
)
GREETING_TEXT = _env("GREETING_MESSAGE") or (
    f"Hi, this is {BUSINESS_NAME}. Sorry we missed your call. "
    "We are sending you a text message right now."
)
# The spoken voice for EVERY <Say> a caller can hear: a warm
# female en-US voice (Polly.Aria-Neural), so clients feel welcomed
# from the first second. Wording stays exactly as before — only
# the voice changes. One shared constant: a <Say> built anywhere
# without it is a regression (a test pins the attribute).
SAY_VOICE = 'voice="Polly.Aria-Neural" language="en-US"'
# Recording disclosure: a caller must hear, in
# words and BEFORE the beep, that their message will be recorded and
# transcribed — the beep alone is not a safe harbour everywhere
# (e.g. California, Smith v LoanMe). The disclosure is baked into
# every default voicemail prompt, immediately before the
# leave-a-message instruction, so no voicemail path (normal, night,
# repeat-caller) can reach <Record> without it.
RECORDING_DISCLOSURE = (
    "Your message will be recorded and transcribed, including by an "
    "automated service, and shared with the business."
)
RECORDING_DISCLOSURE_ES = (
    "Su mensaje será grabado y transcrito, incluso por un servicio "
    "automatizado, y compartido con el negocio."
)
# GREETING_ES_DISCLOSURE=1 appends the Spanish disclosure right after
# the English one, for businesses whose callers are mostly Spanish
# speakers: a disclosure only counts if it is understood. Off by
# default; the spoken voice stays Polly.Aria-Neural en-US either way.
GREETING_ES_DISCLOSURE = _env("GREETING_ES_DISCLOSURE", "0") == "1"
_DISCLOSURE_BLOCK = RECORDING_DISCLOSURE + (
    f" {RECORDING_DISCLOSURE_ES}" if GREETING_ES_DISCLOSURE else ""
)
# Voicemail prompts (spoken only — never part of any SMS, so they are
# free wording, overridable via env like the other canned texts).
# PROMPT follows the greeting on the normal path; AGAIN_PROMPT is the
# whole spoken message for a rate-limited repeat caller, whose first
# call already carried the greeting + text-back.
VOICEMAIL_PROMPT = _env("VOICEMAIL_PROMPT_MESSAGE") or (
    f"{_DISCLOSURE_BLOCK} "
    "Please leave a short message after the beep, and press pound when you are done."
)
VOICEMAIL_AGAIN_PROMPT = _env("VOICEMAIL_AGAIN_MESSAGE") or (
    f"Hi, this is {BUSINESS_NAME}. Sorry we missed your call. "
    f"{_DISCLOSURE_BLOCK} "
    "Please leave a short message after the beep, "
    "and press pound when you are done."
)
FOLLOWUP_TEXT = _env("FOLLOWUP_MESSAGE") or (
    f"Hi! This is {OWNER_NAME} with {BUSINESS_NAME}, following up on your call. "
    "Still need a hand with your project? Just text me here and I'll reply shortly."
)
MEDIA_NOTE = "[customer sent a photo/media attachment]"
MAX_FORWARD_LEN = 500

# Twilio / carrier opt-out keywords: never ack these, and they cancel
# any pending follow-up. Opt-out is STICKY at the app level too: once
# a caller opts out, no further sends go to that number at all (no
# ack for a later text, no text-back for a later call, no follow-up)
# until the caller opts back in — mirroring what Twilio/carriers
# enforce on their side, without depending on a refused API call to
# discover it. Opt-in keywords (Twilio's resume set) clear the flag.
OPT_OUT_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
# Opt-in is the carrier-standard resume set ONLY:
# START / UNSTOP. YES was removed — a bare "YES" (the
# natural answer to "can you come Tuesday?") silently re-opted a
# number back in after STOP; it is now just an ordinary customer text.
OPT_IN_WORDS = {"START", "UNSTOP"}
# Filler that may surround a keyword without changing its meaning:
# "STOP!", "stop please", "STOP ALL" are all opt-outs. Punctuation is
# stripped and the remaining tokens must be the keyword plus filler.
_KEYWORD_FILLER = {"PLEASE", "ALL", "NOW", "THANKS", "THANK", "YOU"}

# Rate limits: (max_events, window_seconds)
# One caller: 1 text-back per 6h, 2 per day (was 1/30min + 4/day — a
# robot calling 10x a day collected 4 identical texts; a real client
# needs the first one, and a second only if they call again hours
# later). The same claim gates the owner note, so repeat calls inside
# 6h stay silent for the owner too — the first note already has the
# number.
TEXT_BACK_LIMIT = (1, 6 * 3600)
TEXT_BACK_DAY_LIMIT = (2, 24 * 3600)
ACK_LIMIT = (2, 60 * 60)  # 2 acks per caller per hour
ACK_GLOBAL_DAY_LIMIT = (50, 24 * 3600)
# Inbound SMS flood bound: a real client conversation fits easily in
# 20 texts/hour; a robot texting the Twilio number used to generate
# one paid forward to the owner per message, with NO cap at all.
FORWARD_LIMIT = (20, 60 * 60)
FORWARD_GLOBAL_DAY_LIMIT = (100, 24 * 3600)
# Owner-note budgets for screened-out calls: enough to see that spam
# is happening, never one SMS per robocall.
SPAM_NOTE_LIMIT = (1, 24 * 3600)  # per blocked caller
SPAM_NOTE_GLOBAL_DAY_LIMIT = (3, 24 * 3600)
NIGHT_NOTE_LIMIT = (1, 12 * 3600)  # per night caller
NIGHT_NOTE_GLOBAL_DAY_LIMIT = (10, 24 * 3600)
CAP_ALERT_LIMIT = (1, 24 * 3600)  # "daily cap hit" text to the owner
LOOKUP_ALERT_LIMIT = (1, 24 * 3600)  # "Lookup down / cap hit" owner text
# landline/fixedVoip/unknown callers: no SMS, but possibly real customers
# (home/office phone) — owner callback notes on a real-lead budget, not
# the 3-a-day spam budget.
CALLBACK_NOTE_LIMIT = (1, 24 * 3600)  # per caller
CALLBACK_NOTE_GLOBAL_DAY_LIMIT = (20, 24 * 3600)
# Voicemail owner notes (recording link / transcript): a real client
# leaves one message; a flood leaving dozens must not bury the owner.
VM_NOTE_LIMIT = (3, 24 * 3600)  # per caller
VM_NOTE_GLOBAL_DAY_LIMIT = (30, 24 * 3600)
# Recording caps: claimed before <Record> is emitted.
RECORDING_ALERT_LIMIT = (1, 24 * 3600)  # owner summary, per cap type per day
BALANCE_CHECK_LIMIT = (1, 24 * 3600)  # Twilio balance guard: 1 check/day
BALANCE_ALERT_LIMIT = (1, 24 * 3600)  # low-balance owner SMS: 1/day
# Transcript text cap inside the owner SMS: long enough to carry the
# gist of a 2-minute message, short enough to stay a couple of SMS
# segments (_send_sms hard-caps the body at 1000 chars anyway).
TRANSCRIPT_SMS_CHARS = 600
# Twilio Line Type Intelligence verdicts (v2 enum + legacy "voip").
_LINE_SPAM = {
    "nonFixedVoip",
    "voip",
    "tollFree",
    "premium",
    "sharedCost",
    "uan",
    "voicemail",
    "pager",
    "personal",
}
_LINE_CALLBACK = {"landline", "fixedVoip", "unknown"}

# NANP area codes that are never an ordinary client: toll-free,
# premium-rate, and N11 service codes.
_TOLL_FREE_AREAS = {"800", "833", "844", "855", "866", "877", "888"}
_BLOCKED_AREAS = _TOLL_FREE_AREAS | {"900"} | {f"{d}11" for d in "23456789"}

SEEN_TTL = 48 * 3600  # webhook dedup horizon
CALLER_MAP_TTL = 6 * 3600  # CallSid -> caller, for voicemail callbacks
CALLER_MAP_PRUNE_THRESHOLD = 1000  # prune the caller map above this size
FOLLOWUP_SWEEP_SECONDS = 60
MAX_WEBHOOK_BYTES = 1_000_000  # Twilio webhooks are ~1 KB; cap total body
HITS_PRUNE_THRESHOLD = 1000  # start pruning rate-limit buckets above this
SEEN_PRUNE_THRESHOLD = 5000  # start pruning the dedup store above this

_state_lock = threading.RLock()
_hits: dict[str, list[float]] = {}
_seen_sids: dict[str, float] = {}
_followups: dict[str, float] = {}  # caller -> due timestamp
_opted_out: set[str] = set()  # in-process cache; consent.py is the record
_line_cache: dict[str, tuple[str, float]] = {}  # caller -> (type, at)
_call_callers: dict[str, tuple[str, float]] = {}  # call sid -> (caller, at)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _valid_phone(number: str) -> bool:
    return bool(PHONE_RE.match(number or ""))


_SID_NOISE_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")


def _clean_sid(raw: str) -> str:
    """Canonical webhook SID for dedup keys and log lines.

    Real Twilio SIDs are alphanumeric tokens. Whitespace and control
    characters are stripped: padding cannot dodge dedup, and a crafted
    SID cannot forge log lines — SIDs are the one caller-controlled
    value the handlers write to the log verbatim.
    """
    return _SID_NOISE_RE.sub("", raw.strip())


def _prune_hits(now: float) -> None:
    """Drop rate-limit buckets whose newest hit is >24h old (bounded memory)."""
    if len(_hits) <= HITS_PRUNE_THRESHOLD:
        return
    stale = [k for k, ts in _hits.items() if not ts or now - max(ts) > 24 * 3600]
    for k in stale:
        _hits.pop(k, None)


def _claim(key: str, limit: int, window: int) -> bool:
    """Atomically check a rate limit and consume a slot if it passes.

    Check and mark happen in one critical section: unlike a separate
    check-then-mark pair, two concurrent handlers cannot both pass
    before either has marked (the ack path awaits between the two).
    A consumed slot is spent even if the subsequent send fails
    (fail-closed, same as text-back claiming).
    """
    now = time.time()
    with _state_lock:
        _prune_hits(now)
        hits = [t for t in _hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _hits[key] = hits
            return False
        hits.append(now)
        _hits[key] = hits
        return True


def _claim_many(keys: list[tuple[str, int, int]]) -> bool:
    """Atomically check several rate limits and mark them if ALL pass.

    A failed claim consumes nothing: a caller blocked by the global
    cap does not also burn their per-caller slot.
    """
    now = time.time()
    with _state_lock:
        _prune_hits(now)
        for key, limit, window in keys:
            hits = [t for t in _hits.get(key, []) if now - t < window]
            _hits[key] = hits
            if len(hits) >= limit:
                return False
        for key, _, _ in keys:
            _hits[key].append(now)
        return True


def _claim_text_back(caller: str) -> bool:
    """Atomically check all text-back limits and mark them if all pass.

    Prevents two concurrent webhooks for the same caller from both
    passing the check and sending duplicate SMS.
    """
    return _claim_many(
        [
            (f"textback:{caller}", *TEXT_BACK_LIMIT),
            (f"textback-day:{caller}", *TEXT_BACK_DAY_LIMIT),
            ("textback-global", GLOBAL_TEXTBACK_DAY_LIMIT, 24 * 3600),
        ]
    )


def _global_textback_cap_reached() -> bool:
    now = time.time()
    with _state_lock:
        hits = [t for t in _hits.get("textback-global", []) if now - t < 24 * 3600]
        return len(hits) >= GLOBAL_TEXTBACK_DAY_LIMIT


def _hits_count(key: str, window: int) -> int:
    """How many hits a rate-limit key has inside its window (read-only;
    unlike _claim this consumes nothing)."""
    now = time.time()
    with _state_lock:
        return len([t for t in _hits.get(key, []) if now - t < window])


def _claim_recording(caller: str) -> bool:
    """Atomically claim a voicemail-recording slot:
    per-caller AND global daily caps, checked together so a failed
    claim consumes neither."""
    return _claim_many(
        [
            (f"recording:{caller}", VOICEMAIL_PER_CALLER_DAY_LIMIT, 24 * 3600),
            ("recording-global", VOICEMAIL_DAY_LIMIT, 24 * 3600),
        ]
    )


def _recording_cap_kind(caller: str) -> str:
    """Which recording cap is exhausted for this caller (for the
    owner's once-a-day-per-type summary note)."""
    if _hits_count(f"recording:{caller}", 24 * 3600) >= VOICEMAIL_PER_CALLER_DAY_LIMIT:
        return "per-caller"
    return "global"


async def _voicemail_offer(caller: str, prompt: str, tag: str) -> str | None:
    """The prompt to offer the recorder with, or None when voicemail
    is disabled or a recording cap is exhausted. On a cap the
    decision is logged distinctly and the owner gets ONE summary
    note per day per cap type — never one per capped call."""
    if not VOICEMAIL_ENABLED:
        return None
    if _claim_recording(caller):
        return prompt
    kind = _recording_cap_kind(caller)
    log.info(
        "voicemail decision=skip reason=recording-capped cap=%s hash=%s", kind, tag
    )
    if _claim(f"recording-cap-alert:{kind}", *RECORDING_ALERT_LIMIT):
        limit = (
            VOICEMAIL_PER_CALLER_DAY_LIMIT
            if kind == "per-caller"
            else VOICEMAIL_DAY_LIMIT
        )
        await _send(
            OWNER_NUMBER,
            f"Voicemail recording cap reached ({kind} cap: {limit}/day) - "
            f"callers now get the greeting without the recorder until "
            f"the window rolls.",
        )
    return None


def _forwarded_from(form: dict) -> str:
    """The number that diverted this call to us, E.164, or "".

    Twilio's voice webhook carries ForwardedFrom when the call
    reached the Twilio number through call forwarding. SIP trunk
    setups may instead surface a Diversion header as a SipHeader_*
    parameter, whose value looks like
    '<sip:+12125550147@example.com>;reason=no-answer' — pull the
    number out of whatever shape arrives. Anything unparseable is
    treated as absent (the caller decides what absent means).
    """
    raw = str(form.get("ForwardedFrom", "") or "").strip()
    if not _valid_phone(raw):
        for key, value in form.items():
            if "diver" in str(key).lower():  # Diversion / Diverted-From
                match = re.search(r"\+\d{10,15}", str(value))
                if match:
                    raw = match.group(0)
                    break
        else:
            raw = ""
    return raw if _valid_phone(raw) else ""


def _diverted_stir_disposition(stir_verstat: str, forwarded_from: str) -> str | None:
    """Adjudicate a STIR failure that carries diversion, or None.

    Returns None when the call is not a diverted STIR failure (the
    ordinary rules decide). Otherwise exactly one of:
      "diverted-trusted"    ForwardedFrom == FORWARDED_FROM: our own
                            served line forwarded this call — the
                            failure is an artifact of forwarding,
                            process the call normally. Production
                            evidence: genuine forwarded calls
                            DO carry ForwardedFrom
                            matching the anchor — the test fixtures
                            were built from the real webhook shape.
      "diverted-unverified" no ForwardedFrom in the webhook: the
                            word "Diverted" alone proves nothing
                            — the caller gets at most the
                            line-type screen and then the LIMITED
                            path (owner callback note; no text-back,
                            no recorder), never full service.
      "diverted-foreign"    some OTHER line forwarded the call to
                            us — not the deployment we serve; the
                            caller keeps the spam skip, and the
                            mismatch feeds the anchor-misconfiguration
                            tripwire in the /voice handler.
    """
    stir = stir_verstat.strip()
    if not stir.startswith("TN-Validation-Failed") or "Diverted" not in stir:
        return None
    if not forwarded_from:
        return "diverted-unverified"
    if forwarded_from == FORWARDED_FROM:
        return "diverted-trusted"
    return "diverted-foreign"


def _caller_block_reason(caller: str, stir_verstat: str = "") -> str | None:
    """Why this caller must never get the auto text-back, or None.

    The text-back is for an ordinary US/CA client who just called.
    Everything else is a robot, a call center, or a spoof — and
    texting a spoofed number means texting an innocent stranger,
    whose spam complaint lands on OUR A2P campaign.

    STIR/SHAKEN: only an explicit verification FAILURE blocks.
    Twilio sends StirVerstat only when the call carried a PASSporT;
    a carrier-forwarded real call may arrive with none, or with
    C-level attestation, so absent/C must not lose the client.
    A failure WITH diversion never reaches this function as a raw
    stir value: the /voice handler adjudicates it first (see
    _diverted_stir_disposition) and passes an empty stir for the
    calls it lets through, so only the number rules below apply.
    """
    if stir_verstat.strip().startswith("TN-Validation-Failed"):
        return "stir-failed"
    if not caller.startswith("+1"):
        # Includes anonymous callers (Twilio presents +266696687)
        # and every international number.
        return None if ALLOW_INTERNATIONAL_TEXTBACK else "non-us"
    if len(caller) != 12:  # +1 plus exactly 10 digits
        return "malformed"
    area = caller[2:5]
    if area[0] in "01":
        return "malformed"
    if area in _TOLL_FREE_AREAS:
        return "toll-free"
    if area in _BLOCKED_AREAS:
        return "premium-or-service"
    return None


def _lookup_line_type_api(caller: str) -> str:
    """One paid Twilio Lookup ($0.008). Returns the line type, or
    "invalid" when Twilio says the number itself is not valid.
    Raises on API/network failure — the caller decides fail-open."""
    result = (
        _twilio()
        .lookups.v2.phone_numbers(caller)
        .fetch(fields="line_type_intelligence")
    )
    if getattr(result, "valid", True) is False:
        return "invalid"
    info = getattr(result, "line_type_intelligence", None) or {}
    if isinstance(info, dict):
        return str(info.get("type") or "unknown")
    return str(getattr(info, "type", None) or "unknown")


async def _line_type(caller: str) -> str | None:
    """Cached line type; None = Lookup errored/unavailable,
    "unavailable" = daily Lookup ceiling already exhausted by
    COMPLETED lookups. Only cache misses cost money, and only
    COMPLETED (successful) lookups count against the ceiling:
    a failed lookup must not consume the cap, or an
    outage — or an attacker forcing errors — burns the day's budget
    without a single screen actually happening."""
    now = time.time()
    with _state_lock:
        hit = _line_cache.get(caller)
        if hit and now - hit[1] < LINE_TYPE_CACHE_TTL:
            return hit[0]
        if len(_line_cache) > 5000:
            for k in [
                k for k, v in _line_cache.items() if now - v[1] > LINE_TYPE_CACHE_TTL
            ]:
                _line_cache.pop(k, None)
    if _hits_count("line-lookup-global", 24 * 3600) >= LINE_TYPE_DAY_LIMIT:
        return "unavailable"
    try:
        # Voice webhook budget: Lookup must never eat Twilio's webhook
        # timeout and the sends after it. A slow answer = unavailable.
        line = await asyncio.wait_for(
            asyncio.to_thread(_lookup_line_type_api, caller),
            timeout=LINE_TYPE_TIMEOUT,
        )
    except Exception as exc:  # outage, timeout, Canada approval, auth...
        log.error(
            "line-type lookup unavailable (%s) hash=%s",
            type(exc).__name__,
            _hash(caller),
        )
        return None
    # Completed: NOW it counts against the daily ceiling.
    _claim("line-lookup-global", LINE_TYPE_DAY_LIMIT, 24 * 3600)
    with _state_lock:
        _line_cache[caller] = (line, time.time())
    return line


def _in_quiet_hours(now: datetime | None = None) -> bool:
    if QUIET_HOURS is None:
        return False
    start, end = QUIET_HOURS
    hour = (now or datetime.now(BUSINESS_TZ)).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end  # window wraps midnight


def _already_seen(sid_key: str) -> bool:
    """Idempotency: True if this webhook SID was already processed."""
    now = time.time()
    with _state_lock:
        if len(_seen_sids) > SEEN_PRUNE_THRESHOLD:
            for k in [k for k, t in _seen_sids.items() if now - t > SEEN_TTL]:
                _seen_sids.pop(k, None)
        seen_at = _seen_sids.get(sid_key)
        if seen_at is not None and now - seen_at < SEEN_TTL:
            return True
        _seen_sids[sid_key] = now
        return False


def _remember_caller(call_sid: str, caller: str) -> None:
    """CallSid -> caller, remembered when /voice offers the recorder.

    Twilio's recording and transcription callbacks carry the CallSid
    but NOT the caller's number, so without this map the owner's
    voicemail SMS could only say "unknown caller". In-process and
    short-lived like the other webhook state; if the process restarts
    between the call and the callback, the callbacks simply fall back
    to "unknown caller" — the map is a nicety, never a dependency.
    """
    if not call_sid or not caller:
        return
    now = time.time()
    with _state_lock:
        if len(_call_callers) > CALLER_MAP_PRUNE_THRESHOLD:
            for k in [
                k for k, (_, t) in _call_callers.items() if now - t > CALLER_MAP_TTL
            ]:
                _call_callers.pop(k, None)
        _call_callers[call_sid] = (caller, now)


def _recall_caller(call_sid: str) -> str:
    """The caller remembered for this CallSid, or "" — never stored,
    expired, or lost to a restart. Callers of this helper must treat
    "" as 'unknown', never as an error."""
    if not call_sid:
        return ""
    with _state_lock:
        hit = _call_callers.get(call_sid)
    if hit is None or time.time() - hit[1] > CALLER_MAP_TTL:
        return ""
    return hit[0]


def _store_followup(caller: str, due: float) -> None:
    """Persist an armed follow-up in the consent store:
    with DATABASE_URL the queue survives restarts like the STOP
    records do; with the memory backend it is process-lifetime, same
    as the rest of that backend. A store failure is logged, never
    fatal — the in-process entry still fires this run."""
    try:
        _consent.set_followup(caller, due)
    except Exception:
        log.exception("follow-up persist failed hash=%s", _hash(caller))


def _unstore_followup(caller: str) -> None:
    try:
        _consent.delete_followup(caller)
    except Exception:
        log.exception("follow-up unpersist failed hash=%s", _hash(caller))


def _sync_followups() -> None:
    """Pull store-armed follow-ups into the in-process queue (the
    restart path: entries armed before a redeploy reappear here)."""
    try:
        stored = _consent.get_followups()
    except Exception:
        log.exception("follow-up sync failed")
        return
    if not stored:
        return
    with _state_lock:
        for phone, due in stored.items():
            _followups.setdefault(phone, due)


def _arm_followup(caller: str) -> bool:
    """Arm only with recorded written consent. A missed call, a reply
    or a past job is not prior express written consent for a later
    marketing-flavoured text (TCPA)."""
    if not _followup_consent_ok(caller):
        log.info("follow-up decision=skip reason=no-consent hash=%s", _hash(caller))
        return False
    due = time.time() + FOLLOWUP_DELAY_SECONDS
    with _state_lock:
        _followups[caller] = due
    _store_followup(caller, due)
    return True


def _cancel_followup(caller: str) -> None:
    with _state_lock:
        _followups.pop(caller, None)
    _unstore_followup(caller)


def _record_opt_out(caller: str) -> None:
    # Store first (the durable record, revokes all consent scopes),
    # then the in-process cache. A store failure propagates: better a
    # loud webhook error Twilio retries than a silently lost STOP.
    _consent.record_opt_out(caller)
    with _state_lock:
        _opted_out.add(caller)


def _record_opt_in(caller: str) -> None:
    # START clears the opt-out only; marketing/follow-up consent is
    # NOT resurrected (consent.py) and must be given again.
    _consent.record_opt_in(caller)
    with _state_lock:
        _opted_out.discard(caller)


def _is_opted_out(caller: str) -> bool:
    with _state_lock:
        if caller in _opted_out:
            return True
    # Cache miss after a restart: ask the store, and remember
    # the answer for this process.
    if _consent.is_opted_out(caller):
        with _state_lock:
            _opted_out.add(caller)
        return True
    return False


def _followup_consent_ok(caller: str) -> bool:
    """Prior express written consent on record, and no STOP since."""
    return _consent.has_consent(caller, FOLLOWUP_SCOPE)


def _is_excluded(caller: str) -> bool:
    """True if the caller is on the owner's exclusion list.

    The caller is canonicalized before the lookup, so the check does
    not depend on the exact format the number arrived in (Twilio sends
    E.164, but the list itself is human-typed config).
    """
    if not EXCLUDED_NUMBERS:
        return False
    canonical = _canonical_phone(caller)
    return canonical is not None and canonical in EXCLUDED_NUMBERS


def _followup_sweep() -> None:
    """Send due follow-ups (exactly one per armed missed call)."""
    _sync_followups()  # entries armed before a restart reappear here
    now = time.time()
    with _state_lock:
        due = [c for c, ts in _followups.items() if ts <= now]
    for caller in due:
        # Claim this caller's entry immediately before its own send:
        # a reply that cancels the follow-up while an earlier send in
        # this same sweep is still in flight must still win the race.
        # (An entry re-armed with a later due time is left alone.)
        with _state_lock:
            due_at = _followups.get(caller)
            if due_at is None or due_at > time.time():
                continue
            del _followups[caller]
            opted_out = caller in _opted_out
            excluded = _is_excluded(caller)
        _unstore_followup(caller)  # consumed, whichever way it decides
        opted_out = opted_out or _is_opted_out(caller)
        if opted_out:
            # Never send a follow-up to an opted-out number, even if
            # an entry somehow outlived the opt-out (the entry is
            # already consumed above — exactly one decision, no send).
            log.info("follow-up decision=skip reason=optout hash=%s", _hash(caller))
            continue
        if excluded:
            # Exclusion list: the owner's own circle never gets the
            # follow-up either (entry already consumed above).
            log.info("follow-up decision=skip reason=excluded hash=%s", _hash(caller))
            continue
        if not _followup_consent_ok(caller):
            # Consent revoked/never recorded between arming and due
            # time (or an entry injected by old state): no send.
            log.info("follow-up decision=skip reason=no-consent hash=%s", _hash(caller))
            continue
        quiet_until = _recipient_quiet_until(caller)
        if quiet_until is not None:
            # Recipient-local quiet hours: the follow-up
            # is an INITIATED message, so it waits out the recipient's
            # own night instead of being dropped or sent at 3 a.m.
            # their time. The entry is re-armed (in-process + store)
            # for the moment their quiet window ends; the next sweep
            # after that sends it. Text-backs/acks are responses and
            # never pass through here.
            new_due = quiet_until.timestamp()
            with _state_lock:
                _followups[caller] = new_due
            _store_followup(caller, new_due)
            log.info(
                "follow-up decision=defer reason=recipient-quiet-hours "
                "until=%s hash=%s",
                quiet_until.isoformat(),
                _hash(caller),
            )
            continue
        if _send_sms_safe(caller, FOLLOWUP_TEXT):
            log.info("follow-up sent to hash=%s", _hash(caller))


async def _followup_loop() -> None:
    while True:
        await asyncio.sleep(FOLLOWUP_SWEEP_SECONDS)
        try:
            await asyncio.to_thread(_followup_sweep)
        except Exception:
            # One bad sweep must never kill the loop: follow-ups would
            # silently stop for the rest of the process lifetime.
            # (CancelledError is a BaseException — shutdown still works.)
            log.exception("follow-up sweep failed — loop continues")


_client: Client | None = None


def _twilio() -> Client:
    global _client
    if _client is None:
        _client = Client(
            TWILIO_ACCOUNT_SID,
            TWILIO_AUTH_TOKEN,
            http_client=TwilioHttpClient(timeout=TWILIO_HTTP_TIMEOUT),
        )
    return _client


def _fetch_account_balance() -> float:
    """Current Twilio account balance in USD (one API call). Split
    out so tests can mock it without a Twilio client."""
    result = _twilio().balance.fetch()
    return float(result.balance)


def _check_balance_guard() -> None:
    """At most one balance check per day; below the
    threshold the owner gets ONE alert SMS per day until topped up.
    Every check is logged with the balance as a number (no
    credentials ever). A failed check is logged and forgotten until
    tomorrow — it must never break a send."""
    if not _claim("balance-check", *BALANCE_CHECK_LIMIT):
        return
    try:
        balance = _fetch_account_balance()
    except Exception as exc:
        log.error("twilio balance check failed (%s)", type(exc).__name__)
        return
    log.info(
        "twilio balance check balance=%.2f alert_threshold=%.2f",
        balance,
        TWILIO_BALANCE_ALERT_USD,
    )
    if balance < TWILIO_BALANCE_ALERT_USD and _claim(
        "balance-alert", *BALANCE_ALERT_LIMIT
    ):
        _send_sms_safe(
            OWNER_NUMBER,
            f"Twilio balance is low: ${balance:.2f}. Auto text-backs "
            f"stop entirely at $0 - please top up the Twilio account "
            f"(or enable auto-recharge).",
        )


def _balance_guard_hook() -> None:
    """Piggyback the daily balance check on the first successful SMS
    send of the day (no cron, no infra). Never raises into a send."""
    try:
        _check_balance_guard()
    except Exception:
        log.exception("balance guard failed")


# --- GSM-7 sanitizer for owner-alert SMS ------------------------------
# An SMS whose body contains even ONE character outside the GSM-7
# alphabet (GSM 03.38) is encoded by the carrier as UCS-2: the segment
# size drops from 160 to 70 characters, long alerts get chopped into
# many more segments, and some routes mangle or drop pieces. Customer
# texts are the registered A2P campaign text and are NEVER touched
# here. OWNER alerts are different: they embed caller-supplied content
# (forwarded texts, voicemail transcripts in any language), so a
# Cyrillic name or a pair of guillemets used to flip the whole alert
# to UCS-2. Every send addressed to OWNER_NUMBER therefore passes
# through _sanitize_gsm7 at this single choke point (_send_sms):
# characters outside GSM-7 are transliterated or replaced with a
# GSM-7 equivalent, digits (phone numbers!) and meaning survive.
_GSM7_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ "
    "!\"#¤%&'()*+,-./0123456789:;<=>?¡"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿"
    "abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXT = frozenset("^{}\\[~]|€\f")  # extension table (2 septets each)
_GSM7_ALL = _GSM7_BASIC | _GSM7_EXT

# Cyrillic -> Latin transliteration (Russian + Ukrainian letters).
_CYRILLIC: dict[str, str] = {}
for _lo, _tr in {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "kh",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "shch",
    "ъ": '"',
    "ы": "y",
    "ь": "'",
    "э": "e",
    "ю": "yu",
    "я": "ya",
    "є": "ye",
    "і": "i",
    "ї": "yi",
    "ґ": "g",
}.items():
    _CYRILLIC[_lo] = _tr
    _CYRILLIC[_lo.upper()] = _tr.capitalize() if len(_tr) > 1 else _tr.upper()
del _lo, _tr

_GSM7_REPLACE = {
    "«": '"',
    "»": '"',
    "„": '"',
    "“": '"',
    "”": '"',
    "‟": '"',
    "‚": "'",
    "‘": "'",
    "’": "'",
    "′": "'",
    "″": '"',
    "`": "'",
    "—": "-",
    "–": "-",
    "―": "-",
    "−": "-",
    "…": "...",
    "•": "-",
    "·": "-",
    "\t": " ",
    "\u00a0": " ",
    "\u202f": " ",
    "\u2009": " ",
    "\u200b": "",
    "\ufeff": "",
    "₽": "RUB",
    "©": "(c)",
    "®": "(r)",
    "™": "TM",
    "°": "deg",
    "№": "No",
    "×": "x",
    "÷": "/",
    "±": "+/-",
    "½": "1/2",
    "¼": "1/4",
    "¾": "3/4",
    "→": "->",
    "←": "<-",
    "✓": "v",
}


def _is_gsm7(text: str) -> bool:
    """True if every character of `text` is in the GSM-7 alphabet
    (basic + extension tables), i.e. the SMS stays GSM-7 encoded."""
    return all(ch in _GSM7_ALL for ch in text)


def _sanitize_gsm7(text: str) -> str:
    """Transliterate/replace every non-GSM-7 character so the result
    is pure GSM-7. GSM-7 characters pass through untouched; digits
    (phone numbers) are GSM-7 already and always survive verbatim.
    A character with no sensible equivalent becomes "?" rather than
    silently vanishing."""
    if _is_gsm7(text):
        return text
    out: list[str] = []
    for ch in text:
        if ch in _GSM7_ALL:
            out.append(ch)
        elif ch in _GSM7_REPLACE:
            out.append(_GSM7_REPLACE[ch])
        elif ch in _CYRILLIC:
            out.append(_CYRILLIC[ch])
        else:
            # Accented/decorated Latin (ā, ő, ł...) decomposes to a
            # GSM-7 base letter + combining marks: keep the base.
            base = "".join(
                c
                for c in unicodedata.normalize("NFKD", ch)
                if not unicodedata.combining(c)
            )
            if base and all(c in _GSM7_ALL for c in base):
                out.append(base)
            elif unicodedata.category(ch).startswith(("M", "C")):
                out.append("")  # stray mark / control / format char
            else:
                out.append("?")
    return "".join(out)


# --- Recipient-local quiet hours --------------------------------------
# Minimal NANP area-code -> timezone map (no new dependency): the
# well-known codes of each US/CA zone. An unlisted NANP code and any
# non-NANP number fall back to BUSINESS_TZ, so an unknown
# recipient is never treated worse than
# before, and a KNOWN recipient is judged by their own clock.
def _area_codes(spec: str) -> list[str]:
    return spec.split()


_AREA_TZ_GROUPS: dict[str, str] = {}
for _tz_name, _codes in {
    "America/New_York": _area_codes(
        "201 202 203 207 212 215 216 234 240 267 276 301 302 304 305 315 "
        "321 330 332 339 347 351 352 380 386 401 404 407 410 412 413 419 "
        "423 434 440 443 470 475 478 484 508 513 516 517 518 540 551 561 "
        "570 571 585 586 603 606 607 609 610 614 617 631 646 667 678 681 "
        "703 706 716 717 718 724 727 732 734 754 757 770 772 774 781 786 "
        "802 803 804 810 813 814 828 839 843 845 848 854 856 857 859 860 "
        "862 863 864 865 878 904 908 912 914 917 919 929 934 937 941 947 "
        "954 959 973 978 980 984"
    ),
    "America/Chicago": _area_codes(
        "205 217 218 219 224 225 228 251 256 262 270 309 312 314 318 319 "
        "320 331 334 337 414 417 479 501 504 507 515 534 563 573 601 608 "
        "612 615 618 620 629 630 636 641 651 660 662 708 712 715 731 763 "
        "769 773 779 785 815 816 830 832 847 850 870 872 901 920 931 936 "
        "940 952 985"
    ),
    "America/Denver": _area_codes(
        "208 303 307 385 406 435 505 575 719 720 801 970 986"
    ),
    "America/Phoenix": _area_codes("480 520 602 623 928"),
    "America/Los_Angeles": _area_codes(
        "206 209 213 253 279 310 323 341 360 408 415 424 425 442 458 503 "
        "509 510 530 541 559 562 564 619 626 650 657 661 669 702 707 714 "
        "725 747 760 775 805 818 831 840 858 909 916 925 949 951 971"
    ),
    "America/Anchorage": ["907"],
    "Pacific/Honolulu": ["808"],
    "America/Puerto_Rico": _area_codes("787 939"),
    "America/Toronto": _area_codes(
        "226 249 289 343 365 416 418 437 438 450 514 519 548 579 581 "
        "613 647 705 807 819 873 905"
    ),
    "America/Winnipeg": _area_codes("204 431"),
    "America/Edmonton": _area_codes("403 587 780 825"),
    "America/Vancouver": _area_codes("236 250 604 672 778"),
    "America/Halifax": _area_codes("506 782 902"),
    "America/St_Johns": ["709"],
}.items():
    for _code in _codes:
        _AREA_TZ_GROUPS[_code] = _tz_name
del _tz_name, _codes, _code


def _recipient_tz(phone: str) -> ZoneInfo:
    """The recipient's timezone, from their NANP area code.
    Unknown / non-NANP numbers fall back to BUSINESS_TZ."""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        name = _AREA_TZ_GROUPS.get(digits[:3])
        if name:
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                pass
    return BUSINESS_TZ


def _recipient_quiet_until(phone: str, now: datetime | None = None) -> datetime | None:
    """If `phone`'s owner is inside THEIR quiet hours right now, the
    aware datetime at which those hours end (recipient-local);
    otherwise None. `now` is injectable for tests (any aware tz)."""
    if RECIPIENT_QUIET_HOURS is None:
        return None
    start, end = RECIPIENT_QUIET_HOURS
    tz = _recipient_tz(phone)
    local = (now or datetime.now(UTC)).astimezone(tz)
    hour = local.hour
    in_window = start <= hour < end if start < end else hour >= start or hour < end
    if not in_window:
        return None
    end_today = local.replace(hour=end, minute=0, second=0, microsecond=0)
    if start < end or hour < end:
        return end_today if end_today > local else end_today + timedelta(days=1)
    return end_today + timedelta(days=1)  # evening side of a wrapping window


def _send_sms(to: str, body: str) -> bool:
    """Low-level send. Returns False for an invalid number; raises on
    Twilio API errors (callers use _send_sms_safe / _send)."""
    if DORMANT:
        log.warning("dormant: SMS send refused (missing %s)", ", ".join(MISSING_CONFIG))
        return False
    if not _valid_phone(to):
        log.warning("refusing to send SMS to invalid number hash=%s", _hash(to))
        return False
    if to == OWNER_NUMBER:
        # Owner alerts only (see the GSM-7 note above): embedded
        # caller text / transcripts must not flip the alert to UCS-2.
        body = _sanitize_gsm7(body)
    _twilio().messages.create(to=to, from_=TWILIO_NUMBER, body=body[:1000])
    log.info("sms sent to hash=%s len=%d", _hash(to), len(body))
    _balance_guard_hook()
    return True


def _send_sms_safe(to: str, body: str) -> bool:
    try:
        return _send_sms(to, body)
    except TwilioRestException as exc:
        # Log status/code only: Twilio's free-text message can contain
        # the plaintext destination number, and log lines must carry
        # hashes only. The numeric code is what you act on anyway.
        log.error(
            "sms send failed to hash=%s twilio_status=%s twilio_code=%s",
            _hash(to),
            exc.status,
            exc.code,
        )
        return False
    except Exception:
        # Never let a downstream Twilio failure escape into the webhook
        # handler: a 500 makes Twilio retry, which duplicates messages.
        log.exception("sms send failed to hash=%s", _hash(to))
        return False


async def _send(to: str, body: str) -> bool:
    """Non-blocking send (the Twilio REST client is synchronous)."""
    return await asyncio.to_thread(_send_sms_safe, to, body)


def _check_body_size(request: Request) -> None:
    """Reject oversized webhook bodies before they are parsed.

    The form parser's built-in cap is per-field (1 MB), so without this
    a body of many just-under-the-cap fields would be fully buffered
    and parsed before the signature check ever runs. A malformed
    Content-Length is ignored here — parser and signature handle it.
    """
    try:
        size = int(request.headers.get("content-length", ""))
    except ValueError:
        return
    if size > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="payload too large")


def _verify_signature(request_path: str, form: dict[str, str], signature: str) -> None:
    if not REQUIRE_SIGNATURE:
        return
    url = PUBLIC_BASE_URL.rstrip("/") + request_path
    validator = RequestValidator(TWILIO_AUTH_TOKEN)
    if not validator.validate(url, form, signature or ""):
        log.warning("bad twilio signature for %s", request_path)
        raise HTTPException(status_code=403, detail="invalid signature")


def _twiml_empty() -> Response:
    return Response(
        content='<?xml version="1.0" encoding="UTF-8"?><Response/>',
        media_type="text/xml",
    )


def _twiml_hangup(greeting: bool) -> Response:
    # GREETING_TEXT is operator-configurable: escape it, or a business
    # name like "Smith & Sons" would produce malformed TwiML.
    say = f"<Say {SAY_VOICE}>{_xml_escape(GREETING_TEXT)}</Say>" if greeting else ""
    return Response(
        content=(
            f'<?xml version="1.0" encoding="UTF-8"?><Response>{say}<Hangup/></Response>'
        ),
        media_type="text/xml",
    )


def _xml_attr(value: str) -> str:
    """Escape a value for a double-quoted XML attribute."""
    return _xml_escape(value, {'"': "&quot;"})


def _callback_url(path: str) -> str:
    """Absolute URL Twilio should call back, or "" when no public base
    URL is configured (local dev without signature checks: the
    recording still happens, only the owner callbacks cannot work)."""
    return PUBLIC_BASE_URL.rstrip("/") + path if PUBLIC_BASE_URL else ""


# Signed, expiring listen links. The token
# is HMAC-SHA256 over "<recording_sid>:<expiry>" keyed on the Twilio
# auth token — a server-side secret this service ALREADY requires
# (webhook signature validation dies without it), so no new env var
# is introduced and no existing deployment's config breaks. Rotating
# the auth token invalidates outstanding links, which is the desired
# revocation story.
VM_TOKEN_TTL_SECONDS = 48 * 3600  # 48 hours


def _vm_sign(recording_sid: str, expiry: int) -> str:
    return hmac.new(
        TWILIO_AUTH_TOKEN.encode(),
        f"{recording_sid}:{expiry}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _vm_token(recording_sid: str, expiry: int | None = None) -> str:
    exp = int(time.time()) + VM_TOKEN_TTL_SECONDS if expiry is None else expiry
    return f"{exp}.{_vm_sign(recording_sid, exp)}"


def _vm_link(recording_sid: str) -> str:
    """The listen URL texted to the owner: the old bare-/vm/{sid}
    path plus the signed token query parameter — nothing else about
    the SMS format changes. "" when no public base URL is set."""
    base = _callback_url(f"/vm/{recording_sid}")
    return f"{base}?t={_vm_token(recording_sid)}" if base else ""


def _vm_token_valid(recording_sid: str, token: str) -> bool:
    try:
        exp_text, sig = (token or "").split(".", 1)
        exp = int(exp_text)
    except (ValueError, AttributeError):
        return False
    if exp < int(time.time()):
        return False
    return hmac.compare_digest(sig, _vm_sign(recording_sid, exp))


def _twiml_voicemail(greeting: bool, prompt: str) -> Response:
    """Greeting (optional) + prompt + <Record>: the caller can say a
    few words instead of the call just ending. The recording and
    transcription results come back on their own signed callbacks;
    <Hangup/> after the recorder ends the call once the caller is
    done (silence timeout, pound key, or max length)."""
    says = f"<Say {SAY_VOICE}>{_xml_escape(GREETING_TEXT)}</Say>" if greeting else ""
    says += f"<Say {SAY_VOICE}>{_xml_escape(prompt)}</Say>"
    attrs = f'maxLength="{VOICEMAIL_MAX_SECONDS}" timeout="5" playBeep="true" '
    if TRANSCRIPTION_MODE == "groq":
        # Groq mode: Twilio's transcription stays OFF — it is
        # English-only and would double-bill. The recording-status
        # callback below drives our own Groq transcription of the
        # finished recording, so no transcribeCallback is emitted.
        attrs += 'transcribe="false"'
    else:
        attrs += 'transcribe="true"'
    recording_cb = _callback_url("/voice/recording")
    if recording_cb:
        attrs += (
            f' recordingStatusCallback="{_xml_attr(recording_cb)}"'
            ' recordingStatusCallbackEvent="completed"'
        )
    if TRANSCRIPTION_MODE != "groq":
        transcription_cb = _callback_url("/voice/transcription")
        if transcription_cb:
            attrs += f' transcribeCallback="{_xml_attr(transcription_cb)}"'
    return Response(
        content=(
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f"<Response>{says}<Record {attrs}/><Hangup/></Response>"
        ),
        media_type="text/xml",
    )


def _duration_seconds(raw: str) -> int:
    """Twilio RecordingDuration -> whole seconds (0 when missing or
    unparseable — Twilio reports sub-second recordings as 0)."""
    try:
        return max(0, int(str(raw).strip() or 0))
    except ValueError:
        return 0


def _format_duration(raw: str) -> str:
    """Twilio RecordingDuration seconds -> owner-friendly text."""
    seconds = _duration_seconds(raw)
    if seconds < 60:
        return f"{seconds} sec"
    return f"{seconds // 60} min {seconds % 60} sec"


def _num_media(form: dict[str, object]) -> int:
    try:
        return int(str(form.get("NumMedia", "0") or "0"))
    except ValueError:
        return 0


def _keyword_tokens(body: str) -> list[str]:
    """Normalise an inbound text for keyword matching:
    case-insensitive, punctuation stripped, whitespace collapsed.
    "STOP!", "stop please" and "STOP ALL" all tokenise to a STOP
    keyword plus filler — exact-match parsing missed every one."""
    return re.sub(r"[^A-Za-z0-9]+", " ", body or "").upper().split()


def _is_keyword(body: str, words: set[str]) -> bool:
    tokens = _keyword_tokens(body)
    if not tokens or tokens[0] not in words:
        return False
    # The keyword must lead; everything after it may only be filler
    # (or a repeat of a keyword, e.g. "STOP STOP").
    return all(t in _KEYWORD_FILLER or t in words for t in tokens[1:])


def _is_opt_out(body: str) -> bool:
    return _is_keyword(body, OPT_OUT_WORDS)


def _is_opt_in(body: str) -> bool:
    return _is_keyword(body, OPT_IN_WORDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = (
        asyncio.create_task(_followup_loop())
        if FOLLOWUP_ENABLED and not DORMANT
        else None
    )
    if task is not None:
        log.info("follow-up SMS enabled, delay=%ds", FOLLOWUP_DELAY_SECONDS)
    try:
        yield
    finally:
        if task is not None:
            task.cancel()


class _BodySizeLimitMiddleware:
    """Cap the TOTAL webhook body size on the wire, not just by header.

    `_check_body_size` only sees the Content-Length header; a chunked
    request has none, and its body would be buffered whole before the
    signature check ever runs — unauthenticated memory/CPU burn. This
    middleware counts the streamed bytes of POST /voice and /sms,
    answers 413 the moment the cap is crossed, and otherwise replays
    the buffered body (at most MAX_WEBHOOK_BYTES) to the app.
    """

    def __init__(self, app):  # noqa: ANN001 — raw ASGI callable
        self.app = app

    async def __call__(self, scope, receive, send):  # noqa: ANN001, ANN202
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or scope.get("path")
            not in ("/voice", "/sms", "/voice/recording", "/voice/transcription")
        ):
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > MAX_WEBHOOK_BYTES:
                await Response("payload too large", status_code=413)(
                    scope, receive, send
                )
                return
            chunks.append(chunk)
            if message["type"] == "http.disconnect" or not message.get("more_body"):
                break
        body = b"".join(chunks)
        messages = [
            {"type": "http.request", "body": body, "more_body": False},
            {"type": "http.request", "body": b"", "more_body": False},
        ]
        state = {"i": 0}

        async def replay():  # noqa: ANN202
            idx = min(state["i"], 1)
            state["i"] += 1
            return messages[idx]

        await self.app(scope, replay, send)


# docs/openapi disabled: this is a webhook-only service, there is no
# public API to document and no reason to publish its schema.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(_BodySizeLimitMiddleware)


# GET + HEAD: some monitors / load balancers probe health with HEAD,
# and this FastAPI version does not add HEAD to @app.get routes
# automatically (it answered 405 — found in adversarial round B).
@app.api_route("/", methods=["GET", "HEAD"])
async def health() -> dict[str, bool]:
    # 200 either way so the platform keeps the instance; ok=false +
    # dormant=true is the honest state until the Twilio env is set.
    return {"ok": False, "dormant": True} if DORMANT else {"ok": True}


@app.get("/health")
async def deep_health():
    """Watchdog view: is the TCPA memory reachable and is it durable?
    Booleans/labels only — no numbers, no message texts, no secrets.
    503 only when a configured store is unreachable; a non-durable
    store is reported honestly (durable=false), not hidden."""
    store_ok = _consent.ping()
    body = {
        "ok": store_ok,
        "consent_store": _consent.backend,
        "consent_durable": _consent.durable,
        "consent_store_ok": store_ok,
        "followup_enabled": FOLLOWUP_ENABLED,
        "line_type_screen": LINE_TYPE_SCREEN,
        "transcription_mode": TRANSCRIPTION_MODE,
        "dormant": DORMANT,
        "missing_config": list(MISSING_CONFIG),
    }
    if DORMANT:
        body["ok"] = False
        return body  # 200: reachable and honest, not a crash loop
    if not store_ok:
        raise HTTPException(status_code=503, detail=body)
    return body


@app.post("/voice")
async def voice(request: Request) -> Response:
    if DORMANT:
        # 503, never a friendly 200: Twilio must see a webhook ERROR,
        # not a handled call (see dormant-mode note at startup).
        raise HTTPException(status_code=503, detail="service not configured")
    _check_body_size(request)
    form = dict(await request.form())
    _verify_signature(
        "/voice",
        {k: str(v) for k, v in form.items()},
        request.headers.get("X-Twilio-Signature", ""),
    )
    caller = str(form.get("From", ""))
    call_sid = _clean_sid(str(form.get("CallSid", "")))
    tag = _hash(caller)
    log.info("incoming call sid=%s from hash=%s", call_sid, tag)

    # Twilio retry / replay of the same call webhook: process once.
    if call_sid and _already_seen(f"ca:{call_sid}"):
        log.info("duplicate voice webhook sid=%s ignored", call_sid)
        return _twiml_hangup(greeting=False)

    textback_sent = False
    # Voicemail prompt to offer at the end, or None for the plain
    # silent hangup. Set ONLY on the two approved paths:
    # the normal text-back path and the rate-limited
    # repeat path. Every skip path (spam, landline, quiet hours,
    # excluded, opted-out) returns earlier or never sets this.
    vm_prompt: str | None = None
    if _valid_phone(caller) and caller != OWNER_NUMBER and caller != TWILIO_NUMBER:
        # Spam/scam screen BEFORE the text-back claim: a robocall
        # flood must neither collect texts nor eat the daily cap
        # real clients need. StirVerstat is logged (never the number)
        # so the first weeks of real traffic show what forwarded
        # calls actually carry, before anyone tightens the rule.
        stir = str(form.get("StirVerstat", ""))
        # Diverted STIR failures are adjudicated FIRST: a call
        # forwarded from the business line fails STIR *because* it
        # was forwarded — the plain stir-failed skip would hang up
        # on real traffic. Trusted/unverifiable diversion neutralizes ONLY
        # the stir input: every number rule and the line-type
        # screen below still apply. Foreign diversion keeps a skip,
        # under its own reason so the logs show which branch fired.
        disposition = _diverted_stir_disposition(stir, _forwarded_from(form))
        # Only the anchor-matched branch is trusted.
        # "limited" (diverted-unverified) callers never reach the
        # text-back claim below: after the line-type screen they get
        # the callback-note path instead.
        limited = False
        if disposition == "diverted-foreign":
            block = "diverted-foreign"
            # Anchor-misconfiguration tripwire: a present-but-non-
            # matching ForwardedFrom on every diverted call is also
            # exactly what a WRONG FORWARDED_FROM anchor looks like
            # for this deployment — shout in the log on
            # every such call, and tell the owner once a day.
            log.warning(
                "diverted call from FOREIGN forwarding line hash=%s — if "
                "real clients are being skipped, FORWARDED_FROM is "
                "misconfigured for this deployment",
                tag,
            )
            if _claim("anchor-misconfig-alert", *LOOKUP_ALERT_LIMIT):
                await _send(
                    OWNER_NUMBER,
                    "Warning: a forwarded call arrived from a line that "
                    "does not match the configured forwarding number - "
                    "if real clients are being skipped, call forwarding "
                    "may be misconfigured (FORWARDED_FROM).",
                )
        elif disposition is not None:
            log.info(
                "text-back decision=process reason=%s stir=%s hash=%s",
                disposition,
                _clean_sid(stir)[:40] or "-",
                tag,
            )
            limited = disposition == "diverted-unverified"
            block = _caller_block_reason(caller, "")
        else:
            block = _caller_block_reason(caller, stir)
        if block is not None:
            log.info(
                "text-back decision=skip reason=%s stir=%s hash=%s",
                block,
                _clean_sid(stir)[:40] or "-",
                tag,
            )
            if _claim_many(
                [
                    (f"spam-note:{caller}", *SPAM_NOTE_LIMIT),
                    ("spam-note-global", *SPAM_NOTE_GLOBAL_DAY_LIMIT),
                ]
            ):
                await _send(
                    OWNER_NUMBER,
                    f"Missed call from {caller} - likely spam/scam "
                    f"({block}), no auto text sent.",
                )
            return _twiml_hangup(greeting=False)
        if LINE_TYPE_SCREEN and not _is_excluded(caller) and not _is_opted_out(caller):
            line = await _line_type(caller)
            if line is None or line == "unavailable":
                if _claim("lookup-alert", *LOOKUP_ALERT_LIMIT):
                    await _send(
                        OWNER_NUMBER,
                        "Twilio line-type check "
                        + (
                            "hit its daily cap (possible robocall flood) - "
                            "callers are processed without line-type "
                            "screening until the window rolls."
                            if line == "unavailable"
                            else "is unavailable - callers are screened by the "
                            "free rules only until it recovers."
                        ),
                    )
                if line is None and not LINE_TYPE_FAIL_OPEN:
                    log.info(
                        "text-back decision=skip reason=lookup-down hash=%s",
                        tag,
                    )
                    return _twiml_hangup(greeting=False)
                # Cap exhausted, or an outage with
                # fail-open — the call already passed the STIR /
                # diverted screen, so it is PROCESSED without the
                # line-type screen (text-back and recording caps
                # still bound the cost) instead of being refused.
                log.info(
                    "text-back decision=process reason=lookup-unavailable hash=%s",
                    tag,
                )
            elif line != "mobile":
                callback = line in _LINE_CALLBACK
                log.info(
                    "text-back decision=skip reason=line-%s stir=%s hash=%s",
                    line,
                    _clean_sid(stir)[:40] or "-",
                    tag,
                )
                limits = (
                    (
                        (f"callback-note:{caller}", *CALLBACK_NOTE_LIMIT),
                        ("callback-note-global", *CALLBACK_NOTE_GLOBAL_DAY_LIMIT),
                    )
                    if callback
                    else (
                        (f"spam-note:{caller}", *SPAM_NOTE_LIMIT),
                        ("spam-note-global", *SPAM_NOTE_GLOBAL_DAY_LIMIT),
                    )
                )
                if _claim_many(list(limits)):
                    await _send(
                        OWNER_NUMBER,
                        f"Missed call from {caller} - {line} line, no auto "
                        + (
                            "text possible. Please call back."
                            if callback
                            else "text sent (likely spam/call center)."
                        ),
                    )
                return _twiml_hangup(greeting=False)
        if limited:
            # LIMITED path: a diverted STIR failure
            # with no verifiable forwarding source. Even with a
            # mobile line-type verdict the caller gets NO text-back
            # and NO recorder — only the owner callback note, on the
            # same budget as the landline/unknown bucket, so the lead
            # is not lost but nothing is spent on an unproven caller.
            log.info("text-back decision=skip reason=diverted-unverified hash=%s", tag)
            if (
                not _is_excluded(caller)
                and not _is_opted_out(caller)
                and _claim_many(
                    [
                        (f"callback-note:{caller}", *CALLBACK_NOTE_LIMIT),
                        ("callback-note-global", *CALLBACK_NOTE_GLOBAL_DAY_LIMIT),
                    ]
                )
            ):
                await _send(
                    OWNER_NUMBER,
                    f"Missed call from {caller} - forwarded call "
                    f"could not be verified, no auto text sent. "
                    f"Please call back.",
                )
            return _twiml_hangup(greeting=False)
        if _in_quiet_hours() and not _is_excluded(caller):
            # Night: never auto-text the caller (a 2 a.m. text to a
            # spoofed number is a spam report waiting to happen), but
            # the lead is not lost — the owner gets the number, and
            # the caller's morning text-back slot stays unspent.
            log.info("text-back decision=skip reason=quiet-hours hash=%s", tag)
            if _claim_many(
                [
                    (f"night-note:{caller}", *NIGHT_NOTE_LIMIT),
                    ("night-note-global", *NIGHT_NOTE_GLOBAL_DAY_LIMIT),
                ]
            ):
                await _send(
                    OWNER_NUMBER,
                    f"Missed call from {caller} during quiet hours - "
                    f"no auto text sent. Please call back in the morning.",
                )
            # Instead of a silent hangup, offer
            # the voicemail recorder — no SMS is sent at night, so
            # the TCPA concern does not apply, and a night caller
            # with an emergency job can leave a message. The standard
            # prompt wording is reused as-is; recording caps
            # apply at night too. An opted-out caller keeps the
            # silent hangup.
            if not _is_opted_out(caller):
                night_prompt = await _voicemail_offer(caller, VOICEMAIL_PROMPT, tag)
                if night_prompt is not None:
                    _remember_caller(call_sid, caller)
                    return _twiml_voicemail(greeting=False, prompt=night_prompt)
            return _twiml_hangup(greeting=False)
        if _is_excluded(caller):
            # Exclusion list: the owner's own circle (family,
            # friends) — never text them the business text-back.
            # This check runs BEFORE the text-back
            # claim, so an excluded caller no longer consumes a slot
            # of the 50/day global cap; only their own per-caller
            # note budget is claimed (repeat calls stay silent for
            # the owner too). The owner still gets the note, so the
            # missed call itself is never lost.
            log.info("text-back decision=skip reason=excluded hash=%s", tag)
            if _claim_many(
                [
                    (f"textback:{caller}", *TEXT_BACK_LIMIT),
                    (f"textback-day:{caller}", *TEXT_BACK_DAY_LIMIT),
                ]
            ):
                await _send(
                    OWNER_NUMBER,
                    f"Missed call from {caller} - no text-back sent "
                    f"(number is on the exclusion list).",
                )
            return _twiml_hangup(greeting=False)
        if _claim_text_back(caller):
            if _is_opted_out(caller):
                # Opted-out caller: do not even attempt the send
                # (Twilio would refuse it with error 21610 anyway).
                # The owner still gets the could-not-deliver note
                # below, so the missed call itself is never lost.
                log.info("text-back decision=skip reason=optout hash=%s", tag)
            else:
                textback_sent = await _send(caller, TEXT_BACK)
                # A screened-in caller may also SAY a few words: the
                # recorder is offered whether or not the text-back
                # itself landed (a carrier-blocked number can still
                # leave the owner a voice message) — subject to the
                # recording caps.
                vm_prompt = await _voicemail_offer(caller, VOICEMAIL_PROMPT, tag)
            if textback_sent:
                note = f"Missed call from {caller} - auto text-back sent."
            else:
                # e.g. landline caller: Twilio cannot deliver SMS to it.
                # The owner must still learn about the missed call.
                note = (
                    f"Missed call from {caller} - auto text-back could NOT "
                    f"be delivered (landline or carrier block). Please call back."
                )
            await _send(OWNER_NUMBER, note)
            if textback_sent and FOLLOWUP_ENABLED:
                _arm_followup(caller)
            log.info("text-back processed for hash=%s delivered=%s", tag, textback_sent)
        else:
            log.info("text-back rate-limited for hash=%s", tag)
            if _global_textback_cap_reached() and _claim("cap-alert", *CAP_ALERT_LIMIT):
                # The cap is a cost brake, not a silent failure: the
                # owner hears about it the day it bites (once), so a
                # flood — or a genuinely busy day — is a decision,
                # not a surprise on the Twilio bill.
                await _send(
                    OWNER_NUMBER,
                    f"Missed-call text-back daily cap "
                    f"({GLOBAL_TEXTBACK_DAY_LIMIT}) reached - auto texts "
                    f"are paused until the window rolls. Check for a "
                    f"robocall flood or raise GLOBAL_TEXTBACK_DAY_LIMIT.",
                )
            # Repeat caller: no second text-back, but they may still
            # leave a voice message — unless they are opted out (they
            # keep the silent hangup; excluded callers returned
            # earlier and never reach this branch). Recording caps
            # apply here too.
            if not _is_opted_out(caller):
                vm_prompt = await _voicemail_offer(caller, VOICEMAIL_AGAIN_PROMPT, tag)

    if vm_prompt is not None:
        # The recording's callbacks will carry this CallSid but not
        # the caller's number — remember whose call this is so the
        # owner's voicemail SMS can name the caller.
        _remember_caller(call_sid, caller)
        return _twiml_voicemail(
            greeting=textback_sent and VOICE_GREETING, prompt=vm_prompt
        )
    return _twiml_hangup(greeting=textback_sent and VOICE_GREETING)


async def _handle_owner_message(text: str) -> None:
    """Owner texting the Twilio number: '+1<number> <message>' is routed
    to that customer; anything else is logged and dropped (documented in
    the README — the recommended path is replying from his own line)."""
    consent_m = re.match(
        r"(?i)CONSENT\s+(\+[0-9]{7,15})\s+(.+)$", text.strip(), re.DOTALL
    )
    if consent_m:
        # Owner records a REAL prior express written consent he holds
        # (web form, signed estimate, ...): "CONSENT +1... <source>".
        # The source text is the evidence pointer; without it (regex
        # requires it) nothing is stored. STOP still wins: an opted-out
        # number is refused until the person texts START.
        target = consent_m.group(1)
        source = " ".join(consent_m.group(2).split())[:300]
        stored = _valid_phone(target) and _consent.record_consent(
            target, FOLLOWUP_SCOPE, source=f"owner-recorded: {source}"
        )
        log.info("owner consent record hash=%s stored=%s", _hash(target), bool(stored))
        await _send(
            OWNER_NUMBER,
            f"Consent for {target} "
            + ("recorded." if stored else "NOT recorded (opted out or bad number)."),
        )
        return
    m = OWNER_ROUTE_RE.match(text.strip())
    if not m:
        log.info("owner sms without '+number message' format — dropped")
        return
    target, msg = m.group(1), m.group(2).strip()
    if not _valid_phone(target) or target in (OWNER_NUMBER, TWILIO_NUMBER) or not msg:
        log.info("owner sms with unusable target — dropped")
        return
    if _is_opted_out(target):
        # The owner route must not send straight past a
        # STOP — refuse, and tell
        # the owner why (one note per command he himself sent, so no
        # extra bounding is needed).
        log.info("owner reply refused reason=optout hash=%s", _hash(target))
        await _send(
            OWNER_NUMBER,
            f"Not sent: {target} has opted out (STOP). They must text "
            f"START before they can be messaged through this service.",
        )
        return
    _cancel_followup(target)
    ok = await _send(target, msg)
    log.info("owner reply routed to hash=%s delivered=%s", _hash(target), ok)


@app.post("/sms")
async def sms(request: Request) -> Response:
    if DORMANT:
        # 503, never a friendly 200: Twilio must see a webhook ERROR,
        # not a handled call (see dormant-mode note at startup).
        raise HTTPException(status_code=503, detail="service not configured")
    _check_body_size(request)
    form = dict(await request.form())
    _verify_signature(
        "/sms",
        {k: str(v) for k, v in form.items()},
        request.headers.get("X-Twilio-Signature", ""),
    )
    sender = str(form.get("From", ""))
    raw_body = str(form.get("Body", ""))
    body = raw_body[:MAX_FORWARD_LEN]
    msg_sid = _clean_sid(str(form.get("MessageSid", "")))
    log.info(
        "incoming sms sid=%s from hash=%s len=%d", msg_sid, _hash(sender), len(raw_body)
    )

    # Twilio retry / replay of the same message webhook: process once.
    if msg_sid and _already_seen(f"sm:{msg_sid}"):
        log.info("duplicate sms webhook sid=%s ignored", msg_sid)
        return _twiml_empty()

    if sender == OWNER_NUMBER:
        await _handle_owner_message(raw_body)
        return _twiml_empty()

    if sender == TWILIO_NUMBER:
        # Our own number "texting" us can only be a self-delivery or a
        # spoof; forwarding/acking it would loop sends to ourselves.
        log.warning("sms from own Twilio number ignored")
        return _twiml_empty()

    if _valid_phone(sender):
        # Any reply from the caller cancels a pending follow-up.
        _cancel_followup(sender)
        # Sticky opt-out / opt-in: a STOP-family keyword suppresses
        # ALL further sends to this number (starting with the ack
        # decision below); a START-family keyword re-enables them.
        if _is_opt_out(raw_body):
            _record_opt_out(sender)
        elif _is_opt_in(raw_body):
            _record_opt_in(sender)
        text = body
        if not text.strip() and _num_media(form) > 0:
            text = MEDIA_NOTE
        else:
            # One flat line: a client body must not be able to fake a
            # second "SMS from ..." line inside the owner's message.
            text = " ".join(text.split())
        if text.strip() and not _claim_many(
            [
                (f"forward:{sender}", *FORWARD_LIMIT),
                ("forward-global", *FORWARD_GLOBAL_DAY_LIMIT),
            ]
        ):
            # Texting robot: STOP/START above is already recorded,
            # but no more paid forwards or acks until the window
            # rolls. Logged, so the flood is auditable afterwards.
            log.warning("inbound sms flood cap hit for hash=%s", _hash(sender))
            text = ""
        if text.strip():
            forwarded = await _send(OWNER_NUMBER, f"SMS from {sender}: {text}")
            if not forwarded:
                # Never promise the caller a reply the owner will
                # never see. The failure itself is already logged.
                log.error(
                    "forward to owner failed for hash=%s — ack suppressed",
                    _hash(sender),
                )
            elif _is_opted_out(sender):
                log.info("opt-out in effect for hash=%s — no ack", _hash(sender))
            elif _claim_many(
                [(f"ack:{sender}", *ACK_LIMIT), ("ack-global", *ACK_GLOBAL_DAY_LIMIT)]
            ):
                await _send(sender, CALLER_ACK)

    return _twiml_empty()


# --- Voicemail callbacks and listen proxy --------------------------------
# The <Record> in _twiml_voicemail reports back on two signed
# callbacks. The owner-facing listen link points at THIS service, not
# at Twilio: Twilio's media URLs require account auth, so the proxy
# below fetches the audio server-side with the configured credentials
# and streams it back. The link carries a signed, expiring token
# — the recording SID alone opens nothing.

_RECORDING_SID_RE = re.compile(r"^RE[0-9a-f]{32}$")


@app.post("/voice/recording")
async def voice_recording(request: Request) -> Response:
    """RecordingStatusCallback (status=completed): text the owner the
    caller, the duration and the listen link — exactly once per
    recording, however often Twilio retries the callback."""
    if DORMANT:
        raise HTTPException(status_code=503, detail="service not configured")
    _check_body_size(request)
    form = dict(await request.form())
    _verify_signature(
        "/voice/recording",
        {k: str(v) for k, v in form.items()},
        request.headers.get("X-Twilio-Signature", ""),
    )
    rec_sid = _clean_sid(str(form.get("RecordingSid", "")))
    status = str(form.get("RecordingStatus", ""))
    caller = str(form.get("From", ""))
    if not _valid_phone(caller):
        # The recording-status callback has no From param: resolve
        # the caller from the CallSid remembered at /voice time.
        # "" (restart / expiry) just falls back to "unknown caller".
        caller = _recall_caller(_clean_sid(str(form.get("CallSid", ""))))
    if status != "completed" or not _RECORDING_SID_RE.match(rec_sid):
        log.info(
            "recording callback ignored status=%s sid=%s",
            status or "-",
            rec_sid or "-",
        )
        return _twiml_empty()
    if _already_seen(f"rec:{rec_sid}"):
        log.info("duplicate recording callback sid=%s ignored", rec_sid)
        return _twiml_empty()
    duration = _format_duration(str(form.get("RecordingDuration", "")))
    link = _vm_link(rec_sid)
    who = caller if _valid_phone(caller) else "unknown caller"
    log.info(
        "voicemail recorded hash=%s duration=%s sid=%s",
        _hash(caller),
        duration,
        rec_sid,
    )
    if _claim_many(
        [
            (f"vm-note:{caller or rec_sid}", *VM_NOTE_LIMIT),
            ("vm-note-global", *VM_NOTE_GLOBAL_DAY_LIMIT),
        ]
    ):
        await _send(
            OWNER_NUMBER,
            f"Voicemail from {who} ({duration}) - listen: {link}",
        )
    else:
        log.info("voicemail note capped for hash=%s", _hash(caller))
    if TRANSCRIPTION_MODE == "groq":
        # Twilio's transcription is off on <Record> in this mode:
        # transcribe the finished recording ourselves, off the
        # request path (the listen link above is already out).
        _launch_groq_flow(
            rec_sid, caller, _duration_seconds(str(form.get("RecordingDuration", "")))
        )
    return _twiml_empty()


def _claim_transcript_note(caller: str, rec_sid: str) -> bool:
    """The per-caller + global caps every transcript-related owner
    note (transcript or failure note) is claimed under — one such
    note per voicemail, whichever engine produced it."""
    return _claim_many(
        [
            (f"tr-note:{caller or rec_sid}", *VM_NOTE_LIMIT),
            ("vm-note-global", *VM_NOTE_GLOBAL_DAY_LIMIT),
        ]
    )


async def _send_transcript_note(caller: str, rec_sid: str, text: str) -> None:
    """Text the owner one voicemail transcript: one flat line (a
    transcript must not fake extra structure inside the owner's
    message), capped at TRANSCRIPT_SMS_CHARS, with the listen link.
    Shared by the Twilio transcription callback and the Groq flow
    so both engines produce the identical SMS."""
    text = " ".join(text.split())
    if len(text) > TRANSCRIPT_SMS_CHARS:
        text = text[:TRANSCRIPT_SMS_CHARS].rstrip() + "..."
    link = _vm_link(rec_sid) if _RECORDING_SID_RE.match(rec_sid) else ""
    body = f"Voicemail transcript: {text}"
    if link:
        body += f" - listen: {link}"
    if _claim_transcript_note(caller, rec_sid):
        await _send(OWNER_NUMBER, body)
    else:
        log.info("transcript note capped for hash=%s", _hash(caller))


# --- API transcription (TRANSCRIPTION_MODE == "groq") ----------------------
# The recording itself is capped at VOICEMAIL_MAX_SECONDS, so the
# audio we ship to the STT host is bounded by construction. The
# host is STT_BASE_URL (Groq by default). The flow runs as
# a background task off the recording callback: Twilio is never kept
# waiting on a second vendor, and a transcription failure can never
# lose the voicemail — the listen-link SMS is already out and the
# owner gets a short failure note instead.

_groq_tasks: set[asyncio.Task] = set()


def _launch_groq_flow(rec_sid: str, caller: str, duration_seconds: int) -> None:
    task = asyncio.create_task(
        _groq_transcription_flow(rec_sid, caller, duration_seconds)
    )
    _groq_tasks.add(task)
    task.add_done_callback(_groq_tasks.discard)


def _groq_attempt(audio: bytes) -> tuple[tuple[str, str] | None, bool]:
    """One STT API call (Groq by default; any OpenAI-compatible host
    via STT_BASE_URL). Returns ((text, language), _) on success,
    (None, True) on a TRANSIENT failure worth one retry (transport
    error, 429, 5xx), (None, False) on a permanent one (bad key,
    rejected audio, unparseable or empty result). Never raises; the
    API key is never logged."""
    try:
        with httpx.Client(timeout=GROQ_HTTP_TIMEOUT) as http:
            resp = http.post(
                f"{STT_BASE_URL}/audio/transcriptions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                files={"file": ("recording.mp3", audio, "audio/mpeg")},
                # No language parameter on purpose: the model
                # auto-detects — that is the whole point of the mode.
                # verbose_json (not plain json) because only it
                # carries the detected "language" field we log.
                data={"model": STT_MODEL, "response_format": "verbose_json"},
            )
    except httpx.HTTPError:
        log.warning("groq transcription transport error")
        return None, True
    if resp.status_code != 200:
        log.warning("groq transcription http status=%d", resp.status_code)
        return None, resp.status_code == 429 or resp.status_code >= 500
    try:
        payload = resp.json()
    except ValueError:
        log.warning("groq transcription unparseable response")
        return None, False
    text = " ".join(str(payload.get("text", "")).split())
    if not text:
        log.warning("groq transcription empty result")
        return None, False
    return (text, str(payload.get("language", "") or "")), False


def _groq_transcribe(audio: bytes) -> tuple[str, str] | None:
    """(text, language) or None: one retry on a transient failure,
    then give up — the caller turns None into the failure note."""
    result, retryable = _groq_attempt(audio)
    if result is None and retryable:
        log.info("groq transcription retrying after transient failure")
        result, _ = _groq_attempt(audio)
    return result


async def _groq_transcription_flow(
    rec_sid: str, caller: str, duration_seconds: int
) -> None:
    """Fetch the finished recording from Twilio, transcribe it via
    the STT host (STT_BASE_URL), and text the owner the transcript
    through the same note flow as Twilio's own transcription. Any
    failure lands in the failure note below — never in a lost
    voicemail."""
    if duration_seconds < 1:
        # Whisper-family models invent text on silent or hang-up
        # clips: a sub-second
        # recording holds nothing to transcribe, so the API is not
        # called at all. The listen-link SMS is already out; no
        # transcript note follows it.
        log.info(
            "groq transcription skipped duration=%ds hash=%s sid=%s",
            duration_seconds,
            _hash(caller),
            rec_sid,
        )
        return
    log.info(
        "groq transcription start duration=%ds hash=%s sid=%s",
        duration_seconds,
        _hash(caller),
        rec_sid,
    )
    result: tuple[str, str] | None = None
    try:
        fetched = await asyncio.to_thread(_fetch_recording_media, rec_sid)
    except Exception:
        log.exception("groq flow: recording fetch failed sid=%s", rec_sid)
        fetched = None
    if fetched is not None:
        result = await asyncio.to_thread(_groq_transcribe, fetched[0])
    if result is None:
        log.info(
            "groq transcription failed duration=%ds hash=%s sid=%s",
            duration_seconds,
            _hash(caller),
            rec_sid,
        )
        who = caller if _valid_phone(caller) else "unknown caller"
        link = _vm_link(rec_sid)
        body = f"Voicemail transcript unavailable for {who}"
        if link:
            body += f" - listen: {link}"
        if _claim_transcript_note(caller, rec_sid):
            await _send(OWNER_NUMBER, body)
        else:
            log.info("transcript note capped for hash=%s", _hash(caller))
        return
    text, language = result
    log.info(
        "voicemail transcript mode=groq lang=%s duration=%ds hash=%s len=%d",
        language or "-",
        duration_seconds,
        _hash(caller),
        len(text),
    )
    await _send_transcript_note(caller, rec_sid, text)


@app.post("/voice/transcription")
async def voice_transcription(request: Request) -> Response:
    """TranscribeCallback: text the owner the transcript. A failed or
    empty transcription sends nothing — the recording link already
    went out on the recording callback."""
    if DORMANT:
        raise HTTPException(status_code=503, detail="service not configured")
    _check_body_size(request)
    form = dict(await request.form())
    _verify_signature(
        "/voice/transcription",
        {k: str(v) for k, v in form.items()},
        request.headers.get("X-Twilio-Signature", ""),
    )
    rec_sid = _clean_sid(str(form.get("RecordingSid", "")))
    tr_sid = _clean_sid(str(form.get("TranscriptionSid", "")))
    status = str(form.get("TranscriptionStatus", ""))
    # One flat line, like forwarded SMS bodies: a transcript must not
    # fake extra structure inside the owner's message.
    text = " ".join(str(form.get("TranscriptionText", "")).split())
    if status != "completed" or not text:
        log.info(
            "transcription callback no-text status=%s sid=%s",
            status or "-",
            rec_sid or "-",
        )
        return _twiml_empty()
    dedup = tr_sid or rec_sid
    if dedup and _already_seen(f"tr:{dedup}"):
        log.info("duplicate transcription callback sid=%s ignored", dedup)
        return _twiml_empty()
    caller = str(form.get("From", ""))
    if not _valid_phone(caller):
        # Same gap as the recording callback: no From param, so use
        # the CallSid remembered at /voice time ("" = unknown).
        caller = _recall_caller(_clean_sid(str(form.get("CallSid", ""))))
    log.info("voicemail transcript hash=%s len=%d", _hash(caller), len(text))
    await _send_transcript_note(caller, rec_sid, text)
    return _twiml_empty()


def _fetch_recording_media(recording_sid: str) -> tuple[bytes, str] | None:
    """Download one recording from Twilio with the account credentials
    (the .mp3 rendition). None = Twilio has no such recording (404);
    raises on any other failure — the endpoint turns that into a 502.
    httpx strips the Authorization header when the redirect crosses to
    Twilio's media host, so the credentials never leak to the CDN."""
    url = (
        "https://api.twilio.com/2010-04-01/Accounts/"
        f"{TWILIO_ACCOUNT_SID}/Recordings/{recording_sid}.mp3"
    )
    with httpx.Client(timeout=TWILIO_HTTP_TIMEOUT, follow_redirects=True) as http:
        resp = http.get(url, auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN))
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.content, resp.headers.get("content-type") or "audio/mpeg"


@app.get("/vm/{recording_sid}")
async def voicemail_media(recording_sid: str, request: Request) -> Response:
    """Listen proxy for the link in the owner's voicemail SMS: tap and
    hear the message, no login. The link must carry a valid,
    unexpired signed token — the SID alone is no
    longer a credential, so a forwarded or leaked old-style link is
    worthless. Single-range requests are honored from the in-memory
    body (a voicemail is at most ~2 minutes of audio) so phone
    players that demand ranges still play."""
    if DORMANT:
        raise HTTPException(status_code=503, detail="service not configured")
    if not _RECORDING_SID_RE.match(recording_sid):
        raise HTTPException(status_code=404, detail="not found")
    if not _vm_token_valid(recording_sid, request.query_params.get("t", "")):
        log.warning("vm link rejected (bad/expired token) sid=%s", recording_sid)
        raise HTTPException(status_code=403, detail="link expired or invalid")
    try:
        fetched = await asyncio.to_thread(_fetch_recording_media, recording_sid)
    except Exception:
        log.exception("recording fetch failed sid=%s", recording_sid)
        raise HTTPException(status_code=502, detail="recording unavailable") from None
    if fetched is None:
        raise HTTPException(status_code=404, detail="not found")
    content, content_type = fetched
    total = len(content)
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
    range_header = request.headers.get("range", "").strip()
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header) if range_header else None
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else total - 1
        else:  # suffix range: last N bytes
            start = max(0, total - int(m.group(2)))
            end = total - 1
        end = min(end, total - 1)
        if start >= total or start > end:
            return Response(
                status_code=416, headers={"Content-Range": f"bytes */{total}"}
            )
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        return Response(
            content=content[start : end + 1],
            status_code=206,
            media_type=content_type,
            headers=headers,
        )
    return Response(content=content, media_type=content_type, headers=headers)
