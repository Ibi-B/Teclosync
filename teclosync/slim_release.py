"""Slim release copies for the previous slot.

The previous slot only has to provide a one-run rollback of the state database,
so it keeps the database, the catalogue export and a rewritten manifest. The bulky
M3U exports stay in current/ only. Archive copies are slimmer still (no database).
"""
import hashlib
import json
from pathlib import Path

from teclosync.external_state import READBACK_DESTINATIONS, ExternalStateError

SLIM_PREVIOUS_ARTIFACTS = ('tv-catalog.jsonl.zst',)


def copy_slim_release(store, pointer, destination_prefix, retained_artifacts=SLIM_PREVIOUS_ARTIFACTS):
    """Copy the state database and the retained artifacts of a release.

    Objects are copied server-side with their recorded SHA-256, like copy_release.
    The copied manifest lists only the retained artifacts and records what was left
    out, so audits that walk the manifest see a complete, self-consistent release.
    """
    destination = str(destination_prefix).strip('/')
    with store.step(f'copy_{destination}'):
        return _copy_slim_release(store, pointer, destination, tuple(retained_artifacts))


def _copy_slim_release(store, pointer, destination, retained_artifacts):
    if not isinstance(pointer, dict):
        raise ExternalStateError('release_pointer_missing')
    run_id = pointer.get('run_id')
    manifest_key = pointer.get('manifest_key')
    state_key = pointer.get('state_key')
    if not run_id or not manifest_key:
        raise ExternalStateError('release_pointer_incomplete')
    store.validate_state_pointer(pointer)

    manifest_payload = store.download_to_bytes(manifest_key)
    try:
        manifest = json.loads(manifest_payload)
    except (TypeError, ValueError) as error:
        raise ExternalStateError('release_manifest_invalid_json') from error
    if not isinstance(manifest, dict) or not isinstance(manifest.get('artifacts'), list):
        raise ExternalStateError('release_manifest_invalid_shape')

    source_prefix = manifest_key.rsplit('/', 1)[0]
    target_prefix = store.object_key(f'{destination}/{run_id}')
    readback = destination in READBACK_DESTINATIONS

    retained = []
    omitted = []
    for artifact in manifest['artifacts']:
        relative_path = artifact.get('path')
        expected = artifact.get('sha256')
        if (
            not relative_path
            or not expected
            or relative_path.startswith('/')
            or '..' in Path(relative_path).parts
        ):
            raise ExternalStateError('release_artifact_manifest_invalid')
        if relative_path in retained_artifacts:
            retained.append(artifact)
        else:
            omitted.append(relative_path)
    retained_paths = [artifact['path'] for artifact in retained]
    for required in retained_artifacts:
        if required not in retained_paths:
            raise ExternalStateError(f'slim_artifact_missing:{required}')

    for artifact in retained:
        relative_path = artifact['path']
        store._server_side_copy(
            f'{source_prefix}/{relative_path}',
            f'{target_prefix}/{relative_path}',
            artifact['sha256'],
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
    store._server_side_copy(
        state_key,
        target_state_key,
        state_object_sha256,
        readback,
        Path(state_key).name,
        'release_state_snapshot_hash_mismatch',
    )

    slim_manifest = {
        **manifest,
        'artifacts': retained,
        'slim': {
            'omitted_artifacts': sorted(omitted),
            'source_manifest_sha256': hashlib.sha256(manifest_payload).hexdigest(),
        },
    }
    slim_payload = json.dumps(slim_manifest, indent=2, ensure_ascii=False).encode('utf-8')
    target_manifest_key = f'{target_prefix}/manifest.json'
    store._put_verified_bytes(
        target_manifest_key,
        slim_payload,
        hashlib.sha256(slim_payload).hexdigest(),
    )
    return {
        'run_id': run_id,
        'manifest_key': target_manifest_key,
        'state_key': target_state_key,
        'state_sha256': state_sha256,
        **({'state_object_sha256': state_object_sha256} if pointer.get('state_object_sha256') else {}),
        **({'state_compression': pointer['state_compression']} if pointer.get('state_compression') else {}),
        'slim': {'retained_artifacts': retained_paths},
    }
