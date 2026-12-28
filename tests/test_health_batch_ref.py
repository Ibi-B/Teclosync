import contextlib, hashlib, io, json, tempfile, unittest
from datetime import datetime, timedelta, timezone
from teclosync.health import run, state
from teclosync.health.ledger import Ledger, key
from teclosync.health.store import LocalStore

U1 = "http://h1.example/get.php?username=u1&password=p1"


def put_batch(store, bid, lines):
    body = ("\n".join(lines) + "\n").encode()
    meta = {"schema": 1, "batchId": bid, "count": len(lines),
            "sha256": hashlib.sha256(body).hexdigest()}
    store.put(f"incoming/{bid}.txt", body)
    store.put(f"incoming/{bid}.meta.json", json.dumps(meta).encode())


def go(store, ok=True, *extra, checker=None):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = run.main(["--local-dir", str(store.root), *extra], checker=checker or (lambda u: ok), store=store)
    return code, json.loads(buf.getvalue())


class CountingStore(LocalStore):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.puts = []

    def put(self, path, *args, **kwargs):
        self.puts.append(path)
        return super().put(path, *args, **kwargs)


def limited(_url):
    return {"healthy": False, "inconclusive": True, "reason_code": "rate_limited",
            "sampled_streams": 10, "sample_population": 50, "sample_passed": 0,
            "sample_failed": 0, "sample_inconclusive": 10, "sample_required": 2,
            "sample_population_complete": True}


class BatchReferenceTests(unittest.TestCase):
    def setUp(self):
        self._workers = run.WORKERS
        run.WORKERS = 1

    def tearDown(self):
        run.WORKERS = self._workers

    def test_reference_is_cleared_once_a_deferred_source_resolves(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "resume", [U1])
            go(st, True, "--apply", "--max-seconds", "0")
            ledger, _, _ = state.load(st)
            self.assertEqual(ledger.entries[key(U1)].batch_ref, {"batchId": "resume", "index": 1})

            go(st, True, "--apply")
            ledger, _, _ = state.load(st)
            self.assertIsNone(ledger.entries[key(U1)].batch_ref)
            self.assertEqual(json.loads(st.get("reports/batches/resume.json"))["items"][0]["status"], "healthy")

            counting = CountingStore(d)
            code, summary = go(counting, True, "--apply", "--reuse-hours", "0")
            self.assertEqual(summary["checked"], 1)
            self.assertNotIn("reports/batches/resume.json", counting.puts)

    def test_reference_is_dropped_on_the_run_after_the_batch_is_processed(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "once", [U1])
            go(st, True, "--apply")
            ledger, _, _ = state.load(st)
            self.assertEqual(ledger.entries[key(U1)].batch_ref, {"batchId": "once", "index": 1})

            counting = CountingStore(d)
            go(counting, True, "--apply")
            ledger, _, _ = state.load(counting)
            self.assertIsNone(ledger.entries[key(U1)].batch_ref)
            self.assertNotIn("reports/batches/once.json", counting.puts)

    def test_unresolved_source_keeps_its_reference(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "waiting", [U1])
            go(st, True, "--apply", checker=limited)
            go(st, True, "--apply", checker=limited)
            ledger, _, _ = state.load(st)
            entry = ledger.entries[key(U1)]
            self.assertEqual(entry.batch_ref, {"batchId": "waiting", "index": 1})
            self.assertIsNone(entry.last_result)


class ReuseHoursTests(unittest.TestCase):
    def setUp(self):
        self._workers = run.WORKERS
        run.WORKERS = 1

    def tearDown(self):
        run.WORKERS = self._workers

    def test_zero_disables_reuse_and_default_keeps_it(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "z", [U1])
            go(st, True, "--apply")
            calls = []
            go(st, True, "--apply", checker=lambda url: calls.append(url) or True)
            self.assertEqual(calls, [])
            go(st, True, "--apply", "--reuse-hours", "0", checker=lambda url: calls.append(url) or True)
            self.assertEqual(len(calls), 1)

    def test_out_of_range_values_are_rejected(self):
        for value in ("-1", "169"):
            with tempfile.TemporaryDirectory() as d:
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                    run.main(["--local-dir", d, "--reuse-hours", value], checker=lambda u: True, store=LocalStore(d))

    def test_ledger_never_reuses_with_a_zero_window(self):
        now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
        ledger = Ledger()
        ledger.add(U1)
        k = key(U1)
        ledger.record(k, True, now, {"healthy": True})
        self.assertTrue(ledger.reusable(k, now, timedelta(hours=1)))
        self.assertFalse(ledger.reusable(k, now, timedelta(0)))
        self.assertTrue(ledger.due(k, now, timedelta(0)))


if __name__ == "__main__":
    unittest.main()
