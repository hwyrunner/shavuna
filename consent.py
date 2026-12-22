"""Consent / opt-out store — the TCPA memory of the service.

Why this exists: STOP opt-outs used to live in
an in-process set, so every Render restart/redeploy FORGOT them, and
the follow-up SMS had no consent record at all. Under the TCPA a text
to someone who opted out, or a marketing-flavoured follow-up without
prior express written consent, is $500-$1,500 per message. Twilio's
own STOP blocking (error 21610) is a second line of defence, never
the plan: it does not cover a future number/provider change and it
keeps no consent evidence we can show anyone.

What is stored, per phone number:
  * opt-out state (when, from which keyword/source) — STOP WINS OVER
    EVERYTHING: recording an opt-out revokes every consent scope for
    that number, and has_consent() is False while opted out even if a
    consent row somehow survives.
  * consent records: who (E.164 number), scope (e.g. "followup_sms"),
    when (epoch seconds, UTC), source (where the consent was given —
    "web form", "signed estimate", "owner recorded: ...") and an
    evidence string (form id / document reference / note). A START
    keyword clears the opt-out but does NOT resurrect marketing
    consent — that must be given again, explicitly.

Backends, honestly labelled by `durable`:
  * Postgres (DATABASE_URL set) — the ONLY durable backend here.
    Survives Render restarts, redeploys and sleeps. Any free Postgres
    works (the operator creates one and pastes the connection string
    into the hosting env).
  * SQLite (CONSENT_DB_PATH set) — durable on a machine with a real
    disk, NOT on Render free: its filesystem is ephemeral and the
    file dies with the instance. `durable` is therefore False.
  * Memory (default) — process lifetime only. `durable` is False.

main.py enforces the consequences: follow-up SMS refuses to start
without a durable store, and REQUIRE_DURABLE_CONSENT=1 makes the
whole service refuse to start without one. Nothing here pretends a
file on an ephemeral disk is persistence.
"""

import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("missed-call-sms.consent")

FOLLOWUP_SCOPE = "followup_sms"


class ConsentStore:
    backend = "abstract"
    durable = False

    def record_opt_out(self, phone: str, source: str = "sms-keyword") -> None:
        raise NotImplementedError

    def record_opt_in(self, phone: str, source: str = "sms-keyword") -> None:
        raise NotImplementedError

    def is_opted_out(self, phone: str) -> bool:
        raise NotImplementedError

    def record_consent(
        self,
        phone: str,
        scope: str,
        source: str,
        evidence: str = "",
        at: float | None = None,
    ) -> bool:
        """Store a consent. Returns False (stores nothing) while the
        number is opted out — STOP has priority over any later form
        someone claims was signed; the person must text START first."""
        raise NotImplementedError

    def has_consent(self, phone: str, scope: str) -> bool:
        raise NotImplementedError

    # --- Follow-up queue -------------------------------------------
    # The armed follow-up queue lives in the SAME store as consent:
    # with DATABASE_URL it survives restarts like STOP records do;
    # with the memory backend it is process-lifetime, exactly like
    # the rest of that backend (honestly labelled, never pretended).

    def set_followup(self, phone: str, due: float) -> None:
        raise NotImplementedError

    def get_followups(self) -> dict:
        """All armed follow-ups: {phone: due_epoch_seconds}."""
        raise NotImplementedError

    def delete_followup(self, phone: str) -> None:
        raise NotImplementedError

    def get_record(self, phone: str) -> dict:
        """Inspection view: {"phone", "opted_out", "opt_out_at",
        "opt_out_source", "consents": [{scope, at, source, evidence}]}"""
        raise NotImplementedError

    def ping(self) -> bool:
        return True

    def reset(self) -> None:
        """Tests only."""
        raise NotImplementedError


