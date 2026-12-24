import hashlib
import json
import re
from dataclasses import dataclass
from typing import Iterator, Optional


@dataclass(frozen=True)
class M3UEntry:
    name: str
    url: str
    attributes: dict
    source_record_index: int
    content_hash: str


def _parse_attributes(value: str) -> dict:
    return {
        match.group(1).lower(): match.group(2)
        for match in re.finditer(r'([A-Za-z0-9_-]+)="([^"]*)"', value)
    }


def _entry_content_hash(source_id: str, name: str, url: str, attributes: dict) -> str:
    """Fingerprint the complete parsed entry, not just its display name and URL."""
    canonical_entry = json.dumps(
        {
            'source_id': source_id,
            'name': name,
            'url': url,
            'attributes': attributes,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(canonical_entry.encode('utf-8')).hexdigest()


def new_stats() -> dict:
    return {'parsed_entries': 0, 'extinf_without_url': 0, 'url_without_extinf': 0}


def malformed_total(stats: dict) -> int:
    return stats['extinf_without_url'] + stats['url_without_extinf']


def parse_m3u(
    lines: Iterator[str],
    source_id: str,
    stats: Optional[dict] = None,
) -> Iterator[M3UEntry]:
    """Yield valid entries and recover from malformed ones.

    An EXTINF is only ever paired with the first stream URL that follows it.
    An EXTINF that is followed by another EXTINF, or by end of input, is
    discarded and counted. A stream URL with no pending EXTINF is skipped and
    counted. Counters are written to ``stats`` once the iterator is exhausted.
    """
    if stats is None:
        stats = {}
    for key, value in new_stats().items():
        stats.setdefault(key, value)
    pending = None
    index = 0
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.startswith('#EXTINF:'):
            if pending is not None:
                stats['extinf_without_url'] += 1
            comma = line.find(',', 8)
            attributes = _parse_attributes(line[8:comma] if comma >= 0 else line[8:])
            pending = (attributes, line[comma + 1:].strip() if comma >= 0 else '')
            continue
        if line.startswith('#'):
            continue
        if pending is None:
            stats['url_without_extinf'] += 1
            continue
        attributes, name = pending
        pending = None
        index += 1
        stats['parsed_entries'] += 1
        digest = _entry_content_hash(source_id, name, line, attributes)
        yield M3UEntry(
            name=name,
            url=line,
            attributes=attributes,
            source_record_index=index,
            content_hash=digest,
        )
    if pending is not None:
        stats['extinf_without_url'] += 1
