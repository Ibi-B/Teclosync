import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import inspect_health_state
from scripts.inspect_health_state import (
    child_names,
    inspect_slot,
    prefix_usage,
    rules_overlapping,
    verdict,
)


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


class MemoryStore:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})

    def get(self, relative):
        return self.objects.get(relative)

    def put_state(self, slot, run_id, ledger, manifest, **overrides):
        ledger_raw = json.dumps(ledger).encode()
        manifest_raw = json.dumps(manifest).encode()
        pointer = {
            'version': run_id,
            'ledgerSha256': _sha(ledger_raw),
            'manifestSha256': _sha(manifest_raw),
            'updatedAt': '2026-12-27T03:00:00+00:00',
        }
        pointer.update(overrides)
        base = f'state/versions/{run_id}'
        self.objects[f'{base}/ledger.json'] = ledger_raw
        self.objects[f'{base}/manifest.json'] = manifest_raw
        self.objects[f'state/{slot}.json'] = json.dumps(pointer).encode()


def _ledger(**states):
    entries = {}
    for state, keys in states.items():
        for key in keys:
            entries[key] = {'state': state, 'fails': 0}
    return {'entries': entries, 'tombstones': ['gone']}


class InspectSlotTests(unittest.TestCase):
    def test_missing_pointer_is_reported_not_raised(self):
        result = inspect_slot(MemoryStore(), 'current')

        self.assertEqual(result['status'], 'pointer_missing')
        self.assertFalse(result['pointer_present'])

    def test_invalid_and_incomplete_pointers(self):
        store = MemoryStore({'state/current.json': b'not json'})
        self.assertEqual(inspect_slot(store, 'current')['status'], 'pointer_invalid')
        store = MemoryStore({'state/current.json': json.dumps({'version': 'v1'}).encode()})
        self.assertEqual(inspect_slot(store, 'current')['status'], 'pointer_incomplete')
        store = MemoryStore({'state/current.json': b'[1]'})
        self.assertEqual(inspect_slot(store, 'current')['status'], 'pointer_invalid')

    def test_unsafe_version_is_rejected(self):
        store = MemoryStore()
        store.put_state('current', 'v1', _ledger(), {}, version='../other')

        self.assertEqual(inspect_slot(store, 'current')['status'], 'pointer_unsafe_version')

    def test_missing_version_objects(self):
        store = MemoryStore()
        store.put_state('current', 'v1', _ledger(active=['a']), {'a': 'https://x.test/a.m3u'})
        del store.objects['state/versions/v1/manifest.json']

        result = inspect_slot(store, 'current')

        self.assertEqual(result['status'], 'version_objects_missing')
        self.assertTrue(result['ledger_present'])
        self.assertFalse(result['manifest_present'])

    def test_hash_mismatch(self):
        store = MemoryStore()
        store.put_state('current', 'v1', _ledger(active=['a']), {'a': 'https://x.test/a.m3u'})
        store.objects['state/versions/v1/ledger.json'] += b' '

        result = inspect_slot(store, 'current')

        self.assertEqual(result['status'], 'hash_mismatch')
        self.assertFalse(result['ledger_sha256_valid'])
        self.assertTrue(result['manifest_sha256_valid'])

    def test_counts_states_and_eligibility_without_exposing_urls(self):
        store = MemoryStore()
        manifest = {
            'a': 'https://x.test/a.m3u',
            'b': 'https://user:secret@x.test/b.m3u',
            'c': 'ftp://x.test/c.m3u',
            'd': 'https://x.test/d.m3u',
        }
        store.put_state(
            'current', 'v1',
            _ledger(active=['a', 'b', 'c'], pending=['d'], quarantined=['e']),
            manifest,
        )

        result = inspect_slot(store, 'current')

        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['states'], {'active': 3, 'pending': 1, 'quarantined': 1})
        self.assertEqual(result['ledger_entries'], 5)
        self.assertEqual(result['active'], 3)
        self.assertEqual(result['active_with_url'], 3)
        self.assertEqual(result['eligible'], 1)
        self.assertEqual(result['eligible_with_credentials'], 2)
        self.assertEqual(result['credentialed_only'], 1)
        self.assertEqual(result['tombstones'], 1)
        serialized = json.dumps(result)
        self.assertNotIn('x.test', serialized)
        self.assertNotIn('secret', serialized)

    def test_valid_ledger_without_active_entries(self):
        store = MemoryStore()
        store.put_state('current', 'v1', _ledger(pending=['a'], quarantined=['b']), {})

        result = inspect_slot(store, 'current')

        self.assertEqual(result['status'], 'no_eligible_sources')
        self.assertEqual(result['active'], 0)

    def test_malformed_ledger_shape(self):
        store = MemoryStore()
        store.put_state('current', 'v1', {'entries': []}, {})

        self.assertEqual(inspect_slot(store, 'current')['status'], 'version_invalid')


