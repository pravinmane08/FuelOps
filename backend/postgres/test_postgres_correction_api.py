"""Synthetic PostgreSQL correction command and replay contracts.

Use only an explicitly configured disposable database. Each test owns an
isolated schema and drops it afterwards. No production connection is supplied.
"""
from contextlib import contextmanager
from io import BytesIO
import json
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

from postgres.correction_api import application
from postgres.migrate import apply_migrations
from postgres.request_deadline import RequestDeadline
from postgres.test_postgres_correction import OPEN, CLOSE, APPROVE, CORRECT
from stock_api import Principal

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
SUPERVISOR = Principal("tenant-a", "supervisor-a", "supervisor", frozenset(("station-1",)))
VIEWER = Principal("tenant-a", "viewer-a", "viewer", frozenset(("station-1",)))
OTHER = Principal("tenant-b", "supervisor-b", "supervisor", frozenset(("station-1",)))


@unittest.skipUnless(ENABLED, "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database")
class PostgresCorrectionApiTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_correction_api_" + uuid.uuid4().hex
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

    def seed_close(self, tenant="tenant-a", shift="shift-1"):
        self.db.execute(OPEN, (
            tenant, "station-1", shift, "diesel", 100000, "operator", "open-" + shift,
        ))
        self.db.execute(CLOSE, (
            tenant, "station-1", shift, "diesel", 100000, 110000,
            6000, 59000, "operator", "close-" + shift,
        ))
        self.db.commit()

    @staticmethod
    def payload(shift="shift-1", amount="600.00", reason="cash_count_error"):
        return {"shift_id": shift, "corrected_collected_rupees": amount, "reason": reason}

    @staticmethod
    def request(app, method, path, *, principal=SUPERVISOR, payload=None, key=None):
        raw = json.dumps(payload).encode() if payload is not None else b""
        env = {
            "REQUEST_METHOD": method, "PATH_INFO": path,
            "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
        }
        if principal is not None:
            env["fuelops.principal"] = principal
        if key is not None:
            env["HTTP_IDEMPOTENCY_KEY"] = key
        response = []
        body = b"".join(app(env, lambda status, headers: response.append((status, headers))))
        return response[0][0], json.loads(body)

    def command(self, app, payload=None, key="fix-1", principal=SUPERVISOR):
        return self.request(
            app, "POST", "/v1/stations/station-1/shifts/correct",
            principal=principal, payload=self.payload() if payload is None else payload,
            key=key,
        )

    def test_command_replay_read_and_immutable_close(self):
        self.seed_close()
        app = application(self.db)
        status, fact = self.command(app)
        self.assertEqual(status, "201 Created")
        self.assertEqual(
            (fact["tenant"], fact["station"], fact["shift_id"],
             fact["original_collected_rupees"], fact["corrected_collected_rupees"],
             fact["delta_rupees"], fact["actor"]),
            ("tenant-a", "station-1", "shift-1", "590.00", "600.00", "10.00",
             "supervisor-a"),
        )
        self.assertNotIn("idempotency_key", fact)
        self.assertTrue(fact["created_at"].endswith("Z"))
        self.assertEqual(self.request(
            app, "GET", "/v1/stations/station-1/shifts/shift-1/correction",
            principal=VIEWER,
        ), ("200 OK", fact))
        self.assertEqual(self.command(app), ("200 OK", fact))
        self.assertEqual(self.command(app, self.payload(amount="601.00"))[1]["error"],
                         "idempotency_conflict")
        self.assertEqual(self.command(app, key="fix-2")[1]["error"], "shift_already_corrected")
        self.db.execute(APPROVE, ("tenant-a", "station-1", "shift-1", "supervisor-a", "approve-1"))
        self.db.commit()
        self.assertEqual(self.command(app), ("200 OK", fact))
        self.assertEqual(self.db.execute(
            "SELECT collected_paise FROM fuelops_shift_close WHERE shift_id = 'shift-1'"
        ).fetchone()[0], 59000)
        self.db.commit()
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_stock_movement"
        ).fetchone()[0], 0)
        self.db.commit()

    def test_authorization_validation_and_scope(self):
        self.seed_close()
        app = application(self.db)
        self.assertEqual(self.command(app, principal=VIEWER)[0], "403 Forbidden")
        self.assertEqual(self.command(app, principal=None)[0], "401 Unauthorized")
        self.assertEqual(self.command(app, principal=OTHER)[1]["error"], "shift_not_closed")
        self.assertEqual(self.command(app, self.payload(amount="590.00"))[1]["error"],
                         "unchanged_cash")
        self.assertEqual(self.command(app, self.payload(reason="free-text"))[1]["error"],
                         "invalid_reason")
        self.assertEqual(self.command(app, key=None)[1]["error"], "invalid_idempotency_key")
        self.assertEqual(self.request(
            app, "GET", "/v1/stations/station-1/shifts/shift-1/correction",
            principal=OTHER,
        )[0], "404 Not Found")
        self.assertEqual(self.request(
            app, "DELETE", "/v1/stations/station-1/shifts/shift-1/correction",
        )[0], "405 Method Not Allowed")
        self.assertEqual(self.request(
            app, "GET", "/v1/stations/station-1/stock/diesel",
        )[0], "404 Not Found")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 0)
        self.db.commit()

    def test_approval_first_and_negative_delta(self):
        self.seed_close()
        self.seed_close(shift="shift-2")
        self.db.execute(APPROVE, ("tenant-a", "station-1", "shift-1", "supervisor", "approve-1"))
        self.db.commit()
        app = application(self.db)
        self.assertEqual(self.command(app)[1]["error"], "shift_already_approved")
        status, fact = self.command(app, self.payload(shift="shift-2", amount="580.00",
                                                       reason="entry_error"))
        self.assertEqual(status, "201 Created")
        self.assertEqual(fact["delta_rupees"], "-10.00")

    def test_server_serialization_abort_retries_whole_command(self):
        self.seed_close()

        class AbortFirstLock:
            """Inject one server-side 40001 inside the real transaction."""

            def __init__(self, connection):
                self.connection = connection
                self.info = connection.info
                self.aborted = False

            def transaction(self):
                return self.connection.transaction()

            def execute(self, query, params=None):
                if not self.aborted and "fuelops_lock_station" in query:
                    self.aborted = True
                    self.connection.execute("""
                        DO $$ BEGIN
                            RAISE EXCEPTION 'synthetic serialization abort'
                                USING ERRCODE = '40001';
                        END; $$
                    """)
                return self.connection.execute(query, params)

        connection = AbortFirstLock(self.db)
        app = application(connection)
        status, fact = self.command(app)
        self.assertTrue(connection.aborted)
        self.assertEqual(status, "201 Created")
        self.assertEqual(self.command(app), ("200 OK", fact))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 1)
        self.db.commit()

    def test_station_lock_timeout_is_bounded_and_not_retried(self):
        self.seed_close()
        holder = self.connect()
        try:
            holder.execute("SELECT fuelops_lock_station(%s, %s)",
                           ("tenant-a", "station-1"))
            app = application(self.db)
            status, body = self.command(app)
            self.assertEqual((status, body), (
                "503 Service Unavailable", {"error": "transaction_lock_timeout"},
            ))
            self.assertEqual(self.db.info.transaction_status.name, "IDLE")
            self.assertEqual(self.db.execute(
                "SELECT count(*) FROM fuelops_shift_cash_correction"
            ).fetchone()[0], 0)
            self.db.commit()
        finally:
            holder.rollback()
            holder.close()
        self.assertEqual(self.command(app)[0], "201 Created")

    def test_deferred_commit_cancellation_is_unknown_and_not_retried(self):
        self.seed_close()
        # A synthetic deferred constraint trigger blocks only at COMMIT,
        # after the correction statement and transaction body have completed.
        self.db.execute("""
            CREATE FUNCTION fuelops_delay_correction_commit()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_sleep(8);
                RETURN NEW;
            END;
            $$;
            CREATE CONSTRAINT TRIGGER fuelops_delay_correction_commit
            AFTER INSERT ON fuelops_shift_cash_correction
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION fuelops_delay_correction_commit();
        """)
        self.db.commit()
        app = application(self.db, deadline=RequestDeadline(2))
        started = time.monotonic()
        status, body = self.command(app)
        elapsed = time.monotonic() - started
        self.assertEqual((status, body), (
            "503 Service Unavailable", {"error": "commit_outcome_unknown"},
        ))
        self.assertLess(elapsed, 6)
        self.assertTrue(self.db.closed)
        # A fresh connection may observe absence, but the API never treats
        # that observation as proof of rollback or automatically replays.
        fresh = self.connect()
        try:
            self.assertEqual(fresh.execute(
                "SELECT count(*) FROM fuelops_shift_cash_correction"
            ).fetchone()[0], 0)
        finally:
            fresh.close()


    def test_server_statement_timeout_fails_closed_and_rolls_back(self):
        self.seed_close()

        class SleepOnLock:
            """Inject a synthetic slow server statement inside the transaction."""
            def __init__(self, connection):
                self.connection = connection
                self.info = connection.info
                self.injected = False

            def transaction(self):
                return self.connection.transaction()

            def execute(self, query, params=None):
                if not self.injected and "fuelops_lock_station" in query:
                    self.injected = True
                    self.connection.execute("SELECT pg_sleep(6)")
                return self.connection.execute(query, params)

        connection = SleepOnLock(self.db)
        app = application(connection)
        self.assertEqual(self.command(app), (
            "503 Service Unavailable", {"error": "transaction_statement_timeout"},
        ))
        self.assertTrue(connection.injected)
        self.assertEqual(self.db.info.transaction_status.name, "IDLE")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 0)
        self.db.commit()
        self.assertEqual(self.command(app)[0], "201 Created")

    def test_request_deadline_cancels_blocking_statement_before_commit(self):
        self.seed_close()

        class SlowStatement:
            """Hold a real server statement beyond the request budget."""
            def __init__(self, connection):
                self.connection = connection
                self.info = connection.info
                self.injected = False
                self.cancel_calls = 0

            def transaction(self):
                return self.connection.transaction()

            def cancel_safe(self, *, timeout):
                self.cancel_calls += 1
                return self.connection.cancel_safe(timeout=timeout)

            def execute(self, query, params=None):
                if not self.injected and "fuelops_lock_station" in query:
                    self.injected = True
                    # Isolate the watchdog from the normal statement timeout.
                    self.connection.execute(
                        "SELECT set_config('statement_timeout', '8000ms', true)"
                    )
                    self.connection.execute("SELECT pg_sleep(8)")
                return self.connection.execute(query, params)

        connection = SlowStatement(self.db)
        app = application(connection, deadline=RequestDeadline(2))
        started = time.monotonic()
        self.assertEqual(self.command(app), (
            "503 Service Unavailable", {"error": "request_deadline_exceeded"},
        ))
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(connection.cancel_calls, 1)
        self.assertEqual(self.db.info.transaction_status.name, "IDLE")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 0)
        self.db.commit()
        # The watchdog was joined before rollback/lease reuse.
        self.assertEqual(self.command(application(self.db))[0], "201 Created")

    def test_lost_commit_acknowledgement_requires_explicit_exact_replay(self):
        self.seed_close()

        class LostCommitAcknowledgement:
            """Commit on the server, then simulate a lost transport acknowledgement."""
            def __init__(self, connection):
                self.connection = connection
                self.info = connection.info

            def execute(self, query, params=None):
                return self.connection.execute(query, params)

            def close(self):
                self.connection.close()

            @contextmanager
            def transaction(self):
                with self.connection.transaction():
                    yield
                error = RuntimeError("synthetic transport secret")
                error.sqlstate = "08006"
                raise error

        lost = LostCommitAcknowledgement(self.db)
        self.assertEqual(self.command(application(lost)), (
            "503 Service Unavailable", {"error": "commit_outcome_unknown"},
        ))
        self.assertTrue(self.db.closed)
        # The first COMMIT actually succeeded. Resolve the ambiguity only by
        # explicitly replaying the identical key/payload/actor on a fresh lease.
        self.db = self.connect()
        app = application(self.db)
        outcome_path = "/v1/stations/station-1/shifts/shift-1/correction/outcome"
        self.assertEqual(self.request(
            app, "GET", outcome_path, key="fix-1",
        )[0], "200 OK")
        status, fact = self.command(app)
        self.assertEqual(status, "200 OK")
        self.assertEqual(fact["corrected_collected_rupees"], "600.00")
        self.assertEqual(self.command(app, self.payload(amount="601.00"))[1]["error"],
                         "idempotency_conflict")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 1)
        self.db.commit()

    def test_outcome_lookup_is_scoped_read_only_and_not_proof_of_rollback(self):
        self.seed_close()
        self.seed_close(shift="shift-2")
        app = application(self.db)
        path = "/v1/stations/station-1/shifts/shift-1/correction/outcome"
        other_path = "/v1/stations/station-1/shifts/shift-2/correction/outcome"
        self.assertEqual(self.request(app, "GET", path, key="fix-1"), (
            "404 Not Found", {"error": "correction_outcome_not_found"},
        ))
        self.assertEqual(self.request(app, "GET", path, principal=VIEWER, key="fix-1")[0],
                         "403 Forbidden")
        self.assertEqual(self.request(app, "GET", path)[1]["error"],
                         "invalid_idempotency_key")
        status, fact = self.command(app)
        self.assertEqual(status, "201 Created")
        self.assertEqual(self.request(app, "GET", path, key="fix-1"),
                         ("200 OK", fact))
        self.assertEqual(self.request(app, "GET", other_path, key="fix-1")[1]["error"],
                         "idempotency_conflict")
        other_actor = Principal("tenant-a", "supervisor-b", "supervisor",
                                frozenset(("station-1",)))
        self.assertEqual(self.request(app, "GET", path, principal=other_actor, key="fix-1")[1]["error"],
                         "idempotency_conflict")
        self.assertEqual(self.request(app, "GET", path, principal=OTHER, key="fix-1")[1]["error"],
                         "correction_outcome_not_found")
        self.db.execute(APPROVE, ("tenant-a", "station-1", "shift-1", "supervisor-a", "approve-1"))
        self.db.commit()
        self.assertEqual(self.request(app, "GET", path, key="fix-1"), ("200 OK", fact))
        self.assertEqual(self.request(app, "POST", path, key="fix-1")[0],
                         "405 Method Not Allowed")
        self.assertEqual(self.db.info.transaction_status.name, "IDLE")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 1)
        self.db.commit()
        self.assertNotIn("idempotency_key", fact)

    def test_waiting_exact_replay_observes_committed_fact(self):
        self.seed_close()
        # Hold the same station lock and insert the first fact without
        # committing. The API worker must wait, then return the original fact.
        self.db.execute(CORRECT, (
            "tenant-a", "station-1", "shift-1", 59000, 60000,
            "cash_count_error", "supervisor-a", "fix-1",
        ))
        started = threading.Event()
        result = {}

        def worker():
            conn = self.connect()
            try:
                result["pid"] = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
                conn.commit()
                started.set()
                result["response"] = self.command(application(conn))
            except Exception as exc:
                result["error"] = exc
            finally:
                conn.close()
                started.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5))
        self.assertIn("pid", result)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            row = self.admin.execute(
                "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                (result["pid"],),
            ).fetchone()
            if row and row[0] == "Lock":
                break
            if not thread.is_alive():
                break
            time.sleep(0.02)
        else:
            self.db.rollback()
            thread.join(5)
            self.fail("worker did not wait on station lock: " + repr(result))
        self.assertTrue(thread.is_alive(), repr(result))
        self.db.commit()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", result)
        self.assertEqual(result["response"][0], "200 OK")
        self.assertEqual(result["response"][1]["corrected_collected_rupees"], "600.00")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM fuelops_shift_cash_correction"
        ).fetchone()[0], 1)
        self.db.commit()


if __name__ == "__main__":
    unittest.main()
