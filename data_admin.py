"""Customer data export / deletion for the consent store — CLI only.

    python data_admin.py export <phone_e164>
    python data_admin.py delete <phone_e164>

What this service holds about a number is exactly the consent store:
opt-out state and consent records. Delete erases consent records but
KEEPS a STOP opt-out row on purpose: the suppression entry is the only
thing guaranteeing the person is never texted again, and TCPA
compliance requires honouring it. Tell the customer plainly: "your
consents are deleted; your number stays on the do-not-text list so we
can keep that promise." Call/SMS metadata also exists at Twilio — the
account holder deletes that in Twilio, this tool cannot.

Operator-only (Render shell / local), never an HTTP route. Backend:
DATABASE_URL -> Postgres, else CONSENT_DB_PATH SQLite; with neither
there is no durable store to administer and the tool refuses.
"""

import argparse
import json
import os
import sqlite3
import sys


def connect(env=None):
    env = os.environ if env is None else env
    dsn = (env.get("DATABASE_URL") or "").strip()
    if dsn:
        import psycopg

        return psycopg.connect(dsn), "%s"
    path = (env.get("CONSENT_DB_PATH") or "").strip()
    if not path:
        raise SystemExit("no durable consent store: set DATABASE_URL or CONSENT_DB_PATH")
    return sqlite3.connect(path), "?"


def _rows(cur):
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def export_customer(conn, ph, phone):
    return {
        "phone": phone,
        "opt_outs": _rows(conn.execute(
            f"SELECT * FROM consent_opt_outs WHERE phone = {ph}", (phone,))),
        "consents": _rows(conn.execute(
            f"SELECT * FROM consent_records WHERE phone = {ph}", (phone,))),
    }


def delete_customer(conn, ph, phone):
    cur = conn.execute(f"DELETE FROM consent_records WHERE phone = {ph}", (phone,))
    kept = conn.execute(
        f"SELECT COUNT(*) FROM consent_opt_outs WHERE phone = {ph}", (phone,)
    ).fetchone()[0]
    conn.commit()
    return {"consents_deleted": cur.rowcount, "stop_suppression_kept": kept}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("export", "delete"))
    p.add_argument("phone_e164")
    args = p.parse_args(argv)
    conn, ph = connect()
    try:
        fn = export_customer if args.command == "export" else delete_customer
        print(json.dumps(fn(conn, ph, args.phone_e164),
                         ensure_ascii=False, indent=2, default=str))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
