"""Write the owner's private, unfiltered per-source playlists.

Unlike teclosync.public_export, nothing is filtered or sanitised, so the output
can contain credentialed URLs. It is written under its own directory, uploaded
only to the private R2 prefix, and must never be copied into the git publish.
"""
import gzip
import json
import re
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from teclosync import progress
from teclosync.build import IO_BUFFER, format_m3u_entry, sha256_file
from teclosync.public_export import _valid_path_component

GZIP_LEVEL = 6
_RUN_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')


class GzipM3UWriter:
    """Stream records into a gzip file, created on the first record.

    Reopening after close appends a new gzip member without a second header,
    which any gzip reader decodes as one continuous stream.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.count = 0
        self._raw = None
        self._gzip = None

    def write(self, record):
        if self._gzip is None:
            self._raw = open(self.path, 'ab' if self.count else 'wb', buffering=IO_BUFFER)
            self._gzip = gzip.GzipFile(
                filename='', mode='wb', fileobj=self._raw,
                compresslevel=GZIP_LEVEL, mtime=0,
            )
            if not self.count:
                self._gzip.write(b'#EXTM3U\n')
        self._gzip.write(format_m3u_entry(record).encode('utf-8'))
        self.count += 1

    def close(self):
        if self._gzip is not None:
            self._gzip.close()
            self._raw.close()
            self._gzip = None
            self._raw = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def write_private_catalogue(database, sources, source_status, output_dir, run_id, generated_at=None):
    """Write gzip playlists plus a small catalogue.json under output_dir/releases/<run_id>/."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError('invalid_private_release_id')
    release_dir = Path(output_dir) / 'releases' / run_id
    playlists_dir = release_dir / 'playlists'
    playlists_dir.mkdir(parents=True, exist_ok=True)

    status_by_source = {
        row.get('source_id'): row
        for row in source_status
        if isinstance(row, dict) and row.get('source_id')
    }
    wanted = {s.get('id') for s in sources if _valid_path_component(s.get('id'))}

    writers = {}
    scanned = 0
    started = time.perf_counter()
    current_id = None
    with ExitStack() as stack:
        for row in database.iter_channels():
            scanned += 1
            source_id = row['source_id']
            if source_id != current_id:
                if current_id in writers:
                    writers[current_id].close()
                current_id = source_id
            if source_id not in wanted:
                continue
            writer = writers.get(source_id)
            if writer is None:
                writer = writers[source_id] = stack.enter_context(
                    GzipM3UWriter(playlists_dir / f'{source_id}.m3u8')
                )
            writer.write(row)

    playlists = []
    total_bytes = 0
    for source in sources:
        source_id = source.get('id')
        writer = writers.get(source_id) if _valid_path_component(source_id) else None
        if writer is None or not writer.count:
            continue
        status = status_by_source.get(source_id, {})
        size = writer.path.stat().st_size
        total_bytes += size
        playlists.append({
            'id': source_id,
            'name': source.get('name') or source_id,
            'category': source.get('category') or 'other',
            'region': source.get('region') or '',
            'channelCount': writer.count,
            'status': status.get('status') or 'unknown',
            'dataState': status.get('data_state') or 'unknown',
            'path': f'releases/{run_id}/playlists/{source_id}.m3u8',
            'encoding': 'gzip',
            'bytes': size,
            'sha256': sha256_file(writer.path),
        })
    if not playlists:
        raise ValueError('no_private_playlists_to_publish')

    catalogue = {
        'schemaVersion': 1,
        'provider': 'Teclosync',
        'visibility': 'private',
        'releaseId': run_id,
        'generatedAt': generated_at or datetime.now(timezone.utc).isoformat(),
        'playlistCount': len(playlists),
        'channelCount': sum(p['channelCount'] for p in playlists),
        'playlists': playlists,
    }
    (release_dir / 'catalogue.json').write_text(
        json.dumps(catalogue, indent=2, ensure_ascii=False) + '\n', encoding='utf-8',
    )
    progress.log(
        'private_export_stats',
        scanned=scanned,
        playlists=len(playlists),
        channels=catalogue['channelCount'],
        gz_mb=total_bytes / 1e6,
        elapsed_s=time.perf_counter() - started,
        peak_rss_mb=progress.peak_rss_mb(),
    )
    return catalogue
