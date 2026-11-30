"""Synthetic PostgreSQL cash correction guards and approval races.

Use only an explicitly configured disposable database. Every test owns an
isolated schema and drops it afterwards; no production connection is supplied.
"""
import os
import threading
import time
import unittest
import uuid

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.migrate import apply_migrations

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)

OPEN = """INSERT INTO fuelops_shift_open
    (tenant, station, shift_id, product, opening_milli, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s)"""
CLOSE = """INSERT INTO fuelops_shift_close
    (tenant, station, shift_id, product, opening_milli, closing_milli,
     rate_paise, collected_paise, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
APPROVE = """INSERT INTO fuelops_shift_approval
    (tenant, station, shift_id, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s)"""
CORRECT = """INSERT INTO fuelops_shift_cash_correction
    (tenant, station, shift_id, original_paise, corrected_paise,
     reason, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    RETURNING id, original_paise, corrected_paise, reason, created_at"""


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_correction_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.db = self.connect()
        apply_migrations(self.db, expected_schema=self.schema)

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.admin.close()

    def connect(self):
        conn = psycopg.connect(DSN)
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema)))
        conn.execute("SET lock_timeout = '10s'")
        conn.commit()
        return conn

    def seed_close(self, tenant="tenant-a", shift="shift-1", key="1"):
        self.db.execute(OPEN, (
            tenant, "station-1", shift, "diesel", 100000, "operator", "open-" + key,
        ))
        self.db.execute(CLOSE, (
            tenant, "station-1", shift, "diesel", 100000, 110000,
            6000, 59000, "operator", "close-" + key,
        ))

    @staticmethod
    def correct(conn, tenant="tenant-a", shift="shift-1", key="fix-1",
                original=59000, corrected=60000, reason="cash_count_error"):
        return conn.execute(CORRECT, (
            tenant, "station-1", shift, original, corrected, reason, "supervisor", key,
        )).fetchone()

    @staticmethod
    def approve(conn, tenant="tenant-a", shift="shift-1", key="approve-1"):
        conn.execute(APPROVE, (tenant, "station-1", shift, "supervisor", key))

    def start_blocked(self, operation):
        started = threading.Event()
        result = {}

        def worker():
            conn = self.connect()
            try:
                result["pid"] = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
                started.set()
                result["value"] = operation(conn)
                conn.commit()
            except Exception as exc:
                result["error"] = exc
                conn.rollback()
            finally:
                conn.close()
                started.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5), "worker did not start")
        self.assertIn("pid", result)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = self.admin.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                (result["pid"],),
            ).fetchone()
            if row and row[0] == "Lock":
                return thread, result
            if not thread.is_alive():
                break
            time.sleep(0.02)
        self.db.rollback()
        thread.join(5)
        self.fail("worker did not block on the station lock: " + repr(result))

    def finish(self, thread):
        thread.join(10)
        self.assertFalse(thread.is_alive(), "worker did not finish")

    def test_scoped_fact_guards_and_immutability(self):
        self.seed_close()
        self.seed_close("tenant-b")
        self.seed_close(shift="shift-2", key="2")
        self.db.commit()
        first = self.correct(self.db)
        other = self.correct(self.db, tenant="tenant-b")
        self.assertNotEqual(first[0], other[0])
        self.assertEqual(first[1:4], (59000, 60000, "cash_count_error"))
        self.assertIsNotNone(first[4])
        self.db.commit()
        self.assertEqual(
            self.db.execute("SELECT collected_paise FROM fuelops_shift_close "
                            "WHERE tenant = 'tenant-a' AND shift_id = 'shift-1'").fetchone()[0],
            59000,
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_stock_movement").fetchone()[0], 0,
        )
        for statement, error in (
            ("UPDATE fuelops_shift_cash_correction SET corrected_paise = 61000", "append-only"),
            ("DELETE FROM fuelops_shift_cash_correction", "append-only"),
        ):
            with self.assertRaisesRegex(psycopg.Error, error):
                self.db.execute(statement)
            self.db.rollback()
        with self.assertRaisesRegex(psycopg.Error, "shift_already_corrected"):
            self.correct(self.db, key="fix-2")
        self.db.rollback()
        with self.assertRaisesRegex(psycopg.Error, "shift_close_required_or_amount_mismatch"):
            self.correct(self.db, shift="shift-2", original=1)
        self.db.rollback()
        with self.assertRaisesRegex(psycopg.Error, "shift_close_required_or_amount_mismatch"):
            self.correct(self.db, shift="missing")
        self.db.rollback()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.correct(self.db, shift="shift-2", key="fix-2", corrected=59000)
        self.db.rollback()
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.correct(self.db, shift="shift-2", key="fix-2", reason="free_text")
        self.db.rollback()
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.correct(self.db, shift="shift-2", key="fix-1")
        self.db.rollback()
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_shift_cash_correction").fetchone()[0], 2,
        )

    def test_approval_wins_race_and_rejects_correction(self):
        self.seed_close()
        self.db.commit()
        self.approve(self.db)
        thread, result = self.start_blocked(self.correct)
        self.db.commit()
        self.finish(thread)
        self.assertIsInstance(result.get("error"), psycopg.Error)
        self.assertEqual(result["error"].sqlstate, "P0001")
        self.assertIn("shift_already_approved", str(result["error"]))
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_shift_cash_correction").fetchone()[0], 0,
        )

    def test_correction_wins_race_and_approval_follows(self):
        self.seed_close()
        self.db.commit()
        self.correct(self.db)
        thread, result = self.start_blocked(self.approve)
        self.db.commit()
        self.finish(thread)
        self.assertNotIn("error", result)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_shift_cash_correction").fetchone()[0], 1,
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_shift_approval").fetchone()[0], 1,
        )


if __name__ == "__main__":
    unittest.main()
