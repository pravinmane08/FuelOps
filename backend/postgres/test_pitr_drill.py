import unittest

from postgres.pitr_drill import (
    _parse_archive_state,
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

    def test_parses_archiver_state(self):
        self.assertEqual(
            _parse_archive_state("7|00000001000000000000000A"),
            (7, "00000001000000000000000A"),
        )

    def test_parses_empty_archive_state(self):
        self.assertEqual(_parse_archive_state("0|"), (0, ""))

    def test_rejects_malformed_archiver_state(self):
        for value in (None, "", "wal", "x|00000001000000000000000A",
                      "1|short", "1|00000001000000000000000Z", "1|" + "A" * 90):
            with self.subTest(value=value):
                with self.assertRaisesRegex(RuntimeError, "pitr_archive_state_invalid"):
                    _parse_archive_state(value)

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