class MemoryConsentStore(ConsentStore):
    backend = "memory"
    durable = False

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._opt_outs: dict[str, dict] = {}
        self._consents: dict[tuple[str, str], dict] = {}
        self._followups: dict[str, float] = {}

    def set_followup(self, phone, due):
        with self._lock:
            self._followups[phone] = float(due)

    def get_followups(self):
        with self._lock:
            return dict(self._followups)

    def delete_followup(self, phone):
        with self._lock:
            self._followups.pop(phone, None)

    def record_opt_out(self, phone, source="sms-keyword"):
        with self._lock:
            self._opt_outs[phone] = {"at": time.time(), "source": source}
            for key in [k for k in self._consents if k[0] == phone]:
                del self._consents[key]

    def record_opt_in(self, phone, source="sms-keyword"):
        with self._lock:
            self._opt_outs.pop(phone, None)

    def is_opted_out(self, phone):
        with self._lock:
            return phone in self._opt_outs

    def record_consent(self, phone, scope, source, evidence="", at=None):
        with self._lock:
            if phone in self._opt_outs:
                return False
            self._consents[(phone, scope)] = {
                "scope": scope,
                "at": float(at if at is not None else time.time()),
                "source": source,
                "evidence": evidence,
            }
            return True

    def has_consent(self, phone, scope):
        with self._lock:
            return phone not in self._opt_outs and (phone, scope) in self._consents

    def get_record(self, phone):
        with self._lock:
            out = self._opt_outs.get(phone) or {}
            return {
                "phone": phone,
                "opted_out": phone in self._opt_outs,
                "opt_out_at": out.get("at"),
                "opt_out_source": out.get("source"),
                "consents": [
                    dict(v)
                    for (p, _), v in sorted(self._consents.items())
                    if p == phone
                ],
            }

    def reset(self):
        with self._lock:
            self._opt_outs.clear()
            self._consents.clear()
            self._followups.clear()


# SQLite and Postgres share the SQL shape; only placeholders, the
# upsert dialect and connection handling differ.
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS consent_opt_outs ("
    " phone TEXT PRIMARY KEY, at REAL NOT NULL, source TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS consent_records ("
    " phone TEXT NOT NULL, scope TEXT NOT NULL, at REAL NOT NULL,"
    " source TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '',"
    " PRIMARY KEY (phone, scope))",
    "CREATE TABLE IF NOT EXISTS followup_queue ("
    " phone TEXT PRIMARY KEY, due REAL NOT NULL)",
)


