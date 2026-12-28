from __future__ import annotations
import hashlib, json, re
from dataclasses import dataclass
from urllib.parse import urlsplit

INCOMING = "incoming"
MAX_LINES = 5000
MAX_BYTES = 2_000_000
MAX_INDEXED_ITEMS = 10_000
MAX_CHUNK_BYTES = 1_750_000
MAX_CHUNK_LINES = 4_500
MAX_CHUNK_ITEMS = 9_000


@dataclass(frozen=True)
class BatchItem:
    """One indexed source candidate, or one invalid input line reserving its index."""
    source_index: int
    url: str | None
    invalid_reason: str | None = None


@dataclass
class Batch:
    batch_id: str
    items: list[BatchItem]
    submission_group: str | None = None
    chunk_index: int | None = None

    @property
    def urls(self) -> list[str]:
        return [item.url for item in self.items if item.url is not None]

    @property
    def bad_lines(self) -> int:
        return sum(item.url is None for item in self.items)


PLAYLIST_MARKER = "#EXT"
URL_RE = re.compile(r"""https?://[^\s<>"'\[\]()]+""", re.IGNORECASE)
TRAILING = ".,;:!?"


def _clean(line: str) -> str:
    """Strip whitespace and any UTF-8 BOM (U+FEFF) from both ends of a line."""
    return line.strip(" \t\r\n\ufeff")


def extract_urls(line: str) -> list[str]:
    """Every usable http(s) URL in a line, in order, without within-line duplicates.

    Accepts plain URLs, Markdown links [url](url), <url>, quoted URLs and several URLs per line.
    """
    out: list[str] = []
    for match in URL_RE.finditer(line):
        url = match.group(0).rstrip(TRAILING)
        try:
            parts = urlsplit(url)
            if parts.scheme.lower() in ("http", "https") and parts.hostname and url not in out:
                out.append(url)
        except ValueError:
            continue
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
    is_chunked = "submissionGroup" in meta
    source_index_start = meta.get("sourceIndexStart", 1)
    if not isinstance(source_index_start, int) or isinstance(source_index_start, bool) or source_index_start < 1:
        raise ValueError("source_index")
    if is_chunked:
        if (
            not isinstance(meta.get("submissionGroup"), str)
            or not meta["submissionGroup"]
            or not isinstance(meta.get("chunkIndex"), int)
            or isinstance(meta.get("chunkIndex"), bool)
            or not isinstance(meta.get("chunkCount"), int)
            or isinstance(meta.get("chunkCount"), bool)
            or meta["chunkIndex"] < 1
            or meta["chunkCount"] < meta["chunkIndex"]
            or meta["chunkCount"] > 18
            or len(payload) > MAX_CHUNK_BYTES
            or meta.get("payloadBytes") != len(payload)
            or not isinstance(meta.get("indexedItems"), int)
            or isinstance(meta.get("indexedItems"), bool)
            or source_index_start > 9_007_199_254_740_991 - MAX_CHUNK_ITEMS
        ):
            raise ValueError("chunk_metadata")

    lines = [_clean(l) for l in payload.decode("utf-8").splitlines()]
    if any(l.upper().startswith(PLAYLIST_MARKER) for l in lines):
        raise ValueError("playlist_body")
    lines = [l for l in lines if l and not l.startswith("#")]
    max_lines = MAX_CHUNK_LINES if is_chunked else MAX_LINES
    if len(lines) > max_lines or len(lines) != meta.get("count"):
        raise ValueError("count")

    # Every extracted URL gets a stable position across all chunks of one
    # submission. Invalid meaningful lines reserve a position, and multiple
    # URLs on one line receive consecutive indexes.
    items: list[BatchItem] = []
    local_item_count = 0
    source_index = source_index_start - 1
    for line in lines:
        found = extract_urls(line)
        if found:
            for url in found:
                source_index += 1
                local_item_count += 1
                if local_item_count > (MAX_CHUNK_ITEMS if is_chunked else MAX_INDEXED_ITEMS):
                    raise ValueError("too_many_items")
                items.append(BatchItem(source_index, url))
        else:
            source_index += 1
            local_item_count += 1
            if local_item_count > (MAX_CHUNK_ITEMS if is_chunked else MAX_INDEXED_ITEMS):
                raise ValueError("too_many_items")
            items.append(BatchItem(source_index, None, "no_valid_url"))
    if is_chunked and local_item_count != meta.get("indexedItems"):
        raise ValueError("indexed_count")
    return Batch(
        batch_id,
        items,
        meta.get("submissionGroup") if is_chunked else None,
        meta.get("chunkIndex") if is_chunked else None,
    )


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
    # Chunk indexes, not hash-derived batch IDs, define original submission order.
    valid.sort(key=lambda batch: (
        batch.submission_group or batch.batch_id,
        batch.chunk_index or 0,
        batch.batch_id,
    ))
    return valid, invalid, sorted(texts - metas)
