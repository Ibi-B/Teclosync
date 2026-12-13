from __future__ import annotations
import hashlib, json
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

QUARANTINE_AFTER = 3
RETIRE_AFTER_DAYS = 180
QUARANTINE_RECHECK_DAYS = 7
_DEFAULT_PORTS = {"http": 80, "https": 443}


def utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def normalize(url: str) -> str:
    p = urlsplit(url.strip())
    scheme, host = p.scheme.lower(), (p.hostname or "").lower()
    port = p.port
    netloc = host if port in (None, _DEFAULT_PORTS.get(scheme)) else f"{host}:{port}"
    if p.username:
        auth = p.username + (":" + p.password if p.password else "")
        netloc = f"{auth}@{netloc}"
    query = urlencode(sorted(parse_qsl(p.query, keep_blank_values=True)))
    return urlunsplit((scheme, netloc, p.path, query, ""))


def key(url: str) -> str:
    return hashlib.sha256(normalize(url).encode()).hexdigest()


@dataclass
class Entry:
    state: str = "pending"
    fails: int = 0
    first_failed: str | None = None
    last_checked: str | None = None
    last_ok: str | None = None


class Ledger:
    def __init__(self, data: dict | None = None):
        data = data or {}
        self.entries = {k: Entry(**v) for k, v in data.get("entries", {}).items()}
        self.tombstones = set(data.get("tombstones", []))

    def to_json(self) -> str:
        return json.dumps({"entries": {k: asdict(v) for k, v in self.entries.items()},
                           "tombstones": sorted(self.tombstones)}, sort_keys=True)

    def add(self, url: str) -> bool:
        k = key(url)
        if k in self.tombstones or k in self.entries:
            return False
        self.entries[k] = Entry()
        return True

    def due(self, k: str, now: datetime) -> bool:
        e = self.entries[k]
        if e.state != "quarantined" or not e.last_checked:
            return True
        return utc(now) - datetime.fromisoformat(e.last_checked) >= timedelta(days=QUARANTINE_RECHECK_DAYS)

    def record(self, k: str, ok: bool, now: datetime) -> None:
        e, now = self.entries[k], utc(now)
        e.last_checked = now.isoformat()
        if ok:
            e.state, e.fails, e.first_failed, e.last_ok = "active", 0, None, now.isoformat()
            return
        e.fails += 1
        e.first_failed = e.first_failed or now.isoformat()
        if e.last_ok is None or e.fails >= QUARANTINE_AFTER:
            e.state = "quarantined"

    def purge(self, now: datetime) -> list[str]:
        cutoff = utc(now) - timedelta(days=RETIRE_AFTER_DAYS)
        dead = [k for k, e in self.entries.items()
                if e.state == "quarantined" and e.first_failed
                and datetime.fromisoformat(e.first_failed) < cutoff]
        for k in dead:
            del self.entries[k]
            self.tombstones.add(k)
        return dead

    def active_keys(self) -> set[str]:
        return {k for k, e in self.entries.items() if e.state == "active"}
