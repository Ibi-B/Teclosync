from __future__ import annotations
import hashlib, json, re
from dataclasses import dataclass
from urllib.parse import urlsplit

INCOMING = "incoming"
MAX_LINES = 5000
MAX_BYTES = 2_000_000


@dataclass
class Batch:
    batch_id: str
    urls: list[str]
    bad_lines: int


PLAYLIST_MARKER = "#EXT"
URL_RE = re.compile(r"https?://[^\s<>\"'\[\]()]+", re.IGNORECASE)
TRAILING = ".,;:!?"


def _clean(line: str) -> str:
    """Strip whitespace and any UTF-8 BOM (U+FEFF) from both ends of a line."""
    return line.strip(" \t\r\n\ufeff")


def extract_urls(line: str) -> list[str]:
    """Every usable http(s) URL in a line, in order, without duplicates.

    Accepts plain URLs, Markdown links [url](url), <url>, quoted URLs and several URLs per line.
    """
    out: list[str] = []
    for match in URL_RE.finditer(line):
        url = match.group(0).rstrip(TRAILING)
        parts = urlsplit(url)
        if parts.scheme.lower() in ("http", "https") and parts.hostname and url not in out:
            out.append(url)
    return out


def _load(store, batch_id: str) -> Batch:
    meta = json.loads(store.get(f"{INCOMING}/{batch_id}.meta.json"))
    if meta.get("schema") != 1:
        raise ValueError("schema")
    payload = store.get(f"{INCOMING}/{batch_id}.txt")
    if payload is None or len(payload) > MAX_BYTES:
        raise ValueError("payload")
    if hashlib.sha256(payload).hexdigest() != meta.get("sha256"):
        raise ValueError("sha256")
    lines = [_clean(l) for l in payload.decode("utf-8").splitlines()]
    if any(l.upper().startswith(PLAYLIST_MARKER) for l in lines):
        raise ValueError("playlist_body")
    lines = [l for l in lines if l and not l.startswith("#")]
    if len(lines) > MAX_LINES or len(lines) != meta.get("count"):
        raise ValueError("count")
    urls, bad = [], 0
    for line in lines:
        found = extract_urls(line)
        if found:
            urls.extend(found)
        else:
            bad += 1
    return Batch(batch_id, urls, bad)


def read_incoming(store) -> tuple[list[Batch], list[str], list[str]]:
    """Return (valid, invalid, uncommitted). Only a present-but-failing meta makes a batch invalid.

    A .txt without a .meta.json is an upload in flight: it is never counted or moved.
    """
    valid, invalid, metas, texts = [], [], set(), set()
    for key in store.list_keys(INCOMING):
        name = key[len(INCOMING) + 1:]
        if name.endswith(".meta.json"):
            metas.add(name[:-len(".meta.json")])
        elif name.endswith(".txt"):
            texts.add(name[:-len(".txt")])
    for batch_id in sorted(metas):
        try:
            valid.append(_load(store, batch_id))
        except Exception:
            invalid.append(batch_id)
    return valid, invalid, sorted(texts - metas)
