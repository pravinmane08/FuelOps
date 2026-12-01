"""Synthetic PostgreSQL contracts for cross-worker pool metrics aggregation."""
import os
import unittest
import uuid

try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None

from postgres.migrate import apply_migrations
from postgres.metrics_aggregation import (
    aggregate_worker_snapshots,
    publish_worker_snapshot,
    retire_worker_snapshot,
)
from postgres.metrics_exposition import render_prometheus_pool_metrics

DSN = os.environ.get("FUELOPS_POSTGRES_DSN")
ENABLED = bool(DSN and psycopg)

WORKER_A = "11111111-1111-4111-8111-111111111111"
WORKER_B = "22222222-2222-4222-8222-222222222222"


def pool_snapshot(
    *, max_size=4, total=2, idle=1, leased=1, creating=0, waiting=2,
    created=1, reused=2, waits=4,
):
    return {
        "max_size": max_size,
        "total": total,
        "idle": idle,
        "leased": leased,
        "creating": creating,
        "waiting": waiting,
        "closed": False,
        "counters": {
            "acquisitions": created + reused,
            "created": created,
            "reused": reused,
            "waits": waits,
            "acquire_timeouts": 0,
            "connect_failures": 0,
            "discarded": 0,
            "closed_idle": 0,
        },
    }


@unittest.skipUnless(
    ENABLED,
    "set FUELOPS_POSTGRES_DSN to a disposable synthetic PostgreSQL database",
)
class PostgresMetricsAggregationTests(unittest.TestCase):
    def setUp(self):
        self.schema = "fuelops_metrics_" + uuid.uuid4().hex
        self.admin = psycopg.connect(DSN, autocommit=True)
        self.admin.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema))
        )
        self.db = psycopg.connect(DSN)
        self.db.execute(
            sql.SQL("SET search_path TO {}").format(sql.Identifier(self.schema))
        )
        self.db.commit()
        apply_migrations(self.db, expected_schema=self.schema)

    def tearDown(self):
        self.db.close()
        self.admin.execute(
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(self.schema))
        )
        self.admin.close()

    def test_sums_live_workers_and_renders_worker_count_without_ids(self):
        publish_worker_snapshot(self.db, WORKER_A, pool_snapshot())
        publish_worker_snapshot(
            self.db, WORKER_B,
            pool_snapshot(
                max_size=3, total=1, idle=0, leased=1, waiting=1,
                created=1, reused=1, waits=5,
            ),
        )
        result = aggregate_worker_snapshots(self.db)
        self.assertEqual(self.db.info.transaction_status.name, "IDLE")
        self.assertEqual(result["worker_count"], 2)
        aggregate = result["pool_snapshot"]
        self.assertEqual(aggregate["max_size"], 7)
        self.assertEqual(aggregate["total"], 3)
        self.assertEqual(aggregate["idle"], 1)
        self.assertEqual(aggregate["leased"], 2)
        self.assertEqual(aggregate["waiting"], 3)
        self.assertEqual(aggregate["counters"]["acquisitions"], 5)
        self.assertEqual(aggregate["counters"]["waits"], 9)

        rendered = render_prometheus_pool_metrics(
            aggregate, worker_count=result["worker_count"], max_pool_size=4096,
        )
        self.assertIn("fuelops_postgres_pool_workers 2", rendered)
        self.assertIn("fuelops_postgres_pool_max_size 7", rendered)
        self.assertIn("fuelops_postgres_pool_connections 3", rendered)
        self.assertNotIn(WORKER_A, rendered)
        self.assertNotIn(WORKER_B, rendered)

    def test_republishing_same_instance_replaces_instead_of_double_counting(self):
        publish_worker_snapshot(self.db, WORKER_A, pool_snapshot())
        publish_worker_snapshot(
            self.db, WORKER_A,
            pool_snapshot(created=2, reused=3, waits=8),
        )
        result = aggregate_worker_snapshots(self.db)
        self.assertEqual(result["worker_count"], 1)
        self.assertEqual(result["pool_snapshot"]["counters"]["acquisitions"], 5)
        self.assertEqual(result["pool_snapshot"]["counters"]["waits"], 8)

    def test_stale_workers_are_excluded_and_pruned_on_next_publish(self):
        publish_worker_snapshot(self.db, WORKER_A, pool_snapshot())
        publish_worker_snapshot(self.db, WORKER_B, pool_snapshot())
        self.db.execute(
            "UPDATE fuelops_operations_metrics_worker_snapshot"
            " SET captured_at = clock_timestamp() - INTERVAL '2 minutes'"
            " WHERE worker_instance_id = %s",
            (WORKER_A,),
        )
        self.db.commit()

        result = aggregate_worker_snapshots(self.db, stale_after_seconds=30)
        self.assertEqual(result["worker_count"], 1)
        publish_worker_snapshot(
            self.db, "33333333-3333-4333-8333-333333333333",
            pool_snapshot(), stale_after_seconds=30,
        )
        remaining = self.db.execute(
            "SELECT count(*) FROM fuelops_operations_metrics_worker_snapshot"
        ).fetchone()[0]
        self.assertEqual(remaining, 2)

    def test_graceful_retirement_removes_only_the_selected_worker(self):
        publish_worker_snapshot(self.db, WORKER_A, pool_snapshot())
        publish_worker_snapshot(self.db, WORKER_B, pool_snapshot())
        retire_worker_snapshot(self.db, WORKER_A)
        result = aggregate_worker_snapshots(self.db)
        self.assertEqual(result["worker_count"], 1)

    def test_no_active_workers_and_worker_limit_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "no_active_worker_snapshots"):
            aggregate_worker_snapshots(self.db)
        publish_worker_snapshot(self.db, WORKER_A, pool_snapshot())
        publish_worker_snapshot(self.db, WORKER_B, pool_snapshot())
        with self.assertRaisesRegex(ValueError, "active_worker_limit_exceeded"):
            aggregate_worker_snapshots(self.db, max_workers=1)

    def test_invalid_identity_and_snapshot_are_rejected_before_write(self):
        with self.assertRaisesRegex(ValueError, "worker_instance_id_invalid"):
            publish_worker_snapshot(self.db, "not-a-uuid", pool_snapshot())
        closed = pool_snapshot()
        closed["closed"] = True
        with self.assertRaisesRegex(ValueError, "closed_worker_snapshot"):
            publish_worker_snapshot(self.db, WORKER_A, closed)
        extra = pool_snapshot()
        extra["station"] = "synthetic-station"
        with self.assertRaisesRegex(ValueError, "invalid_pool_metrics_snapshot"):
            publish_worker_snapshot(self.db, WORKER_A, extra)
        count = self.db.execute(
            "SELECT count(*) FROM fuelops_operations_metrics_worker_snapshot"
        ).fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
