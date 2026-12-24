import hashlib
import json
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import zstandard

from teclosync import progress

ZSTD_LEVEL = 6
ZSTD_THREADS = -1
PROGRESS_EVERY = 100_000
IO_BUFFER = 1024 * 1024


class BuildError(Exception):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def format_m3u_entry(record):
    attributes = []
    if record['tvg_id']:
        attributes.append(f'tvg-id="{record["tvg_id"]}"')
    if record['tvg_name']:
        attributes.append(f'tvg-name="{record["tvg_name"]}"')
    if record['tvg_logo']:
        attributes.append(f'tvg-logo="{record["tvg_logo"]}"')
    if record['group_title']:
        attributes.append(f'group-title="{record["group_title"]}"')
    # Extended M3U attributes are space-delimited; the comma separates
    # the attribute block from the display name.
    prefix = ' '.join(attributes)
    return f'#EXTINF:-1 {prefix},{record["name"]}\n{record["stream_url"]}\n'


def write_m3u(path, records):
    with open(path, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write('#EXTM3U\n')
        for record in records:
            stream.write(format_m3u_entry(record))


class LazyM3UWriter:
    """Create the file on the first record, so empty outputs never exist.

    A writer that was closed and written to again appends without a second header.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.count = 0
        self._stream = None

    def write(self, record):
        if self._stream is None:
            mode = 'a' if self.count else 'w'
            self._stream = open(
                self.path, mode, encoding='utf-8', newline='\n', buffering=IO_BUFFER,
            )
            if not self.count:
                self._stream.write('#EXTM3U\n')
        self._stream.write(format_m3u_entry(record))
        self.count += 1

    def close(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


class JsonlZstWriter:
    def __init__(self, path, level=ZSTD_LEVEL, threads=ZSTD_THREADS):
        self.path = Path(path)
        self.level = level
        self.threads = threads
        self.count = 0
        self.write_s = 0.0
        self.close_s = 0.0
        self._file = None
        self._writer = None

    def write(self, record):
        line = (json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
        began = time.perf_counter()
        if self._writer is None:
            self._file = open(self.path, 'wb', buffering=IO_BUFFER)
            compressor = zstandard.ZstdCompressor(level=self.level, threads=self.threads)
            self._writer = compressor.stream_writer(self._file)
            self._writer.__enter__()
        self._writer.write(line)
        self.write_s += time.perf_counter() - began
        self.count += 1

    def close(self):
        began = time.perf_counter()
        try:
            if self._writer is not None:
                self._writer.__exit__(None, None, None)
        finally:
            if self._file is not None:
                self._file.close()
            self._writer = None
            self._file = None
        self.close_s += time.perf_counter() - began

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False


def write_jsonl_zst(path, records, level=ZSTD_LEVEL, threads=ZSTD_THREADS):
    writer = JsonlZstWriter(path, level=level, threads=threads)
    try:
        for record in records:
            writer.write(record)
    finally:
        writer.close()
    return writer.count


def _slices():
    return {
        'live-nordic': lambda record: record['country'] in {'se', 'no', 'dk', 'fi'},
        'live-global': lambda record: True,
        'fast-pluto-plex': lambda record: record['source_id'] in {
            'pluto-tv-all', 'pluto-tv-se', 'plex-us',
        },
        'vod-movies-series': lambda record: record['source_id'] in {
            'iptv-org-movies', 'iptv-org-series', 'iptv-org-classic',
            'iptv-org-animation', 'orphanedfilms-vod', 'jromero88-vod',
            'freemoviesplus',
        },
    }


def build_artifacts(database, output_dir, run_id, epg_source_path=None, source_status=None):
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    slices = _slices()
    catalogue_path = output / 'tv-catalog.jsonl.zst'
    total = 0
    pass_start = time.perf_counter()
    # ExitStack closes every writer, even when the pass fails midway or one
    # close() itself raises, so no file handle outlives the build.
    with ExitStack() as stack:
        m3u_writers = {
            slice_id: stack.enter_context(LazyM3UWriter(output / f'{slice_id}.m3u8'))
            for slice_id in slices
        }
        jsonl = stack.enter_context(JsonlZstWriter(catalogue_path))
        # One ordered pass (ORDER BY source_id, source_record_index in SQLite).
        for record in database.iter_channels():
            total += 1
            for slice_id, predicate in slices.items():
                if predicate(record):
                    m3u_writers[slice_id].write(record)
            jsonl.write(record)
            if total % PROGRESS_EVERY == 0:
                progress.log(
                    'build_progress',
                    records=total,
                    elapsed_s=time.perf_counter() - pass_start,
                    peak_rss_mb=progress.peak_rss_mb(),
                )
    pass_s = time.perf_counter() - pass_start
    if total == 0:
        raise BuildError('no_channels_to_publish')

    hash_start = time.perf_counter()
    artifacts = []
    for slice_id, writer in m3u_writers.items():
        if not writer.count:
            continue
        artifacts.append({
            'id': slice_id,
            'path': writer.path.name,
            'sha256': sha256_file(writer.path),
            'bytes': writer.path.stat().st_size,
            'channel_count': writer.count,
        })
    artifacts.append({
        'id': 'tv-catalog',
        'path': catalogue_path.name,
        'sha256': sha256_file(catalogue_path),
        'bytes': catalogue_path.stat().st_size,
        'record_count': total,
    })
    hash_s = time.perf_counter() - hash_start
    progress.log(
        'build_stats',
        records=total,
        pass_s=pass_s,
        jsonl_write_s=jsonl.write_s,
        jsonl_close_s=jsonl.close_s,
        hash_s=hash_s,
        zstd_level=jsonl.level,
        jsonl_bytes=catalogue_path.stat().st_size,
        peak_rss_mb=progress.peak_rss_mb(),
    )
    if epg_source_path:
        epg_path = output / 'epg-merged.xml.gz'
        with open(epg_source_path, 'rb') as source, open(epg_path, 'wb') as target:
            target.write(source.read())
        artifacts.append({
            'id': 'epg-merged',
            'path': epg_path.name,
            'sha256': sha256_file(epg_path),
            'bytes': epg_path.stat().st_size,
        })
    manifest = {
        'schema_version': 1,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'run_id': run_id,
        'artifacts': artifacts,
        'sources': source_status or [],
    }
    manifest_path = output / 'manifest.json'
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding='utf-8',
    )
    return manifest
