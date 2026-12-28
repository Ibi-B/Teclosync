import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import zstandard

from teclosync.external_state import ExternalStateError, SnapshotStore
from teclosync.slim_release import copy_slim_release

BASE = 'telclosync/state'
BUCKET = 'bucket'


class FakeBody:
    def __init__(self, payload):
        self._buffer = io.BytesIO(payload)

    def read(self, size=-1):
        return self._buffer.read(size)

    def close(self):
        pass


class FakeClient:
    """In-memory stand-in for the S3 calls used by copying and by the audit."""

    def __init__(self):
        self.objects = {}

    def put(self, key, payload, metadata=None):
        self.objects[key] = (payload, dict(metadata or {}))

    def head_object(self, Bucket, Key):
        payload, metadata = self.objects[Key]
        return {
            'ContentLength': len(payload),
            'Metadata': dict(metadata),
            'ContentType': 'application/octet-stream',
        }

    def get_object(self, Bucket, Key):
        return {'Body': FakeBody(self.objects[Key][0])}

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = (Body, {})

    def copy(self, CopySource, Bucket, Key, ExtraArgs=None, Config=None):
        payload, _ = self.objects[CopySource['Key']]
        self.objects[Key] = (payload, dict((ExtraArgs or {}).get('Metadata', {})))


class FakeStore(SnapshotStore):
    def __init__(self, client):
        self.client = client
        self.bucket = BUCKET
        self.prefix = BASE


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


