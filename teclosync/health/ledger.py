from __future__ import annotations
import hashlib, json
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
import time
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
    last_result: dict | None = None
    batch_ref: dict | None = None


class Ledger:
    def __init__(self, data: dict | None = None):
        data = data or {}
        self.entries = {k: Entry(**v) for k, v in data.get("entries", {}).items()}
        self.tombstones = set(data.get("tombstones", []))
        raw_backoff = data.get("host_backoff", {})
        now_epoch = time.time()
        self.host_backoff = {
            host: float(until)
            for host, until in raw_backoff.items()
            if isinstance(host, str)
            and isinstance(until, (int, float))
            and not isinstance(until, bool)
            and float(until) > now_epoch
        } if isinstance(raw_backoff, dict) else {}

    def to_json(self) -> str:
        return json.dumps({
            "entries": {k: asdict(v) for k, v in self.entries.items()},
            "tombstones": sorted(self.tombstones),
            "host_backoff": self.host_backoff,
        }, sort_keys=True)

    def add(self, url: str) -> bool:
        k = key(url)
        if k in self.tombstones or k in self.entries:
            return False
        self.entries[k] = Entry()
        return True

    def reusable(self, k: str, now: datetime, max_age: timedelta) -> bool:
        if max_age <= timedelta(0):
            return False
        e = self.entries[k]
        if e.state != "active" or not e.last_checked or not e.last_result:
            return False
        checked = utc(datetime.fromisoformat(e.last_checked))
        return utc(now) - checked <= max_age and bool(e.last_result.get("healthy"))

    def due(self, k: str, now: datetime, reuse_age: timedelta = timedelta(hours=12)) -> bool:
        e = self.entries[k]
        if self.reusable(k, now, reuse_age):
            return False
        if e.state == "quarantined" and e.last_checked:
            return utc(now) - utc(datetime.fromisoformat(e.last_checked)) >= timedelta(days=QUARANTINE_RECHECK_DAYS)
        return True

    def set_batch_ref(self, k: str, batch_id: str, source_index: int) -> None:
        self.entries[k].batch_ref = {"batchId": batch_id, "index": int(source_index)}

    def clear_batch_ref(self, k: str) -> None:
        self.entries[k].batch_ref = None

    def record(self, k: str, ok: bool, now: datetime, result: dict | None = None) -> None:
        e, now = self.entries[k], utc(now)
        e.last_checked = now.isoformat()
        if result is not None:
            e.last_result = dict(result)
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