class FakeClient:
    def __init__(self, keys):
        self.keys = keys

    def get_paginator(self, name):
        client = self

        class Paginator:
            def paginate(self, Bucket, Prefix, Delimiter=None):
                matching = [item for item in client.keys if item['Key'].startswith(Prefix)]
                if not Delimiter:
                    yield {'Contents': matching}
                    return
                folders, files = set(), []
                for item in matching:
                    rest = item['Key'][len(Prefix):]
                    if Delimiter in rest:
                        folders.add(Prefix + rest.split(Delimiter, 1)[0] + Delimiter)
                    else:
                        files.append(item)
                yield {
                    'CommonPrefixes': [{'Prefix': name} for name in sorted(folders)],
                    'Contents': files,
                }

        return Paginator()


def _obj(key, size=10):
    return {'Key': key, 'Size': size, 'LastModified': datetime(2026, 12, 27, tzinfo=timezone.utc)}


class ListingTests(unittest.TestCase):
    def test_child_names_lists_only_direct_folders(self):
        client = FakeClient([
            _obj('private/a'), _obj('telclosync/state/x'), _obj('telclosync/diagnostic/y'), _obj('top.txt'),
        ])

        self.assertEqual(child_names(client, 'bucket', '')['folders'], ['private', 'telclosync'])
        self.assertEqual(child_names(client, 'bucket', '')['object_count'], 1)
        self.assertEqual(
            child_names(client, 'bucket', 'telclosync/')['folders'], ['diagnostic', 'state'],
        )

    def test_empty_bucket_and_missing_prefix(self):
        client = FakeClient([])

        self.assertEqual(child_names(client, 'bucket', 'telclosync/')['folders'], [])
        usage = prefix_usage(client, 'bucket', 'telclosync/health')
        self.assertEqual(usage['object_count'], 0)
        self.assertIsNone(usage['newest_modified'])

    def test_prefix_usage_counts_groups_and_versions(self):
        client = FakeClient([
            _obj('telclosync/health/state/current.json', 5),
            _obj('telclosync/health/state/versions/v1/ledger.json', 100),
            _obj('telclosync/health/state/versions/v1/manifest.json', 200),
            _obj('telclosync/health/state/versions/v2/ledger.json', 100),
            _obj('telclosync/health/incoming/batch.txt', 7),
            _obj('telclosync/state/current/current.json', 9),
        ])

        usage = prefix_usage(client, 'bucket', 'telclosync/health')

        self.assertEqual(usage['object_count'], 5)
        self.assertEqual(usage['total_bytes'], 412)
        self.assertEqual(usage['objects_by_top_level'], {'incoming': 1, 'state': 4})
        self.assertEqual(usage['state_version_count'], 2)
        self.assertEqual(usage['newest_state_versions'], ['v2', 'v1'])


