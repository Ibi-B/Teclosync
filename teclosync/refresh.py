import asyncio
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from teclosync import progress
from teclosync.logo_enrichment import build_index, enrich_records
from teclosync.normalizers.m3u import is_usable_stream_url, normalize_m3u_entry
from teclosync.parsers.m3u import malformed_total, new_stats, parse_m3u

MAX_CONCURRENT_SOURCES = 3
MAX_REDIRECTS = 5
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
HEARTBEAT_SECONDS = 60
# Upper bound on the wall-clock time one source may hold a concurrency slot,
# across all attempts. A source whose own timeout_seconds is larger keeps it.
MAX_SOURCE_SECONDS = 90
# A feed is failed when more than this share of its entries are malformed.
MAX_MALFORMED_RATIO = 0.10

# Opt-in tvg_logo backfill. Off unless TECLOSYNC_LOGO_ENRICHMENT=1.
LOGO_ENRICHMENT_ENV = 'TECLOSYNC_LOGO_ENRICHMENT'
LOGO_ENRICHMENT_REPORT_ENV = 'TECLOSYNC_LOGO_ENRICHMENT_REPORT'
LOGO_ENRICHMENT_TIMEOUT_SECONDS = 60
LOGO_ENRICHMENT_HEADERS = {
    'User-Agent': 'Teclosync/1.0 (+https://github.com/Ibi-B/Teclosync)',
    'Accept': 'application/json',
}
# Per-source failure details from the latest index load (cleared on each load).
_LOGO_FAILURES = {}
# Per source: (envelope key or None, row keys a usable row must carry).
LOGO_UPSTREAM_SHAPES = {
    'worldwide_logos': (None, ('channel', 'url')),
    'worldwide_channels': ('channels', ('id',)),
    'iptv_logos': (None, ('channel', 'url')),
    'iptv_channels': (None, ('id',)),
}
LOGO_UPSTREAM_URLS = {
    'worldwide_logos': 'https://cdn.worldwide-tv.dev/database/logos.json',
    'worldwide_channels': 'https://cdn.worldwide-tv.dev/database/channels.json',
    'iptv_logos': 'https://iptv-org.github.io/api/logos.json',
    'iptv_channels': 'https://iptv-org.github.io/api/channels.json',
}


class SourceRefreshError(Exception):
    def __init__(
        self,
        source_id,
        reason,
        source_record_count=0,
        duplicate_count=0,
        malformed_count=0,
        detail=None,
    ):
        super().__init__(f'{source_id}: {reason}')
        self.source_id = source_id
        self.reason = reason
        self.source_record_count = source_record_count
        self.duplicate_count = duplicate_count
        self.malformed_count = malformed_count
        self.detail = detail


def _now():
    return time.monotonic()


async def fetch_text(session, source):
    budget = max(MAX_SOURCE_SECONDS, source['timeout_seconds'])
    deadline = _now() + budget
    last_reason = None
    for attempt in range(3):
        remaining = deadline - _now()
        if remaining <= 0:
            break
        timeout = aiohttp.ClientTimeout(total=min(source['timeout_seconds'], remaining))
        try:
            async with session.get(
                source['url'],
                timeout=timeout,
                allow_redirects=True,
                max_redirects=MAX_REDIRECTS,
                headers={'User-Agent': 'Teclosync/0.1'},
            ) as response:
                if response.status in RETRYABLE_STATUS and attempt < 2:
                    last_reason = f'http_{response.status}'
                    await asyncio.sleep(2 ** attempt)
                    continue
                if response.status != 200:
                    raise SourceRefreshError(source['id'], f'http_{response.status}')
                return await response.text(errors='replace')
        except asyncio.TimeoutError:
            # A host that did not answer within its time limit is not retried:
            # a second and third attempt only hold a concurrency slot longer.
            # This clause must precede ClientError, because aiohttp's server
            # timeout errors are subclasses of both.
            raise SourceRefreshError(source['id'], 'TimeoutError')
        except aiohttp.ClientError as error:
            last_reason = type(error).__name__
            if attempt < 2:
                await asyncio.sleep(2 ** attempt)
    raise SourceRefreshError(source['id'], last_reason or 'source_time_budget_exceeded')


class LogoUpstreamError(Exception):
    """A single upstream failed; the message is a short, body-free detail."""


def _clean_detail(value, limit=80):
    text = ''.join(ch if 32 <= ord(ch) < 127 else '?' for ch in str(value))
    return text[:limit]


