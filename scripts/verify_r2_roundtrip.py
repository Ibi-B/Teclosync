#!/usr/bin/env python3
"""Verify real R2 snapshot upload, restore, rotation, archive, and rollback.

This script is deliberately restricted to a unique telclosync/verification/*
prefix. It never reads or changes the production current/previous pointers.
"""
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from boto3.s3.transfer import TransferConfig

from teclosync import external_state
from teclosync.external_state import SnapshotStore, sha256_file
from teclosync.retention import StateRotator

# R2 requires multipart parts of at least 5 MiB. A 12 MiB artifact copied with
# 5 MiB parts takes three upload_part_copy calls, so the multipart path that
# production uses for the 3+ GB state database is exercised here as well.
MULTIPART_ARTIFACT_BYTES = 12 * 1024 * 1024
MULTIPART_PART_BYTES = 5 * 1024 * 1024


def build_test_release(store, root, run_id, value):
    output = root / run_id
    output.mkdir(parents=True, exist_ok=True)
    artifact = output / 'live-global.m3u8'
    artifact.write_text(
        '#EXTM3U\n'
        f'#EXTINF:-1 tvg-id="verify.{value}" group-title="Verification",Test {value}\n'
        f'https://example.invalid/verification/{value}\n',
        encoding='utf-8',
    )
    digest = sha256_file(artifact)
    padding = output / 'padding.bin'
    seed = hashlib.sha256(f'{run_id}:{value}'.encode()).digest()
    padding.write_bytes((seed * (MULTIPART_ARTIFACT_BYTES // len(seed) + 1))[:MULTIPART_ARTIFACT_BYTES])
    # Archives keep only the catalogue export. It is copied by hash and never
    # decoded, so fixed bytes are enough to exercise the slim archive path.
    catalogue = output / 'tv-catalog.jsonl.zst'
    catalogue.write_bytes(f'verification-catalogue-{run_id}-{value}'.encode())
    manifest = {
        'schema_version': 1,
        'run_id': run_id,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'artifacts': [{
            'id': 'live-global',
            'path': artifact.name,
            'sha256': digest,
            'bytes': artifact.stat().st_size,
            'channel_count': 1,
        }, {
            'id': 'padding',
            'path': padding.name,
            'sha256': sha256_file(padding),
            'bytes': padding.stat().st_size,
        }, {
            'id': 'tv-catalog',
            'path': catalogue.name,
            'sha256': sha256_file(catalogue),
            'bytes': catalogue.stat().st_size,
        }],
        'sources': [],
    }
    manifest_key = store.publish_release(
        manifest,
        run_id,
        output,
        relative_prefix='staging',
    )

    database_path = output / 'teclo-sync.db'
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            'CREATE TABLE verification_state (release_id TEXT PRIMARY KEY, value INTEGER NOT NULL)'
        )
        connection.execute(
            'INSERT INTO verification_state (release_id, value) VALUES (?, ?)',
            (run_id, value),
        )
        connection.commit()
    state_key, state_sha256, state_object_sha256, state_compression = store.upload_state_database(
        database_path,
        run_id=run_id,
        relative_prefix='staging',
        return_digest=True,
    )
    return {
        'run_id': run_id,
        'manifest_key': manifest_key,
        'state_key': state_key,
        'state_sha256': state_sha256,
        'state_object_sha256': state_object_sha256,
        'state_compression': state_compression,
    }


class AmbiguousCurrentWrite:
    """Simulate an R2 PUT that commits but whose acknowledgement is lost."""

    def __init__(self, store, failing_run_id):
        self.store = store
        self.failing_run_id = failing_run_id
        self.failed = False

    def __getattr__(self, name):
        return getattr(self.store, name)

    def write_pointer(self, name, payload):
        result = self.store.write_pointer(name, payload)
        if (
            name == 'current/current.json'
            and payload.get('run_id') == self.failing_run_id
            and not self.failed
        ):
            self.failed = True
            raise RuntimeError('simulated_ambiguous_current_pointer_write')
        return result


def assert_release_is_readable(store, pointer, expected_value):
    manifest = json.loads(store.download_to_bytes(pointer['manifest_key']))
    if manifest.get('run_id') != pointer['run_id']:
        raise RuntimeError(f'manifest_run_id_mismatch:{pointer["run_id"]}')
    for artifact in manifest['artifacts']:
        payload = store.download_to_bytes(
            f'{pointer["manifest_key"].rsplit("/", 1)[0]}/{artifact["path"]}'
        )
        if hashlib.sha256(payload).hexdigest() != artifact['sha256']:
            raise RuntimeError(f'artifact_checksum_mismatch:{artifact["path"]}')

    with tempfile.TemporaryDirectory() as directory:
        restored = Path(directory) / 'restored.db'
        store.download_state_database(
            restored,
            key=pointer['state_key'],
            expected_sha256=pointer['state_sha256'],
            expected_object_sha256=pointer.get('state_object_sha256'),
            compression=pointer.get('state_compression'),
        )
        with sqlite3.connect(restored) as connection:
            row = connection.execute(
                'SELECT value FROM verification_state WHERE release_id = ?',
                (pointer['run_id'],),
            ).fetchone()
        if row != (expected_value,):
            raise RuntimeError(f'state_restore_mismatch:{pointer["run_id"]}:{row}')


def assert_copy_recorded_hash_metadata(store, pointer):
    """Every object of a rotated release must carry its SHA-256 as metadata."""
    manifest = json.loads(store.download_to_bytes(pointer['manifest_key']))
    release_prefix = pointer['manifest_key'].rsplit('/', 1)[0]
    expected = {}
    if pointer.get('state_key'):
        expected[pointer['state_key']] = (pointer.get('state_object_sha256') or pointer['state_sha256'], None)
    for artifact in manifest['artifacts']:
        expected[f'{release_prefix}/{artifact["path"]}'] = (
            artifact['sha256'],
            artifact.get('bytes'),
        )
    for key, (sha256, size) in expected.items():
        head = store.client.head_object(Bucket=store.bucket, Key=key)
        recorded = (head.get('Metadata') or {}).get('sha256')
        if recorded != sha256:
            raise RuntimeError(f'server_side_copy_lost_hash_metadata:{key.rsplit("/", 1)[-1]}')
        if size is not None and head['ContentLength'] != size:
            raise RuntimeError(f'server_side_copy_size_mismatch:{key.rsplit("/", 1)[-1]}')


def main():
    configured_prefix = os.environ.get('TECLOSYNC_S3_PREFIX', '').strip('/')
    if not configured_prefix.startswith('telclosync/verification/'):
        raise SystemExit(
            'Refusing to run: TECLOSYNC_S3_PREFIX must be a unique '
            'telclosync/verification/<run-id> prefix.'
        )
    if configured_prefix.count('/') < 2:
        raise SystemExit('Refusing to run: verification prefix must include a unique run ID.')

    store = SnapshotStore(
        bucket=os.environ['TECLOSYNC_S3_BUCKET'],
        endpoint_url=os.environ['TECLOSYNC_S3_ENDPOINT'],
        access_key_id=os.environ['TECLOSYNC_S3_ACCESS_KEY_ID'],
        secret_access_key=os.environ['TECLOSYNC_S3_SECRET_ACCESS_KEY'],
        prefix=configured_prefix,
        region=os.environ.get('TECLOSYNC_S3_REGION', 'auto'),
    )
    result = {
        'verification_prefix': configured_prefix,
        'started_at': datetime.now(timezone.utc).isoformat(),
        'checks': [],
        'success': False,
    }

    # Force the multipart copy path for the 12 MiB test artifact, and count the
    # upload_part_copy calls so the check cannot pass without exercising it.
    external_state.COPY_CONFIG = TransferConfig(
        multipart_threshold=MULTIPART_PART_BYTES,
        multipart_chunksize=MULTIPART_PART_BYTES,
        max_concurrency=4,
    )
    part_copies = []
    original_upload_part_copy = store.client.upload_part_copy

    def counting_upload_part_copy(**kwargs):
        part_copies.append(kwargs['PartNumber'])
        return original_upload_part_copy(**kwargs)

    store.client.upload_part_copy = counting_upload_part_copy

    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rotator = StateRotator(store)
            releases = [
                build_test_release(store, root, f'check-{index}', index)
                for index in range(1, 5)
            ]

            first = rotator.promote(releases[0])
            second = rotator.promote(releases[1])
            third = rotator.promote(releases[2])

            current = store.read_current_pointer()
            previous = store.read_previous_pointer()
            if current != third['current'] or previous != third['previous']:
                raise RuntimeError('current_previous_pointer_rotation_mismatch')
            result['checks'].append('current and previous release rotation')

            if len(part_copies) < 3:
                raise RuntimeError(f'multipart_copy_path_not_exercised:{len(part_copies)}')
            result['checks'].append(
                f'server-side multipart copy of a 12 MiB artifact ({len(part_copies)} part copies)'
            )

            # The archive is slim: exactly the catalogue export, manifest and
            # pointer. The database and the other artifacts must not be there.
            archive_prefix = store.object_key('archive/check-1') + '/'
            listed = sorted(
                item['Key'][len(archive_prefix):]
                for item in store.client.list_objects_v2(
                    Bucket=store.bucket, Prefix=archive_prefix
                ).get('Contents', [])
            )
            if listed != ['manifest.json', 'pointer.json', 'tv-catalog.jsonl.zst']:
                raise RuntimeError(f'archive_not_slim:{listed}')
            archived = store.read_pointer('archive/check-1/pointer.json')
            if archived is None:
                raise RuntimeError('archived_release_pointer_missing')
            if archived.get('state_key') is not None:
                raise RuntimeError('archive_pointer_unexpected_state_key')
            result['checks'].append('archive holds only manifest, pointer and catalogue (no database)')

            assert_release_is_readable(store, current, 3)
            assert_release_is_readable(store, previous, 2)
            archived_manifest = json.loads(store.download_to_bytes(archived['manifest_key']))
            archived_artifacts = archived_manifest['artifacts']
            if [item['path'] for item in archived_artifacts] != ['tv-catalog.jsonl.zst']:
                raise RuntimeError('archive_manifest_artifacts_unexpected')
            archived_catalogue = store.download_to_bytes(
                archived['manifest_key'].rsplit('/', 1)[0] + '/tv-catalog.jsonl.zst'
            )
            if hashlib.sha256(archived_catalogue).hexdigest() != archived_artifacts[0]['sha256']:
                raise RuntimeError('archive_catalogue_checksum_mismatch')
            result['checks'].append(
                'current and previous restore with SHA-256; archived catalogue verified'
            )

            for pointer in (current, previous, archived):
                assert_copy_recorded_hash_metadata(store, pointer)
            result['checks'].append('server-side copies keep SHA-256 metadata and size')

            failing_store = AmbiguousCurrentWrite(store, 'check-4')
            try:
                StateRotator(failing_store).promote(releases[3])
            except RuntimeError as error:
                if 'simulated_ambiguous_current_pointer_write' not in str(error):
                    raise
            else:
                raise RuntimeError('ambiguous_pointer_failure_was_not_injected')

            if store.read_current_pointer() != current:
                raise RuntimeError('current_pointer_rollback_failed')
            if store.read_previous_pointer() != previous:
                raise RuntimeError('previous_pointer_rollback_failed')
            result['checks'].append('ambiguous current write rolls back both pointers')

            # Remove only the orphan copies created by the intentionally failed
            # promotion. The three verified live/archive snapshots are retained
            # until the complete verification has succeeded.
            store.delete_prefix('current/check-4')
            store.delete_prefix('previous/check-3')
            store.delete_prefix('staging/check-4')

        store.delete_prefix('')
        if store.object_exists(store.object_key('current/current.json')):
            raise RuntimeError('verification_prefix_cleanup_failed')
        result['cleanup'] = 'verification prefix deletion verified'
        result['success'] = True
        result['completed_at'] = datetime.now(timezone.utc).isoformat()
    except Exception as error:
        result['success'] = False
        result['error'] = f'{type(error).__name__}: {error}'
        result['completed_at'] = datetime.now(timezone.utc).isoformat()
        Path('state/diagnostics').mkdir(parents=True, exist_ok=True)
        Path('state/diagnostics/r2-verification.json').write_text(
            json.dumps(result, indent=2),
            encoding='utf-8',
        )
        print(json.dumps(result), file=sys.stderr)
        raise SystemExit(1)

    Path('state/diagnostics').mkdir(parents=True, exist_ok=True)
    Path('state/diagnostics/r2-verification.json').write_text(
        json.dumps(result, indent=2),
        encoding='utf-8',
    )
    print(json.dumps(result))


if __name__ == '__main__':
    main()