class VerdictTests(unittest.TestCase):
    def test_verdicts(self):
        empty = {'object_count': 0}
        present = {'object_count': 3}

        self.assertEqual(verdict({'status': 'ok'}, empty), 'health_prefix_empty')
        self.assertEqual(verdict({'status': 'ok'}, present), 'healthy')
        self.assertEqual(verdict({'status': 'pointer_missing'}, present), 'pointer_missing')

    def test_lifecycle_rules_covering_the_health_prefix(self):
        lifecycle = {'rules': [
            {'id': 'archive', 'prefix': 'telclosync/state/archive/', 'delete_rule': True, 'delete_after_days': 1},
            {'id': 'broad', 'prefix': 'telclosync/', 'delete_rule': True, 'delete_after_days': 30},
            {'id': 'all', 'prefix': '', 'delete_rule': True, 'delete_after_days': 7},
            {'id': 'off', 'prefix': 'telclosync/health/', 'delete_rule': False, 'delete_after_days': 1},
        ]}

        found = rules_overlapping(lifecycle, 'telclosync/health')

        self.assertEqual([item['id'] for item in found], ['broad', 'all'])
        self.assertEqual(rules_overlapping({'status': 'not_configured'}, 'telclosync/health'), [])
        self.assertEqual(rules_overlapping(None, 'telclosync/health'), [])


class RunTests(unittest.TestCase):
    def fake_store(self, with_state):
        store = MemoryStore()
        keys = [_obj('private/x'), _obj('telclosync/state/current/current.json')]
        if with_state:
            store.put_state(
                'current', 'v1', _ledger(active=['a']), {'a': 'https://x.test/secret-list.m3u'},
            )
            keys.append(_obj('telclosync/health/state/current.json'))
        store.prefix = 'telclosync/health'
        store.bucket = 'bucket'
        store.client = FakeClient(keys)
        return store

    def run_audit(self, store):
        with (
            patch('teclosync.health.r2.HealthStore.from_env', return_value=store),
            patch.object(inspect_health_state, 'lifecycle_summary', return_value={'status': 'not_configured'}),
            patch.dict('os.environ', {'TECLOSYNC_HEALTH_BRIDGE': '1', 'TECLOSYNC_HEALTH_BRIDGE_LIMIT': '10'}),
        ):
            return inspect_health_state.run()

    def test_missing_health_folder_is_reported_as_an_empty_prefix(self):
        report = self.run_audit(self.fake_store(with_state=False))

        self.assertEqual(report['verdict'], 'health_prefix_empty')
        self.assertEqual(report['current']['status'], 'pointer_missing')
        self.assertEqual(report['bucket_root']['folders'], ['private', 'telclosync'])
        self.assertEqual(report['parent_of_health_prefix']['folders'], ['state'])
        self.assertFalse(report['recoverable_from_previous'])
        self.assertFalse(report['health_prefix_variable_set'])
        self.assertTrue(report['bridge_enabled'])
        self.assertEqual(report['bridge_limit'], 10)

    def test_healthy_state_report_has_counts_and_no_urls(self):
        report = self.run_audit(self.fake_store(with_state=True))

        self.assertEqual(report['verdict'], 'healthy')
        self.assertEqual(report['current']['eligible'], 1)
        serialized = json.dumps(report)
        self.assertNotIn('x.test', serialized)
        self.assertNotIn('secret-list', serialized)

    def test_main_writes_a_report_and_failures_expose_only_the_error_name(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / 'nested' / 'report.json'
            with (
                patch.object(inspect_health_state, 'REPORT', report_path),
                patch.object(inspect_health_state, 'run', side_effect=RuntimeError('bucket=secret-name')),
            ):
                status = inspect_health_state.main()
            written = json.loads(report_path.read_text(encoding='utf-8'))

        self.assertEqual(status, 1)
        self.assertEqual(written, {'success': False, 'read_only': True, 'error': 'RuntimeError'})


if __name__ == '__main__':
    unittest.main()
