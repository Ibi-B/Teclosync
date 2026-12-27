#!/usr/bin/env python3
"""Read-only, counts-only audit of the health bridge state in R2.

The health prefix is resolved exactly as the refresh does (HealthStore.from_env).
The audit reads state/current.json and state/previous.json, the ledger and
manifest they reference, and object names, sizes and dates. It never writes,
and it never prints playlist URLs, credentials or manifest contents.
"""
import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path

from teclosync.health.bridge import _usable

REPORT = Path('state/diagnostics/health-state-audit.json')
STATE = 'state'
MAX_NAMES = 25


def sha256(payload):
    return hashlib.sha256(payload).hexdigest()


def _load_json(payload):
    try:
        return json.loads(payload), True
    except (TypeError, ValueError):
        return None, False


def _text(value):
    return value if isinstance(value, str) else None


def inspect_slot(store, slot):
    """Inspect one state pointer and the ledger and manifest it references."""
    result = {'slot': slot}
    raw = store.get(f'{STATE}/{slot}.json')
    if raw is None:
        result.update(pointer_present=False, status='pointer_missing')
        return result
    result['pointer_present'] = True
    pointer, valid = _load_json(raw)
    if not valid or not isinstance(pointer, dict):
        result['status'] = 'pointer_invalid'
        return result
    fields = ('version', 'ledgerSha256', 'manifestSha256')
    if not all(isinstance(pointer.get(name), str) and pointer.get(name) for name in fields):
        result['status'] = 'pointer_incomplete'
        return result
    version = pointer['version']
    if '/' in version or '\\' in version or '..' in version:
        result['status'] = 'pointer_unsafe_version'
        return result
    result.update(version=version, updated_at=_text(pointer.get('updatedAt')))
    base = f'{STATE}/versions/{version}'
    ledger_raw = store.get(f'{base}/ledger.json')
    manifest_raw = store.get(f'{base}/manifest.json')
    result['ledger_present'] = ledger_raw is not None
    result['manifest_present'] = manifest_raw is not None
    if ledger_raw is None or manifest_raw is None:
        result['status'] = 'version_objects_missing'
        return result
    result['ledger_sha256_valid'] = sha256(ledger_raw) == pointer['ledgerSha256']
    result['manifest_sha256_valid'] = sha256(manifest_raw) == pointer['manifestSha256']
    if not (result['ledger_sha256_valid'] and result['manifest_sha256_valid']):
        result['status'] = 'hash_mismatch'
        return result
    ledger, ledger_ok = _load_json(ledger_raw)
    manifest, manifest_ok = _load_json(manifest_raw)
    entries = ledger.get('entries') if ledger_ok and isinstance(ledger, dict) else None
    if not isinstance(entries, dict) or not manifest_ok or not isinstance(manifest, dict):
        result['status'] = 'version_invalid'
        return result
    states = Counter(
        str(entry.get('state', 'unknown')) for entry in entries.values() if isinstance(entry, dict)
    )
    active = [
        key for key, entry in entries.items()
        if isinstance(entry, dict) and entry.get('state') == 'active'
    ]
    urls = [manifest.get(key) for key in active]
    eligible = sum(1 for url in urls if _usable(url, False))
    eligible_with_credentials = sum(1 for url in urls if _usable(url, True))
    tombstones = ledger.get('tombstones')
    result.update(
        ledger_entries=len(entries),
        tombstones=len(tombstones) if isinstance(tombstones, list) else 0,
        states=dict(sorted(states.items())),
        manifest_entries=len(manifest),
        active=len(active),
        active_with_url=sum(1 for url in urls if isinstance(url, str)),
        eligible=eligible,
        eligible_with_credentials=eligible_with_credentials,
        credentialed_only=eligible_with_credentials - eligible,
    )
    result['status'] = 'ok' if eligible_with_credentials > 0 else 'no_eligible_sources'
    return result


def _page_items(client, bucket, prefix, delimiter=None):
    kwargs = {'Bucket': bucket, 'Prefix': prefix}
    if delimiter:
        kwargs['Delimiter'] = delimiter
    for page in client.get_paginator('list_objects_v2').paginate(**kwargs):
        yield page


