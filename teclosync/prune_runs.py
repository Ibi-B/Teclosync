"""Remove superseded run folders from releases/, current/ and previous/.

Dry run by default. Only run folders that are not referenced by the canonical
current/previous pointers are eligible, and recently written folders are skipped.
The archive/ prefix and the legacy state/ prefix are never touched.
"""
import argparse
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

RESULT_REPORT = Path('state/diagnostics/r2-prune.json')
SLOTS = ('releases', 'current', 'previous')
DEFAULT_MIN_AGE_MINUTES = 120


def pointer_run_id(pointer, base, slot):
    if not isinstance(pointer, dict):
        raise RuntimeError(f'{slot}_pointer_invalid')
    run_id = pointer.get('run_id')
    if not isinstance(run_id, str) or not run_id or '/' in run_id or run_id in {'.', '..'}:
        raise RuntimeError(f'{slot}_pointer_run_id_invalid')
    expected = f'{base}/{slot}/{run_id}/'
    for field in ('manifest_key', 'state_key'):
        value = pointer.get(field)
        if not isinstance(value, str) or not value.startswith(expected):
            raise RuntimeError(f'{slot}_pointer_{field}_mismatch')
    return run_id


def plan_prune(objects, base, keep, now=None, min_age_minutes=DEFAULT_MIN_AGE_MINUTES):
    """Group deletable objects by (slot, run_id); keep maps slot -> run_id."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=min_age_minutes)
    groups = defaultdict(lambda: {'keys': [], 'bytes': 0, 'newest': None})
    for item in objects:
        key = item['Key']
        for slot in SLOTS:
            prefix = f'{base}/{slot}/'
            if not key.startswith(prefix):
                continue
            parts = key[len(prefix):].split('/')
            if len(parts) < 2 or not parts[0]:
                break  # pointer files such as current.json
            run_id = parts[0]
            if keep.get(slot) == run_id:
                break
            group = groups[(slot, run_id)]
            group['keys'].append(key)
            group['bytes'] += int(item.get('Size', 0) or 0)
            modified = item.get('LastModified')
            if modified is not None and (group['newest'] is None or modified > group['newest']):
                group['newest'] = modified
            break

    delete, skipped_recent = [], []
    for (slot, run_id), group in sorted(groups.items()):
        entry = {
            'slot': slot,
            'run_id': run_id,
            'object_count': len(group['keys']),
            'bytes': group['bytes'],
        }
        if group['newest'] is not None and group['newest'] > cutoff:
            skipped_recent.append(entry)
            continue
        entry['keys'] = group['keys']
        delete.append(entry)
    return {'delete': delete, 'skipped_recent': skipped_recent}


def client_from_env():
    import boto3
    from botocore.config import Config

    required = (
        'TECLOSYNC_S3_BUCKET',
        'TECLOSYNC_S3_ENDPOINT',
        'TECLOSYNC_S3_ACCESS_KEY_ID',
        'TECLOSYNC_S3_SECRET_ACCESS_KEY',
        'TECLOSYNC_S3_PREFIX',
    )
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise RuntimeError('missing_required_environment:' + ','.join(missing))
    return boto3.client(
        's3',
        endpoint_url=os.environ['TECLOSYNC_S3_ENDPOINT'],
        region_name=os.environ.get('TECLOSYNC_S3_REGION', 'auto'),
        aws_access_key_id=os.environ['TECLOSYNC_S3_ACCESS_KEY_ID'],
        aws_secret_access_key=os.environ['TECLOSYNC_S3_SECRET_ACCESS_KEY'],
        config=Config(retries={'max_attempts': 3}, s3={'addressing_style': 'path'}),
    )


def list_objects(s3, bucket, prefix):
    result = []
    for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=prefix):
        result.extend(page.get('Contents', []))
    return result


def read_pointer(s3, bucket, key):
    try:
        body = s3.get_object(Bucket=bucket, Key=key)['Body'].read()
    except s3.exceptions.NoSuchKey:
        return None
    return json.loads(body)


def resolve_keep(s3, bucket, base, objects):
    keys = {item['Key'] for item in objects}
    keep = {}
    for slot in ('current', 'previous'):
        pointer = read_pointer(s3, bucket, f'{base}/{slot}/current.json')
        if pointer is None:
            if any(key.startswith(f'{base}/{slot}/') for key in keys):
                raise RuntimeError(f'{slot}_pointer_missing_but_objects_present')
            continue
        run_id = pointer_run_id(pointer, base, slot)
        for field in ('manifest_key', 'state_key'):
            if pointer[field] not in keys:
                raise RuntimeError(f'{slot}_{field}_object_missing')
        keep[slot] = run_id
    if 'current' not in keep:
        raise RuntimeError('current_pointer_required')
    return keep


def delete_keys(s3, bucket, keys):
    deleted, errors = 0, []
    for offset in range(0, len(keys), 1000):
        batch = keys[offset:offset + 1000]
        response = s3.delete_objects(
            Bucket=bucket,
            Delete={'Objects': [{'Key': key} for key in batch], 'Quiet': True},
        )
        failed = response.get('Errors') or []
        errors.extend(f"{item.get('Key')}:{item.get('Code')}" for item in failed)
        deleted += len(batch) - len(failed)
    return deleted, errors


def summarize(plan):
    by_slot = defaultdict(lambda: {'runs': 0, 'objects': 0, 'bytes': 0})
    for entry in plan['delete']:
        slot = by_slot[entry['slot']]
        slot['runs'] += 1
        slot['objects'] += entry['object_count']
        slot['bytes'] += entry['bytes']
    return dict(by_slot)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true', help='Delete the planned run folders')
    parser.add_argument('--min-age-minutes', type=int, default=DEFAULT_MIN_AGE_MINUTES)
    args = parser.parse_args()
    RESULT_REPORT.parent.mkdir(parents=True, exist_ok=True)
    result = {'success': False, 'applied': False, 'read_only': not args.apply}
    try:
        base = os.environ['TECLOSYNC_S3_PREFIX'].strip('/')
        bucket = os.environ['TECLOSYNC_S3_BUCKET']
        s3 = client_from_env()
        objects = list_objects(s3, bucket, base + '/')
        keep = resolve_keep(s3, bucket, base, objects)
        plan = plan_prune(objects, base, keep, min_age_minutes=args.min_age_minutes)
        result.update({
            'production_prefix': base,
            'kept_run_ids': keep,
            'planned_by_slot': summarize(plan),
            'planned_delete_object_count': sum(e['object_count'] for e in plan['delete']),
            'planned_delete_bytes': sum(e['bytes'] for e in plan['delete']),
            'planned_runs': [
                {k: v for k, v in e.items() if k != 'keys'} for e in plan['delete']
            ],
            'skipped_recent_runs': plan['skipped_recent'],
        })
        if args.apply:
            all_keys = [key for entry in plan['delete'] for key in entry['keys']]
            deleted, errors = delete_keys(s3, bucket, all_keys)
            result.update({
                'deleted_object_count': deleted,
                'delete_errors': errors,
                'applied': deleted > 0,
            })
            result['success'] = not errors
        else:
            result['message'] = 'Plan complete. No object was changed.'
            result['success'] = True
    except Exception as error:
        result['error'] = f'{type(error).__name__}: {error}'
    RESULT_REPORT.write_text(json.dumps(result, indent=2, default=str), encoding='utf-8')
    print(json.dumps(result, indent=2, default=str))
    return 0 if result.get('success') else 1


if __name__ == '__main__':
    raise SystemExit(main())
