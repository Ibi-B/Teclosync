import json, tempfile, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from teclosync.health import probe, run
from teclosync.health.ledger import Ledger, key, normalize

NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
U = "http://a.example/get.php?username=u&password=p"


class LedgerTests(unittest.TestCase):
    def test_new_entry_pending_and_dead_goes_straight_to_quarantine(self):
        l = Ledger(); l.add(U); k = key(U)
        self.assertEqual(l.entries[k].state, "pending")
        self.assertNotIn(k, l.active_keys())
        l.record(k, False, NOW)
        self.assertEqual(l.entries[k].state, "quarantined")

    def test_active_needs_three_failures(self):
        l = Ledger(); l.add(U); k = key(U); l.record(k, True, NOW)
        for _ in range(2):
            l.record(k, False, NOW)
        self.assertEqual(l.entries[k].state, "active")
        l.record(k, False, NOW)
        self.assertEqual(l.entries[k].state, "quarantined")

    def test_quarantine_cooldown(self):
        l = Ledger(); l.add(U); k = key(U); l.record(k, False, NOW)
        self.assertFalse(l.due(k, NOW + timedelta(days=3)))
        self.assertTrue(l.due(k, NOW + timedelta(days=8)))

    def test_purge_only_quarantined_and_tombstones(self):
        l = Ledger(); l.add(U); k = key(U)
        l.record(k, True, NOW - timedelta(days=300))
        l.record(k, False, NOW - timedelta(days=290))
        self.assertEqual(l.purge(NOW), [])
        l.entries[k].state = "quarantined"
        self.assertEqual(l.purge(NOW), [k])
        self.assertFalse(l.add(U))

    def test_naive_datetime_ok(self):
        l = Ledger(); l.add(U); l.record(key(U), False, datetime(2026, 1, 1)); l.purge(datetime(2026, 12, 1))

    def test_normalize_query_order_and_default_port(self):
        a = "HTTP://A.example:80/get.php?password=p&username=u#x"
        self.assertEqual(key(a), key(U))
        self.assertNotEqual(normalize("http://a.example:8080/x"), normalize("http://a.example/x"))


class ProbeTests(unittest.TestCase):
    def test_valid_stream(self):
        self.assertTrue(probe.valid_stream(b"#EXTM3U\n#EXT-X", ""))
        self.assertTrue(probe.valid_stream(b"\x47" + b"\0" * 187 + b"\x47", ""))
        self.assertFalse(probe.valid_stream(b"<html>expired</html>", "text/html"))
        self.assertFalse(probe.valid_stream(b"<html>x</html>", ""))
        self.assertFalse(probe.valid_stream(b'{"error":"expired"}', "application/json"))
        self.assertFalse(probe.valid_stream(b"", "video/mp2t"))

    def test_sample_is_capped_live_only_and_covers_whole_file(self):
        lines = [f"http://h/live/u/p/{i}" for i in range(5000)] + ["http://h/movie/u/p/1", "#EXTINF"]
        pool = probe.sample_live(lines)
        self.assertEqual(len(pool), probe.MAX_SAMPLE)
        self.assertTrue(all("/movie/" not in s for s in pool))

    def test_early_exit(self):
        calls = []
        def p(s): calls.append(s); return True
        self.assertTrue(probe.check_streams(list("abcdefghij"), 0.2, p))
        self.assertEqual(len(calls), 2)
        calls.clear()
        def f(s): calls.append(s); return False
        self.assertFalse(probe.check_streams(list("abcdefghij"), 0.2, f))
        self.assertEqual(len(calls), 9)

    def _pre(self, payload):
        import io, unittest.mock as m
        class R(io.BytesIO):
            def __enter__(s): return s
            def __exit__(s, *a): return False
        with m.patch.object(probe, "_open", lambda *a, **k: R(payload)):
            return probe.xtream_precheck(U)

    def test_precheck_quirks(self):
        j = lambda **kw: json.dumps({"user_info": kw}).encode()
        for exp in (None, "", "0", 0):
            self.assertTrue(self._pre(j(auth="1", status="ACTIVE", exp_date=exp)), exp)
        self.assertTrue(self._pre(j(auth=1, status="active", exp_date="9999999999")))
        self.assertFalse(self._pre(j(auth=1, status="Active", exp_date="1000")))
        self.assertFalse(self._pre(j(auth=0, status="Active")))
        self.assertFalse(self._pre(j(auth="x", status="Active")))
        self.assertIsNone(self._pre(b"<html>404</html>"))
        self.assertIsNone(self._pre(b"[]"))

    def test_precheck_http_error_is_none(self):
        import unittest.mock as m, urllib.error
        with m.patch.object(probe, "_open", side_effect=urllib.error.HTTPError(U, 404, "nf", {}, None)):
            self.assertIsNone(probe.xtream_precheck(U))

    def test_short_ts_chunks_no_error(self):
        for n in (1, 100, 188, 189):
            probe.valid_stream(b"\x47" * n, "")
        self.assertTrue(probe.valid_stream(b"\x47" * 100, ""))

    def test_precheck_ignores_non_xtream(self):
        self.assertIsNone(probe.xtream_precheck("http://a.example/list.m3u"))


class RunTests(unittest.TestCase):
    def _run(self, d, *extra, ok=True):
        return run.main(["--ledger", f"{d}/l.json", "--manifest", f"{d}/m.json",
                         "--batch", f"{d}/b.txt", *extra], checker=lambda u: ok)

    def test_dry_run_writes_nothing_apply_does(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "b.txt").write_text(U + "\n")
            self._run(d)
            self.assertFalse(Path(d, "l.json").exists())
            self._run(d, "--apply")
            led = json.loads(Path(d, "l.json").read_text())
            self.assertEqual(next(iter(led["entries"].values()))["state"], "active")
            self.assertNotIn("password", Path(d, "l.json").read_text())

    def test_tombstoned_url_skipped_and_manifest_rechecks(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "b.txt").write_text(U + "\n")
            self._run(d, "--apply", ok=False)
            led = Ledger(json.loads(Path(d, "l.json").read_text()))
            led.entries[key(U)].first_failed = "2025-01-01T00:00:00+00:00"
            Path(d, "l.json").write_text(led.to_json())
            Path(d, "b.txt").write_text("")
            run.main(["--ledger", f"{d}/l.json", "--manifest", f"{d}/m.json", "--apply"],
                     checker=lambda u: False)
            led = Ledger(json.loads(Path(d, "l.json").read_text()))
            self.assertIn(key(U), led.tombstones)
            self.assertEqual(json.loads(Path(d, "m.json").read_text()), {})
            Path(d, "b.txt").write_text(U + "\n")
            self._run(d, "--apply")
            self.assertEqual(json.loads(Path(d, "m.json").read_text()), {})


class SkippedCount(unittest.TestCase):
    def test_backoff_skipped_reconciles(self):
        import io, contextlib
        with tempfile.TemporaryDirectory() as d:
            Path(d, "b.txt").write_text(U + "\nhttp://b.example/x.m3u\n")
            run.main(["--ledger", f"{d}/l.json", "--manifest", f"{d}/m.json", "--batch", f"{d}/b.txt", "--apply"], checker=lambda u: False)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                run.main(["--ledger", f"{d}/l.json", "--manifest", f"{d}/m.json"], checker=lambda u: True)
            s = json.loads(buf.getvalue())
            self.assertEqual((s["checked"], s["skipped"]), (0, 2))


if __name__ == "__main__":
    unittest.main()