def _content_type(response):
    headers = getattr(response, 'headers', None)
    try:
        value = headers.get('Content-Type', '') if headers is not None else ''
    except Exception:
        value = ''
    return _clean_detail(value, 60)


def _with_content_type(detail, content_type):
    return f'{detail} content_type={content_type}' if content_type else detail


def _has_required(row, required):
    return isinstance(row, dict) and all(
        isinstance(row.get(key), str) and row[key].strip() for key in required
    )


def _row_keys(rows):
    for row in rows:
        if isinstance(row, dict):
            return ','.join(_clean_detail(key, 24) for key in sorted(map(str, row))[:8])
    return ''


async def _fetch_json(session, name, url):
    """Return (valid rows, meta) for one upstream or raise LogoUpstreamError."""
    envelope_key, required = LOGO_UPSTREAM_SHAPES[name]
    timeout = aiohttp.ClientTimeout(total=LOGO_ENRICHMENT_TIMEOUT_SECONDS)
    try:
        async with session.get(
            url,
            timeout=timeout,
            headers=LOGO_ENRICHMENT_HEADERS,
        ) as response:
            content_type = _content_type(response)
            if response.status != 200:
                raise LogoUpstreamError(
                    _with_content_type(f'http_{_clean_detail(response.status, 8)}', content_type)
                )
            text = await response.text(errors='replace')
    except LogoUpstreamError:
        raise
    except Exception as error:
        raise LogoUpstreamError(_clean_detail(type(error).__name__))
    try:
        payload = json.loads(text)
    except ValueError:
        raise LogoUpstreamError(_with_content_type('invalid_json', content_type))
    version = ''
    rows = payload
    if envelope_key and isinstance(payload, dict):
        version = _clean_detail(payload.get('version', ''), 24)
        rows = payload.get(envelope_key)
        if not isinstance(rows, list):
            keys = ','.join(_clean_detail(key, 24) for key in list(payload)[:5])
            raise LogoUpstreamError(
                _with_content_type(f'envelope_missing_{envelope_key} keys={keys}', content_type)
            )
    elif not isinstance(payload, list):
        detail = f'top_level={type(payload).__name__}'
        if isinstance(payload, dict):
            keys = ','.join(_clean_detail(key, 24) for key in list(payload)[:5])
            detail += f' keys={keys}'
        raise LogoUpstreamError(_with_content_type(detail, content_type))
    if not rows:
        raise LogoUpstreamError(_with_content_type('empty_list', content_type))
    # Skip individual malformed rows; fail only when no row is usable at all.
    valid = [row for row in rows if _has_required(row, required)]
    if not valid:
        detail = f'rows_missing_{"+".join(required)}'
        keys = _row_keys(rows)
        if keys:
            detail += f' first_row_keys={keys}'
        raise LogoUpstreamError(_with_content_type(detail, content_type))
    return valid, {'version': version, 'skipped': len(rows) - len(valid)}


async def load_logo_enrichment_index(session):
    """Fetch the four upstream indexes independently; any failure means None.

    All-or-nothing: a partial index is never used. Per-source failure details
    (status, error type, content type, row-shape problems; never a response
    body) are kept in _LOGO_FAILURES and logged by source name. On success the
    index summary is added to index.totals so it reaches the report.
    """
    _LOGO_FAILURES.clear()
    names = list(LOGO_UPSTREAM_URLS)
    results = await asyncio.gather(
        *(_fetch_json(session, name, LOGO_UPSTREAM_URLS[name]) for name in names),
        return_exceptions=True,
    )
    payloads = {}
    meta = {}
    for name, result in zip(names, results):
        if isinstance(result, BaseException):
            detail = (
                str(result)
                if isinstance(result, LogoUpstreamError)
                else _clean_detail(type(result).__name__)
            )
            _LOGO_FAILURES[name] = detail
            progress.log('logo_enrichment_unavailable', source=name, reason=detail)
        else:
            payloads[name], meta[name] = result
    if _LOGO_FAILURES:
        return None
    try:
        index = build_index(**payloads)
    except Exception as error:
        detail = _clean_detail(f'{type(error).__name__}: {error}')
        _LOGO_FAILURES['index'] = detail
        progress.log('logo_enrichment_unavailable', source='index', reason=detail)
        return None
    extra = index.summary()
    extra['worldwide_channels_with_iptv_key'] = sum(
        1
        for row in payloads['worldwide_channels']
        if isinstance(row.get('iptv'), str) and row['iptv'].strip()
    )
    extra['worldwide_channels_envelope_version'] = meta['worldwide_channels']['version']
    extra['rows_skipped'] = sum(item['skipped'] for item in meta.values())
    if extra['worldwide_default_logos'] == 0 or extra['worldwide_channels_with_iptv_key'] == 0:
        # Key names only, never values, so upstream field drift is visible.
        extra['worldwide_logos_first_row_keys'] = _row_keys(payloads['worldwide_logos'])
        extra['worldwide_channels_first_row_keys'] = _row_keys(payloads['worldwide_channels'])
        progress.log(
            'logo_enrichment_key_drift',
            worldwide_logos_first_row_keys=extra['worldwide_logos_first_row_keys'],
            worldwide_channels_first_row_keys=extra['worldwide_channels_first_row_keys'],
        )
    index.totals.update(extra)
    progress.log('logo_enrichment_index', **extra)
    return index


