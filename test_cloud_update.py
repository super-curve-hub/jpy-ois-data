"""Synthetic data only. Real JSCC downloads are never invoked in these tests."""
import contextlib
import io
import os
import unittest
from datetime import date, datetime, time, timezone
from decimal import Decimal
from unittest.mock import patch

import cloud_update as cloud
import update_jscc as core

def rows(day, value="1.00"):
    raw = b"synthetic unit test only"
    url = "https://www.jpx.co.jp/jscc/test-att/SettlementRates_" + day.strftime("%Y%m%d") + ".pdf"
    observed = datetime.combine(day, time(8), timezone.utc)
    return core.make_rows(day, {t: Decimal(value) for t in core.TENORS}, url, raw, observed)

A = date(2026, 12, 3)
B = date(2026, 12, 4)
C = date(2026, 12, 7)

class CloudTests(unittest.TestCase):
    def setUp(self):
        self.env = {"SC_JSCC_LIVE": "enabled", "SC_JSCC_PERMISSION_REF": "synthetic-permission",
                    "SC_JSCC_DB_PRIVATE_CONFIRMED": "yes", "SC_JSCC_DATABASE_URL": "fake"}

    def test_gate_default(self):
        with self.assertRaisesRegex(core.Reject, "LIVE_DISABLED"):
            cloud.authorize({})

    def test_gate_ci(self):
        for key in ("GITHUB_ACTIONS", "GITHUB_WORKSPACE"):
            with self.subTest(key=key), self.assertRaisesRegex(core.Reject, "PUBLIC_CI"):
                cloud.authorize(dict(self.env, **{key: "true"}))

    def test_gate_permission(self):
        with self.assertRaisesRegex(core.Reject, "PERMISSION_NOT_CONFIRMED"):
            cloud.authorize(dict(self.env, SC_JSCC_PERMISSION_REF=" "))

    def test_gate_private(self):
        with self.assertRaisesRegex(core.Reject, "PRIVATE_DATABASE_NOT_CONFIRMED"):
            cloud.authorize(dict(self.env, SC_JSCC_DB_PRIVATE_CONFIRMED="no"))

    def test_gate_dsn(self):
        with self.assertRaisesRegex(core.Reject, "DATABASE_NOT_CONFIGURED"):
            cloud.authorize(dict(self.env, SC_JSCC_DATABASE_URL=""))

    def test_gate_config(self):
        self.assertEqual(cloud.authorize(self.env), ("synthetic-permission", "fake"))

    def test_blocked_run_no_fetch(self):
        with patch.object(cloud, "fetch_daily") as fetch, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cloud.main(["--expected-date", "2026-12-04"], env={}), 2)
            fetch.assert_not_called()

    def test_database_gate_closed_or_mismatch(self):
        from unittest.mock import MagicMock
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        for row in (None, (False, "synthetic"), (True, "other")):
            with self.subTest(row=row):
                cur.fetchone.return_value = row
                with self.assertRaisesRegex(core.Reject, "DATABASE_LIVE_DISABLED"):
                    cloud.check_database_authorization(conn, "synthetic")
        cur.fetchone.return_value = (True, "synthetic")
        cloud.check_database_authorization(conn, "synthetic")

    def test_first_and_next(self):
        self.assertEqual(cloud.decide(None, rows(A)), "UPDATED")
        self.assertEqual(cloud.decide(rows(A), rows(B, "1.10")), "UPDATED")

    def test_duplicate(self):
        self.assertEqual(cloud.decide(rows(A), rows(A)), "UNCHANGED")

    def test_same_day_revision(self):
        with self.assertRaisesRegex(core.Reject, "SAME_DAY_REVISION_REVIEW"):
            cloud.decide(rows(A), rows(A, "1.01"))

    def test_rollback(self):
        with self.assertRaisesRegex(core.Reject, "DATE_ROLLBACK"):
            cloud.decide(rows(B), rows(A))

    def test_jump(self):
        with self.assertRaisesRegex(core.Reject, "RATE_JUMP_REVIEW"):
            cloud.decide(rows(A), rows(B, "2.01"))

    def test_missing_tenor(self):
        with self.assertRaisesRegex(core.Reject, "HISTORY_TENORS"):
            cloud.decide(None, rows(A)[:-1])

    def test_unit(self):
        data = rows(A)
        data[0]["unit"] = "bp"
        with self.assertRaisesRegex(core.Reject, "HISTORY_INSTRUMENT_OR_UNIT"):
            cloud.decide(None, data)

@unittest.skipUnless(os.getenv("SC_TEST_POSTGRES_DSN"), "disposable test PostgreSQL not configured")
class DatabaseTests(unittest.TestCase):
    def test_transaction_and_preservation(self):
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
        dsn = os.environ["SC_TEST_POSTGRES_DSN"]
        info = conninfo_to_dict(dsn)
        self.assertEqual(info.get("dbname"), "sc_jscc_test")
        self.assertEqual(info.get("host"), "127.0.0.1")
        with psycopg.connect(dsn, autocommit=True) as conn:
            self.assertEqual(cloud.persist_daily(conn, rows(A), "synthetic"), "UPDATED")
            self.assertEqual(cloud.persist_daily(conn, rows(A), "synthetic"), "UNCHANGED")
            self.assertEqual(cloud.persist_daily(conn, rows(B, "1.10"), "synthetic"), "UPDATED")
            with self.assertRaisesRegex(core.Reject, "SAME_DAY_REVISION_REVIEW"):
                cloud.persist_daily(conn, rows(B, "1.20"), "synthetic")
            with self.assertRaisesRegex(core.Reject, "RATE_JUMP_REVIEW"):
                cloud.persist_daily(conn, rows(C, "5.00"), "synthetic")
            with self.assertRaisesRegex(core.Reject, "DATE_ROLLBACK"):
                cloud.persist_daily(conn, rows(A), "synthetic")
            with conn.cursor() as cur:
                cur.execute("SELECT valuation_date, payload FROM sc_jscc.daily ORDER BY valuation_date")
                self.assertEqual(cur.fetchall(), [(A, rows(A)), (B, rows(B, "1.10"))])
                cur.execute("SELECT count(*) FROM pg_namespace n, "
                            "LATERAL aclexplode(coalesce(n.nspacl, acldefault('n', n.nspowner))) a "
                            "WHERE n.nspname='sc_jscc' AND a.grantee=0")
                self.assertEqual(cur.fetchone()[0], 0)
                cur.execute("SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace, "
                            "LATERAL aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a "
                            "WHERE n.nspname='sc_jscc' AND c.relname='daily' AND a.grantee=0")
                self.assertEqual(cur.fetchone()[0], 0)

if __name__ == "__main__":
    unittest.main()
