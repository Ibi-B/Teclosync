from __future__ import annotations
import json, math, os, random, re, threading, time, urllib.request
from collections import defaultdict
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit, parse_qs

UA = os.environ.get("TECLOSYNC_HEALTH_UA", "VLC/3.0.20 LibVLC/3.0.20")
TIMEOUT = 8
PER_HOST = 2
MAX_PLAYLIST_BYTES = 120_000_000
PLAYLIST_DEADLINE = 40
MAX_SAMPLE = 10
try:
    HOST_MIN_INTERVAL_SECONDS = max(0.05, min(120.0, float(os.environ.get("TECLOSYNC_HEALTH_HOST_INTERVAL_SECONDS", "1.0"))))
except ValueError:
    HOST_MIN_INTERVAL_SECONDS = 1.0
try:
    HOST_BACKOFF_SECONDS = max(1.0, min(900.0, float(os.environ.get("TECLOSYNC_HEALTH_HOST_BACKOFF_SECONDS", "60"))))
except ValueError:
    HOST_BACKOFF_SECONDS = 60.0
try:
    HOST_MAX_INLINE_WAIT_SECONDS = max(1.0, min(60.0, float(os.environ.get("TECLOSYNC_HEALTH_HOST_MAX_INLINE_WAIT_SECONDS", "10"))))
except ValueError:
    HOST_MAX_INLINE_WAIT_SECONDS = 10.0
_locks: dict[str, threading.Semaphore] = defaultdict(lambda: threading.Semaphore(PER_HOST))
_host_rates: dict[str, dict] = {}
_guard = threading.Lock()
_URL_RE = re.compile(r"""https?://[^\s<>"'\[\]()]+""", re.IGNORECASE)
_GROUP_RE = re.compile(r'group-title\s*=\s*"([^"]*)"', re.IGNORECASE)


class HostRateLimited(Exception):
    """The upstream explicitly throttled a request; retry without failing the source."""


def _host_key(url: str) -> str:
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").rstrip(".").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80 if parsed.scheme.lower() == "http" else None
    return f"{hostname}:{port}" if port is not None else hostname


def _sem(host: str) -> threading.Semaphore:
    with _guard:
        return _locks[host]


def _host_rate(host: str) -> dict:
    key = (host or "").strip().lower()
    with _guard:
        return _host_rates.setdefault(key, {
            "lock": threading.Lock(),
            "next_request": 0.0,
            "blocked_until": 0.0,
            "blocked_until_epoch": 0.0,
        })


def restore_host_backoff(persisted: dict | None) -> None:
    """Restore unexpired per-host Retry-After cooldowns from the private health ledger."""
    if not isinstance(persisted, dict):
        return
    wall_now = time.time()
    mono_now = time.monotonic()
    for host, until_epoch in persisted.items():
        if not isinstance(host, str) or not isinstance(until_epoch, (int, float)) or isinstance(until_epoch, bool):
            continue
        remaining = max(0.0, min(900.0, float(until_epoch) - wall_now))
        if remaining <= 0:
            continue
        state = _host_rate(host)
        with state["lock"]:
            state["blocked_until"] = max(state["blocked_until"], mono_now + remaining)
            state["blocked_until_epoch"] = max(state["blocked_until_epoch"], wall_now + remaining)


def host_backoff_snapshot() -> dict[str, float]:
    """Return only unexpired cooldowns; ordinary per-request spacing is process-local."""
    wall_now = time.time()
    mono_now = time.monotonic()
    result = {}
    with _guard:
        items = list(_host_rates.items())
    for host, state in items:
        with state["lock"]:
            remaining = state["blocked_until"] - mono_now
            if remaining > 0:
                result[host] = wall_now + remaining
    return result


def _wait_for_host_slot(host: str) -> None:
    state = _host_rate(host)
    while True:
        with state["lock"]:
            now = time.monotonic()
            scheduled = max(now, state["next_request"], state["blocked_until"])
            delay = scheduled - now
            if delay <= 0:
                state["next_request"] = now + HOST_MIN_INTERVAL_SECONDS
                return
        # Short queues are handled in-process. Longer provider cooldowns are
        # deferred to the next durable health run instead of parking a worker.
        if delay > HOST_MAX_INLINE_WAIT_SECONDS:
            raise HostRateLimited("host cooldown exceeds this run's inline wait budget")
        # Re-check after sleeping: another in-flight request may have extended
        # the host cooldown with a new Retry-After response.
        time.sleep(delay)


