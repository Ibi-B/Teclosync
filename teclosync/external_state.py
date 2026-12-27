import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import boto3
import zstandard as zstd
from boto3.s3.transfer import TransferConfig
from botocore.config import Config

from teclosync import progress

# Per-object publish_op lines are logged only for objects at least this large;
# smaller objects (pointers, manifests) still count towards the step totals.
LOG_MIN_BYTES = 1024 * 1024
# Large objects are never held in memory: they are read and hashed in chunks.
STREAM_CHUNK_BYTES = 8 * 1024 * 1024
# Server-side copies use multipart upload_part_copy above this size, so objects
# beyond the 5 GiB single-request limit still copy. Nothing passes through RAM.
COPY_PART_BYTES = 256 * 1024 * 1024
COPY_CONFIG = TransferConfig(
    multipart_threshold=COPY_PART_BYTES,
    multipart_chunksize=COPY_PART_BYTES,
    max_concurrency=8,
)
# Every object is uploaded and copied with its SHA-256 as user metadata.
SHA256_METADATA_KEY = 'sha256'
# Rotation destinations whose copies are also read back and re-hashed. Other
# destinations (previous, archive) are verified by size and recorded hash.
READBACK_DESTINATIONS = frozenset({'current'})
# Archive copies are slim: only these artifacts are kept, next to a rewritten
# manifest and the archive pointer. The state database and the bulky M3U
# exports stay in current/previous only, so archive growth stays small.
ARCHIVE_RETAINED_ARTIFACTS = ('tv-catalog.jsonl.zst',)


class ExternalStateError(Exception):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


