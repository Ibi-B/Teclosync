import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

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


class PublishTimingTests(unittest.TestCase):
    def capture(self):
        captured = io.StringIO()
        stack = contextlib.ExitStack()
        stack.enter_context(contextlib.redirect_stderr(captured))
        self.addCleanup(stack.close)
        return captured

    def test_copy_release_logs_a_step_with_counts(self):
        objects, metadata, pointer = _release(recorded=True)
        store = _store(MemoryObjectClient(objects, metadata))
        captured = self.capture()

        store.copy_release(pointer, 'archive')

        output = captured.getvalue()
        self.assertIn('publish_step step=copy_archive', output)
        self.assertIn('ops=', output)
        self.assertIn('down_mb=', output)
        self.assertIn('up_mb=', output)
        self.assertIn('copy_mb=', output)
        self.assertIn('hash_mb=', output)

    def test_large_objects_get_per_object_lines_small_ones_do_not(self):
        big = b'x' * (2 * 1024 * 1024)
        objects, metadata, pointer = _release(artifact_bytes=big, state=big + b'db', recorded=True)
        store = _store(MemoryObjectClient(objects, metadata))
        captured = self.capture()

        store.copy_release(pointer, 'previous')

        lines = captured.getvalue().splitlines()
        op_lines = [line for line in lines if 'publish_op' in line]
        self.assertTrue(any('object=live-global.m3u8' in line and 'op=copy' in line for line in op_lines))
        self.assertTrue(any('object=teclo-sync.db' in line and 'op=copy' in line for line in op_lines))
        self.assertFalse(any('object=manifest.json' in line for line in op_lines))
        self.assertTrue(all('step=copy_previous' in line for line in op_lines))

    def test_logs_contain_no_keys_bucket_or_paths(self):
        big = b'x' * (2 * 1024 * 1024)
        objects, metadata, pointer = _release(artifact_bytes=big, state=big)
        store = _store(MemoryObjectClient(objects, metadata))
        captured = self.capture()

        store.copy_release(pointer, 'current')

        output = captured.getvalue()
        self.assertNotIn('secret-bucket-name', output)
        self.assertNotIn('telclosync/state', output)
        self.assertNotIn('releases/', output)
        self.assertNotIn('https://', output)

    def test_upload_state_database_logs_upload_state_step(self):
        content = os.urandom(2 * 1024 * 1024)
        client = MemoryObjectClient()
        store = _store(client)
        captured = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'
            path.write_bytes(content)

            key = store.upload_state_database(path, run_id='run-1')

        self.assertEqual(key, 'telclosync/state/releases/run-1/teclo-sync.db.zst')
        output = captured.getvalue()
        self.assertIn('publish_step step=upload_state', output)
        self.assertIn('publish_op step=upload_state op=up object=teclo-sync.db.zst', output)

    def test_publish_release_logs_upload_release_step(self):
        content = b'#EXTM3U\n'
        client = MemoryObjectClient()
        store = _store(client)
        captured = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'live-global.m3u8').write_bytes(content)
            manifest = {'artifacts': [{
                'path': 'live-global.m3u8',
                'sha256': hashlib.sha256(content).hexdigest(),
            }]}

            store.publish_release(manifest, 'run-1', directory)

        self.assertIn('publish_step step=upload_release', captured.getvalue())

    def test_restore_logs_a_restore_step(self):
        content = b'sqlite'
        key = 'telclosync/state/releases/run-1/teclo-sync.db'
        store = _store(MemoryObjectClient({key: content}))
        captured = self.capture()
        with tempfile.TemporaryDirectory() as directory:
            restored = store.download_state_database(
                Path(directory) / 'state.db',
                key=key,
                expected_sha256=hashlib.sha256(content).hexdigest(),
            )

        self.assertTrue(restored)
        self.assertIn('publish_step step=restore', captured.getvalue())

    def test_delete_prefix_logs_a_cleanup_step(self):
        client = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [{'Contents': [{'Key': 'a'}, {'Key': 'b'}]}]
        client.get_paginator.return_value = paginator
        client.delete_objects.return_value = {}
        store = _store(client)
        captured = self.capture()

        self.assertEqual(store.delete_prefix('releases/run-1'), 2)
        self.assertIn('publish_step step=cleanup', captured.getvalue())

    def test_step_is_reset_after_an_error(self):
        objects, metadata, pointer = _release()
        pointer['state_sha256'] = 'f' * 64
        store = _store(MemoryObjectClient(objects, metadata))
        self.capture()

        with self.assertRaises(ExternalStateError):
            store.copy_release(pointer, 'archive')

        self.assertIsNone(store._active_totals)

    def test_copy_release_still_verifies_and_returns_target_keys(self):
        objects, metadata, pointer = _release()
        client = MemoryObjectClient(objects, metadata)
        store = _store(client)
        self.capture()

        copied = store.copy_release(pointer, 'archive')

        self.assertEqual(copied['manifest_key'], 'telclosync/state/archive/run-9/manifest.json')
        self.assertEqual(copied['state_key'], 'telclosync/state/archive/run-9/teclo-sync.db')
        self.assertEqual(
            client.objects['telclosync/state/archive/run-9/live-global.m3u8'],
            objects['telclosync/state/releases/run-9/live-global.m3u8'],
        )


if __name__ == '__main__':
    unittest.main()
