"""Pure safety/configuration tests for the synthetic backup/restore drill."""
import unittest

from postgres.backup_restore_drill import (
    _client_major,
    _database_url,
    _parse_test_dsn,
    _require_enabled,
)


VALID_DSN = "postgresql://fuelops_test:fuelops_test@localhost:5432/fuelops_test"


class BackupRestoreDrillGuardTests(unittest.TestCase):
    def test_accepts_only_the_documented_loopback_synthetic_dsn(self):
        config = _parse_test_dsn(VALID_DSN)
        self.assertEqual(config, {
            "host": "localhost",
            "port": 5432,
            "user": "fuelops_test",
            "password": "fuelops_test",
            "database": "fuelops_test",
        })
        loopback = _parse_test_dsn(
            "postgres://fuelops_test:synthetic%3Asecret@127.0.0.1/fuelops_test"
        )
        self.assertEqual(loopback["password"], "synthetic:secret")
        self.assertEqual(loopback["port"], 5432)

    def test_rejects_remote_hosts_and_non_loopback_addresses(self):
        for host in (
            "db.synthetic.invalid", "192.0.2.10", "0.0.0.0", "[::1]",
        ):
            with self.subTest(host=host), self.assertRaises(ValueError):
                _parse_test_dsn(
                    f"postgresql://fuelops_test:synthetic@{host}:5432/fuelops_test"
                )

    def test_rejects_wrong_database_user_port_and_zero_port(self):
        invalid = (
            "postgresql://fuelops_test:synthetic@localhost:5432/postgres",
            "postgresql://other:synthetic@localhost:5432/fuelops_test",
            "postgresql://fuelops_test:synthetic@localhost:5433/fuelops_test",
            "postgresql://fuelops_test:synthetic@localhost:0/fuelops_test",
        )
        for dsn in invalid:
            with self.subTest(dsn=dsn), self.assertRaises(ValueError):
                _parse_test_dsn(dsn)

    def test_rejects_query_fragment_missing_password_and_non_uri_dsn(self):
        invalid = (
            VALID_DSN + "?sslmode=require",
            VALID_DSN + "#fragment",
            "postgresql://fuelops_test@localhost:5432/fuelops_test",
            "host=localhost dbname=fuelops_test user=fuelops_test",
            "",
            None,
        )
        for dsn in invalid:
            with self.subTest(dsn=dsn), self.assertRaises(ValueError):
                _parse_test_dsn(dsn)

    def test_drill_requires_explicit_opt_in(self):
        for value in (None, "", "0", "true", "yes"):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                _require_enabled(value)
        _require_enabled("1")

    def test_database_url_quotes_credentials_and_target_database(self):
        config = _parse_test_dsn(
            "postgresql://fuelops_test:synthetic%3Asecret@localhost:5432/fuelops_test"
        )
        self.assertEqual(
            _database_url(config, "fuelops_restore_abc"),
            "postgresql://fuelops_test:synthetic%3Asecret@localhost:5432/fuelops_restore_abc",
        )

    def test_client_version_parser_requires_a_numeric_major(self):
        self.assertEqual(_client_major("pg_dump (PostgreSQL) 16.11"), 16)
        with self.assertRaisesRegex(RuntimeError, "backup_restore_client_version_invalid"):
            _client_major("unknown client version")


if __name__ == "__main__":
    unittest.main()