class SnapshotStore:
    @staticmethod
    def validate_state_pointer(pointer):
        """Reject incomplete or unhashed canonical release pointers."""
        if not isinstance(pointer, dict):
            raise ExternalStateError('state_pointer_invalid_shape')
        if not all(pointer.get(field) for field in ('run_id', 'manifest_key', 'state_key')):
            raise ExternalStateError('state_pointer_incomplete')
        digest = pointer.get('state_sha256')
        if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            raise ExternalStateError('state_pointer_sha256_invalid')
        compression = pointer.get('state_compression')
        object_digest = pointer.get('state_object_sha256')
        if compression not in (None, 'zstd'):
            raise ExternalStateError('state_pointer_compression_unsupported')
        if compression == 'zstd' and (
            not isinstance(object_digest, str)
            or re.fullmatch(r'[0-9a-f]{64}', object_digest) is None
        ):
            raise ExternalStateError('state_pointer_object_sha256_invalid')
        if object_digest is not None and (
            not isinstance(object_digest, str)
            or re.fullmatch(r'[0-9a-f]{64}', object_digest) is None
        ):
            raise ExternalStateError('state_pointer_object_sha256_invalid')
        return digest

    _active_totals = None
    _untracked_totals = None

    def __init__(self, bucket, endpoint_url, access_key_id, secret_access_key, prefix='telclosync/state', region='auto'):
        self.bucket = bucket
        self.prefix = prefix.strip('/')
        self.client = boto3.client(
            's3',
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=Config(retries={'max_attempts': 3}, s3={'addressing_style': 'path'}),
        )

    @staticmethod
    def _new_totals(step):
        return {
            'step': step,
            'ops': 0,
            'down_bytes': 0,
            'down_s': 0.0,
            'up_bytes': 0,
            'up_s': 0.0,
            'copy_bytes': 0,
            'copy_s': 0.0,
            'hash_bytes': 0,
            'hash_s': 0.0,
        }

    @contextmanager
    def step(self, name):
        """Group object operations under one counts-only publish_step log line."""
        previous = self._active_totals
        totals = self._new_totals(name)
        self._active_totals = totals
        began = time.perf_counter()
        try:
            yield totals
        finally:
            self._active_totals = previous
            progress.log(
                'publish_step',
                step=name,
                elapsed_s=time.perf_counter() - began,
                ops=totals['ops'],
                down_mb=totals['down_bytes'] / 1e6,
                down_s=totals['down_s'],
                up_mb=totals['up_bytes'] / 1e6,
                up_s=totals['up_s'],
                copy_mb=totals['copy_bytes'] / 1e6,
                copy_s=totals['copy_s'],
                hash_mb=totals['hash_bytes'] / 1e6,
                hash_s=totals['hash_s'],
                peak_rss_mb=progress.peak_rss_mb(),
            )

    def _record(self, op, name, nbytes, elapsed):
        totals = self._active_totals
        if totals is None:
            if self._untracked_totals is None:
                self._untracked_totals = self._new_totals('untracked')
            totals = self._untracked_totals
        totals['ops'] += 1
        totals[f'{op}_bytes'] += nbytes
        totals[f'{op}_s'] += elapsed
        if nbytes >= LOG_MIN_BYTES:
            progress.log(
                'publish_op',
                step=totals['step'],
                op=op,
                object=name,
                mb=nbytes / 1e6,
                elapsed_s=elapsed,
                mb_s=(nbytes / 1e6 / elapsed) if elapsed > 0 else None,
            )

    def _sha256_bytes(self, payload):
        began = time.perf_counter()
        digest = hashlib.sha256(payload).hexdigest()
        self._record('hash', 'bytes', len(payload), time.perf_counter() - began)
        return digest

    def _hash_file(self, path):
        began = time.perf_counter()
        digest = sha256_file(path)
        self._record('hash', Path(path).name, Path(path).stat().st_size, time.perf_counter() - began)
        return digest

    def _upload_file(self, path, key, sha256, label=None):
        began = time.perf_counter()
        self.client.upload_file(
            str(path),
            self.bucket,
            key,
            ExtraArgs={'Metadata': {SHA256_METADATA_KEY: sha256}},
        )
        self._record('up', label or Path(path).name, Path(path).stat().st_size, time.perf_counter() - began)

    def _stream_object(self, key, sink=None):
        """Read one object in chunks and return (sha256, byte count).

        Each chunk is hashed and, when a sink is given, written to it, so memory
        use stays at one chunk however large the object is.
        """
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        body = response['Body']
        digest = hashlib.sha256()
        total = 0
        io_s = 0.0
        hash_s = 0.0
        while True:
            began = time.perf_counter()
            chunk = body.read(STREAM_CHUNK_BYTES)
            if chunk and sink is not None:
                sink.write(chunk)
            io_s += time.perf_counter() - began
            if not chunk:
                break
            began = time.perf_counter()
            digest.update(chunk)
            hash_s += time.perf_counter() - began
            total += len(chunk)
        name = key.rsplit('/', 1)[-1]
        self._record('down', name, total, io_s)
        self._record('hash', name, total, hash_s)
        return digest.hexdigest(), total

    def _head(self, key):
        response = self.client.head_object(Bucket=self.bucket, Key=key)
        return response['ContentLength'], response.get('Metadata') or {}, response.get('ContentType')

    def object_key(self, relative_key):
        return f'{self.prefix}/{relative_key.strip("/")}' if self.prefix else relative_key.strip('/')

    def _missing_key(self, error):
        code = error.response.get('Error', {}).get('Code', '')
        return code in {'NoSuchKey', '404', 'NotFound'}

    def download_to_bytes(self, key):
        # For small objects only (pointers, manifests). Large objects are streamed.
        began = time.perf_counter()
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        payload = response['Body'].read()
        self._record('down', key.rsplit('/', 1)[-1], len(payload), time.perf_counter() - began)
        return payload

    def _put_verified_bytes(self, key, payload, expected_sha256=None):
        local_sha256 = self._sha256_bytes(payload)
        expected = expected_sha256 or local_sha256
        if local_sha256 != expected:
            raise ExternalStateError(f'local_hash_mismatch:{key}')
        began = time.perf_counter()
        self.client.put_object(Bucket=self.bucket, Key=key, Body=payload)
        self._record('up', key.rsplit('/', 1)[-1], len(payload), time.perf_counter() - began)
        downloaded = self.download_to_bytes(key)
        if self._sha256_bytes(downloaded) != expected:
            raise ExternalStateError(f'remote_hash_mismatch:{key}')
        return key

    def download_state_database(
        self,
        local_path,
        key=None,
        expected_sha256=None,
        expected_object_sha256=None,
        compression=None,
    ):
        # A missing canonical pointer is not permission to restore an unrelated,
        # potentially stale database from the legacy state/ prefix.
        if not key:
            return False
        if not isinstance(expected_sha256, str) or re.fullmatch(r'[0-9a-f]{64}', expected_sha256) is None:
            raise ExternalStateError('state_pointer_sha256_invalid')
        if compression not in (None, 'zstd'):
            raise ExternalStateError('state_pointer_compression_unsupported')
        if compression == 'zstd' and (
            not isinstance(expected_object_sha256, str)
            or re.fullmatch(r'[0-9a-f]{64}', expected_object_sha256) is None
        ):
            raise ExternalStateError('state_pointer_object_sha256_invalid')
        if expected_object_sha256 is not None and (
            not isinstance(expected_object_sha256, str)
            or re.fullmatch(r'[0-9a-f]{64}', expected_object_sha256) is None
        ):
            raise ExternalStateError('state_pointer_object_sha256_invalid')

        with self.step('restore'):
            prefix = f'{self.prefix}/' if self.prefix else ''
            object_key = key if not prefix or key.startswith(prefix) else self.object_key(key)
            path = Path(local_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = path.with_name(f'{path.name}.restore-tmp')
            compressed_path = path.with_name(f'{path.name}.restore-object-tmp')
            try:
                try:
                    if compression == 'zstd':
                        with open(compressed_path, 'wb') as sink:
                            object_digest, _ = self._stream_object(object_key, sink)
                        if object_digest != expected_object_sha256:
                            raise ExternalStateError(
                                f'state_snapshot_object_hash_mismatch:{object_key}'
                            )
                        raw_digest = hashlib.sha256()
                        with open(compressed_path, 'rb') as source, open(temporary_path, 'wb') as sink:
                            with zstd.ZstdDecompressor().stream_reader(source) as reader:
                                while True:
                                    chunk = reader.read(STREAM_CHUNK_BYTES)
                                    if not chunk:
                                        break
                                    sink.write(chunk)
                                    raw_digest.update(chunk)
                        actual = raw_digest.hexdigest()
                    else:
                        with open(temporary_path, 'wb') as sink:
                            actual, _ = self._stream_object(object_key, sink)
                        # Legacy uncompressed objects use the content digest as
                        # both the object and database digest.
                        if expected_object_sha256 and expected_object_sha256 != actual:
                            raise ExternalStateError(
                                f'state_snapshot_object_hash_mismatch:{object_key}'
                            )
                except self.client.exceptions.ClientError as error:
                    if self._missing_key(error):
                        raise ExternalStateError(
                            f'state_snapshot_missing:{object_key}'
                        ) from error
                    raise
                if actual != expected_sha256:
                    raise ExternalStateError(
                        f'state_snapshot_hash_mismatch:{object_key}:'
                        f'expected={expected_sha256}:actual={actual}'
                    )
                os.replace(temporary_path, path)
            finally:
                if temporary_path.exists():
                    temporary_path.unlink()
                if compressed_path.exists():
                    compressed_path.unlink()
            return True

    def upload_state_database(self, local_path, run_id=None, relative_prefix='releases', return_digest=False):
        with self.step('upload_state'):
            path = Path(local_path)
            relative_key = (
                f'{relative_prefix}/{run_id}/teclo-sync.db.zst'
                if run_id
                else 'state/teclo-sync.db.zst'
            )
            key = self.object_key(relative_key)
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    prefix='teclosync-state-',
                    suffix='.db.zst',
                    dir=path.parent,
                    delete=False,
                ) as temporary:
                    temporary_path = Path(temporary.name)
                raw_digest = hashlib.sha256()
                compressor = zstd.ZstdCompressor(level=3)
                with open(path, 'rb') as source, open(temporary_path, 'wb') as compressed:
                    with compressor.stream_writer(compressed, closefd=False) as writer:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            raw_digest.update(chunk)
                            writer.write(chunk)
                object_digest = self._hash_file(temporary_path)
                self._upload_file(temporary_path, key, object_digest, label='teclo-sync.db.zst')
                actual, _ = self._stream_object(key)
                if actual != object_digest:
                    raise ExternalStateError('state_database_remote_hash_mismatch')
                if return_digest:
                    return key, raw_digest.hexdigest(), actual, 'zstd'
                return key
            finally:
                if temporary_path is not None and temporary_path.exists():
                    temporary_path.unlink()

    def upload_verified(self, local_path, relative_key, expected_sha256):
        actual = self._hash_file(local_path)
        if actual != expected_sha256:
            raise ExternalStateError(f'local_hash_mismatch:{relative_key}')
        key = self.object_key(relative_key)
        self._upload_file(local_path, key, expected_sha256)
        remote, _ = self._stream_object(key)
        if remote != expected_sha256:
            raise ExternalStateError(f'remote_hash_mismatch:{relative_key}')
        return key

    def read_pointer(self, name):
        key = self.object_key(name)
        try:
            payload = self.download_to_bytes(key)
        except self.client.exceptions.ClientError as error:
            if self._missing_key(error):
                return None
            raise
        try:
            pointer = json.loads(payload)
        except (TypeError, ValueError) as error:
            raise ExternalStateError(f'pointer_invalid_json:{name}') from error
        if not isinstance(pointer, dict):
            raise ExternalStateError(f'pointer_invalid_shape:{name}')
        return pointer

    def _read_canonical_slot_pointer(self, slot, legacy_name):
        pointer = self.read_pointer(f'{slot}/current.json')
        if pointer is not None:
            return pointer

        # A root-level pointer is migration residue, not a valid recovery source.
        # Refuse to resurrect it and fail closed if slot payloads exist without a
        # canonical pointer; the operator must repair the pointer from a verified
        # snapshot instead of silently rotating from incomplete state.
        if self.read_pointer(legacy_name) is not None:
            raise ExternalStateError(f'{slot}_canonical_pointer_missing_legacy_pointer_present')
        response = self.client.list_objects_v2(
            Bucket=self.bucket,
            Prefix=self.object_key(f'{slot}/') + '/',
            MaxKeys=1,
        )
        if response.get('Contents'):
            raise ExternalStateError(f'{slot}_canonical_pointer_missing_slot_objects_present')
        return None

    def read_current_pointer(self):
        return self._read_canonical_slot_pointer('current', 'current.json')

    def read_previous_pointer(self):
        return self._read_canonical_slot_pointer('previous', 'previous.json')

    def write_pointer(self, name, payload):
        key = self.object_key(name)
        body = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False).encode('utf-8')
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=body,
            ContentType='application/json',
        )
        downloaded = self.download_to_bytes(key)
        if downloaded != body:
            raise ExternalStateError(f'pointer_verification_failed:{name}')
        return key

    def delete_pointer(self, name):
        self.client.delete_object(Bucket=self.bucket, Key=self.object_key(name))

    def _server_side_copy(self, source_key, target_key, expected_sha256, readback, label, source_error):
        """Copy one object inside the bucket without moving its bytes through this host.

        The source is trusted when its recorded SHA-256 metadata matches the
        expected hash; an object without that metadata (uploaded before it was
        recorded) is read and hashed once instead. The copy is verified by size
        and recorded hash, and additionally read back when readback is true or
        when the copy lost the recorded hash.
        """
        source_size, source_meta, content_type = self._head(source_key)
        if source_meta.get(SHA256_METADATA_KEY) != expected_sha256:
            actual, _ = self._stream_object(source_key)
            if actual != expected_sha256:
                raise ExternalStateError(source_error)
        extra_args = {
            'Metadata': {SHA256_METADATA_KEY: expected_sha256},
            'MetadataDirective': 'REPLACE',
        }
        if content_type:
            extra_args['ContentType'] = content_type
        began = time.perf_counter()
        self.client.copy(
            {'Bucket': self.bucket, 'Key': source_key},
            self.bucket,
            target_key,
            ExtraArgs=extra_args,
            Config=COPY_CONFIG,
        )
        self._record('copy', label, source_size, time.perf_counter() - began)
        target_size, target_meta, _ = self._head(target_key)
        if target_size != source_size:
            raise ExternalStateError(f'remote_size_mismatch:{target_key}')
        if readback or target_meta.get(SHA256_METADATA_KEY) != expected_sha256:
            actual, _ = self._stream_object(target_key)
            if actual != expected_sha256:
                raise ExternalStateError(f'remote_hash_mismatch:{target_key}')

    def copy_release(self, pointer, destination_prefix):
        with self.step(f'copy_{str(destination_prefix).strip("/")}'):
            return self._copy_release(pointer, destination_prefix)

    def _copy_release(self, pointer, destination_prefix):
        if not isinstance(pointer, dict):
            raise ExternalStateError('release_pointer_missing')
        run_id = pointer.get('run_id')
        manifest_key = pointer.get('manifest_key')
        state_key = pointer.get('state_key')
        if not run_id or not manifest_key:
            raise ExternalStateError('release_pointer_incomplete')
        self.validate_state_pointer(pointer)

        manifest_payload = self.download_to_bytes(manifest_key)
        try:
            manifest = json.loads(manifest_payload)
        except (TypeError, ValueError) as error:
            raise ExternalStateError('release_manifest_invalid_json') from error
        if not isinstance(manifest, dict) or not isinstance(manifest.get('artifacts'), list):
            raise ExternalStateError('release_manifest_invalid_shape')

        source_prefix = manifest_key.rsplit('/', 1)[0]
        target_prefix = self.object_key(f'{destination_prefix.strip("/")}/{run_id}')
        readback = destination_prefix.strip('/') in READBACK_DESTINATIONS
        for artifact in manifest['artifacts']:
            relative_path = artifact.get('path')
            expected = artifact.get('sha256')
            if not relative_path or not expected or relative_path.startswith('/') or '..' in Path(relative_path).parts:
                raise ExternalStateError('release_artifact_manifest_invalid')
            self._server_side_copy(
                f'{source_prefix}/{relative_path}',
                f'{target_prefix}/{relative_path}',
                expected,
                readback,
                relative_path,
                f'release_artifact_hash_mismatch:{relative_path}',
            )

        if not state_key:
            raise ExternalStateError('release_pointer_state_key_missing')
        state_sha256 = pointer.get('state_sha256')
        if not state_sha256:
            raise ExternalStateError('release_state_snapshot_hash_mismatch')
        state_object_sha256 = pointer.get('state_object_sha256') or state_sha256
        target_state_key = f'{target_prefix}/{Path(state_key).name}'
        self._server_side_copy(
            state_key,
            target_state_key,
            state_object_sha256,
            readback,
            Path(state_key).name,
            'release_state_snapshot_hash_mismatch',
        )
        target_manifest_key = f'{target_prefix}/manifest.json'
        self._put_verified_bytes(
            target_manifest_key,
            manifest_payload,
            hashlib.sha256(manifest_payload).hexdigest(),
        )
        return {
            'run_id': run_id,
            'manifest_key': target_manifest_key,
            'state_key': target_state_key,
            'state_sha256': state_sha256,
            **({'state_object_sha256': state_object_sha256} if pointer.get('state_object_sha256') else {}),
            **({'state_compression': pointer['state_compression']} if pointer.get('state_compression') else {}),
        }

    def archive_release(self, pointer):
        """Copy a slim archive of a release: catalogue export, manifest and pointer.

        The state database and the other artifacts are deliberately not
        archived; the release's `previous` copy is the one-run database
        rollback. The archive manifest lists only what was retained and records
        what was left out, and the returned pointer has no state_key.
        """
        with self.step('copy_archive'):
            return self._archive_release(pointer)

    def _archive_release(self, pointer):
        if not isinstance(pointer, dict):
            raise ExternalStateError('release_pointer_missing')
        run_id = pointer.get('run_id')
        manifest_key = pointer.get('manifest_key')
        if not run_id or not manifest_key:
            raise ExternalStateError('release_pointer_incomplete')

        self.validate_state_pointer(pointer)

        manifest_payload = self.download_to_bytes(manifest_key)
        try:
            manifest = json.loads(manifest_payload)
        except (TypeError, ValueError) as error:
            raise ExternalStateError('release_manifest_invalid_json') from error
        if not isinstance(manifest, dict) or not isinstance(manifest.get('artifacts'), list):
            raise ExternalStateError('release_manifest_invalid_shape')

        source_prefix = manifest_key.rsplit('/', 1)[0]
        target_prefix = self.object_key(f'archive/{run_id}')
        retained = []
        omitted = []
        for artifact in manifest['artifacts']:
            relative_path = artifact.get('path')
            expected = artifact.get('sha256')
            if not relative_path or not expected or relative_path.startswith('/') or '..' in Path(relative_path).parts:
                raise ExternalStateError('release_artifact_manifest_invalid')
            if relative_path in ARCHIVE_RETAINED_ARTIFACTS:
                retained.append(artifact)
            else:
                omitted.append(relative_path)
        retained_paths = [artifact['path'] for artifact in retained]
        for required in ARCHIVE_RETAINED_ARTIFACTS:
            if required not in retained_paths:
                raise ExternalStateError(f'archive_artifact_missing:{required}')

        for artifact in retained:
            relative_path = artifact['path']
            self._server_side_copy(
                f'{source_prefix}/{relative_path}',
                f'{target_prefix}/{relative_path}',
                artifact['sha256'],
                False,
                relative_path,
                f'release_artifact_hash_mismatch:{relative_path}',
            )

        archive_manifest = {
            **manifest,
            'artifacts': retained,
            'archive': {
                'slim': True,
                'omitted_artifacts': sorted(omitted),
                'state_omitted': True,
                'source_manifest_sha256': hashlib.sha256(manifest_payload).hexdigest(),
                'source_state_sha256': pointer.get('state_sha256'),
            },
        }
        archive_payload = json.dumps(archive_manifest, indent=2, ensure_ascii=False).encode('utf-8')
        target_manifest_key = f'{target_prefix}/manifest.json'
        self._put_verified_bytes(
            target_manifest_key,
            archive_payload,
            hashlib.sha256(archive_payload).hexdigest(),
        )
        return {
            'run_id': run_id,
            'manifest_key': target_manifest_key,
            'state_key': None,
            'source_state_sha256': pointer.get('state_sha256'),
            'archive': {'slim': True, 'retained_artifacts': retained_paths},
        }

    def publish_release(self, manifest, run_id, output_dir, relative_prefix='releases'):
        with self.step('upload_release'):
            output = Path(output_dir)
            release_prefix = f'{relative_prefix.strip("/")}/{run_id}'
            for artifact in manifest['artifacts']:
                local_path = output / artifact['path']
                self.upload_verified(
                    local_path,
                    f'{release_prefix}/{artifact["path"]}',
                    artifact['sha256'],
                )
            payload = json.dumps(manifest, indent=2, ensure_ascii=False).encode('utf-8')
            manifest_key = self.object_key(f'{release_prefix}/manifest.json')
            self._put_verified_bytes(
                manifest_key,
                payload,
                hashlib.sha256(payload).hexdigest(),
            )
            return manifest_key

    def upload_diagnostic(self, local_path, run_id, diagnostics_prefix=None):
        path = Path(local_path)
        payload = path.read_bytes()
        configured_prefix = (diagnostics_prefix or '').strip('/')
        if configured_prefix:
            key = f'{configured_prefix}/refresh-{run_id}.json'
        else:
            key = self.object_key(f'diagnostics/refresh-{run_id}.json')
        self._put_verified_bytes(key, payload, hashlib.sha256(payload).hexdigest())
        return key

    def delete_prefix(self, relative_prefix):
        with self.step('cleanup'):
            return self._delete_prefix(relative_prefix)

    def _delete_prefix(self, relative_prefix):
        prefix = self.object_key(relative_prefix).rstrip('/') + '/'
        paginator = self.client.get_paginator('list_objects_v2')
        deleted = 0
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            objects = [{'Key': item['Key']} for item in page.get('Contents', [])]
            for offset in range(0, len(objects), 1000):
                batch = objects[offset:offset + 1000]
                if not batch:
                    continue
                response = self.client.delete_objects(
                    Bucket=self.bucket,
                    Delete={'Objects': batch, 'Quiet': True},
                )
                errors = response.get('Errors', [])
                if errors:
                    raise ExternalStateError(f'prefix_delete_failed:{prefix}:{errors[0]}')
                deleted += len(batch)
        return deleted

    def object_exists(self, key):
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except self.client.exceptions.ClientError:
            return False
