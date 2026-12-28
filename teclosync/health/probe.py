from __future__ import annotations
import json, math, os, random, re, threading, time, urllib.request
from collections import defaultdict
from urllib.parse import urlsplit, urlunsplit, parse_qs

UA = os.environ.get("TECLOSYNC_HEALTH_UA", "VLC/3.0.20 LibVLC/3.0.20")
TIMEOUT = 8
PER_HOST = 2
MAX_PLAYLIST_BYTES = 120_000_000
PLAYLIST_DEADLINE = 40
MAX_SAMPLE = 10
_locks: dict[str, threading.Semaphore] = defaultdict(lambda: threading.Semaphore(PER_HOST))
_guard = threading.Lock()
_URL_RE = re.compile(r"https?://[^\\s<>\\\"'\\[\\]()]+", re.IGNORECASE)
_GROUP_RE = re.compile(r'group-title\\s*=\\s*"([^"]*)"', re.IGNORECASE)


def _sem(host: str) -> threading.Semaphore:
    with _guard:
        return _locks[host]


def _open(url: str, timeout: float = TIMEOUT):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout)


def valid_stream(head: bytes, content_type: str = "") -> bool:
    ct = content_type.lower()
    if not head or "html" in ct or "json" in ct or ct.startswith("text/plain"):
        return False
    s = head.lstrip()[:16]
    if s.startswith(b"#EXTM3U"):
        return True
    if head[0] == 0x47 and (len(head) < 189 or head[188] == 0x47):
        return True
    if s[:1] in (b"<", b"{", b"["):
        return False
    return ct.startswith(("audio/", "video/")) or "mpegurl" in ct


def probe_stream(url: str) -> bool:
    with _sem(urlsplit(url).netloc):
        try:
            with _open(url) as r:
                return valid_stream(r.read(4096), r.headers.get("Content-Type", ""))
        except Exception:
            return False


def xtream_precheck(url: str) -> bool | None:
    p = urlsplit(url)
    q = parse_qs(p.query)
    if not p.path.endswith("get.php") or "username" not in q or "password" not in q:
        return None
    api = urlunsplit((p.scheme, p.netloc, p.path[:-7] + "player_api.php",
                      f"username={q['username'][0]}&password={q['password'][0]}", ""))
    try:
        with _sem(p.netloc), _open(api, TIMEOUT * 2) as r:
            info = json.loads(r.read(200_000))["user_info"]
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    if str(info.get("auth", "")).strip() != "1" or str(info.get("status", "")).strip().lower() != "active":
        return False
    exp = str(info.get("exp_date") or "").strip()
    if not exp.isdigit() or int(exp) == 0:
        return True
    return int(exp) >= time.time()