def child_names(client, bucket, prefix):
    """Names directly under a prefix: folders and objects, nothing deeper."""
    folders, objects = [], 0
    for page in _page_items(client, bucket, prefix, '/'):
        folders += [
            item['Prefix'][len(prefix):].rstrip('/') for item in page.get('CommonPrefixes', [])
        ]
        objects += len(page.get('Contents', []))
    folders = sorted(folders)
    return {
        'folders': folders[:MAX_NAMES],
        'folders_truncated': len(folders) > MAX_NAMES,
        'object_count': objects,
    }


def prefix_usage(client, bucket, prefix):
    root = prefix.rstrip('/') + '/'
    count, total, newest = 0, 0, None
    groups, versions = Counter(), set()
    for page in _page_items(client, bucket, root):
        for item in page.get('Contents', []):
            relative = item['Key'][len(root):]
            count += 1
            total += int(item.get('Size', 0) or 0)
            groups[relative.split('/', 1)[0]] += 1
            modified = item.get('LastModified')
            if modified is not None and (newest is None or modified > newest):
                newest = modified
            parts = relative.split('/')
            if len(parts) > 3 and parts[0] == STATE and parts[1] == 'versions':
                versions.add(parts[2])
    ordered = sorted(versions, reverse=True)
    return {
        'object_count': count,
        'total_bytes': total,
        'newest_modified': newest.isoformat() if newest is not None else None,
        'objects_by_top_level': dict(sorted(groups.items())),
        'state_version_count': len(ordered),
        'newest_state_versions': ordered[:10],
    }


def rules_overlapping(lifecycle, prefix):
    """Enabled lifecycle delete rules whose prefix covers the health prefix."""
    if not isinstance(lifecycle, dict):
        return []
    target = prefix.rstrip('/') + '/'
    found = []
    for rule in lifecycle.get('rules') or []:
        if not rule.get('delete_rule'):
            continue
        rule_prefix = rule.get('prefix') or ''
        if not rule_prefix or target.startswith(rule_prefix) or rule_prefix.startswith(target):
            found.append({
                'id': rule.get('id'),
                'prefix': rule_prefix,
                'delete_after_days': rule.get('delete_after_days'),
            })
    return found


def verdict(current, usage):
    if usage['object_count'] == 0:
        return 'health_prefix_empty'
    if current['status'] == 'ok':
        return 'healthy'
    return current['status']


def lifecycle_summary(bucket):
    try:
        from scripts.inspect_production_r2 import inspect_lifecycle_rules
        return inspect_lifecycle_rules(bucket)
    except Exception as error:
        return {'status': 'error', 'error': type(error).__name__}


def run():
    from teclosync.health.r2 import HealthStore

    store = HealthStore.from_env()
    prefix = store.prefix
    client, bucket = store.client, store.bucket
    parent = prefix.rsplit('/', 1)[0] + '/' if '/' in prefix else ''
    current = inspect_slot(store, 'current')
    previous = inspect_slot(store, 'previous')
    usage = prefix_usage(client, bucket, prefix)
    lifecycle = lifecycle_summary(bucket)
    bridge_limit = os.environ.get('TECLOSYNC_HEALTH_BRIDGE_LIMIT', '').strip()
    return {
        'read_only': True,
        'health_prefix_variable_set': bool(os.environ.get('TECLOSYNC_HEALTH_PREFIX', '').strip()),
        'resolved_health_prefix': prefix,
        'bridge_enabled': os.environ.get('TECLOSYNC_HEALTH_BRIDGE') == '1',
        'bridge_limit': int(bridge_limit) if bridge_limit.isdigit() else None,
        'credential_sources_allowed': os.environ.get('TECLOSYNC_ALLOW_CREDENTIAL_SOURCES', '').strip() == '1',
        'bucket_root': child_names(client, bucket, ''),
        'parent_of_health_prefix': {'prefix': parent, **child_names(client, bucket, parent)},
        'health_prefix_usage': usage,
        'current': current,
        'previous': previous,
        'recoverable_from_previous': previous['status'] == 'ok' and current['status'] != 'ok',
        'lifecycle': lifecycle,
        'lifecycle_rules_covering_health_prefix': rules_overlapping(lifecycle, prefix),
        'verdict': verdict(current, usage),
    }


def main():
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = run()
        result['success'] = True
    except Exception as error:
        result = {'success': False, 'read_only': True, 'error': type(error).__name__}
    REPORT.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get('success') else 1


if __name__ == '__main__':
    sys.exit(main())
