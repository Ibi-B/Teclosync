import json
import tempfile
import unittest
from datetime import datetime, timezone

from teclosync.__main__ import apply_bridge_rotation, source_freshness
from teclosync.health import state
from teclosync.health.bridge import (
    allow_credentials,
    load_eligible_sources,
    load_health_sources,
    read_rotation_state,
    select_batch,
)
from teclosync.health.ledger import Ledger, key
from teclosync.health.store import LocalStore
from teclosync.staging import StagingDatabase

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def sid(i):
    return f'health-{i:016x}'


def day(n):
    return f'2026-12-{n:02d}T03:00:00+00:00'


def source(i):
    return {
        'id': sid(i),
        'name': f'Verified list {i}',
        'category': 'community',
        'format': 'm3u',
        'url': f'http://h{i}.example/list.m3u',
        'enabled': True,
        'status': 'validated',
        'priority': 300 + i,
        'min_records': 1,
        'timeout_seconds': 60,
        'requires_validation': True,
    }


def channel(source_id, run_id):
    return {
        'channel_key': 'k1',
        'source_id': source_id,
        'source_run_id': run_id,
        'source_record_index': 0,
        'name': 'Channel',
        'tvg_id': '',
        'tvg_name': '',
        'tvg_logo': '',
        'group_title': '',
        'country': '',
        'language': '',
        'stream_url': 'http://stream.example/a',
        'original_stream_url': 'http://stream.example/a',
        'stream_type': 'hls',
        'quality': 'unknown',
        'radio': False,
        'provenance': {},
    }


def seed(database, attempts, loaded=()):
    for i, started in attempts.items():
        database.register_source(source(i))
        database.begin_source_run(sid(i), f'run-{i}', started)
    for i in loaded:
        database.replace_source_channels(sid(i), f'run-{i}', [channel(sid(i), f'run-{i}')])


def save_state(store, urls):
    ledger, manifest = Ledger(), {}
    for url in urls:
        ledger.add(url)
        manifest[key(url)] = url
        ledger.record(key(url), True, NOW)
    state.save(store, ledger, manifest, '20261218T120000Z-1', None)


class SelectBatchTests(unittest.TestCase):
    def test_never_attempted_first_then_oldest(self):
        sources = [{'id': i} for i in ('c', 'b', 'a', 'd')]
        last = {'a': '2026-12-01', 'b': '2026-12-03', 'd': '2026-12-02'}
        picked = [s['id'] for s in select_batch(sources, last, 3)]
        self.assertEqual(picked, ['c', 'a', 'd'])

    def test_ties_break_by_id(self):
        sources = [{'id': i} for i in ('c', 'a', 'b')]
        self.assertEqual([s['id'] for s in select_batch(sources, {}, 2)], ['a', 'b'])

    def test_size_zero_and_oversize(self):
        sources = [{'id': i} for i in ('a', 'b')]
        self.assertEqual(select_batch(sources, {}, 0), [])
        self.assertEqual(len(select_batch(sources, {}, 10)), 2)

    def test_rotation_covers_every_source_and_wraps(self):
        sources = [{'id': i} for i in ('a', 'b', 'c', 'd', 'e')]
        last, rounds = {}, []
        for n in (1, 2, 3):
            batch = [s['id'] for s in select_batch(sources, last, 2)]
            for source_id in batch:
                last[source_id] = day(n)
            rounds.append(batch)
        self.assertEqual(rounds, [['a', 'b'], ['c', 'd'], ['e', 'a']])


class AllowCredentialsTests(unittest.TestCase):
    def test_only_exact_one_enables_it(self):
        for value in (None, '', '0', 'true', 'yes', '11'):
            self.assertFalse(allow_credentials(value), value)
        for value in ('1', ' 1 '):
            self.assertTrue(allow_credentials(value), value)


class EligibleSourcesTests(unittest.TestCase):
    def test_userinfo_urls_need_the_opt_in(self):
        urls = ['http://h1.example/a.m3u', 'http://user:pw@h2.example/b.m3u']
        with tempfile.TemporaryDirectory() as d:
            store = LocalStore(d)
            save_state(store, urls)
            sources, stats = load_eligible_sources(store)
            self.assertEqual((len(sources), stats['skippedUnsafe']), (1, 1))
            sources, stats = load_eligible_sources(store, allow_userinfo=True)
            self.assertEqual((len(sources), stats['skippedUnsafe']), (2, 0))
            self.assertNotIn('pw', json.dumps(stats))

    def test_all_eligible_sources_are_returned_without_a_cap(self):
        urls = [f'http://h{i}.example/l.m3u' for i in range(12)]
        with tempfile.TemporaryDirectory() as d:
            store = LocalStore(d)
            save_state(store, urls)
            sources, stats = load_eligible_sources(store)
            self.assertEqual((len(sources), stats['eligible']), (12, 12))
            self.assertEqual([s['priority'] for s in sources], list(range(300, 312)))
            capped, capped_stats = load_health_sources(store, 5)
            self.assertEqual((len(capped), capped_stats['skippedOverLimit']), (5, 7))


