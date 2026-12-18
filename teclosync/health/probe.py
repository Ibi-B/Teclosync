from __future__ import annotations
import json, math, os, random, threading, time, urllib.request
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
    path = urlsplit(url).path
    return "/movie/" not in path and "/series/" not in path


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


def playlist_ok(url: str, min_pass: float = 0.2, probe=probe_stream) -> bool:
    if xtream_precheck(url) is False:
        return False
    try:
        with _sem(urlsplit(url).netloc), _open(url, TIMEOUT * 2) as r:
            if "html" in r.headers.get("Content-Type", "").lower():
                return False
            total = 0
            deadline = time.monotonic() + PLAYLIST_DEADLINE

            def gen():
                nonlocal total
                for raw in r:
                    total += len(raw)
                    if total > MAX_PLAYLIST_BYTES or time.monotonic() > deadline:
                        return
                    yield raw
            pool = sample_live(gen())
    except Exception:
        return False
    return bool(pool) and check_streams(pool, min_pass, probe)
