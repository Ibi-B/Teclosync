import contextlib
import hashlib
import io
import json
import unittest

from teclosync.external_state import ExternalStateError, SnapshotStore


class MemoryObjectClient:
    """In-memory stand-in for the S3 client calls used by SnapshotStore."""

    class exceptions:
        class ClientError(Exception):
            pass

    def __init__(self, objects=None, metadata=None):
        self.objects = dict(objects or {})
        self.metadata = {key: dict(value) for key, value in (metadata or {}).items()}
        self.reads = []
        self.copies = []

    def _missing(self, key):
        error = self.exceptions.ClientError(key)
        error.response = {'Error': {'Code': 'NoSuchKey'}}
        return error

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self._missing(Key)
        self.reads.append(Key)
        return {'Body': io.BytesIO(self.objects[Key])}

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self._missing(Key)
        return {
            'ContentLength': len(self.objects[Key]),
            'Metadata': dict(self.metadata.get(Key, {})),
        }

    def put_object(self, Bucket, Key, Body, **kwargs):
        self.objects[Key] = Body
        self.metadata.pop(Key, None)

    def copy(self, CopySource, Bucket, Key, ExtraArgs=None, Config=None):
        source = CopySource['Key']
        self.copies.append((source, Key))
        self.objects[Key] = self.objects[source]
        extra = ExtraArgs or {}
        self.metadata[Key] = dict(extra.get('Metadata', {}))


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


CATALOGUE = b'catalogue-export-bytes' * 100
LIVE = b'#EXTM3U\n' * 500
STATE = b'sqlite-state' * 1000
PREFIX = 'telclosync/state/previous/run-5'


def _release(recorded=True, extra_artifacts=()):
    artifacts = [
        {'id': 'tv-catalog', 'path': 'tv-catalog.jsonl.zst', 'sha256': _sha(CATALOGUE), 'bytes': len(CATALOGUE)},
        {'id': 'live-global', 'path': 'live-global.m3u8', 'sha256': _sha(LIVE), 'bytes': len(LIVE)},
        *extra_artifacts,
    ]
    manifest = {
        'run_id': 'run-5',
        'generated_at': '2026-12-27T03:00:00+00:00',
        'artifacts': artifacts,
        'sources': [{'source_id': 'iptv-org-global', 'channel_count': 3}],
    }
    manifest_payload = json.dumps(manifest).encode()
    objects = {
        f'{PREFIX}/manifest.json': manifest_payload,
        f'{PREFIX}/tv-catalog.jsonl.zst': CATALOGUE,
        f'{PREFIX}/live-global.m3u8': LIVE,
        f'{PREFIX}/teclo-sync.db': STATE,
    }
    metadata = {}
    if recorded:
        metadata = {
            f'{PREFIX}/tv-catalog.jsonl.zst': {'sha256': _sha(CATALOGUE)},
            f'{PREFIX}/live-global.m3u8': {'sha256': _sha(LIVE)},
            f'{PREFIX}/teclo-sync.db': {'sha256': _sha(STATE)},
        }
    pointer = {
        'run_id': 'run-5',
        'manifest_key': f'{PREFIX}/manifest.json',
        'state_key': f'{PREFIX}/teclo-sync.db',
        'state_sha256': _sha(STATE),
    }
    return objects, metadata, pointer, manifest_payload


def _store(client):
    store = SnapshotStore(
        'secret-bucket-name',
        'https://example.r2.cloudflarestorage.com',
        'access',
        'secret',
        prefix='telclosync/state',
    )
    store.client = client
    return store


