import hashlib
import io
import json
import tempfile
import tracemalloc
import unittest

import zstandard as zstd
from pathlib import Path

from teclosync import external_state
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
        self.read_sizes = []
        self.copies = []

    def _missing(self, key):
        error = self.exceptions.ClientError(key)
        error.response = {'Error': {'Code': 'NoSuchKey'}}
        return error

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise self._missing(Key)
        self.reads.append(Key)
        client = self

        class Body(io.BytesIO):
            def read(self, size=-1):
                client.read_sizes.append(size)
                return super().read(size)

        return {'Body': Body(self.objects[Key])}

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

    def upload_file(self, filename, Bucket, Key, ExtraArgs=None):
        self.objects[Key] = Path(filename).read_bytes()
        self.metadata[Key] = dict((ExtraArgs or {}).get('Metadata', {}))

    def copy(self, CopySource, Bucket, Key, ExtraArgs=None, Config=None):
        source = CopySource['Key']
        self.copies.append((source, Key, Config))
        self.objects[Key] = self.objects[source]
        extra = ExtraArgs or {}
        if extra.get('MetadataDirective') == 'REPLACE':
            self.metadata[Key] = dict(extra.get('Metadata', {}))
        else:
            self.metadata[Key] = dict(self.metadata.get(source, {}))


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


def _release(run_id='run-9', artifact_bytes=b'#EXTM3U\n', state=b'sqlite-snapshot', recorded=False):
    manifest = {
        'run_id': run_id,
        'artifacts': [{
            'id': 'live-global',
            'path': 'live-global.m3u8',
            'sha256': hashlib.sha256(artifact_bytes).hexdigest(),
        }],
    }
    prefix = f'telclosync/state/releases/{run_id}'
    objects = {
        f'{prefix}/manifest.json': json.dumps(manifest).encode(),
        f'{prefix}/live-global.m3u8': artifact_bytes,
        f'{prefix}/teclo-sync.db': state,
    }
    state_sha256 = hashlib.sha256(state).hexdigest()
    metadata = {}
    if recorded:
        metadata = {
            f'{prefix}/live-global.m3u8': {'sha256': hashlib.sha256(artifact_bytes).hexdigest()},
            f'{prefix}/teclo-sync.db': {'sha256': state_sha256},
        }
    pointer = {
        'run_id': run_id,
        'manifest_key': f'{prefix}/manifest.json',
        'state_key': f'{prefix}/teclo-sync.db',
        'state_sha256': state_sha256,
    }
    return objects, metadata, pointer


def _sha(payload):
    return hashlib.sha256(payload).hexdigest()


