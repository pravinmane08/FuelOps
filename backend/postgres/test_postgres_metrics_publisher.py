"""Disposable PostgreSQL integration for the metrics publisher lifecycle."""
import os
import time
import unittest
import uuid

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.connection_pool import SyntheticConnectionPool
from postgres.metrics_aggregation import aggregate_worker_snapshots
from postgres.metrics_publisher import WorkerMetricsPublisher
from postgres.migrate import apply_migrations


DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)
WORKER_ID = "44444444-4444-4444-8444-444444444444"


def pool_snapshot():
    return {
        "max_size": 4,
        "total": 2,
        "idle": 2,
        "leased": 0,
        "creating": 0,
        "waiting": 0,
        "closed": False,
        "counters": {
            "acquisitions": 2,
            "created": 1,
            "reused": 1,
            "waits": 0,
            "acquire_timeouts": 0,
            "connect_failures": 0,
            "discarded": 0,
            "closed_idle": 0,
        },
    }


class FakeObservedPool:
    def metrics_snapshot(self):
        return pool_snapshot()


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresMetricsPublisherTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_publisher_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema))
        )
        self.db = psycopg.connect(DSN, connect_timeout=2)
        self.db.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema))
        )
        self.db.commit()
        apply_migrations(self.db, expected_schema=self.schema)
        self.writer_pool = None
        self.publisher = None

    def tearDown(self):
        if self.publisher is not None:
            self.publisher.close(timeout_seconds=3)
        if self.writer_pool is not None:
            self.writer_pool.close()
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.admin.close()

    def test_background_publisher_persists_and_retires_through_bounded_pool(self):
        def connect(deadline=None):
            connection = psycopg.connect(DSN, connect_timeout=2)
            connection.execute(
                sql.SQL("SET search_path TO {}").format(
                    sql.Identifier(self.schema)
                )
            )
            connection.commit()
            return connection

        self.writer_pool = SyntheticConnectionPool(
            connect, max_size=1, acquire_timeout=0.5,
        )
        self.publisher = WorkerMetricsPublisher(
            FakeObservedPool(),
            self.writer_pool,
            interval_seconds=1,
            stale_after_seconds=30,
            worker_instance_id=WORKER_ID,
        )
        self.publisher.start()

        deadline = time.monotonic() + 3
        count = 0
        while time.monotonic() < deadline:
            count = self.db.execute(
                "SELECT count(*) FROM fuelops_operations_metrics_worker_snapshot"
            ).fetchone()[0]
            self.db.commit()
            if count == 1:
                break
            time.sleep(0.01)
        self.assertEqual(count, 1)

        aggregate = aggregate_worker_snapshots(self.db)
        self.assertEqual(aggregate["worker_count"], 1)
        self.assertEqual(aggregate["pool_snapshot"]["max_size"], 4)

        self.assertTrue(self.publisher.close(timeout_seconds=3))
        remaining = self.db.execute(
            "SELECT count(*) FROM fuelops_operations_metrics_worker_snapshot"
        ).fetchone()[0]
        self.db.commit()
        self.assertEqual(remaining, 0)
        status = self.publisher.status_snapshot()
        self.assertEqual(status["state"], "stopped")
        self.assertGreaterEqual(status["publish_successes"], 1)
        self.assertTrue(status["retired"])

        writer_snapshot = self.writer_pool.metrics_snapshot()
        self.assertEqual(writer_snapshot["leased"], 0)
        self.assertEqual(writer_snapshot["idle"], 1)
        with self.assertRaisesRegex(ValueError, "no_active_worker_snapshots"):
            aggregate_worker_snapshots(self.db)


if __name__ == "__main__":
    unittest.main()
