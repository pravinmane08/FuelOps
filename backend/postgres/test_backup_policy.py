import copy
import unittest

from postgres.backup_policy import plan_backup_retention


NOW = "2026-12-02T12:00:00Z"


def artifact(
    backup_id,
    *,
    created="2026-12-02T11:00:00Z",
    recovery="2026-12-02T11:00:00Z",
    region="region-a",
    domain="domain-a",
    encrypted=True,
    wal=True,
    verified="2026-12-02T11:30:00Z",
    duration=120,
    digest="a" * 64,
):
    return {
        "backup_id": backup_id,
        "created_at": created,
        "recovery_point_at": recovery,
        "sha256": digest,
        "size_bytes": 1024,
        "region": region,
        "failure_domain": domain,
        "encrypted": encrypted,
        "key_ref": "key-synthetic-1",
        "wal_contiguous": wal,
        "restore_verified_at": verified,
        "restore_duration_seconds": duration,
    }


class BackupRetentionPolicyTests(unittest.TestCase):
    def ready_artifacts(self):
        return [
            artifact("backup-primary", region="region-a", domain="domain-a"),
            artifact(
                "backup-replica",
                created="2026-12-02T10:00:00Z",
                recovery="2026-12-02T10:00:00Z",
                region="region-b",
                domain="domain-b",
                verified="2026-12-02T11:00:00Z",
            ),
        ]

    def test_ready_policy_requires_cross_region_copies_and_recent_restore(self):
        result = plan_backup_retention(self.ready_artifacts(), now=NOW)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["recoverable_copy_count"], 2)
        self.assertEqual(result["failure_domain_count"], 2)
        self.assertEqual(result["region_count"], 2)
        self.assertFalse(result["deletion_performed"])

    def test_blocks_when_rpo_is_exceeded(self):
        items = self.ready_artifacts()
        for item in items:
            item["recovery_point_at"] = "2026-12-02T10:00:00Z"
        result = plan_backup_retention(items, now=NOW, max_rpo_seconds=1800)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("rpo_objective_exceeded", result["issues"])

    def test_blocks_when_latest_restore_test_exceeds_rto(self):
        items = self.ready_artifacts()
        items[0]["restore_duration_seconds"] = 900
        items[1]["restore_verified_at"] = "2026-12-02T11:15:00Z"
        result = plan_backup_retention(items, now=NOW, max_rto_seconds=600)
        self.assertIn("rto_objective_exceeded", result["issues"])

    def test_blocks_stale_restore_verification(self):
        items = self.ready_artifacts()
        for item in items:
            item["created_at"] = "2026-10-01T00:00:00Z"
            item["recovery_point_at"] = "2026-10-01T00:00:00Z"
            item["restore_verified_at"] = "2026-10-01T00:00:00Z"
        result = plan_backup_retention(items, now=NOW)
        self.assertIn("restore_test_stale", result["issues"])

    def test_blocks_missing_region_and_failure_domain_copy(self):
        items = [
            artifact("backup-one", region="region-a", domain="domain-a"),
            artifact("backup-two", region="region-a", domain="domain-a"),
        ]
        result = plan_backup_retention(items, now=NOW)
        self.assertIn("minimum_failure_domain_copies_missing", result["issues"])
        self.assertIn("required_region_copy_missing", result["issues"])

    def test_blocks_unencrypted_or_non_contiguous_wal_copies(self):
        items = self.ready_artifacts()
        items[0]["encrypted"] = False
        items[1]["wal_contiguous"] = False
        result = plan_backup_retention(items, now=NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("backup_encryption_unverified", result["issues"])
        self.assertIn("no_recoverable_backup", result["issues"])

    def test_rejects_malformed_or_duplicate_manifest_ids_and_digests(self):
        malformed = self.ready_artifacts()
        malformed[0]["sha256"] = "not-a-digest"
        with self.assertRaisesRegex(ValueError, "backup_manifest_digest_invalid"):
            plan_backup_retention(malformed, now=NOW)
        items = self.ready_artifacts()
        duplicate = [items[0], copy.deepcopy(items[0])]
        with self.assertRaisesRegex(ValueError, "backup_manifest_id_duplicate"):
            plan_backup_retention(duplicate, now=NOW)

    def test_rejects_future_and_inverted_manifest_timestamps(self):
        items = self.ready_artifacts()
        items[0]["created_at"] = "2026-12-03T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "backup_manifest_timestamp_order_invalid"):
            plan_backup_retention(items, now=NOW)
        items = self.ready_artifacts()
        items[0]["recovery_point_at"] = "2026-12-02T11:01:00Z"
        with self.assertRaisesRegex(ValueError, "backup_manifest_timestamp_order_invalid"):
            plan_backup_retention(items, now=NOW)

    def test_retention_buckets_keep_recent_hour_day_week_and_month(self):
        items = self.ready_artifacts()
        items.extend([
            artifact(
                "backup-old-month",
                created="2025-01-01T00:00:00Z",
                recovery="2025-01-01T00:00:00Z",
                region="region-a",
                domain="domain-c",
                verified="2025-01-02T00:00:00Z",
            ),
            artifact(
                "backup-old-week",
                created="2026-10-01T00:00:00Z",
                recovery="2026-10-01T00:00:00Z",
                region="region-a",
                domain="domain-d",
                verified="2026-10-02T00:00:00Z",
            ),
        ])
        result = plan_backup_retention(items, now=NOW)
        self.assertIn("backup-primary", result["retained_backup_ids"])
        self.assertIn("backup-replica", result["retained_backup_ids"])
        self.assertIn("backup-old-month", result["expiry_candidates"])
        self.assertNotIn("backup-old-week", result["expiry_candidates"])

    def test_blocked_policy_never_offers_expiry_candidates(self):
        items = [
            artifact(
                "backup-old-a",
                created="2025-01-01T00:00:00Z",
                recovery="2025-01-01T00:00:00Z",
                region="region-a",
                domain="domain-a",
                verified="2025-01-02T00:00:00Z",
            ),
            artifact(
                "backup-old-b",
                created="2025-01-02T00:00:00Z",
                recovery="2025-01-02T00:00:00Z",
                region="region-b",
                domain="domain-b",
                verified="2025-01-03T00:00:00Z",
            ),
        ]
        result = plan_backup_retention(items, now=NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["expiry_candidates"], [])
        self.assertFalse(result["deletion_performed"])

    def test_empty_inventory_is_blocked_and_never_deletes(self):
        result = plan_backup_retention([], now=NOW)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("backup_inventory_empty", result["issues"])
        self.assertEqual(result["expiry_candidates"], [])
        self.assertFalse(result["deletion_performed"])

    def test_rejects_invalid_policy_bounds_and_boolean_integer_values(self):
        with self.assertRaisesRegex(ValueError, "backup_policy_rpo_invalid"):
            plan_backup_retention(self.ready_artifacts(), now=NOW, max_rpo_seconds=True)
        with self.assertRaisesRegex(ValueError, "backup_policy_minimum_copies_invalid"):
            plan_backup_retention(self.ready_artifacts(), now=NOW, minimum_copies=0)
        with self.assertRaisesRegex(ValueError, "backup_policy_regions_invalid"):
            plan_backup_retention(
                self.ready_artifacts(), now=NOW,
                required_regions=("region-a", "region-a"),
            )

    def test_is_deterministic_and_does_not_mutate_input(self):
        items = self.ready_artifacts()
        original = copy.deepcopy(items)
        first = plan_backup_retention(items, now=NOW)
        second = plan_backup_retention(items, now=NOW)
        self.assertEqual(first, second)
        self.assertEqual(items, original)


if __name__ == "__main__":
    unittest.main()