def _write_logo_enrichment_report(totals):
    path = os.environ.get(LOGO_ENRICHMENT_REPORT_ENV)
    if not path:
        return
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(totals, sort_keys=True), encoding='utf-8')
    except OSError:
        pass


def ingest_m3u(source, source_url, text, retrieved_at, diagnostics=None, enrichment=None):
    records = []
    rejected = []
    rejected_count = 0
    parse_stats = new_stats()
    for entry in parse_m3u(text.splitlines(), source['id'], parse_stats):
        record = normalize_m3u_entry(entry, source, source_url, retrieved_at)
        if not is_usable_stream_url(record['stream_url']):
            rejected_count += 1
            if len(rejected) < 20:
                rejected.append({
                    'source_record_index': entry.source_record_index,
                    'name': record['name'],
                    'stream_url': record['stream_url'][:180],
                    'reason': 'invalid_or_placeholder_stream_url',
                })
            continue
        records.append(record)
    if enrichment is not None:
        # Runs after channel_key is fixed and only ever fills an empty tvg_logo.
        records, _ = enrich_records(records, enrichment)
    if diagnostics is not None:
        diagnostics['rejected_stream_count'] = rejected_count
        diagnostics['rejected_stream_examples'] = rejected
        diagnostics['parsed_entry_count'] = parse_stats['parsed_entries']
        diagnostics['malformed_entry_count'] = malformed_total(parse_stats)
        diagnostics['extinf_without_url_count'] = parse_stats['extinf_without_url']
        diagnostics['url_without_extinf_count'] = parse_stats['url_without_extinf']
    return records


def _diagnostic_reason(error):
    error_type = type(error).__name__
    if isinstance(error, (ValueError, sqlite3.Error)):
        detail = str(error).strip()
        if detail:
            return f'{error_type}: {detail[:240]}'
    return error_type


async def refresh_source(session, database, source, run_id, started_at, enrichment=None):
    try:
        if source['format'] != 'm3u':
            raise SourceRefreshError(source['id'], 'unsupported_format_for_refresh')
        text = await fetch_text(session, source)
        ingest_diagnostics = {}
        ingest_kwargs = {'diagnostics': ingest_diagnostics}
        if enrichment is not None:
            ingest_kwargs['enrichment'] = enrichment
        records = ingest_m3u(source, source['url'], text, run_id, **ingest_kwargs)
        malformed = ingest_diagnostics.get('malformed_entry_count', 0)
        parsed = ingest_diagnostics.get('parsed_entry_count', 0)
        if malformed:
            malformed_ratio = malformed / (parsed + malformed)
            if parsed == 0 or malformed_ratio > MAX_MALFORMED_RATIO:
                raise SourceRefreshError(
                    source['id'],
                    'm3u_no_valid_entries' if parsed == 0 else 'm3u_malformed_ratio_exceeded',
                    source_record_count=parsed,
                    malformed_count=malformed,
                    detail=(
                        f'parsed={parsed} '
                        f'extinf_without_url={ingest_diagnostics["extinf_without_url_count"]} '
                        f'url_without_extinf={ingest_diagnostics["url_without_extinf_count"]}'
                    ),
                )
        summary = database.summarize_source_channels(source['id'], records)
        if summary['record_count'] < source['min_records']:
            database.record_source_duplicates(source['id'], run_id, records)
            raise SourceRefreshError(
                source['id'],
                f'record_count_{summary["record_count"]}_below_minimum_{source["min_records"]}',
                source_record_count=summary['source_record_count'],
                duplicate_count=summary['duplicate_count'],
                malformed_count=malformed,
            )
        stored_summary = database.replace_source_channels(
            source['id'],
            run_id,
            records,
        )
        if not isinstance(stored_summary, dict):
            stored_summary = summary
        healthy = {
            'source_id': source['id'],
            'status': 'healthy',
            'record_count': stored_summary.get('record_count', summary['record_count']),
            'source_record_count': stored_summary.get(
                'source_record_count',
                summary['source_record_count'],
            ),
            'duplicate_count': stored_summary.get(
                'duplicate_count',
                summary['duplicate_count'],
            ),
            'rejected_stream_count': ingest_diagnostics.get('rejected_stream_count', 0),
            'rejected_stream_examples': ingest_diagnostics.get('rejected_stream_examples', []),
        }
        if malformed:
            healthy['malformed_entry_count'] = malformed
        return healthy
    except SourceRefreshError as error:
        database.fail_source_run(source['id'], run_id)
        failure = {
            'source_id': source['id'],
            'status': 'failed',
            'reason': error.reason,
            'record_count': 0,
            'source_record_count': error.source_record_count,
            'duplicate_count': error.duplicate_count,
        }
        if error.malformed_count:
            failure['malformed_entry_count'] = error.malformed_count
        if error.detail:
            failure['reason_detail'] = error.detail
        return failure
    except Exception as error:
        database.fail_source_run(source['id'], run_id)
        return {
            'source_id': source['id'],
            'status': 'failed',
            'reason': _diagnostic_reason(error),
            'record_count': 0,
            'source_record_count': 0,
            'duplicate_count': 0,
        }


