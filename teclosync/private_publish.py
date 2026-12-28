"""Upload the private export to its own R2 prefix and flip a small pointer.

This never touches the archive/previous/current rotation. Objects are written
immutably under <prefix>/releases/<run_id>/ and verified by size and recorded
SHA-256 (no read-back), then <prefix>/current.json is replaced last. A private
Cloudflare Worker with an R2 binding can serve the pointer's catalogue.
"""
import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from teclosync import progress

DEFAULT_PREFIX = 'private'
KEEP_RELEASES = 3
UPLOAD_WORKERS = 4
SHA256_METADATA_KEY = 'sha256'
_PREFIX = re.compile(r'[a-z0-9][a-z0-9_-]*(/[a-z0-9][a-z0-9_-]*)*')
_RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


class PrivatePublishError(Exception):
    pass


def resolve_prefix(value, state_prefix=''):
    prefix = (value or DEFAULT_PREFIX).strip().strip('/')
    if not _PREFIX.fullmatch(prefix):
        raise PrivatePublishError('private_prefix_invalid')
    state = (state_prefix or '').strip('/')
    if state and (prefix == state or prefix.startswith(state + '/') or state.startswith(prefix + '/')):
        raise PrivatePublishError('private_prefix_overlaps_state_prefix')
    return prefix


def _upload(client, bucket, local_path, key, content_type, content_encoding, sha256, cache_control):
    extra = {
        'ContentType': content_type,
        'CacheControl': cache_control,
        'Metadata': {SHA256_METADATA_KEY: sha256},
    }
    if content_encoding:
        extra['ContentEncoding'] = content_encoding
    client.upload_file(str(local_path), bucket, key, ExtraArgs=extra)
    head = client.head_object(Bucket=bucket, Key=key)
    if head['ContentLength'] != Path(local_path).stat().st_size:
        raise PrivatePublishError(f'private_size_mismatch:{key.rsplit("/", 1)[-1]}')
    if (head.get('Metadata') or {}).get(SHA256_METADATA_KEY) != sha256:
        raise PrivatePublishError(f'private_hash_missing:{key.rsplit("/", 1)[-1]}')
    return head['ContentLength']


def _release_ids(client, bucket, prefix):
    ids = []
    paginator = client.get_paginator('list_objects_v2')
    for page in paginator.paginate(Bucket=bucket, Prefix=f'{prefix}/releases/', Delimiter='/'):
        for item in page.get('CommonPrefixes', []):
            ids.append(item['Prefix'].rstrip('/').rsplit('/', 1)[-1])
    return sorted(ids)


def _delete_release(client, bucket, prefix, run_id):
    paginator = client.get_paginator('list_objects_v2')
    for page in paginator.paginate(Bucket=bucket, Prefix=f'{prefix}/releases/{run_id}/'):
        objects = [{'Key': item['Key']} for item in page.get('Contents', [])]
        for offset in range(0, len(objects), 1000):
            response = client.delete_objects(
                Bucket=bucket,
                Delete={'Objects': objects[offset:offset + 1000], 'Quiet': True},
            )
            if response.get('Errors'):
                raise PrivatePublishError('private_prune_failed')


def publish_private_release(client, bucket, prefix, catalogue, local_root, keep=KEEP_RELEASES):
    run_id = catalogue['releaseId']
    if not _RUN_ID.fullmatch(run_id):
        raise PrivatePublishError('private_run_id_invalid')
    local_root = Path(local_root)
    began = time.perf_counter()
    jobs = []
    for playlist in catalogue['playlists']:
        jobs.append((
            local_root / playlist['path'],
            f'{prefix}/{playlist["path"]}',
            'audio/x-mpegurl', 'gzip', playlist['sha256'],
        ))
    catalogue_local = local_root / 'releases' / run_id / 'catalogue.json'
    catalogue_bytes = catalogue_local.read_bytes()
    catalogue_sha = hashlib.sha256(catalogue_bytes).hexdigest()
    catalogue_key = f'{prefix}/releases/{run_id}/catalogue.json'
    jobs.append((catalogue_local, catalogue_key, 'application/json', None, catalogue_sha))

    immutable = 'private, max-age=31536000, immutable'
    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as pool:
        futures = [
            pool.submit(_upload, client, bucket, path, key, ctype, enc, sha, immutable)
            for path, key, ctype, enc, sha in jobs
        ]
        uploaded_bytes = sum(future.result() for future in futures)

    pointer = {
        'schema_version': 1,
        'run_id': run_id,
        'catalogue_key': catalogue_key,
        'catalogue_sha256': catalogue_sha,
        'generated_at': catalogue['generatedAt'],
        'playlist_count': catalogue['playlistCount'],
        'channel_count': catalogue['channelCount'],
    }
    pointer_key = f'{prefix}/current.json'
    body = json.dumps(pointer, indent=2, sort_keys=True).encode('utf-8')
    client.put_object(
        Bucket=bucket, Key=pointer_key, Body=body,
        ContentType='application/json', CacheControl='private, no-cache',
    )
    if client.get_object(Bucket=bucket, Key=pointer_key)['Body'].read() != body:
        raise PrivatePublishError('private_pointer_verification_failed')

    pruned = 0
    for old in _release_ids(client, bucket, prefix)[:-keep] if keep > 0 else []:
        if old != run_id:
            _delete_release(client, bucket, prefix, old)
            pruned += 1
    stats = {
        'files': len(jobs),
        'up_mb': round(uploaded_bytes / 1e6, 1),
        'pruned_releases': pruned,
    }
    progress.log('private_publish', elapsed_s=time.perf_counter() - began, **stats)
    return stats