class RotationStateTests(unittest.TestCase):
    def test_latest_attempt_and_loaded_sources(self):
        with tempfile.TemporaryDirectory() as d:
            database = StagingDatabase(f'{d}/staging.db')
            seed(database, {0: day(1), 1: day(2)}, loaded=[1])
            database.begin_source_run(sid(0), 'run-0b', day(5))
            last, loaded = read_rotation_state(database.path)
            self.assertEqual(last, {sid(0): day(5), sid(1): day(2)})
            self.assertEqual(loaded, {sid(1)})


class ApplyBridgeRotationTests(unittest.TestCase):
    def run_case(self, attempts, loaded, size, known=()):
        with tempfile.TemporaryDirectory() as d:
            database = StagingDatabase(f'{d}/staging.db')
            seed(database, attempts, loaded)
            enabled = [{'id': name} for name in known]
            candidates = [source(i) for i in range(5)]
            result = apply_bridge_rotation(enabled, candidates, size, database.path)
        return enabled, result

    def test_new_sources_go_first_and_loaded_sources_are_retained(self):
        attempts = {0: day(1), 1: day(2), 2: day(3)}
        enabled, (bridge_ids, retained_ids, counts) = self.run_case(
            attempts, loaded=[0, 1, 2], size=2, known=['cfg-one'],
        )
        self.assertEqual(counts, {'selected': 2, 'retained': 3, 'waiting': 0})
        self.assertEqual(retained_ids, {sid(0), sid(1), sid(2)})
        self.assertEqual(bridge_ids, {sid(i) for i in range(5)})
        self.assertEqual(
            [s['id'] for s in enabled],
            ['cfg-one', sid(3), sid(4), sid(0), sid(1), sid(2)],
        )

    def test_oldest_attempts_are_refreshed_once_all_have_been_tried(self):
        attempts = {i: day(i + 1) for i in range(5)}
        enabled, (_, retained_ids, counts) = self.run_case(
            attempts, loaded=range(5), size=2,
        )
        self.assertEqual(counts, {'selected': 2, 'retained': 3, 'waiting': 0})
        self.assertEqual(retained_ids, {sid(2), sid(3), sid(4)})
        self.assertEqual([s['id'] for s in enabled][:2], [sid(0), sid(1)])

    def test_unloaded_sources_that_miss_the_batch_are_waiting(self):
        enabled, (_, retained_ids, counts) = self.run_case(
            {0: day(1), 1: day(2)}, loaded=[], size=1,
        )
        self.assertEqual(counts, {'selected': 1, 'retained': 0, 'waiting': 4})
        self.assertEqual(retained_ids, set())
        self.assertEqual([s['id'] for s in enabled], [sid(2)])

    def test_sources_already_enabled_are_not_added_twice(self):
        enabled, (_, _, counts) = self.run_case({}, loaded=[], size=10, known=[sid(0)])
        self.assertEqual(counts['selected'], 4)
        self.assertEqual([s['id'] for s in enabled].count(sid(0)), 1)

    def test_database_failure_adds_nothing_and_reports_only_a_type_name(self):
        with tempfile.TemporaryDirectory() as d:
            enabled = []
            result = apply_bridge_rotation(enabled, [source(0)], 2, d)
        self.assertEqual((result[0], result[1]), (set(), set()))
        self.assertEqual(list(result[2]), ['error'])
        self.assertEqual(enabled, [])

    def test_counts_hold_no_url_text(self):
        _, (_, _, counts) = self.run_case({0: day(1)}, loaded=[0], size=1)
        self.assertNotIn('http', json.dumps(counts))


class SourceFreshnessTests(unittest.TestCase):
    def test_retained_sources_are_not_reported_as_missing(self):
        with tempfile.TemporaryDirectory() as d:
            database = StagingDatabase(f'{d}/staging.db')
            seed(database, {0: day(1), 1: day(2)}, loaded=[0])
            rows = source_freshness(
                database,
                [source(0), source(1)],
                {'sources': []},
                retained_ids={sid(0)},
            )
        by_id = {row['source_id']: row for row in rows}
        self.assertEqual(
            (by_id[sid(0)]['status'], by_id[sid(0)]['data_state']),
            ('not_refreshed', 'retained_last_good'),
        )
        self.assertEqual(
            (by_id[sid(1)]['status'], by_id[sid(1)]['data_state']),
            ('missing', 'unavailable'),
        )


if __name__ == '__main__':
    unittest.main()
