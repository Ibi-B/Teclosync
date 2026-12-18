import json, re, tempfile, unittest
from datetime import datetime, timezone

from teclosync.health import state
from teclosync.health.bridge import load_health_sources
from teclosync.health.ledger import Ledger, key
from teclosync.health.store import LocalStore

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
U = [f"http://h{i}.example:8444/get.php?username=u{i}&password=p{i}&type=m3u" for i in range(1, 5)]
ID_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def save(store, ok=(), pending=(), failed=(), drop_manifest=()):
    ledger, manifest = Ledger(), {}
    for url in [*ok, *pending, *failed]:
        ledger.add(url)
        manifest[key(url)] = url
    for url in ok:
        ledger.record(key(url), True, NOW)
    for url in failed:
        ledger.record(key(url), False, NOW)
    for url in drop_manifest:
        manifest.pop(key(url))
    state.save(store, ledger, manifest, "20261218T120000Z-1", None)


class BridgeTests(unittest.TestCase):
    def _run(self, limit=None, **kw):
        with tempfile.TemporaryDirectory() as d:
            store = LocalStore(d)
            if kw:
                save(store, **kw)
            return load_health_sources(store) if limit is None else load_health_sources(store, limit)

    def test_empty_state_gives_no_sources(self):
        sources, stats = self._run()
        self.assertEqual(sources, [])
        self.assertEqual(stats, {"active": 0, "eligible": 0, "skippedUnsafe": 0, "skippedOverLimit": 0})

    def test_only_active_entries_become_sources(self):
        sources, stats = self._run(ok=[U[0], U[1]], pending=[U[2]], failed=[U[3]])
        self.assertEqual({s["url"] for s in sources}, {U[0], U[1]})
        self.assertEqual((stats["active"], stats["eligible"]), (2, 2))

    def test_userinfo_and_missing_manifest_entries_are_skipped(self):
        bad = "http://user:pw@h9.example/list.m3u"
        sources, stats = self._run(ok=[U[0], bad, U[1]], drop_manifest=[U[1]])
        self.assertEqual([s["url"] for s in sources], [U[0]])
        self.assertEqual((stats["active"], stats["eligible"], stats["skippedUnsafe"]), (3, 1, 2))

    def test_limit_applies_and_is_counted(self):
        sources, stats = self._run(limit=2, ok=[U[0], U[1], U[2]])
        self.assertEqual((len(sources), stats["skippedOverLimit"], stats["eligible"]), (2, 1, 2))

    def test_ids_are_valid_stable_and_unique(self):
        first, _ = self._run(ok=[U[0], U[1], U[2]])
        second, _ = self._run(ok=[U[2], U[0], U[1]])
        ids = [s["id"] for s in first]
        self.assertEqual(sorted(ids), sorted(s["id"] for s in second))
        self.assertEqual(set(ids), {f"health-{key(u)[:16]}" for u in U[:3]})
        self.assertEqual(len(set(ids)), 3)
        for s in first:
            self.assertTrue(ID_RE.fullmatch(s["id"]), s["id"])
        self.assertEqual([s["priority"] for s in first], [300, 301, 302])

    def test_source_fields_and_names_do_not_expose_the_url(self):
        sources, _ = self._run(ok=[U[0]])
        s = sources[0]
        self.assertEqual((s["format"], s["enabled"], s["status"], s["min_records"]), ("m3u", True, "validated", 1))
        self.assertNotIn("example", s["name"])
        self.assertNotIn("example", s["id"])

    def test_stats_hold_no_url_text(self):
        _, stats = self._run(ok=[U[0], "http://user:pw@h9.example/list.m3u"])
        text = json.dumps(stats)
        for needle in ("example", "password", "http"):
            self.assertNotIn(needle, text)


if __name__ == "__main__":
    unittest.main()
