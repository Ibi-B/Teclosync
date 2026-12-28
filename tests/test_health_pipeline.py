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
    store.put(f"incoming/{bid}.txt", body)
    store.put(f"incoming/{bid}.meta.json", json.dumps(meta).encode())


def put_chunk(store, bid, group, index, count, source_index_start, lines):
    body = ("\n".join(lines) + "\n").encode()
    indexed = len(lines)
    marker = {
        "schema": 1, "batchId": bid, "count": len(lines),
        "sha256": hashlib.sha256(body).hexdigest(),
        "submissionGroup": group, "chunkIndex": index, "chunkCount": count,
        "sourceIndexStart": source_index_start,
        "indexedItems": indexed, "payloadBytes": len(body),
    }
    store.put(f"incoming/{bid}.txt", body)
    store.put(f"incoming/{bid}.meta.json", json.dumps(marker).encode())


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
            self.assertEqual(
                [(item.source_index, item.url is None) for item in valid[0].items],
                [(1, False), (2, True), (3, False)],
            )
            self.assertEqual(sorted(invalid), ["b", "c", "d"])
            s.put("incoming/inflight.txt", b"http://x.example/a\n")
            self.assertEqual(read_incoming(s)[2], ["inflight"])
            self.assertNotIn("inflight", read_incoming(s)[1])


