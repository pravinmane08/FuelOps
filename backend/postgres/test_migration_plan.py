"""Driver-independent contracts for the read-only migration preflight."""
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest

from postgres.migration_plan import plan_migrations
from postgres.migrate import apply_migrations


class Result:
    def __init__(self, rows):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class FakeConnection:
    def __init__(self, *, schema="fuelops_test", history=None, history_exists=True):
        self.schema = schema
        self.history = list(history or ())
        self.history_exists = history_exists
        self.statements = []

    def execute(self, statement, params=None, **kwargs):
        normalized = " ".join(statement.split())
        self.statements.append(normalized)
        if normalized.startswith("SELECT current_schema()"):
            relation = "fuelops_test.fuelops_schema_migration" if self.history_exists else None
            return Result([(self.schema, relation)])
        if normalized.startswith("SELECT version, checksum"):
            return Result(self.history)
        raise AssertionError("unexpected SQL in read-only preflight: " + normalized)

    class _Transaction:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

    def transaction(self):
        return self._Transaction()


class MigrationPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.first = self.write("0001_ledger.sql", "CREATE TABLE synthetic_one (id integer);\n")
        self.third = self.write("0003_audit.sql", "CREATE TABLE synthetic_three (id integer);\n")

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, content):
        path = self.directory / name
        path.write_text(content, encoding="utf-8")
        return path

    def checksum(self, path):
        return sha256(path.read_bytes()).hexdigest()

    def test_empty_history_returns_pending_files_and_executes_select_only(self):
        connection = FakeConnection(history_exists=False)
        plan = plan_migrations(connection, expected_schema="fuelops_test", migration_dir=self.directory)
        self.assertEqual(plan["status"], "pending")
        self.assertEqual(plan["applied"], ())
        self.assertEqual(plan["pending"], ("0001_ledger.sql", "0003_audit.sql"))
        self.assertEqual(plan["blockers"], ())
        self.assertTrue(all(statement.startswith("SELECT") for statement in connection.statements))

    def test_matching_applied_prefix_returns_only_later_migrations(self):
        connection = FakeConnection(history=[("0001_ledger.sql", self.checksum(self.first))])
        plan = plan_migrations(connection, expected_schema="fuelops_test", migration_dir=self.directory)
        self.assertEqual(plan["status"], "pending")
        self.assertEqual(plan["applied"], ("0001_ledger.sql",))
        self.assertEqual(plan["pending"], ("0003_audit.sql",))

    def test_checksum_drift_blocks_plan(self):
        connection = FakeConnection(history=[("0001_ledger.sql", "0" * 64)])
        plan = plan_migrations(connection, expected_schema="fuelops_test", migration_dir=self.directory)
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("migration_checksum_mismatch:0001_ledger.sql", plan["blockers"])

    def test_missing_applied_file_blocks_plan(self):
        connection = FakeConnection(history=[("0002_removed.sql", "0" * 64)])
        plan = plan_migrations(connection, expected_schema="fuelops_test", migration_dir=self.directory)
        self.assertIn("migration_file_missing:0002_removed.sql", plan["blockers"])

    def test_pending_earlier_file_before_applied_later_file_blocks_plan(self):
        connection = FakeConnection(history=[("0003_audit.sql", self.checksum(self.third))])
        plan = plan_migrations(connection, expected_schema="fuelops_test", migration_dir=self.directory)
        self.assertIn("migration_order_gap:0001_ledger.sql", plan["blockers"])

    def test_schema_mismatch_blocks_before_history_read(self):
        connection = FakeConnection(
            schema="public",
            history=[("0001_ledger.sql", self.checksum(self.first))],
        )
        plan = plan_migrations(connection, expected_schema="fuelops_test", migration_dir=self.directory)
        self.assertEqual(plan["status"], "blocked")
        self.assertIn("migration_schema_mismatch", plan["blockers"])
        self.assertEqual(len(connection.statements), 1)

    def test_invalid_and_duplicate_migration_versions_block_plan(self):
        self.write("0001_duplicate.sql", "SELECT 1;\n")
        self.write("README.sql", "SELECT 1;\n")
        connection = FakeConnection(history_exists=False)
        plan = plan_migrations(connection, expected_schema="fuelops_test", migration_dir=self.directory)
        self.assertIn("migration_version_duplicate:0001", plan["blockers"])
        self.assertIn("migration_filename_invalid:README.sql", plan["blockers"])

    def test_apply_refuses_drift_before_any_ddl(self):
        connection = FakeConnection(history=[("0001_ledger.sql", "0" * 64)])
        with self.assertRaisesRegex(ValueError, "migration_checksum_mismatch"):
            apply_migrations(
                connection, expected_schema="fuelops_test", migration_dir=self.directory
            )
        self.assertTrue(all(statement.startswith("SELECT") for statement in connection.statements))

    def test_expected_schema_must_be_a_safe_identifier(self):
        connection = FakeConnection()
        with self.assertRaisesRegex(ValueError, "migration_expected_schema_invalid"):
            plan_migrations(
                connection,
                expected_schema="fuelops_test; DROP SCHEMA public",
                migration_dir=self.directory,
            )
        self.assertEqual(connection.statements, [])


if __name__ == "__main__":
    unittest.main()
