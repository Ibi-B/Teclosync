"""Pure, fail-closed tvg_logo backfill from public upstream logo indexes.

Only empty ``tvg_logo`` values are filled, and only with validated https URLs
that already exist upstream. Nothing is downloaded, mirrored or re-hosted, and
no other field is touched, so channel keys and stored identities never change.

Join order for each record:
1. Existing non-empty ``tvg_logo`` is kept as is.
2. Worldwide TV Logos, exact iptv-org ID (``X@Feed`` first, then ``X``), then
   the channel's ``parent`` chain. Only the default variant (``variant`` is
   null) on the Worldwide CDN is accepted.
3. iptv-org ``logos.json``, exact ``X@Feed`` then channel-level ``X``.
4. Only when ``tvg_id`` is empty and ``country`` is set: a unique normalized
   (name, country) match in iptv-org ``channels.json`` resolves to a channel ID
   that is then run through steps 2 and 3. Closed channels and collisions are
   skipped.
"""
import ipaddress
import math
import re
import unicodedata
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

WORLDWIDE_HOST = 'cdn.worldwide-tv.dev'
WORLDWIDE_BASE = 'https://cdn.worldwide-tv.dev/database/'
WORLDWIDE_PATH_PREFIX = '/database/'
FORMAT_RANK = {'PNG': 0, 'WEBP': 1, 'JPEG': 2}
FORMAT_ALIASES = {'JPG': 'JPEG'}
TARGET_WIDTH = 512
MAX_ASPECT_RATIO = 3.0
MAX_PARENT_DEPTH = 3
COUNTER_NAMES = (
    'records',
    'kept_existing',
    'filled',
    'filled_worldwide',
    'filled_iptv_org',
    'filled_by_name',
    'collisions_skipped',
    'no_match',
    'errors',
)

_SENSITIVE_QUERY_KEYS = {
    'token', 'accesstoken', 'apikey', 'auth', 'authorization', 'password',
    'passwd', 'secret', 'signature', 'sig', 'jwt', 'key', 'xamzcredential',
    'xamzsignature', 'xamzsecuritytoken', 'username', 'user', 'pass', 'pwd',
}
_PRIVATE_HOSTS = {'localhost', 'localhost.localdomain'}
_PRIVATE_SUFFIXES = (
    '.localhost', '.local', '.internal', '.lan', '.home', '.home.arpa',
    '.corp', '.intranet', '.private', '.example', '.invalid', '.test',
)


def _clean_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def is_safe_https_url(value):
    """Syntactic check only: https, public host, no credentials or secrets."""
    if not isinstance(value, str):
        return False
    candidate = value.strip()
    if not candidate:
        return False
    try:
        parsed = urlsplit(candidate)
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != 'https' or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    host = parsed.hostname.rstrip('.').lower()
    if host in _PRIVATE_HOSTS or host.endswith(_PRIVATE_SUFFIXES):
        return False
    try:
        address = ipaddress.ip_address(unquote(host))
    except ValueError:
        if '.' not in host:
            return False
    else:
        if not address.is_global:
            return False
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if re.sub(r'[^a-z0-9]', '', key.lower()) in _SENSITIVE_QUERY_KEYS:
            return False
    return True


def _is_worldwide_url(value):
    if not is_safe_https_url(value):
        return False
    parsed = urlsplit(value.strip())
    return (
        (parsed.hostname or '').lower() == WORLDWIDE_HOST
        and parsed.path.startswith(WORLDWIDE_PATH_PREFIX)
    )


def _worldwide_url(value):
    """Absolute CDN URL for a logos.json ``url`` (relative values join the CDN base)."""
    if not isinstance(value, str) or not value.strip():
        return None
    joined = urljoin(WORLDWIDE_BASE, value.strip())
    return joined if _is_worldwide_url(joined) else None


def normalize_name(value):
    if not isinstance(value, str):
        return ''
    decomposed = unicodedata.normalize('NFKD', value)
    stripped = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r'[^0-9a-z]+', '', stripped.casefold())


def parse_tvg_id(value):
    """Split ``Channel.cc@Feed`` into (channel, feed); feed is None if absent."""
    value = _clean_id(value)
    if not value:
        return None, None
    channel, separator, feed = value.partition('@')
    channel = channel.strip() or None
    feed = feed.strip() or None
    return (channel, feed if separator else None)


def _positive_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value)


class EnrichmentIndex:
    def __init__(self, ww_default, ww_parent, ww_current, ww_legacy, iptv_best, names):
        self.ww_default = ww_default
        self.ww_parent = ww_parent
        self.ww_current = ww_current
        self.ww_legacy = ww_legacy
        self.iptv_best = iptv_best
        self.names = names
        self.totals = dict.fromkeys(COUNTER_NAMES, 0)

    def summary(self):
        return {
            'worldwide_default_logos': len(self.ww_default),
            'worldwide_iptv_ids': len(self.ww_current) + len(self.ww_legacy),
            'iptv_org_logo_keys': len(self.iptv_best),
            'iptv_org_name_keys': len(self.names),
        }

    def _resolve_worldwide_channel(self, channel):
        seen = set()
        for _ in range(MAX_PARENT_DEPTH + 1):
            if channel is None or channel in seen:
                return None
            seen.add(channel)
            url = self.ww_default.get(channel)
            if url:
                return url
            channel = self.ww_parent.get(channel)
        return None

    def lookup_worldwide(self, iptv_id):
        """Return (url or None, ambiguous). Current IDs win over legacy ones."""
        ambiguous = False
        for table in (self.ww_current, self.ww_legacy):
            channels = table.get(iptv_id)
            if not channels:
                continue
            urls = {
                url
                for url in (self._resolve_worldwide_channel(c) for c in channels)
                if url
            }
            if len(urls) == 1:
                return next(iter(urls)), ambiguous
            if len(urls) > 1:
                return None, True
        return None, ambiguous

    def lookup_iptv_org(self, channel, feed):
        if feed:
            url = self.iptv_best.get((channel, feed))
            if url:
                return url
        return self.iptv_best.get((channel, None))