async def _heartbeat(tracker, interval):
    while True:
        await asyncio.sleep(interval)
        now = time.monotonic()
        in_flight = ','.join(
            f'{source_id}:{now - began:.0f}s'
            for source_id, began in sorted(tracker['in_flight'].items())
        )
        progress.log(
            'heartbeat',
            done=tracker['done'],
            total=tracker['total'],
            failed=tracker['failed'],
            elapsed_s=now - tracker['start'],
            in_flight=in_flight or None,
        )


async def refresh_sources(
    database,
    sources,
    run_id=None,
    heartbeat_seconds=HEARTBEAT_SECONDS,
    enrichment=None,
):
    if run_id is None:
        run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    started_at = datetime.now(timezone.utc).isoformat()
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_SOURCES)
    tracker = {
        'total': len(sources),
        'done': 0,
        'failed': 0,
        'in_flight': {},
        'start': time.monotonic(),
    }
    enrichment_requested = enrichment is not None or os.environ.get(LOGO_ENRICHMENT_ENV) == '1'
    progress.log('refresh_start', total=len(sources), concurrency=MAX_CONCURRENT_SOURCES)
    async with aiohttp.ClientSession() as session:
        if enrichment is None and enrichment_requested:
            _LOGO_FAILURES.clear()
            enrichment = await load_logo_enrichment_index(session)

        async def run(source):
            async with semaphore:
                tracker['in_flight'][source['id']] = time.monotonic()
                try:
                    refresh_kwargs = {}
                    if enrichment is not None:
                        refresh_kwargs['enrichment'] = enrichment
                    result = await refresh_source(
                        session, database, source, run_id, started_at, **refresh_kwargs
                    )
                finally:
                    began = tracker['in_flight'].pop(source['id'], None)
                elapsed = time.monotonic() - began if began is not None else 0.0
                tracker['done'] += 1
                if result.get('status') != 'healthy':
                    tracker['failed'] += 1
                progress.log_source(result, elapsed)
                return result

        heartbeat = None
        if heartbeat_seconds and heartbeat_seconds > 0:
            heartbeat = asyncio.create_task(_heartbeat(tracker, heartbeat_seconds))
        try:
            results = await asyncio.gather(*(run(source) for source in sources))
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                try:
                    await heartbeat
                except asyncio.CancelledError:
                    pass
    progress.log(
        'refresh_end',
        done=tracker['done'],
        total=tracker['total'],
        failed=tracker['failed'],
        elapsed_s=time.monotonic() - tracker['start'],
    )
    result = {'run_id': run_id, 'started_at': started_at, 'sources': list(results)}
    if enrichment is not None:
        totals = dict(enrichment.totals)
        progress.log('logo_enrichment', **totals)
        result['logo_enrichment'] = totals
        _write_logo_enrichment_report(totals)
    elif enrichment_requested:
        unavailable = {'unavailable': 1}
        if _LOGO_FAILURES:
            unavailable['failed'] = dict(_LOGO_FAILURES)
        _write_logo_enrichment_report(unavailable)
    return result
