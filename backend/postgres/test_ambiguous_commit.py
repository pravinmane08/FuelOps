import unittest

from postgres.ambiguous_commit import (
    AmbiguousCommitUnresolved,
    resolve_ambiguous_commit,
)


class AmbiguousCommitResolutionTests(unittest.TestCase):
    def test_returns_existing_synthetic_result(self):
        calls = []
        result = resolve_ambiguous_commit(
            lambda: calls.append("lookup") or {"movement_id": "synthetic-001"}
        )
        self.assertEqual(result, {"movement_id": "synthetic-001"})
        self.assertEqual(calls, ["lookup"])

    def test_lookup_failure_propagates_without_replay(self):
        calls = []

        def lookup():
            calls.append("lookup")
            raise RuntimeError("synthetic database unavailable")

        with self.assertRaisesRegex(RuntimeError, "synthetic database unavailable"):
            resolve_ambiguous_commit(lookup)
        self.assertEqual(calls, ["lookup"])

    def test_missing_result_fails_closed_without_replay(self):
        calls = []

        def lookup():
            calls.append("lookup")
            return None

        with self.assertRaises(AmbiguousCommitUnresolved):
            resolve_ambiguous_commit(lookup)
        self.assertEqual(calls, ["lookup"])


if __name__ == "__main__":
    unittest.main()
