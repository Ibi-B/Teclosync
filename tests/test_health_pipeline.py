import contextlib, hashlib, io, json, tempfile, unittest
from pathlib import Path
from teclosync.health import run, state
from teclosync.health.batches import read_incoming
from teclosync.health.ledger import key
from teclosync.health.safe import guarded, redact
from teclosync.health.store import LocalStore

U1, U2, U3 = (f"http://h{i}.example/get.php?username=u{i}&password=p{i}" for i in (1, 2, 3))


def put_batch(store, bid, lines, count=None, corrupt=False):
    body = ("\n".join(lines) + "\n").encode()
    meta = {"schema": 1, "batchId": bid, "count": len(lines) if count is None else count,
            "sha256": "0" * 64 if corrupt else hashlib.sha256(body).hexdigest()}
    store.put(f"health/incoming/{bid}.txt", body)
    store.put(f"health/incoming/{bid}.meta.json", json.dumps(meta).encode())


class ReadOnlyStore(LocalStore):
    def put(self, *a): raise AssertionError("write in dry run")
    def delete(self, *a): raise AssertionError("delete in dry run")
    def move(self, *a): raise AssertionError("move in dry run")


def go(store, ok=True, *extra, checker=None):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = run.main(["--local-dir", str(store.root), *extra], checker=checker or (lambda u: ok), store=store)
    return code, json.loads(buf.getvalue())


class BatchTests(unittest.TestCase):
    def test_valid_invalid_and_bad_lines(self):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            put_batch(s, "a", [U1, "ftp://x/y", "# c"[:0] or U2])
            put_batch(s, "b", [U1], corrupt=True)
            put_batch(s, "c", [U1], count=5)
            put_batch(s, "d", ["http://h.example/%d" % i for i in range(5001)])
            valid, invalid, uncommitted = read_incoming(s)
            self.assertEqual([b.batch_id for b in valid], ["a"])
            self.assertEqual(valid[0].bad_lines, 1)
            self.assertEqual(sorted(invalid), ["b", "c", "d"])
            s.put("health/incoming/inflight.txt", b"http://x.example/a\n")
            self.assertEqual(read_incoming(s)[2], ["inflight"])
            self.assertNotIn("inflight", read_incoming(s)[1])


class StateTests(unittest.TestCase):
    def test_roundtrip_conflict_and_hash_check(self):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            led, man, ptr = state.load(s)
            led.add(U1); man[key(U1)] = U1
            p1 = state.save(s, led, man, "20260101T000000Z-1", ptr)
            led2, man2, ptr2 = state.load(s)
            self.assertEqual(man2, man); self.assertEqual(ptr2["version"], p1["version"])
            with self.assertRaises(state.StateConflict):
                state.save(s, led2, man2, "20260102T000000Z-2", None)
            Path(d, "health/state/versions/20260101T000000Z-1/ledger.json").write_text("{}")
            with self.assertRaises(state.StateError):
                state.load(s)

    def test_prune_keeps_newest_and_pinned(self):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            led, man, ptr = state.load(s)
            for i in range(14):
                ptr = state.save(s, led, man, f"20260101T0000{i:02d}Z-{i}", ptr, keep=3)
            versions = {k.split("/")[3] for k in s.list_keys("health/state/versions")}
            self.assertEqual(len(versions), 3)
            prev = json.loads(s.get("health/state/previous.json"))["version"]
            self.assertIn(prev, versions)
            self.assertIn(ptr["version"], versions)

    def test_prune_protects_pinned_older_than_keep(self):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            for v in ("20260101T000001Z-1", "20260101T000002Z-2", "20260101T000003Z-3"):
                s.put(f"health/state/versions/{v}/ledger.json", b"{}")
            s.put("health/state/current.json", json.dumps({"version": "20260101T000003Z-3"}).encode())
            s.put("health/state/previous.json", json.dumps({"version": "20260101T000001Z-1"}).encode())
            state.prune(s, keep=1)
            left = {k.split("/")[3] for k in s.list_keys("health/state/versions")}
            self.assertEqual(left, {"20260101T000001Z-1", "20260101T000003Z-3"})