def build_database(directory):
    path = Path(directory) / 'release.db'
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE sources (source_id TEXT PRIMARY KEY, name TEXT, category TEXT, format TEXT);
            CREATE TABLE source_runs (source_id TEXT, run_id TEXT, started_at TEXT, status TEXT, record_count INTEGER);
            CREATE TABLE channels (source_id TEXT, channel_key TEXT, name TEXT, tvg_logo TEXT,
                                   country TEXT, language TEXT, radio INTEGER, stream_url TEXT);
            CREATE TABLE programmes (id INTEGER PRIMARY KEY);
            INSERT INTO sources VALUES ('s1', 'Source 1', 'test', 'm3u');
            INSERT INTO source_runs VALUES ('s1', 'run-2', '2026-12-28T10:00:00Z', 'healthy', 2);
            INSERT INTO channels VALUES ('s1', 'k1', 'One', NULL, NULL, NULL, 0, 'https://example.invalid/1');
            INSERT INTO channels VALUES ('s1', 'k2', 'Two', NULL, NULL, NULL, 0, 'https://example.invalid/2');
            """
        )
    return path.read_bytes()


def build_release(client, directory, slot='current', run_id='run-2'):
    prefix = f'{BASE}/{slot}/{run_id}'
    database = build_database(directory)
    database_object = zstandard.ZstdCompressor().compress(database)
    records = [
        {
            'source_id': 's1',
            'channel_key': key,
            'name': name,
            'stream_url': f'https://example.invalid/{index}',
            'provenance': {'source': 's1', 'source_url': 'https://example.invalid/list'},
        }
        for index, (key, name) in enumerate((('k1', 'One'), ('k2', 'Two')), 1)
    ]
    catalogue = zstandard.ZstdCompressor().compress(
        '\n'.join(json.dumps(record) for record in records).encode() + b'\n'
    )
    playlist = (
        '#EXTM3U\n'
        '#EXTINF:-1,One\nhttps://example.invalid/1\n'
        '#EXTINF:-1,Two\nhttps://example.invalid/2\n'
    ).encode()
    manifest = {
        'schema_version': 1,
        'run_id': run_id,
        'generated_at': '2026-12-28T10:00:00+00:00',
        'artifacts': [
            {'id': 'live-global', 'path': 'live-global.m3u8', 'sha256': sha(playlist),
             'bytes': len(playlist), 'channel_count': 2},
            {'id': 'tv-catalog', 'path': 'tv-catalog.jsonl.zst', 'sha256': sha(catalogue),
             'bytes': len(catalogue)},
        ],
        'sources': [{'source_id': 's1', 'channel_count': 2}],
    }
    client.put(f'{prefix}/live-global.m3u8', playlist, {'sha256': sha(playlist)})
    client.put(f'{prefix}/tv-catalog.jsonl.zst', catalogue, {'sha256': sha(catalogue)})
    client.put(f'{prefix}/teclo-sync.db.zst', database_object, {'sha256': sha(database_object)})
    client.put(f'{prefix}/manifest.json', json.dumps(manifest).encode())
    return {
        'run_id': run_id,
        'manifest_key': f'{prefix}/manifest.json',
        'state_key': f'{prefix}/teclo-sync.db.zst',
        'state_sha256': sha(database),
        'state_object_sha256': sha(database_object),
        'state_compression': 'zstd',
    }


def load_audit_module():
    path = Path(__file__).resolve().parents[1] / 'scripts' / 'inspect_production_r2.py'
    spec = importlib.util.spec_from_file_location('inspect_production_r2_under_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SlimReleaseTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.client = FakeClient()
        self.store = FakeStore(self.client)
        self.pointer = build_release(self.client, self.directory.name)

    def keys_under(self, slot, run_id='run-2'):
        prefix = f'{BASE}/{slot}/{run_id}/'
        return sorted(key[len(prefix):] for key in self.client.objects if key.startswith(prefix))

    def test_previous_keeps_database_catalogue_and_manifest_only(self):
        slim = copy_slim_release(self.store, self.pointer, 'previous')

        self.assertEqual(
            self.keys_under('previous'),
            ['manifest.json', 'teclo-sync.db.zst', 'tv-catalog.jsonl.zst'],
        )
        self.assertEqual(slim['manifest_key'], f'{BASE}/previous/run-2/manifest.json')
        self.assertEqual(slim['state_key'], f'{BASE}/previous/run-2/teclo-sync.db.zst')
        self.assertEqual(slim['slim'], {'retained_artifacts': ['tv-catalog.jsonl.zst']})
        self.assertEqual(self.keys_under('current'), [
            'live-global.m3u8', 'manifest.json', 'teclo-sync.db.zst', 'tv-catalog.jsonl.zst',
        ])

    def test_slim_manifest_lists_only_what_was_copied_and_records_the_rest(self):
        slim = copy_slim_release(self.store, self.pointer, 'previous')
        manifest = json.loads(self.client.objects[slim['manifest_key']][0])

        self.assertEqual([item['path'] for item in manifest['artifacts']], ['tv-catalog.jsonl.zst'])
        self.assertEqual(manifest['slim']['omitted_artifacts'], ['live-global.m3u8'])
        self.assertEqual(manifest['run_id'], 'run-2')
        self.assertEqual(manifest['sources'], [{'source_id': 's1', 'channel_count': 2}])

    def test_copies_keep_their_sha256_metadata_and_pointer_hashes(self):
        slim = copy_slim_release(self.store, self.pointer, 'previous')

        for name in ('teclo-sync.db.zst', 'tv-catalog.jsonl.zst'):
            source_payload, _ = self.client.objects[f'{BASE}/current/run-2/{name}']
            target_payload, target_metadata = self.client.objects[f'{BASE}/previous/run-2/{name}']
            self.assertEqual(target_payload, source_payload)
            self.assertEqual(target_metadata['sha256'], sha(source_payload))
        self.assertEqual(slim['state_sha256'], self.pointer['state_sha256'])
        self.assertEqual(slim['state_object_sha256'], self.pointer['state_object_sha256'])
        self.assertEqual(slim['state_compression'], 'zstd')

    def test_a_release_without_the_catalogue_is_refused(self):
        manifest = json.loads(self.client.objects[self.pointer['manifest_key']][0])
        manifest['artifacts'] = [item for item in manifest['artifacts'] if item['path'] != 'tv-catalog.jsonl.zst']
        self.client.put(self.pointer['manifest_key'], json.dumps(manifest).encode())

        with self.assertRaisesRegex(ExternalStateError, 'slim_artifact_missing:tv-catalog.jsonl.zst'):
            copy_slim_release(self.store, self.pointer, 'previous')
        self.assertEqual(self.keys_under('previous'), [])

    def test_a_corrupt_source_object_is_not_copied(self):
        key = f'{BASE}/current/run-2/teclo-sync.db.zst'
        self.client.put(key, b'corrupt', {'sha256': 'f' * 64})

        with self.assertRaisesRegex(ExternalStateError, 'release_state_snapshot_hash_mismatch'):
            copy_slim_release(self.store, self.pointer, 'previous')

    def test_the_slim_previous_release_can_be_archived_on_the_next_rotation(self):
        slim = copy_slim_release(self.store, self.pointer, 'previous')

        archived = self.store.archive_release(slim)

        self.assertEqual(archived['archive']['retained_artifacts'], ['tv-catalog.jsonl.zst'])
        self.assertEqual(
            self.keys_under('archive'),
            ['manifest.json', 'tv-catalog.jsonl.zst'],
        )


class ProductionAuditTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        previous_cwd = os.getcwd()
        os.chdir(self.directory.name)
        self.addCleanup(os.chdir, previous_cwd)
        self.audit = load_audit_module()
        self.client = FakeClient()
        self.store = FakeStore(self.client)
        self.pointer = build_release(self.client, self.directory.name)

    def test_audit_passes_for_the_full_current_release(self):
        report = self.audit.verify_release(self.client, BUCKET, BASE, 'current', self.pointer)

        self.assertEqual(report['artifact_count'], 2)
        self.assertTrue(report['state_sha256_verified'])
        self.assertTrue(report['database_and_catalogue']['catalogue']['matches_database_keys'])

    def test_audit_passes_for_a_slim_previous_release(self):
        slim = copy_slim_release(self.store, self.pointer, 'previous')

        report = self.audit.verify_release(self.client, BUCKET, BASE, 'previous', slim)

        self.assertEqual([item['path'] for item in report['artifacts']], ['tv-catalog.jsonl.zst'])
        self.assertTrue(report['state_sha256_verified'])
        self.assertTrue(report['state_object_sha256_verified'])
        self.assertEqual(report['source_count_mismatches'], {})
        self.assertEqual(report['database_and_catalogue']['integrity_check'], ['ok'])
        catalogue = report['database_and_catalogue']['catalogue']
        self.assertEqual(catalogue['record_count'], 2)
        self.assertTrue(catalogue['matches_database_keys'])


if __name__ == '__main__':
    unittest.main()