class ServerSideCopyTests(unittest.TestCase):
    def setUp(self):
        self.big = b'artifact-bytes-' * 1000
        self.state = b'sqlite-bytes-' * 2000
        self.objects, self.metadata, self.pointer = _release(
            artifact_bytes=self.big,
            state=self.state,
            recorded=True,
        )
        self.prefix = 'telclosync/state/releases/run-9'
        self.client = MemoryObjectClient(self.objects, self.metadata)
        self.store = _store(self.client)

    def test_objects_with_recorded_hash_are_copied_without_reading_their_bytes(self):
        self.store.copy_release(self.pointer, 'archive')

        copied_sources = {source for source, _, _ in self.client.copies}
        self.assertEqual(
            copied_sources,
            {f'{self.prefix}/live-global.m3u8', f'{self.prefix}/teclo-sync.db'},
        )
        self.assertEqual(
            set(self.client.reads),
            {f'{self.prefix}/manifest.json', 'telclosync/state/archive/run-9/manifest.json'},
        )

    def test_compressed_state_snapshot_is_copied_with_object_digest_and_pointer_metadata(self):
        import zstandard as zstd

        raw_state = b'compressed-sqlite-state' * 100
        compressed_state = zstd.ZstdCompressor(level=3).compress(raw_state)
        prefix = f'{self.prefix}'
        key = f'{prefix}/teclo-sync.db.zst'
        self.client.objects.pop(f'{prefix}/teclo-sync.db')
        self.client.metadata.pop(f'{prefix}/teclo-sync.db')
        self.client.objects[key] = compressed_state
        object_digest = _sha(compressed_state)
        self.client.metadata[key] = {'sha256': object_digest}
        pointer = {
            **self.pointer,
            'state_key': key,
            'state_sha256': _sha(raw_state),
            'state_object_sha256': object_digest,
            'state_compression': 'zstd',
        }

        copied = self.store.copy_release(pointer, 'previous')

        self.assertEqual(copied['state_key'], 'telclosync/state/previous/run-9/teclo-sync.db.zst')
        self.assertEqual(copied['state_sha256'], _sha(raw_state))
        self.assertEqual(copied['state_object_sha256'], object_digest)
        self.assertEqual(copied['state_compression'], 'zstd')
        self.assertEqual(
            self.client.metadata[copied['state_key']],
            {'sha256': object_digest},
        )

    def test_copies_record_the_expected_hash_as_metadata(self):
        copied = self.store.copy_release(self.pointer, 'previous')

        self.assertEqual(
            self.client.metadata[copied['state_key']],
            {'sha256': _sha(self.state)},
        )
        self.assertEqual(
            self.client.metadata['telclosync/state/previous/run-9/live-global.m3u8'],
            {'sha256': _sha(self.big)},
        )

    def test_copies_use_the_multipart_transfer_config(self):
        self.store.copy_release(self.pointer, 'archive')

        configs = {config for _, _, config in self.client.copies}
        self.assertEqual(configs, {external_state.COPY_CONFIG})
        self.assertEqual(external_state.COPY_CONFIG.multipart_threshold, 256 * 1024 * 1024)
        self.assertEqual(external_state.COPY_CONFIG.multipart_chunksize, 256 * 1024 * 1024)

    def test_archive_and_previous_destinations_are_not_read_back(self):
        for destination in ('archive', 'previous'):
            self.client.reads.clear()
            copied = self.store.copy_release(self.pointer, destination)

            self.assertNotIn(copied['state_key'], self.client.reads)
            self.assertNotIn(
                f'telclosync/state/{destination}/run-9/live-global.m3u8',
                self.client.reads,
            )

    def test_current_destination_is_read_back_and_hashed(self):
        copied = self.store.copy_release(self.pointer, 'current')

        self.assertIn(copied['state_key'], self.client.reads)
        self.assertIn('telclosync/state/current/run-9/live-global.m3u8', self.client.reads)

    def test_corruption_in_the_current_copy_is_detected(self):
        original_copy = self.client.copy

        def corrupting_copy(CopySource, Bucket, Key, ExtraArgs=None, Config=None):
            original_copy(CopySource, Bucket, Key, ExtraArgs=ExtraArgs, Config=Config)
            payload = bytearray(self.client.objects[Key])
            payload[0] ^= 0xFF
            self.client.objects[Key] = bytes(payload)

        self.client.copy = corrupting_copy

        with self.assertRaisesRegex(ExternalStateError, 'remote_hash_mismatch'):
            self.store.copy_release(self.pointer, 'current')

    def test_size_mismatch_is_detected_for_every_destination(self):
        original_copy = self.client.copy

        def truncating_copy(CopySource, Bucket, Key, ExtraArgs=None, Config=None):
            original_copy(CopySource, Bucket, Key, ExtraArgs=ExtraArgs, Config=Config)
            self.client.objects[Key] = self.client.objects[Key][:-1]

        self.client.copy = truncating_copy

        with self.assertRaisesRegex(ExternalStateError, 'remote_size_mismatch'):
            self.store.copy_release(self.pointer, 'archive')

    def test_copy_that_loses_the_recorded_hash_falls_back_to_read_back(self):
        def metadata_dropping_copy(CopySource, Bucket, Key, ExtraArgs=None, Config=None):
            self.client.objects[Key] = self.client.objects[CopySource['Key']]
            self.client.metadata[Key] = {}

        self.client.copy = metadata_dropping_copy

        copied = self.store.copy_release(self.pointer, 'archive')

        self.assertIn(copied['state_key'], self.client.reads)

    def test_copy_without_recorded_hash_and_corrupt_bytes_fails(self):
        def bad_copy(CopySource, Bucket, Key, ExtraArgs=None, Config=None):
            payload = bytearray(self.client.objects[CopySource['Key']])
            payload[0] ^= 0xFF
            self.client.objects[Key] = bytes(payload)
            self.client.metadata[Key] = {}

        self.client.copy = bad_copy

        with self.assertRaisesRegex(ExternalStateError, 'remote_hash_mismatch'):
            self.store.copy_release(self.pointer, 'previous')

    def test_source_without_recorded_hash_is_read_and_verified_once(self):
        objects, _, pointer = _release(artifact_bytes=self.big, state=self.state, recorded=False)
        client = MemoryObjectClient(objects)
        store = _store(client)

        store.copy_release(pointer, 'archive')

        reads = [key for key in client.reads if key.endswith(('.m3u8', '.db'))]
        self.assertEqual(
            sorted(reads),
            [f'{self.prefix}/live-global.m3u8', f'{self.prefix}/teclo-sync.db'],
        )

    def test_corrupt_source_is_rejected_before_any_copy(self):
        objects, metadata, pointer = _release(artifact_bytes=self.big, state=self.state, recorded=False)
        objects[f'{self.prefix}/teclo-sync.db'] = b'corrupt-state'
        client = MemoryObjectClient(objects, metadata)
        store = _store(client)

        with self.assertRaisesRegex(ExternalStateError, 'release_state_snapshot_hash_mismatch'):
            store.copy_release(pointer, 'archive')

        copied_state = [pair for pair in client.copies if pair[0].endswith('.db')]
        self.assertEqual(copied_state, [])

    def test_corrupt_artifact_source_is_rejected(self):
        objects, metadata, pointer = _release(artifact_bytes=self.big, state=self.state, recorded=False)
        objects[f'{self.prefix}/live-global.m3u8'] = b'corrupt-artifact'
        client = MemoryObjectClient(objects, metadata)
        store = _store(client)

        with self.assertRaisesRegex(ExternalStateError, 'release_artifact_hash_mismatch'):
            store.copy_release(pointer, 'archive')

        self.assertEqual(client.copies, [])

    def test_missing_state_hash_in_pointer_is_rejected(self):
        self.pointer.pop('state_sha256')

        with self.assertRaisesRegex(ExternalStateError, 'state_pointer_sha256_invalid'):
            self.store.copy_release(self.pointer, 'archive')

    def test_large_objects_never_go_through_download_to_bytes(self):
        keys = []
        original = self.store.download_to_bytes

        def recording(key):
            keys.append(key)
            return original(key)

        self.store.download_to_bytes = recording
        self.store.copy_release(self.pointer, 'current')

        self.assertTrue(all(key.endswith('manifest.json') for key in keys))