def build_index(worldwide_logos, worldwide_channels, iptv_logos, iptv_channels):
    """Build the lookup tables; raise ValueError if any upstream looks unusable."""
    for payload in (worldwide_logos, worldwide_channels, iptv_logos, iptv_channels):
        if not isinstance(payload, list) or not payload:
            raise ValueError('upstream_payload_unusable')

    ww_default, ww_parent, ww_current, ww_legacy = {}, {}, {}, {}
    for row in worldwide_logos:
        if not isinstance(row, dict):
            continue
        channel = _clean_id(row.get('channel'))
        if not channel:
            continue
        parent = _clean_id(row.get('parent'))
        if parent:
            ww_parent.setdefault(channel, parent)
        iptv = _clean_id(row.get('iptv'))
        if iptv:
            ww_current.setdefault(iptv, set()).add(channel)
        url = _worldwide_url(row.get('url')) if row.get('variant') is None else None
        if url:
            previous = ww_default.get(channel)
            if previous is None or url < previous:
                ww_default[channel] = url
    for row in worldwide_channels:
        if not isinstance(row, dict):
            continue
        channel = _clean_id(row.get('id'))
        if not channel:
            continue
        parent = _clean_id(row.get('parent'))
        if parent:
            ww_parent.setdefault(channel, parent)
        iptv = _clean_id(row.get('iptv'))
        if iptv:
            ww_current.setdefault(iptv, set()).add(channel)
        legacy_ids = row.get('iptv_ids')
        if isinstance(legacy_ids, list):
            for item in legacy_ids:
                item = _clean_id(item)
                if item and item != iptv:
                    ww_legacy.setdefault(item, set()).add(channel)

    best = {}
    for row in iptv_logos:
        if not isinstance(row, dict):
            continue
        channel = _clean_id(row.get('channel'))
        if not channel:
            continue
        feed = _clean_id(row.get('feed'))
        fmt = str(row.get('format') or '').strip().upper()
        fmt = FORMAT_ALIASES.get(fmt, fmt)
        if fmt not in FORMAT_RANK:
            continue
        url = row.get('url')
        if not is_safe_https_url(url):
            continue
        url = url.strip()
        width = _positive_number(row.get('width'))
        height = _positive_number(row.get('height'))
        if width is None or height is None:
            continue
        if max(width, height) / min(width, height) > MAX_ASPECT_RATIO:
            continue
        key = (
            0 if row.get('in_use') is True else 1,
            FORMAT_RANK[fmt],
            abs(width - TARGET_WIDTH),
            url,
        )
        current = best.get((channel, feed))
        if current is None or key < current[0]:
            best[(channel, feed)] = (key, url)
    iptv_best = {key: value[1] for key, value in best.items()}

    names = {}
    for row in iptv_channels:
        if not isinstance(row, dict) or row.get('closed'):
            continue
        channel = _clean_id(row.get('id'))
        name = normalize_name(row.get('name'))
        country = _clean_id(row.get('country'))
        if channel and name and country:
            names.setdefault((name, country.upper()), set()).add(channel)

    return EnrichmentIndex(ww_default, ww_parent, ww_current, ww_legacy, iptv_best, names)


def _enrich_one(record, index, stats):
    if not isinstance(record, dict):
        raise TypeError('record_not_dict')
    if str(record.get('tvg_logo') or '').strip():
        stats['kept_existing'] += 1
        return record

    by_name = False
    tvg_id = _clean_id(record.get('tvg_id'))
    if tvg_id:
        channel, feed = parse_tvg_id(tvg_id)
        if not channel:
            stats['no_match'] += 1
            return record
        ids_to_try = [tvg_id, channel] if feed else [channel]
    else:
        country = _clean_id(record.get('country'))
        name = normalize_name(record.get('name'))
        if not country or not name:
            stats['no_match'] += 1
            return record
        matches = index.names.get((name, country.upper()))
        if not matches:
            stats['no_match'] += 1
            return record
        if len(matches) > 1:
            stats['collisions_skipped'] += 1
            return record
        channel, feed, by_name = next(iter(matches)), None, True
        ids_to_try = [channel]

    ambiguous = False
    url, origin = None, None
    for iptv_id in ids_to_try:
        found, collided = index.lookup_worldwide(iptv_id)
        ambiguous = ambiguous or collided
        if found:
            url, origin = found, 'worldwide'
            break
    if url is None:
        found = index.lookup_iptv_org(channel, feed)
        if found:
            url, origin = found, 'iptv_org'
    if ambiguous:
        stats['collisions_skipped'] += 1
    if url is None:
        if not ambiguous:
            stats['no_match'] += 1
        return record
    stats['filled'] += 1
    stats['filled_worldwide' if origin == 'worldwide' else 'filled_iptv_org'] += 1
    if by_name:
        stats['filled_by_name'] += 1
    return {**record, 'tvg_logo': url}


def enrich_records(records, index):
    """Return (records, stats). Inputs are never mutated; failures leave records as is."""
    stats = dict.fromkeys(COUNTER_NAMES, 0)
    if index is None:
        return records, stats
    enriched = []
    for record in records:
        stats['records'] += 1
        try:
            enriched.append(_enrich_one(record, index, stats))
        except Exception:
            stats['errors'] += 1
            enriched.append(record)
    for key, value in stats.items():
        index.totals[key] += value
    return enriched, stats
