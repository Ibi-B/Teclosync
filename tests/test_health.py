import json, time, unittest
from datetime import datetime, timedelta, timezone
from teclosync.health import probe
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


    def test_recent_healthy_result_is_reusable_until_ttl_expires(self):
        l = Ledger()
        l.add(U)
        k = key(U)
        result = {"healthy": True, "totalEntries": 20}
        l.record(k, True, NOW, result)
        self.assertTrue(l.reusable(k, NOW + timedelta(hours=11), timedelta(hours=12)))
        self.assertFalse(l.due(k, NOW + timedelta(hours=11)))
        self.assertFalse(l.reusable(k, NOW + timedelta(hours=13), timedelta(hours=12)))
        self.assertTrue(l.due(k, NOW + timedelta(hours=13)))
        restored = Ledger(json.loads(l.to_json()))
        self.assertEqual(restored.entries[k].last_result, result)

    def test_host_backoff_round_trips_and_expired_values_are_discarded(self):
        l = Ledger()
        l.host_backoff = {"provider.example:8443": time.time() + 120}
        restored = Ledger(json.loads(l.to_json()))
        self.assertIn("provider.example:8443", restored.host_backoff)
        expired = Ledger({"host_backoff": {"expired.example": time.time() - 10}})
        self.assertEqual(expired.host_backoff, {})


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

    def test_all_selected_samples_are_checked_for_explicit_coverage(self):
        calls = []
        def p(s): calls.append(s); return True
        self.assertTrue(probe.check_streams(list("abcdefghij"), 0.2, p))
        self.assertEqual(len(calls), 10)
        calls.clear()
        def f(s): calls.append(s); return False
        self.assertFalse(probe.check_streams(list("abcdefghij"), 0.2, f))
        self.assertEqual(len(calls), 10)

    def test_sample_report_counts_inconclusive_results(self):
        report = probe.check_streams_report(
            list("abcdefghij"),
            0.2,
            lambda value: None if value in {"c", "d"} else value in {"a", "b"},
        )
        self.assertEqual(report, {
            "healthy": True,
            "sampled_streams": 10,
            "sample_passed": 2,
            "sample_failed": 6,
            "sample_inconclusive": 2,
            "sample_required": 2,
            "inconclusive": False,
        })


    def test_open_turns_http_429_into_host_backoff(self):
        import email.message
        import unittest.mock as m
        import urllib.error
        headers = email.message.Message()
        headers["Retry-After"] = "5"
        error = urllib.error.HTTPError(
            "https://rate-limit-test.example/list.m3u", 429, "Too Many Requests", headers, None
        )
        with m.patch.object(probe, "_wait_for_host_slot"):
            with m.patch.object(probe, "_rate_limited_urlopen", side_effect=error):
                with m.patch.object(probe.time, "monotonic", return_value=100.0):
                    with self.assertRaises(probe.HostRateLimited):
                        probe._open("https://rate-limit-test.example/list.m3u")
        self.assertEqual(probe._host_rate("rate-limit-test.example:443")["blocked_until"], 105.0)

    def test_host_requests_are_spaced(self):
        import unittest.mock as m
        host = "spacing-test.example"
        state = probe._host_rate(host)
        state["next_request"] = 0.0
        state["blocked_until"] = 0.0
        with m.patch.object(probe.time, "monotonic", side_effect=[100.0, 100.0, 101.0]):
            with m.patch.object(probe.time, "sleep") as sleep:
                probe._wait_for_host_slot(host)
                probe._wait_for_host_slot(host)
        sleep.assert_called_once_with(probe.HOST_MIN_INTERVAL_SECONDS)


    def test_persisted_host_cooldown_is_restored_between_runs(self):
        import unittest.mock as m
        host = "restore-cooldown.example"
        with m.patch.object(probe.time, "time", return_value=100.0):
            with m.patch.object(probe.time, "monotonic", return_value=50.0):
                probe.restore_host_backoff({host: 110.0})
                self.assertEqual(probe._host_rate(host)["blocked_until"], 60.0)
                self.assertEqual(probe.host_backoff_snapshot().get(host), 110.0)

    def test_redirect_destination_also_observes_host_spacing(self):
        import io, unittest.mock as m, urllib.request
        handler = probe._RateLimitedRedirectHandler()
        request = urllib.request.Request("https://source.example/list.m3u")
        with m.patch.object(probe, "_wait_for_host_slot") as wait:
            redirected = handler.redirect_request(
                request, io.BytesIO(), 302, "Found", {}, "https://redirect-target.example/list.m3u"
            )
        self.assertIsNotNone(redirected)
        wait.assert_called_once_with("redirect-target.example:443")



    def test_long_persisted_cooldown_defers_instead_of_waiting_for_full_retry_after(self):
        import unittest.mock as m
        host = "long-wait-test.example"
        state = probe._host_rate(host)
        state["blocked_until"] = time.monotonic() + 120.0
        with self.assertRaises(probe.HostRateLimited):
            probe._wait_for_host_slot(host)

    def test_host_key_ignores_credentials_and_normalizes_default_ports(self):
        self.assertEqual(
            probe._host_key("http://user:one@provider.example/list.m3u"),
            probe._host_key("http://other:two@provider.example:80/list.m3u"),
        )
        self.assertEqual(
            probe._host_key("https://provider.example/list.m3u"),
            probe._host_key("https://provider.example:443/list.m3u"),
        )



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

    def test_classify_entry_uses_only_clear_path_or_group_signals(self):
        self.assertEqual(probe.classify_entry("https://cdn.example/live/1.ts"), "live")
        self.assertEqual(probe.classify_entry("https://cdn.example/movie/1.mp4"), "vod")
        self.assertEqual(probe.classify_entry("https://cdn.example/item/1.m3u8", '#EXTINF:-1 group-title="Movies",Film'), "vod")
        self.assertEqual(probe.classify_entry("https://cdn.example/item/1.m3u8", '#EXTINF:-1 group-title="News",News'), "live")
        self.assertIsNone(probe.classify_entry("https://cdn.example/item/1.m3u8"))

    def _playlist_report(self, body, stream_probe=lambda _: True):
        import io
        from unittest import mock
        class Response(io.BytesIO):
            headers = {"Content-Type": "application/x-mpegURL"}
            def __enter__(self): return self
            def __exit__(self, *args): return False
        with mock.patch.object(probe, "_open", side_effect=lambda *args, **kwargs: Response(body)), mock.patch.object(probe, "xtream_precheck", return_value=None):
            return probe.playlist_report("https://cdn.example/catalogue.m3u", probe=stream_probe)

    def test_playlist_report_returns_counts_when_all_entries_are_classifiable(self):
        body = ("\n".join([
            "#EXTM3U",
            '#EXTINF:-1 group-title="News",Live channel',
            "https://cdn.example/live/1.ts",
            '#EXTINF:-1 group-title="Movies",Film',
            "https://cdn.example/movie/2.mp4",
        ]) + "\n").encode()
        result = self._playlist_report(body)
        self.assertEqual(result, {
            "healthy": True,
            "inconclusive": False,
            "reason_code": None,
            "total_entries": 2,
            "channels": 1,
            "vod": 1,
            "sampled_streams": 1,
            "sample_population": 1,
            "sample_passed": 1,
            "sample_failed": 0,
            "sample_inconclusive": 0,
            "sample_required": 1,
            "sample_population_complete": True,
        })

    def test_playlist_report_uses_null_category_counts_when_not_classifiable(self):
        body = "\n".join([
            "#EXTM3U",
            "#EXTINF:-1,Unknown",
            "https://cdn.example/item/1.bin",
        ]).encode()
        result = self._playlist_report(body)
        self.assertTrue(result["healthy"])
        self.assertEqual(result["total_entries"], 1)
        self.assertIsNone(result["channels"])
        self.assertIsNone(result["vod"])
        self.assertEqual(result["sampled_streams"], 1)
        self.assertEqual(result["sample_population"], 1)
        self.assertTrue(result["sample_population_complete"])

    def test_playlist_report_failure_has_safe_reason_code_and_counts_only(self):
        body = "\n".join([
            "#EXTM3U",
            '#EXTINF:-1 group-title="News",Live',
            "https://cdn.example/live/1.ts",
        ]).encode()
        result = self._playlist_report(body, stream_probe=lambda _: False)
        self.assertFalse(result["healthy"])
        self.assertEqual(result["reason_code"], "sample_failed")
        self.assertEqual((result["total_entries"], result["channels"], result["vod"]), (1, 1, 0))
        self.assertEqual((result["sampled_streams"], result["sample_population"]), (1, 1))
        self.assertEqual(result["sample_failed"], 1)
        self.assertNotIn("cdn.example", json.dumps(result))


    def test_playlist_rate_limit_is_inconclusive_not_a_failed_source(self):
        from unittest import mock
        with mock.patch.object(
            probe, "_open", side_effect=probe.HostRateLimited("429")
        ), mock.patch.object(probe, "xtream_precheck", return_value=None):
            result = probe.playlist_report("https://rate-limit-test.example/list.m3u")
        self.assertFalse(result["healthy"])
        self.assertTrue(result["inconclusive"])
        self.assertEqual(result["reason_code"], "rate_limited")
        self.assertFalse(result["sample_population_complete"])

if __name__ == "__main__":
    unittest.main()
