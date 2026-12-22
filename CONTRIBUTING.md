# Contributing to Shavuna

Issues and pull requests are welcome. This document covers running
the project locally, running the tests, and the code style the
project expects.

## Run locally

With Docker (one step — app plus a Postgres consent store):

```bash
cp .env.example .env   # fill in your own values
docker compose up --build
```

Without Docker:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in your own values — see README, Configuration
.venv/bin/uvicorn main:app --env-file .env --host 0.0.0.0 --port 8000
```

For development tooling (lint, format, test extras), also install:

```bash
.venv/bin/pip install -r requirements-dev.txt
```

The service is a single FastAPI app (`main.py`); configuration is
environment variables only — see [`.env.example`](.env.example) for
the full list with defaults. For local debugging only, you may set
`REQUIRE_SIGNATURE=0`; never do that in production.

## Run the tests

```bash
.venv/bin/python -m pytest -q
```

The suite is hermetic: tests use mocks and fixtures, need no Twilio
account and no network, and must pass at any time of day
(`conftest.py` pins the time-sensitive defaults). CI also enforces
a 98% coverage gate on `main.py`:

```bash
.venv/bin/python -m pytest -q --cov=main --cov-fail-under=98
```

Add a test for any behaviour change — in this codebase, a feature
without a test is treated as a bug waiting for a witness.

## Code style

Style is defined by [`ruff.toml`](ruff.toml) and enforced in CI:

- Python 3.12 (`target-version = "py312"`), line length 88.
- Ruff lint rule sets: `E`, `F`, `W`, `S` (Bandit security rules),
  `SIM`, `UP`, `B`. `main.py` gets the full security rule set with
  no exceptions; the documented per-file exceptions apply only to
  test files.
- Formatting is `ruff format`.

Before submitting, run:

```bash
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Pre-commit hooks (ruff + gitleaks secret scanning) are configured
in [`.pre-commit-config.yaml`](.pre-commit-config.yaml); install
them once with:

```bash
.venv/bin/pre-commit install
```

## Pull requests

- Keep changes focused; do not mix behaviour changes with
  reformatting.
- Never commit real credentials, phone numbers, or a filled-in
  `.env` — the shipped demo profile is fictional on purpose.
- Describe the behaviour change and the test that covers it.
