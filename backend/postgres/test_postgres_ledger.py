"""Synthetic PostgreSQL migration and two-connection concurrency contracts.

Only run against an explicitly configured disposable test database. Each test
uses a unique schema and drops it afterwards. Never point this at production.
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

from postgres.migrate import MIGRATIONS, apply_migrations, plan_migrations

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)

OPEN = """INSERT INTO fuelops_shift_open
    (tenant, station, shift_id, product, opening_milli, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s)"""
MOVEMENT = """INSERT INTO fuelops_stock_movement
    (tenant, station, product, kind, quantity_milli, reference, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"""
CLOSE = """INSERT INTO fuelops_shift_close
    (tenant, station, shift_id, product, opening_milli, closing_milli,
     rate_paise, collected_paise, actor, idempotency_key)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    RETURNING ledger_dispensed_milli, expected_paise"""


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresLedgerTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_test_" + uuid.uuid4().hex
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

    def seed(self):
        self.db.execute(OPEN, ("tenant-a", "station-1", "shift-1", "diesel", 100000, "operator", "open-1"))
        self.db.execute(MOVEMENT, ("tenant-a", "station-1", "diesel", "RECEIPT", 100000, "delivery-1", "operator", "receipt-1"))
        self.db.commit()

    def dispense(self, conn, key="dispense-1"):
        conn.execute(MOVEMENT, ("tenant-a", "station-1", "diesel", "DISPENSE", 25000, "shift-1", "operator", key))

    def close_shift(self, conn):
        return conn.execute(CLOSE, (
            "tenant-a", "station-1", "shift-1", "diesel", 100000, 125000,
            6000, 150000, "operator", "close-1",
        )).fetchone()

    def start_blocked(self, operation):
        """Start a second connection and prove it is waiting on a DB lock."""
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

    def test_migration_is_idempotent_and_checksum_pinned(self):
        apply_migrations(self.db, expected_schema=self.schema)
        self.assertEqual(
            [row[0] for row in self.db.execute(
                "SELECT version FROM fuelops_schema_migration ORDER BY version"
            ).fetchall()],
            [path.name for path in sorted(MIGRATIONS.glob("*.sql"))],
        )
        self.db.execute("UPDATE fuelops_schema_migration SET checksum = 'changed'")
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "migration_checksum_mismatch"):
            apply_migrations(self.db, expected_schema=self.schema)

    def test_migration_preflight_is_read_only_and_schema_scoped(self):
        before = self.db.execute(
            "SELECT count(*) FROM fuelops_schema_migration"
        ).fetchone()[0]
        plan = plan_migrations(self.db, expected_schema=self.schema)
        self.assertEqual(plan["status"], "current")
        self.assertEqual(plan["pending"], ())
        self.assertEqual(
            plan["applied"],
            tuple(path.name for path in sorted(MIGRATIONS.glob("*.sql"))),
        )
        self.assertEqual(plan["blockers"], ())
        after = self.db.execute(
            "SELECT count(*) FROM fuelops_schema_migration"
        ).fetchone()[0]
        self.assertEqual(after, before)

        wrong_schema = plan_migrations(self.db, expected_schema="fuelops_wrong_schema")
        self.assertEqual(wrong_schema["status"], "blocked")
        self.assertIn("migration_schema_mismatch", wrong_schema["blockers"])

    def test_close_wins_race_and_rejects_late_dispense(self):
        self.seed()
        self.assertEqual(self.close_shift(self.db), (0, 150000))
        thread, result = self.start_blocked(self.dispense)
        self.db.commit()
        self.finish(thread)
        self.assertIsInstance(result.get("error"), psycopg.Error)
        self.assertEqual(result["error"].sqlstate, "P0001")
        self.assertIn("shift_already_closed", str(result["error"]))
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_stock_movement").fetchone()[0], 1
        )

    def test_dispense_wins_race_and_close_snapshots_committed_ledger(self):
        self.seed()
        self.dispense(self.db)
        thread, result = self.start_blocked(self.close_shift)
        self.db.commit()
        self.finish(thread)
        self.assertNotIn("error", result)
        self.assertEqual(result["value"], (25000, 150000))
        self.assertEqual(
            self.db.execute("SELECT ledger_dispensed_milli FROM fuelops_shift_close").fetchone()[0],
            25000,
        )

    def test_scope_guards_and_append_only_facts(self):
        self.seed()
        self.dispense(self.db)
        self.assertEqual(self.close_shift(self.db), (25000, 150000))
        self.db.execute(
            "INSERT INTO fuelops_shift_approval VALUES (%s, %s, %s, %s, %s)",
            ("tenant-a", "station-1", "shift-1", "supervisor", "approve-1"),
        )
        # The same shift ID in another tenant is independent.
        self.db.execute(OPEN, ("tenant-b", "station-1", "shift-1", "diesel", 0, "operator", "open-1"))
        self.db.execute(MOVEMENT, ("tenant-b", "station-1", "diesel", "RECEIPT", 1000, "delivery-1", "operator", "receipt-1"))
        self.db.execute(MOVEMENT, ("tenant-b", "station-1", "diesel", "DISPENSE", 1000, "shift-1", "operator", "dispense-1"))
        self.db.commit()
        for statement in (
            "UPDATE fuelops_shift_close SET collected_paise = 0",
            "DELETE FROM fuelops_stock_movement",
            "UPDATE fuelops_shift_approval SET actor = 'other'",
        ):
            with self.assertRaisesRegex(psycopg.Error, "append-only"):
                with self.db.transaction():
                    self.db.execute(statement)
            self.db.rollback()
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM fuelops_shift_approval").fetchone()[0], 1
        )

    def test_database_rejects_invalid_shift_and_negative_stock(self):
        self.seed()
        with self.assertRaisesRegex(psycopg.Error, "shift_open_mismatch"):
            self.db.execute(CLOSE, (
                "tenant-a", "station-1", "shift-1", "petrol", 100000, 125000,
                6000, 150000, "operator", "close-1",
            ))
        self.db.rollback()
        with self.assertRaisesRegex(psycopg.Error, "shift_not_open_or_product_mismatch"):
            self.db.execute(MOVEMENT, (
                "tenant-a", "station-1", "diesel", "DISPENSE", 1000, "missing", "operator", "bad-1",
            ))
        self.db.rollback()
        with self.assertRaisesRegex(psycopg.Error, "insufficient_stock"):
            self.db.execute(MOVEMENT, (
                "tenant-a", "station-1", "diesel", "DISPENSE", 100001, "shift-1", "operator", "bad-2",
            ))
        self.db.rollback()