class _RateLimitedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = _host_key(newurl)
        if host:
            _wait_for_host_slot(host)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _rate_limited_urlopen(request, timeout):
    opener = urllib.request.build_opener(_RateLimitedRedirectHandler())
    return opener.open(request, timeout=timeout)


def _retry_after_seconds(value: str | None) -> float:
    if value:
        try:
            return max(0.0, min(900.0, float(value.strip())))
        except (TypeError, ValueError):
            try:
                at = parsedate_to_datetime(value)
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone.utc)
                return max(0.0, min(900.0, at.timestamp() - time.time()))
            except (TypeError, ValueError, OverflowError):
                pass
    return HOST_BACKOFF_SECONDS


def _defer_host(host: str, seconds: float) -> None:
    state = _host_rate(host)
    with state["lock"]:
        bounded = max(0.0, min(900.0, seconds))
        state["blocked_until"] = max(state["blocked_until"], time.monotonic() + bounded)
        state["blocked_until_epoch"] = max(state["blocked_until_epoch"], time.time() + bounded)


def _open(url: str, timeout: float = TIMEOUT):
    host = _host_key(url)
    _wait_for_host_slot(host)
    try:
        return _rate_limited_urlopen(
            urllib.request.Request(url, headers={"User-Agent": UA}),
            timeout=timeout,
        )
    except HTTPError as error:
        if error.code == 429:
            retry_after = error.headers.get("Retry-After") if error.headers else None
            throttled_url = getattr(error, "url", url)
            _defer_host(_host_key(throttled_url), _retry_after_seconds(retry_after))
            raise HostRateLimited("upstream rate limited the request") from error
        raise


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


def probe_stream(url: str) -> bool | None:
    with _sem(_host_key(url)):
        try:
            with _open(url) as r:
                return valid_stream(r.read(4096), r.headers.get("Content-Type", ""))
        except HostRateLimited:
            return None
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
        with _sem(_host_key(api)), _open(api, TIMEOUT * 2) as r:
            info = json.loads(r.read(200_000))["user_info"]
    except HostRateLimited:
        raise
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


def check_streams_report(
    streams: list[str],
    min_pass: float = 0.2,
    probe=probe_stream,
) -> dict:
    """Probe every selected sample and report passed, failed and inconclusive counts."""
    need = max(1, math.ceil(min_pass * len(streams)))
    passed = failed = inconclusive = 0
    for stream in streams:
        try:
            result = probe(stream)
        except HostRateLimited:
            result = None
        if result is None:
            inconclusive += 1
        elif result:
            passed += 1
        else:
            failed += 1
    healthy = passed >= need
    return {
        "healthy": healthy,
        "sampled_streams": len(streams),
        "sample_passed": passed,
        "sample_failed": failed,
        "sample_inconclusive": inconclusive,
        "sample_required": need,
        "inconclusive": bool(not healthy and inconclusive),
    }


def check_streams(streams: list[str], min_pass: float = 0.2, probe=probe_stream) -> bool:
    return bool(check_streams_report(streams, min_pass, probe)["healthy"])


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


def _rate_limited_report() -> dict:
    return {
        "healthy": False,
        "inconclusive": True,
        "reason_code": "rate_limited",
        "total_entries": None,
        "channels": None,
        "vod": None,
        "sampled_streams": 0,
        "sample_population": 0,
        "sample_passed": 0,
        "sample_failed": 0,
        "sample_inconclusive": 0,
        "sample_required": 0,
        "sample_population_complete": False,
    }


