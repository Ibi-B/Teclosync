from __future__ import annotations
from urllib.parse import urlsplit

from . import state

MAX_SOURCES = 200
CATEGORY = "community"


def resolve_limit(value) -> int:
    """Parse TECLOSYNC_HEALTH_BRIDGE_LIMIT.

    Unset, empty, invalid or non-positive values mean no limit (MAX_SOURCES).
    Larger values are capped at MAX_SOURCES.
    """
    if value is None:
        return MAX_SOURCES
    try:
        parsed = int(str(value).strip())
    except ValueError:
        return MAX_SOURCES
    if parsed <= 0:
        return MAX_SOURCES
    return min(parsed, MAX_SOURCES)


def _usable(url) -> bool:
    if not isinstance(url, str):
        return False
    try:
        p = urlsplit(url.strip())
        _ = p.port
    except ValueError:
        return False
    return p.scheme in {"http", "https"} and bool(p.hostname) and not p.username and not p.password


def load_health_sources(store, limit: int = MAX_SOURCES):
    """Return (sources, stats) for ledger-active health URLs. Stats are counts only."""
    ledger, manifest, _ = state.load(store)
    stats = {"active": 0, "eligible": 0, "skippedUnsafe": 0, "skippedOverLimit": 0}
    sources = []
    for k in sorted(ledger.active_keys()):
        stats["active"] += 1
        url = manifest.get(k)
        if not _usable(url):
            stats["skippedUnsafe"] += 1
        elif len(sources) >= limit:
            stats["skippedOverLimit"] += 1
        else:
            sources.append({
                "id": f"health-{k[:16]}",
                "name": f"Verified list {k[:6]}",
                "category": CATEGORY,
                "format": "m3u",
                "url": url.strip(),
                "enabled": True,
                "status": "validated",
                "priority": 300 + len(sources),
                "min_records": 1,
                "timeout_seconds": 60,
                "requires_validation": True,
            })
    stats["eligible"] = len(sources)
    return sources, stats
