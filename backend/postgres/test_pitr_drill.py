import unittest

from postgres.pitr_drill import (
    _is_wal_name,
    _require_enabled,
    _verify_recovery_snapshot,
    run_pitr_drill,
)


class PointInTimeRecoveryDrillTests(unittest.TestCase):
    def test_requires_exact_opt_in(self):
        for value in (None, "", "true", "yes", "0"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(RuntimeError, "pitr_drill_not_explicitly_enabled"):
                    _require_enabled(value)
        self.assertIsNone(_require_enabled("1"))

    def test_disabled_run_stops_before_docker_access(self):
        with self.assertRaisesRegex(RuntimeError, "pitr_drill_not_explicitly_enabled"):
            run_pitr_drill(enabled="false")

    def test_accepts_exact_wal_segment_name(self):
        self.assertTrue(_is_wal_name("00000001000000000000000A"))

    def test_rejects_non_segment_archive_names_as_targets(self):
        for value in (
            "",
            "00000001000000000000000Z",
            "000000010000000000000003.00000028.backup",
            "00000002.history",
            "00000001000000000000000A.partial",
        ):
            with self.subTest(value=value):
                self.assertFalse(_is_wal_name(value))

    def test_accepts_exact_point_in_time_snapshot(self):
        self.assertEqual(
            _verify_recovery_snapshot("1", "0", "f"),
            {
                "before_target_rows": 1,
                "after_target_rows": 0,
                "promoted": True,
            },
        )

    def test_rejects_missing_pre_target_fact(self):
        with self.assertRaisesRegex(RuntimeError, "pitr_recovery_snapshot_mismatch"):
            _verify_recovery_snapshot("0", "0", "f")

    def test_rejects_post_target_fact(self):
        with self.assertRaisesRegex(RuntimeError, "pitr_recovery_snapshot_mismatch"):
            _verify_recovery_snapshot("1", "1", "f")

    def test_rejects_unpromoted_recovery(self):
        with self.assertRaisesRegex(RuntimeError, "pitr_recovery_snapshot_mismatch"):
            _verify_recovery_snapshot("1", "0", "t")


if __name__ == "__main__":
    unittest.main()