class ArchiveReleaseTests(unittest.TestCase):
    def setUp(self):
        captured = io.StringIO()
        stack = contextlib.ExitStack()
        stack.enter_context(contextlib.redirect_stderr(captured))
        self.addCleanup(stack.close)
        self.captured = captured
        self.objects, self.metadata, self.pointer, self.manifest_payload = _release()
        self.client = MemoryObjectClient(self.objects, self.metadata)
        self.store = _store(self.client)

    def archived_keys(self):
        prefix = 'telclosync/state/archive/run-5/'
        return sorted(key[len(prefix):] for key in self.client.objects if key.startswith(prefix))

    def test_archive_holds_only_catalogue_manifest_and_nothing_else(self):
        self.store.archive_release(self.pointer)

        self.assertEqual(self.archived_keys(), ['manifest.json', 'tv-catalog.jsonl.zst'])
        self.assertEqual(
            self.client.copies,
            [(f'{PREFIX}/tv-catalog.jsonl.zst', 'telclosync/state/archive/run-5/tv-catalog.jsonl.zst')],
        )

    def test_state_database_and_other_artifacts_are_never_read_or_copied(self):
        self.store.archive_release(self.pointer)

        self.assertNotIn(f'{PREFIX}/teclo-sync.db', self.client.reads)
        self.assertNotIn(f'{PREFIX}/live-global.m3u8', self.client.reads)
        self.assertEqual(
            set(self.client.reads),
            {f'{PREFIX}/manifest.json', 'telclosync/state/archive/run-5/manifest.json'},
        )

    def test_archive_manifest_lists_only_retained_and_records_what_was_left_out(self):
        pointer = self.store.archive_release(self.pointer)

        manifest = json.loads(self.client.objects[pointer['manifest_key']])
        self.assertEqual([item['path'] for item in manifest['artifacts']], ['tv-catalog.jsonl.zst'])
        self.assertEqual(manifest['run_id'], 'run-5')
        self.assertEqual(manifest['sources'], [{'source_id': 'iptv-org-global', 'channel_count': 3}])
        self.assertEqual(
            manifest['archive'],
            {
                'slim': True,
                'omitted_artifacts': ['live-global.m3u8'],
                'state_omitted': True,
                'source_manifest_sha256': _sha(self.manifest_payload),
                'source_state_sha256': _sha(STATE),
            },
        )

    def test_returned_pointer_has_no_state_key(self):
        pointer = self.store.archive_release(self.pointer)

        self.assertEqual(
            pointer,
            {
                'run_id': 'run-5',
                'manifest_key': 'telclosync/state/archive/run-5/manifest.json',
                'state_key': None,
                'source_state_sha256': _sha(STATE),
                'archive': {'slim': True, 'retained_artifacts': ['tv-catalog.jsonl.zst']},
            },
        )

    def test_catalogue_copy_records_its_hash_as_metadata(self):
        self.store.archive_release(self.pointer)

        self.assertEqual(
            self.client.metadata['telclosync/state/archive/run-5/tv-catalog.jsonl.zst'],
            {'sha256': _sha(CATALOGUE)},
        )

    def test_catalogue_source_without_recorded_hash_is_verified_once(self):
        objects, _, pointer, _ = _release(recorded=False)
        client = MemoryObjectClient(objects)

        _store(client).archive_release(pointer)

        self.assertEqual(
            [key for key in client.reads if key.endswith('.zst')],
            [f'{PREFIX}/tv-catalog.jsonl.zst'],
        )

    def test_corrupt_catalogue_source_is_rejected_before_any_copy(self):
        objects, _, pointer, _ = _release(recorded=False)
        objects[f'{PREFIX}/tv-catalog.jsonl.zst'] = b'corrupt'
        client = MemoryObjectClient(objects)

        with self.assertRaisesRegex(ExternalStateError, 'release_artifact_hash_mismatch'):
            _store(client).archive_release(pointer)

        self.assertEqual(client.copies, [])

    def test_manifest_without_the_catalogue_artifact_is_rejected(self):
        manifest = {
            'run_id': 'run-5',
            'artifacts': [
                {'id': 'live-global', 'path': 'live-global.m3u8', 'sha256': _sha(LIVE), 'bytes': len(LIVE)},
            ],
        }
        self.client.objects[f'{PREFIX}/manifest.json'] = json.dumps(manifest).encode()

        with self.assertRaisesRegex(ExternalStateError, 'archive_artifact_missing:tv-catalog.jsonl.zst'):
            self.store.archive_release(self.pointer)

        self.assertEqual(self.client.copies, [])

    def test_unsafe_artifact_path_is_rejected(self):
        manifest = {
            'run_id': 'run-5',
            'artifacts': [
                {'id': 'x', 'path': '../escape.bin', 'sha256': _sha(b'x'), 'bytes': 1},
            ],
        }
        self.client.objects[f'{PREFIX}/manifest.json'] = json.dumps(manifest).encode()

        with self.assertRaisesRegex(ExternalStateError, 'release_artifact_manifest_invalid'):
            self.store.archive_release(self.pointer)

    def test_size_mismatch_of_the_catalogue_copy_is_detected(self):
        original_copy = self.client.copy

        def truncating_copy(CopySource, Bucket, Key, ExtraArgs=None, Config=None):
            original_copy(CopySource, Bucket, Key, ExtraArgs=ExtraArgs, Config=Config)
            self.client.objects[Key] = self.client.objects[Key][:-1]

        self.client.copy = truncating_copy

        with self.assertRaisesRegex(ExternalStateError, 'remote_size_mismatch'):
            self.store.archive_release(self.pointer)

    def test_pointer_validation_matches_copy_release(self):
        with self.assertRaisesRegex(ExternalStateError, 'release_pointer_missing'):
            self.store.archive_release(None)
        with self.assertRaisesRegex(ExternalStateError, 'release_pointer_incomplete'):
            self.store.archive_release({'run_id': 'run-5'})

    def test_step_is_logged_with_counts_only(self):
        self.store.archive_release(self.pointer)

        output = self.captured.getvalue()
        self.assertIn('publish_step step=copy_archive', output)
        self.assertNotIn('secret-bucket-name', output)
        self.assertNotIn('telclosync/state', output)

    def test_archive_does_not_read_back_the_destination_catalogue(self):
        self.store.archive_release(self.pointer)

        self.assertNotIn('telclosync/state/archive/run-5/tv-catalog.jsonl.zst', self.client.reads)


if __name__ == '__main__':
    unittest.main()
