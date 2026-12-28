import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from teclosync import progress
from teclosync.build import build_artifacts
from teclosync.config import load_sources
from teclosync.external_state import SnapshotStore
from teclosync.refresh import refresh_sources
from teclosync.private_export import write_private_catalogue
from teclosync.public_export import write_public_catalogue
from teclosync.retention import StateRotator
from teclosync.staging import StagingDatabase
from teclosync.validation import ValidationError, validate_refresh


def write_diagnostics(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')


def persist_diagnostics(path, payload, store, run_id):
    write_diagnostics(path, payload)
    if store is None:
        return
    try:
        key = store.upload_diagnostic(
            path,
            run_id,
            diagnostics_prefix=os.environ.get('TECLOSYNC_DIAGNOSTICS_PREFIX'),
        )
        payload['diagnostics_object_key'] = key
        write_diagnostics(path, payload)
    except Exception as error:
        payload['diagnostics_upload_error'] = f'{type(error).__name__}: {error}'
        write_diagnostics(path, payload)


def source_freshness(database, sources, refresh_result, retained_ids=frozenset()):
    results = {item['source_id']: item for item in refresh_result['sources']}
    statuses = []
    for source in sources:
        result = results.get(source['id'])
        if result is None:
            if source['id'] in retained_ids:
                result = {'status': 'not_refreshed', 'reason': None}
            else:
                result = {'status': 'missing', 'reason': 'missing_result'}
        count = database.source_channel_count(source['id'])
        if result['status'] == 'healthy':
            data_state = 'fresh'
        elif count > 0:
            data_state = 'retained_last_good'
        else:
            data_state = 'unavailable'
        statuses.append({
            'source_id': source['id'],
            'status': result['status'],
            'data_state': data_state,
            'channel_count': count,
            'accepted_record_count': result.get('record_count', 0),
            'source_record_count': result.get('source_record_count', 0),
            'duplicate_count': result.get('duplicate_count', 0),
            'rejected_stream_count': result.get('rejected_stream_count', 0),
            'rejected_stream_examples': result.get('rejected_stream_examples', []),
            'reason': result.get('reason'),
        })
    return statuses


def load_bridge_candidates():
    """Opt-in bridge, step 1: every eligible ledger-active health URL as a candidate source.

    Returns (candidates, batch size, counts-only info). Never records URLs or messages.
    TECLOSYNC_HEALTH_BRIDGE_LIMIT is the number of lists refreshed per run (default 10).
    TECLOSYNC_ALLOW_CREDENTIAL_SOURCES=1 accepts list URLs that carry user:pass@ userinfo.
    """
    info = {'enabled': True}
    try:
        from teclosync.health.bridge import allow_credentials, load_eligible_sources, resolve_limit
        from teclosync.health.r2 import HealthStore

        size = resolve_limit(os.environ.get('TECLOSYNC_HEALTH_BRIDGE_LIMIT'))
        allow = allow_credentials(os.environ.get('TECLOSYNC_ALLOW_CREDENTIAL_SOURCES'))
        candidates, stats = load_eligible_sources(HealthStore.from_env(), allow_userinfo=allow)
        info.update(stats)
        info['limit'] = size
        info['allowCredentials'] = int(allow)
        return candidates, size, info
    except Exception as error:
        info['error'] = type(error).__name__
        return [], 0, info


def apply_bridge_rotation(enabled_sources, candidates, size, database_path):
    """Opt-in bridge, step 2: refresh the least recently attempted batch and keep loaded sources.

    Appends the batch plus every candidate that already holds channels to enabled_sources.
    Returns (bridge source IDs, retained-only source IDs, counts-only info).
    """
    try:
        from teclosync.health.bridge import read_rotation_state, select_batch

        last_attempt, loaded = read_rotation_state(database_path)
        known = {source['id'] for source in enabled_sources}
        pool = [source for source in candidates if source['id'] not in known]
        batch = select_batch(pool, last_attempt, size)
        batch_ids = {source['id'] for source in batch}
        retained = [
            source for source in pool
            if source['id'] not in batch_ids and source['id'] in loaded
        ]
        enabled_sources.extend(batch)
        enabled_sources.extend(retained)
        retained_ids = {source['id'] for source in retained}
        counts = {
            'selected': len(batch),
            'retained': len(retained),
            'waiting': len(pool) - len(batch) - len(retained),
        }
        return batch_ids | retained_ids, retained_ids, counts
    except Exception as error:
        return set(), set(), {'error': type(error).__name__}


def scrub_bridge_results(refresh_result, bridge_ids):
    if not bridge_ids or not isinstance(refresh_result, dict):
        return
    for item in refresh_result.get('sources', []):
        if not isinstance(item, dict) or item.get('source_id') not in bridge_ids:
            continue
        item.pop('rejected_stream_examples', None)
        reason = item.get('reason')
        if isinstance(reason, str):
            item['reason'] = reason.split(':', 1)[0]


def run_refresh(args):
    started_at = datetime.now(timezone.utc)
    run_id = started_at.strftime('%Y%m%dT%H%M%SZ')
    diagnostics_path = Path(args.diagnostics) / f'refresh-{run_id}.json'
    sources = load_sources(args.config)
    enabled_sources = [source for source in sources if source.get('enabled', False)]
    bridge_ids, bridge_info = set(), None
    bridge_candidates, bridge_batch_size = [], 0
    if os.environ.get('TECLOSYNC_HEALTH_BRIDGE') == '1':
        with progress.phase('bridge_load'):
            bridge_candidates, bridge_batch_size, bridge_info = load_bridge_candidates()
    store = None
    current_pointer = None
    restored = False

    if args.publish:
        try:
            with progress.phase('state_restore'):
                store = SnapshotStore(
                    bucket=os.environ['TECLOSYNC_S3_BUCKET'],
                    endpoint_url=os.environ['TECLOSYNC_S3_ENDPOINT'],
                    access_key_id=os.environ['TECLOSYNC_S3_ACCESS_KEY_ID'],
                    secret_access_key=os.environ['TECLOSYNC_S3_SECRET_ACCESS_KEY'],
                    prefix=os.environ.get('TECLOSYNC_S3_PREFIX', 'telclosync/state'),
                    region=os.environ.get('TECLOSYNC_S3_REGION', 'auto'),
                )
                current_pointer = store.read_current_pointer()
                if current_pointer is not None:
                    store.validate_state_pointer(current_pointer)
                state_key = (
                    current_pointer.get('state_key')
                    if isinstance(current_pointer, dict)
                    else None
                )
                expected_state_sha256 = (
                    current_pointer.get('state_sha256')
                    if isinstance(current_pointer, dict)
                    else None
                )
                restored = store.download_state_database(
                    args.database,
                    key=state_key,
                    expected_sha256=expected_state_sha256,
                    expected_object_sha256=(
                        current_pointer.get('state_object_sha256')
                        if isinstance(current_pointer, dict)
                        else None
                    ),
                    compression=(
                        current_pointer.get('state_compression')
                        if isinstance(current_pointer, dict)
                        else None
                    ),
                )
        except Exception as error:
            diagnostics = {
                'run_id': run_id,
                'started_at': started_at.isoformat(),
                'publish_requested': True,
                'publish_succeeded': False,
                'last_good_restored': False,
                'error': f'{type(error).__name__}: {error}',
                'failed_at': 'state_restore',
            }
            persist_diagnostics(diagnostics_path, diagnostics, store, run_id)
            print(json.dumps(diagnostics), file=sys.stderr)
            return 1

    database = StagingDatabase(args.database)
    retained_ids = set()
    if bridge_info is not None:
        bridge_ids, retained_ids, rotation_counts = apply_bridge_rotation(
            enabled_sources,
            bridge_candidates,
            bridge_batch_size,
            args.database,
        )
        bridge_info.update(rotation_counts)
        progress.log(
            'bridge',
            **{
                key: value
                for key, value in bridge_info.items()
                if isinstance(value, (int, str))
            },
        )
    refresh_targets = [
        source for source in enabled_sources if source['id'] not in retained_ids
    ]
    for source in enabled_sources:
        database.register_source(source)
    for source in refresh_targets:
        database.begin_source_run(source['id'], run_id, started_at.isoformat())
    with progress.phase('refresh', sources=len(refresh_targets)):
        refresh_result = asyncio.run(refresh_sources(database, refresh_targets, run_id))
    scrub_bridge_results(refresh_result, bridge_ids)
    diagnostics = {
        'run_id': run_id,
        'started_at': started_at.isoformat(),
        'publish_requested': args.publish,
        'publish_succeeded': False,
        'last_good_restored': restored,
        'sources': refresh_result['sources'],
    }
    if bridge_info is not None:
        diagnostics['health_bridge'] = bridge_info
    try:
        with progress.phase('validate'):
            validation_report = validate_refresh(database, refresh_targets, refresh_result)
        diagnostics['validation'] = validation_report
        if not validation_report['publication_allowed']:
            raise ValidationError('publication_not_allowed')
        statuses = source_freshness(
            database,
            enabled_sources,
            refresh_result,
            retained_ids=retained_ids,
        )
        diagnostics['source_freshness'] = statuses
        with progress.phase('build'):
            manifest = build_artifacts(database, args.output, run_id, source_status=statuses)
        diagnostics['artifacts'] = manifest['artifacts']
        try:
            public_catalogue = write_public_catalogue(
                database,
                enabled_sources,
                statuses,
                Path(args.output) / 'public' / 'iptv',
                run_id,
                generated_at=manifest['generated_at'],
            )
            diagnostics['public_catalogue'] = {
                'path': str(Path(args.output) / 'public' / 'iptv' / 'catalogue.json'),
                'playlist_count': public_catalogue['playlistCount'],
                'channel_count': public_catalogue['channelCount'],
            }
        except Exception as error:
            # The read-only mobile mirror is an additive consumer export. Its
            # failure must never block the canonical R2 snapshot rotation.
            diagnostics['public_catalogue_error'] = (
                f'{type(error).__name__}: {error}'
            )
        private_catalogue = None
        if os.environ.get('TECLOSYNC_PRIVATE_EXPORT') == '1':
            # Personal export includes every source still represented in the
            # current restored database, not just today's configured/healthy list.
            # Older R2 release snapshots are never consulted for this export.
            try:
                export_sources = list(enabled_sources)
                export_ids = {source['id'] for source in export_sources}
                retained_source_ids = set()
                for source in database.iter_sources_with_channels():
                    if source['id'] in export_ids:
                        continue
                    export_sources.append(source)
                    export_ids.add(source['id'])
                    retained_source_ids.add(source['id'])
                export_statuses = source_freshness(
                    database,
                    export_sources,
                    refresh_result,
                    retained_ids=retained_source_ids,
                )
                with progress.phase('private_export'):
                    private_catalogue = write_private_catalogue(
                        database,
                        export_sources,
                        export_statuses,
                        Path(args.output) / 'private',
                        run_id,
                        generated_at=manifest['generated_at'],
                    )
                diagnostics['private_catalogue'] = {
                    'playlist_count': private_catalogue['playlistCount'],
                    'channel_count': private_catalogue['channelCount'],
                    'retained_source_count': len(retained_source_ids),
                }
            except Exception as error:
                diagnostics['private_catalogue_error'] = type(error).__name__
        if args.publish:
            with progress.phase('publish'):
                manifest_key = store.publish_release(manifest, run_id, args.output)
                state_key, state_sha256, state_object_sha256, state_compression = store.upload_state_database(
                    args.database,
                    run_id=run_id,
                    return_digest=True,
                )
                new_release_pointer = {
                    'run_id': run_id,
                    'manifest_key': manifest_key,
                    'state_key': state_key,
                    'state_sha256': state_sha256,
                    'state_object_sha256': state_object_sha256,
                    'state_compression': state_compression,
                }
                rotation = StateRotator(store).promote(new_release_pointer)
            diagnostics['publish_succeeded'] = True
            diagnostics['current_pointer'] = rotation['current']
            diagnostics['previous_pointer'] = rotation['previous']
            diagnostics['archived_pointer'] = rotation['archived']
            diagnostics['cleanup_errors'] = rotation['cleanup_errors']
            if private_catalogue is not None:
                try:
                    from teclosync import private_publish

                    private_prefix = private_publish.resolve_prefix(
                        os.environ.get('TECLOSYNC_PRIVATE_PREFIX'),
                        store.prefix,
                    )
                    with progress.phase('private_publish'):
                        diagnostics['private_publish'] = private_publish.publish_private_release(
                            store.client,
                            store.bucket,
                            private_prefix,
                            private_catalogue,
                            Path(args.output) / 'private',
                        )
                except Exception as error:
                    diagnostics['private_publish_error'] = type(error).__name__
        diagnostics['completed_at'] = datetime.now(timezone.utc).isoformat()
        persist_diagnostics(diagnostics_path, diagnostics, store, run_id)
        print(json.dumps({
            'run_id': run_id,
            'healthy_sources': len(validation_report['healthy_sources']),
            'published': args.publish and diagnostics['publish_succeeded'],
            'diagnostics_object_key': diagnostics.get('diagnostics_object_key'),
            'diagnostics_upload_error': diagnostics.get('diagnostics_upload_error'),
        }))
        return 0
    except Exception as error:
        diagnostics['completed_at'] = datetime.now(timezone.utc).isoformat()
        diagnostics['error'] = f'{type(error).__name__}: {error}'
        persist_diagnostics(diagnostics_path, diagnostics, store, run_id)
        print(json.dumps(diagnostics), file=sys.stderr)
        return 1


def main():
    parser = argparse.ArgumentParser(description='Teclosync source registry and controlled refresh tools')
    parser.add_argument('command', choices=['validate-config', 'list-sources', 'refresh'])
    parser.add_argument('--config', default='config/sources.json')
    parser.add_argument('--database', default='state/teclo-sync.db')
    parser.add_argument('--output', default='state/artifacts')
    parser.add_argument('--diagnostics', default='state/diagnostics')
    parser.add_argument('--publish', action='store_true')
    args = parser.parse_args()
    if args.command == 'refresh':
        raise SystemExit(run_refresh(args))
    try:
        sources = load_sources(args.config)
    except (ValueError, OSError) as error:
        parser.exit(1, f'Configuration error: {error}\n')
    if args.command == 'list-sources':
        print(json.dumps(sources, indent=2, ensure_ascii=False))
    else:
        print(json.dumps({
            'valid': True,
            'sources': len(sources),
            'enabled': sum(source.get('enabled', False) for source in sources),
        }))


if __name__ == '__main__':
    main()