def is_live(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return "/movie/" not in path and "/series/" not in path


def classify_entry(url: str, extinf: str = "") -> str | None:
    """Return 'live', 'vod', or None when the playlist does not expose a safe classification."""
    path_segments = {part.lower() for part in urlsplit(url).path.split("/") if part}
    if path_segments.intersection({"movie", "movies", "series", "vod", "film", "films"}):
        return "vod"
    if path_segments.intersection({"live", "tv", "channel", "channels"}):
        return "live"

    match = _GROUP_RE.search(extinf or "")
    if match:
        group = re.sub(r"[^a-z0-9]+", " ", match.group(1).lower()).split()
        group_words = set(group)
        if group_words.intersection({"movie", "movies", "series", "vod", "film", "films"}):
            return "vod"
        if group_words.intersection({"live", "tv", "channel", "channels", "news", "sports", "sport"}):
            return "live"
    return None


def sample_live(lines, k: int = MAX_SAMPLE) -> list[str]:
    pool, seen = [], 0
    for raw in lines:
        l = raw.strip() if isinstance(raw, str) else raw.decode("utf-8", "replace").strip()
        if not l or l.startswith("#") or "://" not in l or not is_live(l):
            continue
        seen += 1
        if len(pool) < k:
            pool.append(l)
        elif (j := random.randrange(seen)) < k:
            pool[j] = l
    return pool


def check_streams(streams: list[str], min_pass: float = 0.2, probe=probe_stream) -> bool:
    need = max(1, math.ceil(min_pass * len(streams)))
    passed = 0
    for i, s in enumerate(streams):
        passed += bool(probe(s))
        if passed >= need:
            return True
        if passed + (len(streams) - i - 1) < need:
            return False
    return False


def _entry_urls(line: str) -> list[str]:
    found = []
    for match in _URL_RE.finditer(line):
        value = match.group(0).rstrip(".,;:!?")
        try:
            parsed = urlsplit(value)
            if parsed.scheme.lower() in ("http", "https") and parsed.hostname and value not in found:
                found.append(value)
        except ValueError:
            continue
    return found


def playlist_report(url: str, min_pass: float = 0.2, probe=probe_stream) -> dict:
    """Probe a playlist and return only safe status codes and counts-only entry metadata."""
    if xtream_precheck(url) is False:
        return {
            "healthy": False, "reason_code": "xtream_auth_failed",
            "total_entries": None, "channels": None, "vod": None,
        }

    entries = live = vod = 0
    all_classified = True
    complete = True
    pool: list[str] = []
    sampled_live = 0
    total_bytes = 0
    deadline = time.monotonic() + PLAYLIST_DEADLINE
    current_extinf = ""

    try:
        with _sem(urlsplit(url).netloc), _open(url, TIMEOUT * 2) as response:
            if "html" in response.headers.get("Content-Type", "").lower():
                return {
                    "healthy": False, "reason_code": "invalid_content",
                    "total_entries": None, "channels": None, "vod": None,
                }

            for raw in response:
                total_bytes += len(raw)
                if total_bytes > MAX_PLAYLIST_BYTES:
                    complete = False
                    break
                if time.monotonic() > deadline:
                    complete = False
                    break
                line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw).strip()
                if not line:
                    continue
                if line.upper().startswith("#EXTINF"):
                    current_extinf = line
                    continue
                if line.startswith("#"):
                    continue

                urls = _entry_urls(line)
                for stream_url in urls:
                    entries += 1
                    category = classify_entry(stream_url, current_extinf)
                    if category == "live":
                        live += 1
                    elif category == "vod":
                        vod += 1
                    else:
                        all_classified = False

                    # Preserve the historical behavior: probe live and unclassified
                    # entries, while excluding explicitly identified VOD records.
                    if category != "vod":
                        sampled_live += 1
                        if len(pool) < MAX_SAMPLE:
                            pool.append(stream_url)
                        elif (slot := random.randrange(sampled_live)) < MAX_SAMPLE:
                            pool[slot] = stream_url
                current_extinf = ""
    except Exception:
        return {
            "healthy": False, "reason_code": "fetch_failed",
            "total_entries": None, "channels": None, "vod": None,
        }

    total_count = entries if complete else None
    classified_channels = live if complete and all_classified else None
    classified_vod = vod if complete and all_classified else None

    if entries == 0:
        return {
            "healthy": False, "reason_code": "empty_playlist",
            "total_entries": total_count, "channels": classified_channels, "vod": classified_vod,
        }
    if not pool:
        return {
            "healthy": False, "reason_code": "no_live_entries",
            "total_entries": total_count, "channels": classified_channels, "vod": classified_vod,
        }
    if not complete and not pool:
        return {
            "healthy": False, "reason_code": "scan_limited",
            "total_entries": None, "channels": None, "vod": None,
        }
    try:
        ok = check_streams(pool, min_pass, probe)
    except Exception:
        return {
            "healthy": False, "reason_code": "probe_error",
            "total_entries": total_count, "channels": classified_channels, "vod": classified_vod,
        }
    return {
        "healthy": bool(ok),
        "reason_code": None if ok else "sample_failed",
        "total_entries": total_count,
        "channels": classified_channels,
        "vod": classified_vod,
    }


def playlist_ok(url: str, min_pass: float = 0.2, probe=probe_stream) -> bool:
    """Backward-compatible boolean interface."""
    return bool(playlist_report(url, min_pass, probe).get("healthy"))