class StreamingTests(unittest.TestCase):
    def setUp(self):
        self.original_chunk = external_state.STREAM_CHUNK_BYTES
        external_state.STREAM_CHUNK_BYTES = 1024
        self.addCleanup(setattr, external_state, 'STREAM_CHUNK_BYTES', self.original_chunk)

    def test_read_back_hashes_in_bounded_chunks(self):
        payload = bytes(range(256)) * 40
        key = 'telclosync/state/releases/run-1/teclo-sync.db'
        client = MemoryObjectClient({key: payload})
        store = _store(client)

        digest, size = store._stream_object(key)

        self.assertEqual((digest, size), (_sha(payload), len(payload)))
        self.assertTrue(all(size == 1024 for size in client.read_sizes))
        self.assertGreater(len(client.read_sizes), 5)

    def test_restore_streams_to_disk_in_bounded_chunks(self):
        payload = b'0123456789abcdef' * 4096
        key = 'telclosync/state/releases/run-1/teclo-sync.db'
        client = MemoryObjectClient({key: payload})
        store = _store(client)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'restored' / 'state.db'

            restored = store.download_state_database(path, key=key, expected_sha256=_sha(payload))

            self.assertTrue(restored)
            self.assertEqual(path.read_bytes(), payload)
            self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertTrue(all(size == 1024 for size in client.read_sizes))

    def test_failed_restore_removes_the_temporary_file(self):
        key = 'telclosync/state/releases/run-1/teclo-sync.db'
        client = MemoryObjectClient({key: b'corrupt' * 1000})
        store = _store(client)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'
            path.write_bytes(b'known-good')

            with self.assertRaisesRegex(ExternalStateError, 'state_snapshot_hash_mismatch'):
                store.download_state_database(path, key=key, expected_sha256=_sha(b'other'))

            self.assertEqual(path.read_bytes(), b'known-good')
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_missing_snapshot_removes_the_temporary_file(self):
        client = MemoryObjectClient()
        store = _store(client)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'

            with self.assertRaisesRegex(ExternalStateError, 'state_snapshot_missing'):
                store.download_state_database(
                    path,
                    key='telclosync/state/releases/run-1/teclo-sync.db',
                    expected_sha256=_sha(b'missing'),
                )

            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_upload_verification_streams_and_records_the_hash(self):
        content = b'state-bytes' * 500
        client = MemoryObjectClient()
        store = _store(client)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'
            path.write_bytes(content)

            key = store.upload_state_database(path, run_id='run-1')

        compressed = client.objects[key]
        self.assertEqual(key, 'telclosync/state/releases/run-1/teclo-sync.db.zst')
        self.assertEqual(client.metadata[key], {'sha256': _sha(compressed)})
        self.assertEqual(zstd.ZstdDecompressor().stream_reader(io.BytesIO(compressed)).read(), content)
        self.assertTrue(client.read_sizes)
        self.assertTrue(all(size == 1024 for size in client.read_sizes))

    def test_upload_verified_detects_a_corrupted_remote_object(self):
        class CorruptingClient(MemoryObjectClient):
            def upload_file(self, filename, Bucket, Key, ExtraArgs=None):
                super().upload_file(filename, Bucket, Key, ExtraArgs=ExtraArgs)
                self.objects[Key] = self.objects[Key][:-1] + b'X'

        content = b'artifact' * 300
        store = _store(CorruptingClient())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'artifact.m3u8'
            path.write_bytes(content)

            with self.assertRaisesRegex(ExternalStateError, 'remote_hash_mismatch'):
                store.upload_verified(path, 'current/artifact.m3u8', _sha(content))

    def test_streaming_a_large_object_keeps_python_allocations_small(self):
        external_state.STREAM_CHUNK_BYTES = 1024 * 1024
        payload = b'z' * (64 * 1024 * 1024)
        key = 'telclosync/state/releases/run-1/teclo-sync.db'
        client = MemoryObjectClient({key: payload})
        store = _store(client)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'
            tracemalloc.start()
            try:
                store.download_state_database(path, key=key, expected_sha256=_sha(payload))
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertEqual(path.stat().st_size, len(payload))
        self.assertLess(peak, 16 * 1024 * 1024)


if __name__ == '__main__':
    unittest.main()
