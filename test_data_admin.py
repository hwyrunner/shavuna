"""Tests for the data_admin CLI: export and deletion of one
customer's consent-store records, including the rule that deletion
keeps the STOP suppression entry."""

import sqlite3

import data_admin


def _db(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db")
    conn.execute(
        "CREATE TABLE consent_opt_outs (phone TEXT PRIMARY KEY, at REAL, source TEXT)"
    )
    conn.execute(
        "CREATE TABLE consent_records (phone TEXT, scope TEXT, at REAL, "
        "source TEXT, evidence TEXT)"
    )
    conn.execute("INSERT INTO consent_opt_outs VALUES ('+15550001111',1,'sms-keyword')")
    conn.execute(
        "INSERT INTO consent_records VALUES "
        "('+15550001111','followup_sms',1,'form','x'),"
        "('+15550002222','followup_sms',1,'form','y')"
    )
    conn.commit()
    return conn


def test_export(tmp_path):
    out = data_admin.export_customer(_db(tmp_path), "?", "+15550001111")
    assert len(out["opt_outs"]) == 1 and len(out["consents"]) == 1


def test_delete_keeps_stop_suppression(tmp_path):
    conn = _db(tmp_path)
    assert data_admin.delete_customer(conn, "?", "+15550001111") == {
        "consents_deleted": 1,
        "stop_suppression_kept": 1,
    }
    out = data_admin.export_customer(conn, "?", "+15550001111")
    assert out["consents"] == [] and len(out["opt_outs"]) == 1
    assert len(data_admin.export_customer(conn, "?", "+15550002222")["consents"]) == 1
