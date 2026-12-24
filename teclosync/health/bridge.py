from __future__ import annotations
import sqlite3
from contextlib import closing
from urllib.parse import urlsplit

from . import state

MAX_SOURCES = 200
DEFAULT_BATCH = 10
CATEGORY = 'community'


def resolve_limit(value) -> int:
    '''Parse TECLOSYNC_HEALTH_BRIDGE_LIMIT: how many bridge lists are refreshed per run.

    Unset, empty, invalid or non-positive values mean DEFAULT_BATCH.
    Larger values are capped at MAX_SOURCES.
    '''
    if value is None:
        return DEFAULT_BATCH
    try:
        parsed = int(str(value).strip())
    except ValueError:
        return DEFAULT_BATCH
    if parsed <= 0:
        return DEFAULT_BATCH
    return min(parsed, MAX_SOURCES)


def allow_credentials(value) -> bool:
    '''TECLOSYNC_ALLOW_CREDENTIAL_SOURCES: only the exact value 1 turns it on.'''
    return str(value if value is not None else '').strip() == '1'


def _usable(url, allow_userinfo: bool = False) -> bool:
    if not isinstance(url, str):
        return False
    try:
        p = urlsplit(url.strip())
        _ = p.port
    except ValueError:
        return False
    if p.scheme not in {'http', 'https'} or not p.hostname:
        return False
    return allow_userinfo or not (p.username or p.password)


def _source(k, url, index):
    return {
        'id': f'health-{k[:16]}',
        'name': f'Verified list {k[:6]}',
        'category': CATEGORY,
        'format': 'm3u',
        'url': url.strip(),
        'enabled': True,
        'status': 'validated',
        'priority': 300 + index,
        'min_records': 1,
        'timeout_seconds': 60,
        'requires_validation': True,
    }


def load_eligible_sources(store, allow_userinfo: bool = False):
    '''Return (every eligible source, stats) for ledger-active health URLs. Stats are counts only.'''
    ledger, manifest, _ = state.load(store)
    stats = {'active': 0, 'eligible': 0, 'skippedUnsafe': 0}
    sources = []
    for k in sorted(ledger.active_keys()):
        stats['active'] += 1
        url = manifest.get(k)
        if not _usable(url, allow_userinfo):
            stats['skippedUnsafe'] += 1
        else:
            sources.append(_source(k, url, len(sources)))
    stats['eligible'] = len(sources)
    return sources, stats


def load_health_sources(store, limit: int = MAX_SOURCES, allow_userinfo: bool = False):
    '''Return (first `limit` eligible sources, stats). Kept for callers that want a plain cap.'''
    sources, stats = load_eligible_sources(store, allow_userinfo)
    limit = max(limit, 0)
    stats['skippedOverLimit'] = max(len(sources) - limit, 0)
    sources = sources[:limit]
    stats['eligible'] = len(sources)
    return sources, stats


def select_batch(sources, last_attempt, size):
    '''Pick the `size` least recently attempted sources: never attempted first, ties by ID.'''
    ordered = sorted(sources, key=lambda s: (last_attempt.get(s['id']) or '', s['id']))
    return ordered[:max(int(size), 0)]


def read_rotation_state(database_path):
    '''Return ({source_id: latest attempt started_at}, {source_ids that hold channels}).'''
    with closing(sqlite3.connect(str(database_path))) as connection:
        last_attempt = dict(connection.execute(
            'SELECT source_id, MAX(started_at) FROM source_runs GROUP BY source_id'
        ).fetchall())
        loaded = {
            row[0] for row in connection.execute('SELECT DISTINCT source_id FROM channels')
        }
    return last_attempt, loaded
