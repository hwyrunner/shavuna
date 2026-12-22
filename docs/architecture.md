# Architecture (single-tenant)

This document describes the public, single-tenant version of
Shavuna: one business, one deployment, one Twilio number. It is a
technical overview of the code in this repository — nothing more.

## Components

| Component | Role |
|---|---|
| `main.py` | The whole service: a single FastAPI application exposing the Twilio voice/SMS webhooks, the voicemail recording and transcription callbacks, the signed voicemail listen link, and `/health`. All business-specific text is built from environment variables (business profile), not from code. |
| `consent.py` | Consent and opt-out store: per-number opt-out state (STOP/START handling) and consent records, with pluggable storage backends (below). |
| `data_admin.py` | Operator CLI for exporting or deleting one customer's consent-store data. Command-line only; it is not an HTTP route. |
| Twilio | Telephony provider: hosts the number missed calls are forwarded to, delivers the voice/SMS webhooks, sends the SMS, records voicemail, and (optionally) reports the caller's line type via Lookup. |
| Speech-to-text host (optional) | Any OpenAI-compatible host serving whisper-large-v3; transcribes voicemail recordings when an API key is configured. Without it, Twilio's built-in transcription is used. |
| Postgres (required for production) | Durable storage for the consent store when `DATABASE_URL` is set. Required for production (durable consent); without it the service falls back to in-memory storage and consent records are lost on restart. |

## Call, SMS, and voicemail flow

1. **Missed call.** The owner's main line forwards an unanswered
   call to the Twilio number. Twilio sends `POST /voice` to the
   service. The service validates the Twilio signature, applies its
   screens in order (exclusions, opt-out state, quiet hours,
   line type, per-caller and global rate limits), and — for a
   caller who passes — sends the text-back SMS with the business
   profile text and notifies the owner. A short spoken greeting may
   be played before the call ends.
2. **Caller reply.** The caller replies to the text-back SMS.
   Twilio sends `POST /sms`; the service forwards the reply to the
   owner's mobile. The owner can also reply through the service by
   texting `+1<customer number> <message>` to the Twilio number.
   Opt-out keywords (STOP and the other FCC keywords) are recorded
   in the consent store instead of being acknowledged, and suppress
   all further sends to that number until START.
3. **Voicemail.** A caller who passes the screens can leave a voice
   message (`<Record>` in the TwiML response). Twilio posts the
   recording to `POST /voice/recording` and the transcription to
   `POST /voice/transcription`; when an external speech-to-text
   host is configured, the service fetches the recording and
   transcribes it there instead. The owner receives an SMS with a
   signed, expiring (48 h) listen link (`GET /vm/{recording_sid}`)
   plus the transcript.
4. **Follow-up (optional, off by default).** If enabled, one
   follow-up SMS is queued for the next day when a caller never
   replies; any reply cancels it.

All webhooks are idempotent: Twilio retries and replays are
deduplicated by CallSid / MessageSid, and a failed send never turns
into a webhook `500` that would make Twilio retry and duplicate.

## Where data lives

- **Consent / opt-out store** (`consent.py`), per phone number:
  opt-out state and consent records. Backends, in priority order:
  Postgres via `DATABASE_URL` (durable, survives restarts),
  SQLite via `CONSENT_DB_PATH`, otherwise in-process memory
  (forgotten on restart — the service can be configured with
  `REQUIRE_DURABLE_CONSENT=1` to refuse that configuration).
- **In-process memory only:** rate-limit counters, webhook
  deduplication, and other short-lived runtime state. These reset
  on restart and are not shared between instances, so the service
  is run as a single instance.
- **At the providers:** call, message, and recording metadata and
  the voicemail audio itself live in the operator's Twilio account;
  recordings sent for transcription are processed by the configured
  speech-to-text host.
- **Logs:** phone numbers appear only as SHA-256 hashes; message
  bodies are never logged.

## Configuration

Everything is configured through environment variables; see
[`.env.example`](../.env.example) for the complete list and the
README's Configuration table for the required ones.