class PlaylistBodyGuardTests(unittest.TestCase):
    def _ids(self, lines):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            count = len([l for l in lines if l.strip(" \t\ufeff") and not l.strip(" \t\ufeff").startswith("#")])
            put_batch(s, "x", lines, count=count)
            valid, invalid, _ = read_incoming(s)
            return [b.batch_id for b in valid], invalid, valid

    def test_m3u_markers_reject_batch_case_insensitive_and_padded(self):
        for marker in ("#EXTM3U", "#EXTINF:-1,Chan", "#extinf:-1,x", "   #ExtM3u", "\ufeff#EXTM3U", "\t#EXTGRP:News"):
            ok, bad, _ = self._ids([marker, U1])
            self.assertEqual((ok, bad), ([], ["x"]), marker)

    def test_plain_comments_are_still_ignored(self):
        ok, bad, valid = self._ids(["# my notes", U1])
        self.assertEqual((ok, bad, valid[0].urls), (["x"], [], [U1]))

    def test_bom_on_first_url_is_stripped(self):
        ok, bad, valid = self._ids(["\ufeff" + U1, U2])
        self.assertEqual((ok, bad, valid[0].urls, valid[0].bad_lines), (["x"], [], [U1, U2], 0))

    def test_bom_in_raw_bytes_hash_still_matches(self):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            body = ("\ufeff" + U1 + "\n").encode("utf-8")
            meta = {"schema": 1, "batchId": "b", "count": 1, "sha256": hashlib.sha256(body).hexdigest()}
            s.put("incoming/b.txt", body)
            s.put("incoming/b.meta.json", json.dumps(meta).encode())
            valid, invalid, _ = read_incoming(s)
            self.assertEqual(([b.urls for b in valid], invalid), ([[U1]], []))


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
            Path(d, "state/versions/20260101T000000Z-1/ledger.json").write_text("{}")
            with self.assertRaises(state.StateError):
                state.load(s)

    def test_prune_keeps_newest_and_pinned(self):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            led, man, ptr = state.load(s)
            for i in range(14):
                ptr = state.save(s, led, man, f"20260101T0000{i:02d}Z-{i}", ptr, keep=3)
            versions = {k.split("/")[2] for k in s.list_keys("state/versions")}
            self.assertEqual(len(versions), 3)
            prev = json.loads(s.get("state/previous.json"))["version"]
            self.assertIn(prev, versions)
            self.assertIn(ptr["version"], versions)

    def test_prune_protects_pinned_older_than_keep(self):
        with tempfile.TemporaryDirectory() as d:
            s = LocalStore(d)
            for v in ("20260101T000001Z-1", "20260101T000002Z-2", "20260101T000003Z-3"):
                s.put(f"state/versions/{v}/ledger.json", b"{}")
            s.put("state/current.json", json.dumps({"version": "20260101T000003Z-3"}).encode())
            s.put("state/previous.json", json.dumps({"version": "20260101T000001Z-1"}).encode())
            state.prune(s, keep=1)
            left = {k.split("/")[2] for k in s.list_keys("state/versions")}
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
            self.assertEqual(len(LocalStore(d).list_keys("incoming")), 2)
            self.assertEqual(LocalStore(d).list_keys("state"), [])

    def test_dry_run_leaves_invalid_and_inflight_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "good", [U1]); put_batch(st, "bad", [U2], corrupt=True)
            st.put("incoming/inflight.txt", b"http://x.example/a\n")
            before = st.list_keys("")
            code, s = go(ReadOnlyStore(d))
            self.assertEqual((code, s["invalidBatches"], s["uncommitted"], s["batches"]), (0, 1, 1, 1))
            self.assertEqual(st.list_keys(""), before)

    def test_playlist_body_batch_is_rejected_on_apply_and_untouched_on_dry_run(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "body", ["#EXTM3U", "#EXTINF:-1,Chan", "http://chan.example/1.ts"])
            before = st.list_keys("")
            code, s = go(ReadOnlyStore(d))
            self.assertEqual((code, s["invalidBatches"], s["added"], s["checked"]), (0, 1, 0, 0))
            self.assertEqual(st.list_keys(""), before)
            code, s = go(st, True, "--apply")
            self.assertEqual((s["invalidBatches"], s["added"], s["checked"]), (1, 0, 0))
            self.assertEqual(st.list_keys("incoming"), [])
            self.assertEqual(len(st.list_keys("rejected")), 2)
            led, man, _ = state.load(st)
            self.assertEqual(man, {})

    def test_apply_leaves_inflight_txt_alone(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "good", [U1])
            st.put("incoming/inflight.txt", b"http://x.example/a\n")
            code, s = go(st, True, "--apply")
            self.assertEqual((s["invalidBatches"], s["uncommitted"]), (0, 1))
            self.assertEqual(st.list_keys("incoming"), ["incoming/inflight.txt"])
            self.assertEqual(st.list_keys("rejected"), [])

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
            self.assertEqual(st.list_keys("incoming"), ["incoming/a.txt"])
            code, s = go(st, True, "--apply")
            self.assertEqual((code, s["invalidBatches"], s["uncommitted"], s["added"]), (0, 0, 0, 0))
            self.assertEqual(st.list_keys("incoming"), [])
            self.assertEqual(st.list_keys("rejected"), [])

    def test_apply_moves_both_files_and_continues_past_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "good", [U1, U2]); put_batch(st, "bad", [U3], corrupt=True)
            code, s = go(st, True, "--apply")
            self.assertEqual((code, s["batches"], s["invalidBatches"], s["active"]), (0, 1, 1, 2))
            self.assertEqual(st.list_keys("incoming"), [])
            self.assertEqual(len(st.list_keys("processed")), 2)
            self.assertEqual(len(st.list_keys("rejected")), 2)
            self.assertEqual(len(st.list_keys("reports")), 4)
            self.assertNotIn("password", json.dumps(s))
            for report_key in st.list_keys("reports"):
                report_bytes = st.get(report_key).decode()
                self.assertNotIn("password", report_bytes)
                self.assertNotIn("h1.example", report_bytes)
            batch_report = json.loads(st.get("reports/batches/good.json"))
            self.assertEqual([(item["index"], item["status"]) for item in batch_report["items"]], [(1, "healthy"), (2, "healthy")])
            self.assertIsNone(batch_report["items"][0]["totalEntries"])

    def test_batch_results_keep_indices_for_duplicate_and_invalid_items(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "indexed", [U1, U1, "ftp://invalid.example/list", U2])
            def classified(_url):
                return {"healthy": True, "reason_code": None, "total_entries": 24, "channels": 20, "vod": 4}
            code, summary = go(st, checker=classified)
            self.assertEqual(code, 0)
            report = summary["batchResults"][0]
            self.assertEqual(report["batchId"], "indexed")
            self.assertEqual(
                [(item["index"], item["status"], item["reasonCode"]) for item in report["items"]],
                [(1, "healthy", None), (2, "duplicate", "duplicate_in_batch"), (3, "invalid", "no_valid_url"), (4, "healthy", None)],
            )
            self.assertEqual((report["items"][0]["totalEntries"], report["items"][0]["channels"], report["items"][0]["vod"]), (24, 20, 4))
            self.assertNotIn("https://", json.dumps(summary))

    def test_apply_persists_per_batch_counts_only_report(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "persisted", [U1, U2])
            def classified(_url):
                return {"healthy": True, "reason_code": None, "total_entries": 7, "channels": 7, "vod": 0}
            code, summary = go(st, True, "--apply", checker=classified)
            self.assertEqual(code, 0)
            report = json.loads(st.get("reports/batches/persisted.json"))
            self.assertEqual(report["schema"], 1)
            self.assertEqual(report["batchId"], "persisted")
            self.assertEqual([item["index"] for item in report["items"]], [1, 2])
            self.assertTrue(all(item["status"] == "healthy" for item in report["items"]))
            self.assertTrue(all(item["channels"] == 7 for item in report["items"]))
            serialized = st.get("reports/batches/persisted.json").decode()
            self.assertNotIn("h1.example", serialized)
            self.assertNotIn("password", serialized)
    def test_deadline_deferral_is_resolved_in_the_original_batch_report(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "resume", [U1])
            code, first = go(st, True, "--apply", "--max-seconds", "0")
            self.assertEqual((first["deferred"], first["checked"]), (1, 0))
            original = json.loads(st.get("reports/batches/resume.json"))
            self.assertEqual(original["items"][0]["status"], "deferred")

            def verified(_url):
                return {
                    "healthy": True, "reason_code": None,
                    "total_entries": 12, "channels": 10, "vod": 2,
                    "sampled_streams": 10, "sample_population": 46,
                    "sample_passed": 8, "sample_failed": 2,
                    "sample_inconclusive": 0, "sample_required": 2,
                    "sample_population_complete": True,
                }

            code, second = go(st, True, "--apply", checker=verified)
            self.assertEqual((second["checked"], second["ok"], second["failed"]), (1, 1, 0))
            updated = json.loads(st.get("reports/batches/resume.json"))
            self.assertEqual(updated["items"][0]["status"], "healthy")
            self.assertEqual(updated["items"][0]["sampledStreams"], 10)
            self.assertEqual(updated["items"][0]["samplePopulation"], 46)
            ledger, _, _ = state.load(st)
            self.assertEqual(ledger.entries[key(U1)].batch_ref, {"batchId": "resume", "index": 1})

    def test_rate_limited_probe_stays_pending_and_is_not_counted_as_failure(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "limited", [U1])

            def limited(_url):
                return {
                    "healthy": False, "inconclusive": True,
                    "reason_code": "rate_limited",
                    "sampled_streams": 10, "sample_population": 200,
                    "sample_passed": 1, "sample_failed": 2,
                    "sample_inconclusive": 7, "sample_required": 2,
                    "sample_population_complete": True,
                }

            code, first = go(st, True, "--apply", checker=limited)
            self.assertEqual((first["checked"], first["inconclusive"], first["rateLimited"]), (1, 1, 1))
            self.assertEqual((first["failed"], first["ok"]), (0, 0))
            batch = json.loads(st.get("reports/batches/limited.json"))
            self.assertEqual(batch["items"][0]["status"], "deferred")
            self.assertEqual(batch["items"][0]["reasonCode"], "rate_limited")
            ledger, _, _ = state.load(st)
            entry = ledger.entries[key(U1)]
            self.assertEqual((entry.fails, entry.state, entry.last_checked), (0, "pending", None))

            def verified(_url):
                return {"healthy": True, "reason_code": None, "total_entries": 10,
                        "channels": 10, "vod": 0, "sampled_streams": 10,
                        "sample_population": 10, "sample_passed": 10,
                        "sample_failed": 0, "sample_inconclusive": 0,
                        "sample_required": 2, "sample_population_complete": True}

            code, second = go(st, True, "--apply", checker=verified)
            self.assertEqual((second["checked"], second["ok"]), (1, 1))
            batch = json.loads(st.get("reports/batches/limited.json"))
            self.assertEqual(batch["items"][0]["status"], "healthy")
            self.assertEqual(batch["items"][0]["samplePassed"], 10)

    def test_recent_healthy_result_is_reused_with_sample_coverage(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "initial", [U1])

            def verified(_url):
                return {"healthy": True, "reason_code": None, "total_entries": 10,
                        "channels": 10, "vod": 0, "sampled_streams": 10,
                        "sample_population": 240, "sample_passed": 9,
                        "sample_failed": 1, "sample_inconclusive": 0,
                        "sample_required": 2, "sample_population_complete": True}

            go(st, True, "--apply", checker=verified)
            put_batch(st, "duplicate-later", [U1])
            calls = []
            code, summary = go(st, True, "--apply", checker=lambda url: calls.append(url) or False)
            self.assertEqual(calls, [])
            self.assertEqual((summary["checked"], summary["reused"]), (0, 1))
            report = json.loads(st.get("reports/batches/duplicate-later.json"))
            self.assertEqual(report["items"][0]["status"], "duplicate")
            self.assertTrue(report["items"][0]["reused"])
            self.assertEqual((report["items"][0]["sampledStreams"], report["items"][0]["samplePopulation"]), (10, 240))


    def test_replay_after_state_commit_before_move_keeps_original_result(self):
        class FailFirstMove(LocalStore):
            failed = False
            def move(self, src, dst):
                if not self.failed:
                    self.failed = True
                    raise OSError("simulated crash before first incoming move")
                return super().move(src, dst)

        with tempfile.TemporaryDirectory() as d:
            put_batch(LocalStore(d), "crash-replay", [U1])
            with self.assertRaises(OSError):
                go(FailFirstMove(d), True, "--apply", checker=lambda _url: True)

            st = LocalStore(d)
            self.assertEqual(len(st.list_keys("incoming")), 2)
            ledger, _, _ = state.load(st)
            self.assertEqual(ledger.entries[key(U1)].batch_ref, {"batchId": "crash-replay", "index": 1})

            code, second = go(st, True, "--apply", checker=lambda _url: False)
            self.assertEqual(code, 0)
            report = json.loads(st.get("reports/batches/crash-replay.json"))
            self.assertEqual(report["items"][0]["status"], "healthy")
            self.assertTrue(report["items"][0]["reused"])
            self.assertEqual(st.list_keys("incoming"), [])

    def test_deadline_defers_but_saves_pending(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            put_batch(st, "a", [U1, U2, U3])
            code, s = go(st, True, "--apply", "--max-seconds", "0")
            self.assertEqual((s["checked"], s["deferred"], s["added"]), (0, 3, 3))
            batch = s["batchResults"][0]
            self.assertEqual([(item["index"], item["status"], item["reasonCode"]) for item in batch["items"]], [(1, "deferred", "time_budget"), (2, "deferred", "time_budget"), (3, "deferred", "time_budget")])
            led, man, _ = state.load(st)
            self.assertEqual(len(man), 3)
            self.assertTrue(all(e.state == "pending" for e in led.entries.values()))
            self.assertEqual(st.list_keys("incoming"), [])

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
                store.put("state/current.json", json.dumps({"version": "other"}).encode())
                return real(store, *a, **k)
            state.save = racing
            try:
                code, s = go(st, True, "--apply")
            finally:
                state.save = real
            self.assertEqual((code, s["error"]), (1, "state_conflict"))
            self.assertEqual(len(st.list_keys("incoming")), 2)


    def test_chunk_order_preserves_duplicate_winner_and_global_indexes(self):
        with tempfile.TemporaryDirectory() as d:
            st = LocalStore(d)
            group = "submission-group-123456"
            # The later chunk deliberately sorts first by its batch ID.
            put_chunk(st, "a-later", group, 2, 2, 2, [U1])
            put_chunk(st, "z-earlier", group, 1, 2, 1, [U1])
            code, summary = go(st, True, "--apply")
            self.assertEqual(code, 0)
            reports = {
                item["index"]: item["status"]
                for report in summary["batchResults"]
                for item in report["items"]
            }
            self.assertEqual(reports, {1: "healthy", 2: "duplicate"})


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
