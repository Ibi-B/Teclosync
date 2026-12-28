import contextlib, io, json, tempfile, unittest
from teclosync.health import run
from teclosync.health.store import LocalStore

class HealthReportPointerTests(unittest.TestCase):
    def invoke(self, store, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = run.main(["--local-dir", str(store.root), *args], checker=lambda _: True, store=store)
        return code, json.loads(output.getvalue())

    def test_apply_writes_report_then_fixed_current_pointer(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(directory)
            code, summary = self.invoke(store, "--apply")
            self.assertEqual(code, 0)
            self.assertFalse(summary["dryRun"])
            pointer = json.loads(store.get("reports/current.json"))
            self.assertEqual(pointer["runId"], summary["runId"])
            self.assertIn("updatedAt", pointer)
            report = json.loads(store.get("reports/" + summary["runId"] + ".json"))
            self.assertEqual(report["runId"], summary["runId"])
            self.assertNotIn("manifest", report)

    def test_dry_run_does_not_publish_report_or_pointer(self):
        with tempfile.TemporaryDirectory() as directory:
            store = LocalStore(directory)
            code, summary = self.invoke(store)
            self.assertEqual(code, 0)
            self.assertTrue(summary["dryRun"])
            self.assertEqual(store.list_keys("reports"), [])

if __name__ == "__main__":
    unittest.main()
