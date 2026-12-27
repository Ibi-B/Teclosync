import io
import unittest
from urllib.error import HTTPError

from unittest.mock import patch

from scripts.inspect_production_r2 import archive_pointer_report, read_cloudflare_json


class Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self):
        return self.payload


class ProductionAuditRetryTests(unittest.TestCase):
    def test_cloudflare_transient_500_is_retried(self):
        transient = HTTPError(
            "https://api.cloudflare.com/test",
            500,
            "Internal Server Error",
            {},
            io.BytesIO(b"temporary"),
        )
        response = Response(b'{"success":true,"result":{"rules":[]}}')

        with (
            patch("scripts.inspect_production_r2.urlopen", side_effect=[transient, response]) as urlopen,
            patch("scripts.inspect_production_r2.time.sleep") as sleep,
        ):
            result = read_cloudflare_json(
                "https://api.cloudflare.com/test",
                {"Authorization": "Bearer test"},
            )

        self.assertTrue(result["success"])
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once()

    def test_non_retryable_cloudflare_error_is_not_retried(self):
        error = HTTPError(
            "https://api.cloudflare.com/test",
            403,
            "Forbidden",
            {},
            io.BytesIO(b"forbidden"),
        )

        with (
            patch("scripts.inspect_production_r2.urlopen", side_effect=error) as urlopen,
            patch("scripts.inspect_production_r2.time.sleep") as sleep,
        ):
            with self.assertRaises(HTTPError):
                read_cloudflare_json(
                    "https://api.cloudflare.com/test",
                    {"Authorization": "Bearer test"},
                )

        self.assertEqual(urlopen.call_count, 1)
        sleep.assert_not_called()


class ArchivePointerReportTests(unittest.TestCase):
    PREFIX = "telclosync/state/archive/"

    def keys(self, *names):
        return {f"{self.PREFIX}run-1/{name}" for name in names}

    def slim_pointer(self, **overrides):
        pointer = {
            "run_id": "run-1",
            "manifest_key": f"{self.PREFIX}run-1/manifest.json",
            "state_key": None,
            "archive": {"slim": True, "retained_artifacts": ["tv-catalog.jsonl.zst"]},
        }
        pointer.update(overrides)
        return pointer

    def full_pointer(self, **overrides):
        pointer = {
            "run_id": "run-1",
            "manifest_key": f"{self.PREFIX}run-1/manifest.json",
            "state_key": f"{self.PREFIX}run-1/teclo-sync.db",
            "state_sha256": "a" * 64,
        }
        pointer.update(overrides)
        return pointer

    def report(self, pointer, keys, key=None):
        return archive_pointer_report(
            self.PREFIX, key or f"{self.PREFIX}run-1/pointer.json", pointer, keys
        )

    def test_full_archive_pointer_is_still_valid(self):
        keys = self.keys("manifest.json", "teclo-sync.db", "pointer.json")

        result = self.report(self.full_pointer(), keys)

        self.assertTrue(result["references_valid_archive_objects"])
        self.assertFalse(result["slim"])

    def test_full_archive_pointer_with_missing_database_is_invalid(self):
        keys = self.keys("manifest.json", "pointer.json")

        self.assertFalse(self.report(self.full_pointer(), keys)["references_valid_archive_objects"])

    def test_full_archive_pointer_with_wrong_database_path_is_invalid(self):
        pointer = self.full_pointer(state_key=f"{self.PREFIX}run-2/teclo-sync.db")
        keys = self.keys("manifest.json", "pointer.json") | {pointer["state_key"]}

        self.assertFalse(self.report(pointer, keys)["references_valid_archive_objects"])

    def test_slim_pointer_with_its_objects_is_valid(self):
        keys = self.keys("manifest.json", "tv-catalog.jsonl.zst", "pointer.json")

        result = self.report(self.slim_pointer(), keys)

        self.assertTrue(result["references_valid_archive_objects"])
        self.assertTrue(result["slim"])

    def test_slim_pointer_with_missing_retained_artifact_is_invalid(self):
        keys = self.keys("manifest.json", "pointer.json")

        self.assertFalse(self.report(self.slim_pointer(), keys)["references_valid_archive_objects"])

    def test_slim_pointer_must_not_carry_a_state_key(self):
        keys = self.keys("manifest.json", "tv-catalog.jsonl.zst", "pointer.json", "teclo-sync.db")
        pointer = self.slim_pointer(state_key=f"{self.PREFIX}run-1/teclo-sync.db")

        self.assertFalse(self.report(pointer, keys)["references_valid_archive_objects"])

    def test_slim_pointer_with_empty_or_unsafe_retained_list_is_invalid(self):
        keys = self.keys("manifest.json", "tv-catalog.jsonl.zst", "pointer.json")
        for retained in ([], ["../x"], ["sub/tv-catalog.jsonl.zst"], [5], "tv-catalog.jsonl.zst"):
            pointer = self.slim_pointer(archive={"slim": True, "retained_artifacts": retained})
            with self.subTest(retained=retained):
                self.assertFalse(self.report(pointer, keys)["references_valid_archive_objects"])

    def test_pointer_outside_archive_prefix_or_wrong_run_is_invalid(self):
        keys = self.keys("manifest.json", "tv-catalog.jsonl.zst", "pointer.json")
        outside = self.slim_pointer(manifest_key="telclosync/state/current/run-1/manifest.json")
        wrong_run = self.slim_pointer(run_id="run-2")

        self.assertFalse(self.report(outside, keys)["references_valid_archive_objects"])
        self.assertFalse(self.report(wrong_run, keys)["references_valid_archive_objects"])

    def test_non_dict_pointer_is_invalid_not_an_error(self):
        result = self.report(["not", "a", "pointer"], set())

        self.assertFalse(result["references_valid_archive_objects"])


if __name__ == "__main__":
    unittest.main()