def playlist_report(url: str, min_pass: float = 0.2, probe=probe_stream) -> dict:
    """Probe one playlist, sample at most ten streams, and report exact sample coverage."""
    try:
        auth = xtream_precheck(url)
    except HostRateLimited:
        return _rate_limited_report()
    if auth is False:
        return {
            "healthy": False, "reason_code": "xtream_auth_failed",
            "total_entries": None, "channels": None, "vod": None,
            "sampled_streams": 0, "sample_population": 0,
            "sample_passed": 0, "sample_failed": 0,
            "sample_inconclusive": 0, "sample_required": 0,
            "sample_population_complete": False,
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
        with _sem(_host_key(url)), _open(url, TIMEOUT * 2) as response:
            if "html" in response.headers.get("Content-Type", "").lower():
                return {
                    "healthy": False, "reason_code": "invalid_content",
                    "total_entries": None, "channels": None, "vod": None,
                    "sampled_streams": 0, "sample_population": 0,
                    "sample_passed": 0, "sample_failed": 0,
                    "sample_inconclusive": 0, "sample_required": 0,
                    "sample_population_complete": False,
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

                    # VOD entries are excluded from playback sampling. N below is
                    # the complete live/unclassified candidate population.
                    if category != "vod":
                        sampled_live += 1
                        if len(pool) < MAX_SAMPLE:
                            pool.append(stream_url)
                        elif (slot := random.randrange(sampled_live)) < MAX_SAMPLE:
                            pool[slot] = stream_url
                current_extinf = ""
    except HostRateLimited:
        return _rate_limited_report()
    except Exception:
        complete = False
        return {
            "healthy": False, "reason_code": "fetch_failed",
            "total_entries": None, "channels": None, "vod": None,
            "sampled_streams": 0, "sample_population": 0,
            "sample_passed": 0, "sample_failed": 0,
            "sample_inconclusive": 0, "sample_required": 0,
            "sample_population_complete": complete,
        }

    total_count = entries if complete else None
    classified_channels = live if complete and all_classified else None
    classified_vod = vod if complete and all_classified else None

    if entries == 0:
        return {
            "healthy": False, "reason_code": "scan_limited" if not complete else "empty_playlist",
            "total_entries": total_count, "channels": None, "vod": None,
            "sampled_streams": 0, "sample_population": 0,
            "sample_passed": 0, "sample_failed": 0,
            "sample_inconclusive": 0, "sample_required": 0,
            "sample_population_complete": complete,
        }
    if not pool:
        return {
            "healthy": False, "reason_code": "scan_limited" if not complete else "no_live_entries",
            "total_entries": total_count,
            "channels": classified_channels,
            "vod": classified_vod,
            "sampled_streams": 0, "sample_population": sampled_live,
            "sample_passed": 0, "sample_failed": 0,
            "sample_inconclusive": 0, "sample_required": 0,
            "sample_population_complete": complete,
        }

    try:
        sample = check_streams_report(pool, min_pass, probe)
    except Exception:
        return {
            "healthy": False, "reason_code": "probe_error",
            "total_entries": total_count, "channels": classified_channels,
            "vod": classified_vod, "sampled_streams": len(pool),
            "sample_population": sampled_live, "sample_passed": 0,
            "sample_failed": 0, "sample_inconclusive": len(pool),
            "sample_required": max(1, math.ceil(min_pass * len(pool))),
            "sample_population_complete": complete,
        }
    healthy = bool(sample["healthy"])
    inconclusive = bool(sample["inconclusive"])
    return {
        "healthy": healthy,
        "inconclusive": inconclusive,
        "reason_code": None if healthy else ("rate_limited" if inconclusive else "sample_failed"),
        "total_entries": total_count,
        "channels": classified_channels,
        "vod": classified_vod,
        "sampled_streams": sample["sampled_streams"],
        "sample_population": sampled_live,
        "sample_passed": sample["sample_passed"],
        "sample_failed": sample["sample_failed"],
        "sample_inconclusive": sample["sample_inconclusive"],
        "sample_required": sample["sample_required"],
        "sample_population_complete": complete,
    }

def playlist_ok(url: str, min_pass: float = 0.2, probe=probe_stream) -> bool:
    """Backward-compatible boolean interface."""
    return bool(playlist_report(url, min_pass, probe).get("healthy"))
