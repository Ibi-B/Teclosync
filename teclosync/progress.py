import re
import sys
import time
from contextlib import contextmanager

_UNSAFE = re.compile(r'[^A-Za-z0-9_.,:-]')


def safe_token(value, max_len=60):
    """Reduce a value to a short code: text before the first colon, safe chars only."""
    text = str(value).split(':', 1)[0].strip()
    return _UNSAFE.sub('_', text)[:max_len] or 'unknown'


def _format(value):
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        return f'{value:.1f}'
    if isinstance(value, int):
        return str(value)
    return _UNSAFE.sub('_', str(value))[:200]


def log(event, **fields):
    """Write one counts-only line to stderr and flush it immediately."""
    parts = ['[teclosync]', safe_token(event)]
    parts.extend(
        f'{key}={_format(value)}'
        for key, value in fields.items()
        if value is not None
    )
    print(' '.join(parts), file=sys.stderr, flush=True)


def peak_rss_mb():
    """Peak resident memory of this process in MB, or None where unsupported."""
    try:
        import resource
    except ImportError:
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == 'darwin':
        peak /= 1024
    return peak / 1024


def log_source(result, elapsed_s):
    reason = result.get('reason')
    log(
        'source',
        source_id=result.get('source_id'),
        status=result.get('status'),
        elapsed_s=float(elapsed_s),
        records=result.get('record_count', 0),
        source_records=result.get('source_record_count', 0),
        duplicates=result.get('duplicate_count', 0),
        rejected=result.get('rejected_stream_count', 0),
        malformed_entries=result.get('malformed_entry_count') or None,
        reason=safe_token(reason) if reason else None,
    )


@contextmanager
def phase(name, **fields):
    start = time.monotonic()
    log('phase', name=name, state='start', **fields)
    try:
        yield
    except BaseException as error:
        log(
            'phase',
            name=name,
            state='error',
            elapsed_s=time.monotonic() - start,
            error=type(error).__name__,
        )
        raise
    log('phase', name=name, state='end', elapsed_s=time.monotonic() - start)
