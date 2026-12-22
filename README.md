![Shavuna — missed-call text-back for small businesses](assets/banner.png)

# Shavuna

**Missed call → instant SMS to the caller + the voicemail transcript to your phone.** Don't lose customers to a missed call while you're on a ladder.

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.12-blue.svg)
![Tests](https://img.shields.io/badge/tests-334%20passing-green.svg)
[![CI](https://github.com/hwyrunner/shavuna/actions/workflows/ci.yml/badge.svg)](https://github.com/hwyrunner/shavuna/actions/workflows/ci.yml)
[![CodeQL](https://github.com/hwyrunner/shavuna/actions/workflows/codeql.yml/badge.svg)](https://github.com/hwyrunner/shavuna/actions/workflows/codeql.yml)
![Lint: ruff](https://img.shields.io/badge/lint-ruff-blue.svg)

## 📞 Live demo

**Call the demo line +1 (833) 419-1250 and let it ring out** — nobody picks up; that unanswered call is exactly what triggers the text-back, which arrives on your phone seconds later. That number is a live demo line running this service with a fictional demo business profile.

Honest demo caveats, all enforced by the code itself:

- **Quiet hours (default 22:00–07:00, business timezone):** no
  text-back is sent at night — you will be offered the voicemail
  recorder instead. Call again in the morning to see the text-back.
- **Line-type screen:** the text-back goes to mobile numbers.
  VoIP callers are screened out as likely spam (the demo "owner"
  is told no text was sent); landline and unknown-type callers
  get no text either — the "owner" gets a "please call back"
  note instead. If the line-type lookup itself is unavailable
  or its daily cap is reached, calls are processed without the
  screen.
- **US numbers only:** callers from non-US numbers are not texted.
- **Daily cap:** the demo line has a global daily text-back cap
  (default 50/day) as a cost ceiling; if it is exhausted, the demo
  stops texting back until the next day. Per-caller limits also
  apply (1 text-back per 6 hours, max 2/day), so repeated test
  calls from the same number will not each get a text.

## Example conversation (mock)

> **This is an illustrative example, not a real screenshot or a real
> conversation.** The business, the customer, and every message below
> are fictional; the only real number shown is the public demo line.

```text
Caller            calls the business line — no answer, the call is
                  forwarded to the demo line +1 (833) 419-1250

Shavuna (SMS)  -> Hi, you just called Demo Handyman Co. Sorry we
                  missed you — this is Sam. We do TV mounting
                  $149, furniture assembly from $59 and picture
                  hanging $85/hr. Reply here and I'll get right
                  back to you.

Caller (SMS)   -> Hi! Can you mount a 65" TV tomorrow morning?

Shavuna        -> forwards the reply to the owner's mobile; the
                  owner answers from his own phone and books the job

Or, if the caller leaves a voicemail instead of replying:

Shavuna (SMS)  -> to the owner: "Voicemail from your caller —
                  listen: <signed link, expires in 48 h>
                  Transcript: 'Hi, this is Alex, please call me
                  back about mounting a TV on Saturday.'"
```

## What it is

When a call to your business number goes unanswered, Shavuna
**automatically texts the caller back** with your services and prices,
**forwards their reply to your personal mobile**, and lets you answer
them right from your phone. If the caller leaves a voicemail, you get
an SMS with a signed listen link **and the transcript**. One small
Python service, one Twilio number, no CRM, no app for the customer
to install.

Built for solo operators and small crews — handymen, plumbers,
electricians, cleaners, movers — anyone whose phone IS the business.

## How it works

| Feature | Trigger | What happens |
|---|---|---|
| Missed-call text-back | A call to your line goes unanswered and is forwarded to your Twilio number | The service answers, plays a short greeting ("…we're texting you right now"), hangs up, and SMSes the caller your services and prices |
| Reply forwarding | The caller replies to the text-back | The reply lands on your personal mobile; you answer from your phone and book the job |
| Voicemail + transcript | The caller chooses to leave a message (or calls during quiet hours) | You get an SMS with a signed, expiring listen link (48 h) plus the transcript — language auto-detected, 50+ languages via whisper-large-v3 |
| Landline safety net | The caller's number can't receive SMS | No text is attempted; you still get the missed-call alert marked "please call back". A missed call is never silently lost |
| Night mode | A call arrives during quiet hours (default 22:00–07:00) | No text at night; the caller is offered the voicemail recorder instead of a silent hangup |

Every behaviour below is covered by an automated test:

- **Profile-driven texts** — business name, your name, services and
  prices come from environment variables. Your business, your words;
  no code edits. Full per-message overrides if you want them.
- **Twilio signature validation** on every webhook; forged requests
  get `403` and send nothing. API docs endpoints disabled.
- **Idempotent webhooks** — Twilio retries and replays are
  deduplicated by CallSid / MessageSid, so nobody gets two texts.
- **Failure-proof sends** — a Twilio error never turns into a webhook
  `500` (which would make Twilio retry and duplicate); the owner is
  notified about the missed call either way.
- **Anti-spam / anti-abuse limits** — per caller: 1 text-back per
  6 hours, max 2/day; acknowledgements max 2/hour; plus a global
  daily text-back cap (default 50) as a cost ceiling.
- **Voicemail caps** — recordings are capped (default 3 per
  caller/day, 30/day total) so a troll can't drain your Twilio
  balance on voicemail minutes. Transcription defaults to Twilio
  (English only) or whisper-large-v3 at an OpenAI-compatible host
  with `GROQ_API_KEY` set — the host is interchangeable via
  `STT_BASE_URL` / `STT_MODEL` (same model weights on Groq, Together
  and DeepInfra).
- **Quiet hours** (default 22:00–07:00) — no texts at night.
  Follow-ups additionally respect the *recipient's* local quiet
  hours, judged in their timezone.
- **Line-type screen** (Twilio Lookup, default ON) — landlines and
  office VoIP are detected *up front*, before any text is attempted:
  they get no SMS, you get a "please call back" note. VoIP call
  centers are screened as spam.
- **TCPA consent & opt-out** — STOP (and the other FCC opt-out
  keywords) is forwarded to you but never gets an acknowledgement
  text back, cancels follow-ups, and suppresses all further sends
  to that number until the customer opts back in with START.
  Opt-outs and consent records live in Postgres (`DATABASE_URL`)
  and survive restarts.
- **Low-balance alert** — the Twilio balance is checked once a day;
  below $3 you get one alert SMS a day until you top up, instead of
  the service dying silently at $0.
- **MMS doesn't get lost** — a photo with no text is forwarded to
  you as "[customer sent a photo/media attachment]".
- **Optional follow-up** — one polite follow-up SMS a day later if
  the caller never replied. **Off by default** (`FOLLOWUP_ENABLED=1`
  to enable); any reply cancels it.
- **Privacy-conscious logging** — phone numbers appear in logs only
  as SHA-256 hashes; message bodies are never logged.
- **Safe configuration** — dangerous misconfigurations make the
  service refuse to start instead of failing on the first real
  call; with the Twilio configuration missing, it instead starts
  in a dormant mode (webhooks return `503` and no SMS is sent).
  Nonsense values (e.g. a negative daily cap) are clamped with a
  warning.

## Why not DIY?

| | Shavuna | DIY Twilio script | Answering service |
|---|---|---|---|
| Time to live | Typically around 30 minutes of setup steps, plus A2P 10DLC approval (a few hours to a few days) before texts deliver | Days of edge cases | Days of onboarding |
| Cost | You pay only the provider fees (see Cost below), self-hosted | Same provider fees | Typically around $100+/mo, often per-minute |
| Missed-call edge cases (retries, duplicates, landlines, night calls, STOP) | Handled and tested | You discover them in production | Handled, but by a stranger |
| Voicemail transcript in your caller's language | whisper-large-v3, 50+ languages | Extra project | Varies |
| Your data & customer list | Yours — runs on your accounts | Yours | Their system |

## Architecture

```mermaid
flowchart LR
    A[Caller] -->|calls your business line| B[Your carrier]
    B -->|no answer / busy / unreachable<br/>conditional forwarding *61 / *62 / *67| C[Twilio number]
    C -->|POST /voice| D[Shavuna service]
    D -->|text-back SMS| A
    A -->|replies by SMS| C
    C -->|POST /sms| D
    D -->|forwards reply| E[Owner mobile]
    A -->|leaves voicemail| D
    D -->|audio| F[STT: whisper-large-v3]
    F -->|transcript| D
    D -->|SMS: listen link + transcript| E
```

Your main line forwards unanswered calls to the Twilio number using
standard GSM conditional call forwarding (`*61*` / `*62*` / `*67*`).
The service is a single FastAPI app (`main.py`); the only durable
state is the Postgres consent/opt-out store. See
[docs/architecture.md](docs/architecture.md) for the component and
data-flow overview.

## Quick Start

**With Docker (one step — service plus a Postgres consent store):**

```bash
git clone <this repository> shavuna && cd shavuna
cp .env.example .env   # fill in your values — see Configuration below
docker compose up --build
```

> **Local development only:** change the Postgres password in `docker-compose.yml` before any real deployment.

**Without Docker (manual):**

```bash
git clone <this repository> shavuna && cd shavuna
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in your values — see Configuration below
.venv/bin/uvicorn main:app --env-file .env --host 0.0.0.0 --port 8000
```

Then point your Twilio number's Voice webhook at
`https://your-service/voice` and Messaging webhook at
`https://your-service/sms`, and enable conditional forwarding on
your main line.

**Setup in outline:** create a Twilio account and buy a local
number with Voice + SMS; register your A2P 10DLC brand and
campaign (mandatory — approval takes from a few hours to a few
days, and carriers silently filter unregistered business SMS);
deploy this service with the environment variables below; point
the number's webhooks at it; then enable conditional forwarding
on your main line. The Configuration table below is the complete
list of what the service needs.

## Configuration

All configuration is environment variables — see
[`.env.example`](.env.example) for the full list with defaults.

| Variable | Required | Description |
|---|---|---|
| `TWILIO_ACCOUNT_SID` | Yes | Your Twilio account SID (Console home page) |
| `TWILIO_AUTH_TOKEN` | Yes | Your Twilio auth token — used for API calls and webhook signature validation |
| `TWILIO_NUMBER` | Yes | The Twilio number missed calls are forwarded to (E.164) |
| `OWNER_NUMBER` | Yes | Your personal mobile (E.164) — alerts, forwarded replies and transcripts go here |
| `PUBLIC_BASE_URL` | Yes* | Public URL of this service; *required when `REQUIRE_SIGNATURE=1` (the default) |
| `BUSINESS_NAME` | Yes | Your business name — builds every customer-facing text |
| `OWNER_NAME` | Yes | Your first name, as customers should see it |
| `SERVICES_LINE` | Yes | Your services and prices line, exactly as it should appear in the text-back |
| `DATABASE_URL` | Yes, for production | Postgres connection string for durable STOP opt-outs, consent records and the follow-up queue. Required for production (durable consent); without it the service falls back to in-memory storage and consent records are lost on restart |
| `REQUIRE_DURABLE_CONSENT` | Yes: set `1` | Refuse to start without `DATABASE_URL`, instead of forgetting opt-outs on restart |
| `REQUIRE_SIGNATURE` | Keep `1` | `0` disables Twilio signature checks — local debugging ONLY |
| `GROQ_API_KEY` | No | Enables whisper-large-v3 transcription (any OpenAI-compatible STT host key; see `STT_BASE_URL`) |
| `QUIET_HOURS` | No | No auto texts to callers in this window (default `22-7`, business timezone) |
| `FOLLOWUP_ENABLED` | No | `1` enables the single next-day follow-up SMS (default off) |

## Twilio webhooks

Set these on your Twilio number (Console → Phone Numbers → your
number). Everything else is wired up by the service itself.

| Webhook | URL | Method | Where |
|---|---|---|---|
| Voice | `https://your-service/voice` | POST | Number's Voice Configuration |
| Messaging | `https://your-service/sms` | POST | Number's Messaging Configuration |
| Recording | `https://your-service/voice/recording` | POST | Set automatically by the service in its TwiML `<Record>` action — nothing to configure |
| Transcription | `https://your-service/voice/transcription` | POST | Transcription callback, also set by the service when a recording is made |
| Voicemail listen link | `https://your-service/vm/{recording_sid}` | GET | Signed, expiring link the service texts to the owner — not a Twilio setting |

## Testing

```bash
.venv/bin/python -m pytest -q
```

334 automated tests cover the text-back flow, webhook
signature validation and idempotency, the anti-spam limits, the
line-type screen, TCPA consent/opt-out handling, voicemail and
transcription, quiet hours, and adversarial/forged-webhook cases.
CI additionally runs ruff (including security rules), a 98%
coverage gate on `main.py`, and a dependency vulnerability audit.

## Cost

Self-hosting the code is free. You pay only the providers:

- **Twilio number:** ~$1.15/month (US local number, Voice + SMS,
  Twilio list price).
- **SMS:** ~$0.008 per segment at US list prices — a typical
  text-back conversation costs a few cents.
- **A2P 10DLC registration:** Twilio and the carriers charge
  brand-registration and recurring campaign fees for US business
  messaging; the exact amounts depend on the campaign type and
  are shown in the Twilio Console during registration.
- **Twilio Lookup (line-type screen):** $0.008 per NEW number
  checked, cached for 30 days, with a daily lookup cap
  (default 500/day) as a cost ceiling.
- **Voice minutes:** forwarded calls and voicemail recordings
  are billed by Twilio at its per-minute voice rates; voicemail
  is additionally capped per caller and per day (defaults 3 and
  30) to bound that cost.
- **Speech-to-text (optional):** whisper-large-v3 runs
  ~$0.00045–0.00185 per audio minute depending on the host
  (DeepInfra / Together / Groq); Twilio's built-in transcription
  is $0.05/min and English only.
- **Hosting:** any small Python host works at small-business
  call volumes. Budget for a paid hosting tier if you want to
  avoid free-tier cold starts (see Known limitations), plus a
  Postgres database (free tiers exist) — `DATABASE_URL` is
  required for durable opt-outs.

## Managed option

Don't want to run it yourself? **Managed setup and support are
available from the author** — open an issue in this repository,
or call or text the live demo line: +1 (833) 419-1250.

## Compliance

Read this before going live — the code helps, but registration is
yours:

- **A2P 10DLC (US) is mandatory.** US carriers silently filter
  business SMS from unregistered numbers. Register an A2P 10DLC
  brand and campaign in Twilio for **your** business, with **your
  own** rendered text-back message as the campaign sample. The demo
  profile in this repo is fictional — never register or send with
  it. Approval typically takes from a few hours to a few days, and
  a first application is sometimes rejected — read the reason,
  fix the description, and resubmit.
- **Opt-out is built in.** STOP/HELP handling follows the FCC
  rules: opt-outs are honoured immediately, stored durably (with
  `DATABASE_URL` set), and never argued with.
- **Quiet hours.** Auto texts are suppressed at night
  (configurable), and initiated follow-ups also respect the
  recipient's local quiet hours.
- **Only people who called you.** The text-back goes solely to
  someone who just called your business number — it is a reply to
  their call, never a cold marketing message. There is no list
  import and no bulk-send feature, by design.

## Known limitations (stated up front)

- **In-memory state.** Rate limits and webhook dedup live in
  process memory: they reset on restart/redeploy and are not
  shared between instances. Run a single instance (fine at
  small-business call volumes). STOP opt-outs, consent records and
  the follow-up queue are different: with `DATABASE_URL` set they
  live in Postgres and survive restarts.
- **Hosting cold starts.** On free hosting tiers the first webhook
  after idle can take seconds. A paid tier or keep-alive avoids it;
  the code cannot.
- **Robocalls that hang up instantly** still trigger one text-back
  (the first webhook carries no call-duration data). Bounded by the
  rate limits and the global daily cap.
- **Owner replies through the service** use an explicit format
  (`+1<customer number> <message>`); replying from your own line
  directly is simpler and recommended.

## Contributing

Issues and pull requests are welcome — see
[CONTRIBUTING.md](CONTRIBUTING.md) for how to run the project
locally, run the tests, and match the code style. Please run
`pytest` and `ruff check .` before submitting, and add a test for
any behaviour change — in this codebase, a feature without a test
is treated as a bug waiting for a witness. To report a security
vulnerability, see [SECURITY.md](SECURITY.md).

## License

AGPL-3.0 — see [LICENSE](LICENSE). If you offer this code (or a
modified version of it) to users as a network service, the AGPL
requires you to make the source code of your version available
to those users under the same license. Running a modified
version as a closed, paid service without opening your changes
is not permitted by the license.

**Brand:** the license covers the code only. The name "Shavuna"
and the Shavuna logo are not licensed — forks must rename the
product and must not present themselves as Shavuna.