class RunTests(unittest.TestCase):
    def setUp(self):
        self._w = run.WORKERS
        run.WORKERS = 1

    def tearDown(self):
        run.WORKERS = self._w

    def test_dry_run_touches_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            put_batch(LocalStore(d), "a", [U1, U2])
            code, s = go(ReadOnlyStore(d))
            self.assertEqual((code, s["dryRun"], s["added"], s["checked"], s["ok"]), (0, True, 2, 2, 2))
            self.assertEqual(len(LocalStore(d).list_keys("health/incoming")), 2)
            self.assertEqual(LocalStore(d).list_keys("health/state"), [])

    def test_dry_run_leaves_invalid_and_inflight_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "good", [U1]); put_batch(st, "bad", [U2], corrupt=True)
            st.put("health/incoming/inflight.txt", b"http://x.example/a\n")
            before = st.list_keys("health")
            code, s = go(ReadOnlyStore(d))
            self.assertEqual((code, s["invalidBatches"], s["uncommitted"], s["batches"]), (0, 1, 1, 1))
            self.assertEqual(st.list_keys("health"), before)

    def test_apply_leaves_inflight_txt_alone(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "good", [U1])
            st.put("health/incoming/inflight.txt", b"http://x.example/a\n")
            code, s = go(st, True, "--apply")
            self.assertEqual((s["invalidBatches"], s["uncommitted"]), (0, 1))
            self.assertEqual(st.list_keys("health/incoming"), ["health/incoming/inflight.txt"])
            self.assertEqual(st.list_keys("health/rejected"), [])

    def test_crash_mid_move_never_rejects_next_run(self):
        class Crashy(LocalStore):
            n = 0
            def move(self, src, dst):
                Crashy.n += 1
                if Crashy.n == 2:
                    raise OSError("crash")
                return super().move(src, dst)
        with tempfile.TemporaryDirectory() as d:
            put_batch(LocalStore(d), "a", [U1])
            with self.assertRaises(OSError):
                go(Crashy(d), True, "--apply")
            st = LocalStore(d)
            self.assertEqual(st.list_keys("health/incoming"), ["health/incoming/a.txt"])
            code, s = go(st, True, "--apply")
            self.assertEqual((code, s["invalidBatches"], s["uncommitted"], s["added"]), (0, 0, 0, 0))
            self.assertEqual(st.list_keys("health/incoming"), [])
            self.assertEqual(st.list_keys("health/rejected"), [])

    def test_apply_moves_both_files_and_continues_past_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "good", [U1, U2]); put_batch(st, "bad", [U3], corrupt=True)
            code, s = go(st, True, "--apply")
            self.assertEqual((code, s["batches"], s["invalidBatches"], s["active"]), (0, 1, 1, 2))
            self.assertEqual(st.list_keys("health/incoming"), [])
            self.assertEqual(len(st.list_keys("health/processed")), 2)
            self.assertEqual(len(st.list_keys("health/rejected")), 2)
            self.assertEqual(len(st.list_keys("health/reports")), 1)
            self.assertNotIn("password", json.dumps(s))
            self.assertNotIn("password", st.get(st.list_keys("health/reports")[0]).decode())

    def test_deadline_defers_but_saves_pending(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "a", [U1, U2, U3])
            code, s = go(st, True, "--apply", "--max-seconds", "0")
            self.assertEqual((s["checked"], s["deferred"], s["added"]), (0, 3, 3))
            led, man, _ = state.load(st)
            self.assertEqual(len(man), 3)
            self.assertTrue(all(e.state == "pending" for e in led.entries.values()))
            self.assertEqual(st.list_keys("health/incoming"), [])

    def test_queue_order_pending_then_oldest(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "a", [U1, U2])
            go(st, True, "--apply")
            led, man, ptr = state.load(st)
            led.entries[key(U1)].last_checked = "2026-01-02T00:00:00+00:00"
            led.entries[key(U2)].last_checked = "2026-01-01T00:00:00+00:00"
            led.entries[key(U1)].state = led.entries[key(U2)].state = "active"
            led.add(U3); man[key(U3)] = U3
            state.save(st, led, man, "20990101T000000Z-x", ptr)
            seen = []
            go(st, True, checker=lambda u: seen.append(u) or True)
            self.assertEqual(seen, [U3, U2, U1])

    def test_summary_reconciles_with_backoff(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "a", [U1, U2])
            go(st, False, "--apply")
            code, s = go(st, True)
            self.assertEqual((s["checked"], s["skipped"], s["deferred"]), (0, 2, 0))

    def test_checker_exception_is_counted_not_fatal(self):
        def boom(u): raise RuntimeError(u)
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "a", [U1])
            code, s = go(st, checker=boom)
            self.assertEqual((code, s["errors"], s["failed"]), (0, 1, 1))

    def test_state_conflict_leaves_batches(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "a", [U1])
            real = state.save
            def racing(store, *a, **k):
                store.put("health/state/current.json", json.dumps({"version": "other"}).encode())
                return real(store, *a, **k)
            state.save = racing
            try:
                code, s = go(st, True, "--apply")
            finally:
                state.save = real
            self.assertEqual((code, s["error"]), (1, "state_conflict"))
            self.assertEqual(len(st.list_keys("health/incoming")), 2)


class SafeTests(unittest.TestCase):
    def test_redact(self):
        out = redact(f"fail {U1} and password=abc&x=1 tail")
        for leak in ("h1.example", "p1", "abc"):
            self.assertNotIn(leak, out)

    def test_guarded_hides_urls_and_traceback(self):
        def boom(argv): raise ValueError(U1)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = guarded(boom)
        self.assertEqual(code, 1)
        self.assertNotIn("h1.example", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