class _SQLConsentStore(ConsentStore):
    ph = "?"  # placeholder

    def _connect(self):  # noqa: ANN202
        raise NotImplementedError

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            for stmt in _SCHEMA:
                conn.execute(stmt)

    def _q(self, sql: str) -> str:
        return sql.replace("?", self.ph)

    def record_opt_out(self, phone, source="sms-keyword"):
        with self._lock, self._connect() as conn:
            conn.execute(
                self._q(
                    "INSERT INTO consent_opt_outs (phone, at, source) VALUES (?, ?, ?)"
                    " ON CONFLICT(phone) DO UPDATE SET at = excluded.at,"
                    " source = excluded.source"
                ),
                (phone, time.time(), source),
            )
            conn.execute(
                self._q("DELETE FROM consent_records WHERE phone = ?"), (phone,)
            )

    def record_opt_in(self, phone, source="sms-keyword"):
        with self._lock, self._connect() as conn:
            conn.execute(
                self._q("DELETE FROM consent_opt_outs WHERE phone = ?"), (phone,)
            )

    def is_opted_out(self, phone):
        with self._lock, self._connect() as conn:
            row = conn.execute(
                self._q("SELECT 1 FROM consent_opt_outs WHERE phone = ?"), (phone,)
            ).fetchone()
        return row is not None

    def record_consent(self, phone, scope, source, evidence="", at=None):
        with self._lock, self._connect() as conn:
            if conn.execute(
                self._q("SELECT 1 FROM consent_opt_outs WHERE phone = ?"), (phone,)
            ).fetchone():
                return False
            conn.execute(
                self._q(
                    "INSERT INTO consent_records (phone, scope, at, source, evidence)"
                    " VALUES (?, ?, ?, ?, ?)"
                    " ON CONFLICT(phone, scope) DO UPDATE SET at = excluded.at,"
                    " source = excluded.source, evidence = excluded.evidence"
                ),
                (
                    phone,
                    scope,
                    float(at if at is not None else time.time()),
                    source,
                    evidence,
                ),
            )
            return True

    def has_consent(self, phone, scope):
        with self._lock, self._connect() as conn:
            row = conn.execute(
                self._q(
                    "SELECT 1 FROM consent_records WHERE phone = ? AND scope = ?"
                    " AND phone NOT IN (SELECT phone FROM consent_opt_outs)"
                ),
                (phone, scope),
            ).fetchone()
        return row is not None

    def get_record(self, phone):
        with self._lock, self._connect() as conn:
            out = conn.execute(
                self._q("SELECT at, source FROM consent_opt_outs WHERE phone = ?"),
                (phone,),
            ).fetchone()
            rows = conn.execute(
                self._q(
                    "SELECT scope, at, source, evidence FROM consent_records"
                    " WHERE phone = ? ORDER BY scope"
                ),
                (phone,),
            ).fetchall()
        return {
            "phone": phone,
            "opted_out": out is not None,
            "opt_out_at": float(out[0]) if out else None,
            "opt_out_source": out[1] if out else None,
            "consents": [
                {"scope": r[0], "at": float(r[1]), "source": r[2], "evidence": r[3]}
                for r in rows
            ],
        }

    def set_followup(self, phone, due):
        with self._lock, self._connect() as conn:
            conn.execute(
                self._q(
                    "INSERT INTO followup_queue (phone, due) VALUES (?, ?)"
                    " ON CONFLICT(phone) DO UPDATE SET due = excluded.due"
                ),
                (phone, float(due)),
            )

    def get_followups(self):
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT phone, due FROM followup_queue").fetchall()
        return {r[0]: float(r[1]) for r in rows}

    def delete_followup(self, phone):
        with self._lock, self._connect() as conn:
            conn.execute(
                self._q("DELETE FROM followup_queue WHERE phone = ?"), (phone,)
            )

    def ping(self):
        try:
            with self._lock, self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            log.exception("consent store ping failed (%s)", self.backend)
            return False

    def reset(self):
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM consent_opt_outs")
            conn.execute("DELETE FROM consent_records")
            conn.execute("DELETE FROM followup_queue")


class SQLiteConsentStore(_SQLConsentStore):
    backend = "sqlite"
    durable = False  # ephemeral on Render free — see module docstring

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self):
        return sqlite3.connect(self.path)


class PostgresConsentStore(_SQLConsentStore):
    backend = "postgres"
    durable = True
    ph = "%s"

    def __init__(self, database_url: str) -> None:
        import psycopg  # deferred: only needed with DATABASE_URL

        self._psycopg = psycopg
        self._url = database_url
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self):
        # Short timeout: a webhook must fail loud and fast, not hang
        # Twilio into a retry storm, if the database is unreachable.
        return self._psycopg.connect(self._url, connect_timeout=5)


def build_store_from_env() -> ConsentStore:
    """DATABASE_URL -> Postgres (durable); CONSENT_DB_PATH -> SQLite;
    otherwise memory. A DATABASE_URL that does not work is a HARD
    startup failure, never a silent fall-back to memory: silently
    forgetting STOPs is exactly the bug this module exists to kill."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if url:
        try:
            store = PostgresConsentStore(url)
        except ImportError as exc:
            raise RuntimeError(
                "DATABASE_URL is set but psycopg is not installed — "
                "refusing to fall back to in-memory opt-outs"
            ) from exc
        except Exception as exc:
            raise RuntimeError(
                f"DATABASE_URL is set but the consent database is unreachable "
                f"({type(exc).__name__}) — refusing to start with amnesia"
            ) from exc
        log.info("consent store: postgres (durable)")
        return store
    path = os.environ.get("CONSENT_DB_PATH", "").strip()
    if path:
        log.warning(
            "consent store: sqlite at %s — NOT durable on Render free "
            "(ephemeral disk); set DATABASE_URL for real persistence",
            path,
        )
        return SQLiteConsentStore(path)
    log.warning(
        "consent store: MEMORY ONLY — STOP opt-outs are forgotten on every "
        "restart/redeploy. Set DATABASE_URL (free Postgres) before relying "
        "on this in production; follow-up SMS stays locked without it."
    )
    return MemoryConsentStore()
