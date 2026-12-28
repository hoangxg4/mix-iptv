#!/usr/bin/env python3
"""IPTV Playlist Generator - Async version with config and caching."""
import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import gzip
import xml.etree.ElementTree as ET
import aiohttp
import aiohttp.client_exceptions
from urllib.parse import urlparse, urljoin
from datetime import datetime, timedelta, timezone
import unicodedata
from aiohttp_socks import ProxyConnector
from cache import Cache
from config import DEFAULT_CONFIG, load_config, GROUP_PRIORITY, GROUP_FALLBACK_PRIORITY, SPAM_KEYWORDS
from config import GROUP_KEYWORDS, GROUP_JUNK, COUNTRY_TOKENS, VN_BRAND_QUALIFIERS, fold_text
from config import RE_SPECIAL_CHARS
from config import RE_QUALITY_TOKENS, RE_MARKER_TOKENS, RE_PAREN_TAG
from config import RE_COUNTRY_PREFIX, RE_SEGMENT_SPLIT, RE_SEGMENT_JUNK
from config import RE_BRAND_NUM, RE_KPLUS, RE_KPLUS_NUM, RE_DUP_TOKEN, RE_HAS_LETTER
from config import RE_INTL
from config import RE_TVG_ID, RE_TVG_LOGO, RE_GROUP_TITLE, RE_TVG_URL, RE_NAT_KEY
from epg import parse_xmltv_datetime, programme_in_window, dedup_programmes
from health import HealthStore, classify_status, FATAL_STATUSES, BLOCKED_STATUSES
from m3u_parse import first_unquoted_comma, parse_m3u, parse_stream_url
from output import generate_channels_json, write_m3u_playlist, write_stats_json
from providers import (
    StalkerPortal, date_stamp, fetch_xtream, parse_provider_line, provider_label,
    split_die_marker, stalker_stream_url, xtream_stream_url,
)

try:
    from aiohttp.resolver import AsyncResolver as _AsyncResolver
except ImportError:
    _AsyncResolver = None

# Logging configuration
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logging.getLogger('asyncio').setLevel(logging.CRITICAL)
logger = logging.getLogger(__name__)

# HTTP statuses that mean the stream/EPG is dead — a proxy cannot rescue them.
_FATAL_HTTP_STATUSES = tuple(sorted(FATAL_STATUSES))
_HLS_CONTENT_TYPES = frozenset({
    'application/vnd.apple.mpegurl', 'application/x-mpegurl',
    'audio/mpegurl', 'audio/x-mpegurl',
})
_HLS_CHECK_TIMEOUT = 10
_HLS_SLOW_TIMEOUT = 25
_AMBIGUOUS_DIE_RUNS = 3
_SLOW_PASS_PER_HOST = 3
_MAX_SLOW_RETRIES = 64
_WEB_PAGE_PATHS = ('/channel/', '/watch/', '/video/', '/page/')


def _is_ambiguous_keepable(url):
    """Only timed-out stream-like URLs survive an ambiguous network failure."""
    parsed = urlparse(url)
    path = parsed.path.lower()
    if path.endswith(('.html', '.htm', '.xhtml')):
        return False
    if any(marker in path for marker in _WEB_PAGE_PATHS):
        return False
    if path.endswith('/') and not parsed.query:
        return False
    return path.endswith(('.m3u8', '.mpd', '.smil', '.ts', '.m3u')) or bool(parsed.query)


def _classify_payload(content_type, chunk):
    """Classify a response sample so HTML/JSON pages never pass as streams."""
    ct = (content_type or '').split(';', 1)[0].strip().lower()
    head = (chunk or b'').lstrip()[:512].lower()
    if (ct.startswith('text/html') or ct == 'application/xhtml+xml'
            or head.startswith(b'<!doctype html') or b'<html' in head[:128]
            or b'<head' in head[:128]):
        return 'html'
    if ct in _HLS_CONTENT_TYPES or head.startswith(b'#extm3u') or head.startswith(b'#ext-x-'):
        return 'hls'
    if (ct in ('application/json', 'text/json') or ct.endswith('+json')
            or head.startswith(b'{') or head.startswith(b'[')):
        return 'json'
    if ct == 'application/dash+xml' or b'<mpd' in head[:256]:
        return 'dash'
    return 'stream'


def _attr(value):
    return str(value or '').replace('"', "'").replace('\n', ' ').strip()

# Connection errors that a proxy retry cannot fix (DNS failure). Empty tuple on
# aiohttp builds without ClientConnectorDNSError, in which case the generic
# ClientConnectorError branch below handles it.
_FATAL_CONNECTOR_ERRORS = tuple(
    cls for cls in (getattr(aiohttp, 'ClientConnectorDNSError', None),) if cls is not None
)


# ---------------------------------------------------------------------------
# M3U Builder
# ---------------------------------------------------------------------------

class _ProxiedSession:
    def __init__(self, session, proxy_url):
        self._session = session
        self._proxy_url = proxy_url

    @property
    def closed(self):
        return self._session.closed

    @property
    def connector(self):
        return self._session.connector

    def get(self, *args, **kwargs):
        kwargs.setdefault('proxy', self._proxy_url)
        return self._session.get(*args, **kwargs)

    def head(self, *args, **kwargs):
        kwargs.setdefault('proxy', self._proxy_url)
        return self._session.head(*args, **kwargs)

    async def close(self):
        await self._session.close()


class M3UBuilder:
    """Builds merged M3U playlist from multiple sources with EPG mapping."""

    def __init__(self, config=None):
        self.config = config or load_config()
        g = self.config['general']
        self.source_file = g['source_file']
        self.xtream_source_file = g.get('xtream_source_file', 'xtream_sources.txt')
        self.stalker_source_file = g.get('stalker_source_file', 'stalker_sources.txt')
        self.epg_source_file = g.get('epg_source_file', 'epg_sources.txt')
        self.output_file = g['output_file']
        self.output_epg = g['output_epg']
        self.output_channels = g.get('output_channels', 'channels.json')
        self.output_stats = g.get('output_stats', 'docs/stats.json')
        self.timeout = g['timeout']
        self.stream_timeout = g['stream_timeout']
        self.max_workers = g['max_workers']
        self.spam_keywords = g['spam_keywords']
        self.epg_base_url = g.get('epg_base_url', 'https://github.com/hoangxg4/mix-iptv/releases/latest/download')
        self.epg_trim_days = g.get('epg_trim_days', 7)
        self.die_cleanup_days = max(0, int(g.get('die_cleanup_days', 30) or 0))
        self._die_dates = {}

        c = self.config['cache']
        self.health = HealthStore(os.path.join(c['dir'], 'health.json'))
        self.cache = Cache(cache_dir=c['dir'], default_ttl=c['epg_ttl'])
        self.cache_enabled = c['enabled']
        self.timeout_streak_path = os.path.join(
            os.path.dirname(self.output_stats) or '.', 'timeout_streaks.json'
        )
        self.timeout_streaks = {}

        p = self.config.get('proxy', {})
        self.proxy_enabled = p.get('enabled', False)
        self.proxy_socks5 = p.get('socks5', '')
        self.proxy_http = p.get('http', '') or p.get('http_proxy', '')
        self._proxy_session = None
        self._epg_fatal = set()
        self._epg_parse_sem = None

        self.epg_urls = set()
        self.unique_links = {}
        self.epg_id_map = {}
        self.xml_name_mapping = {}
        self.epg_xml_roots = []
        self.epg_entries = []
        self.final_used_ids = set()
        self.source_status = {}
        self.final_playlist = []

        # Async HTTP session (initialized in async context)
        self._session = None

    @property
    def proxy_url(self):
        return self.proxy_socks5 or self.proxy_http

    def _connector_kwargs(self):
        """Shared TCPConnector kwargs: async DNS + pool sized for max_workers.

        aiohttp's default ThreadedResolver runs getaddrinfo in the default
        executor (8 threads on a 4-vCPU runner), which saturates under 384
        concurrent checks. AsyncResolver resolves on the event loop instead.
        """
        kwargs = dict(
            limit=max(128, self.max_workers * 2),
            limit_per_host=max(32, self.max_workers // 4),
            ttl_dns_cache=300,
            keepalive_timeout=30,
            force_close=False,
            enable_cleanup_closed=True,
        )
        if _AsyncResolver is not None:
            kwargs['resolver'] = _AsyncResolver()
        return kwargs

    async def _get_session(self):
        """Get or create the aiohttp session."""
        if self._session is None or self._session.closed:
            connector = aiohttp.TCPConnector(**self._connector_kwargs())
            timeout = aiohttp.ClientTimeout(
                total=self.timeout,
                sock_connect=min(5, self.timeout),
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                headers={'User-Agent': 'Mozilla/5.0'},
            )
        return self._session

    def _load_timeout_streaks(self):
        """Load consecutive ambiguous-timeout counts persisted across CI runs."""
        try:
            with open(self.timeout_streak_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.timeout_streaks = {
                    str(u): int(n) for u, n in data.items() if int(n) > 0
                }
        except (OSError, ValueError, TypeError):
            self.timeout_streaks = {}

    def _save_timeout_streaks(self):
        parent = os.path.dirname(self.timeout_streak_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f'{self.timeout_streak_path}.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.timeout_streaks, f, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp, self.timeout_streak_path)

    def _clear_timeout_streak(self, url):
        if url in self.timeout_streaks:
            del self.timeout_streaks[url]

    async def _get_proxy_session(self):
        """Get or create a session routed through the configured SOCKS5 or HTTP proxy.

        Used for link checking geo-blocked streams. Falls back to direct
        connection if proxy is not configured or fails.
        """
        if not self.proxy_enabled or not self.proxy_url:
            return await self._get_session()
        if self._proxy_session is None or self._proxy_session.closed:
            try:
                timeout = aiohttp.ClientTimeout(total=self.stream_timeout)
                headers = {'User-Agent': 'Mozilla/5.0'}
                if urlparse(self.proxy_url).scheme.lower() == 'http':
                    connector = aiohttp.TCPConnector(**self._connector_kwargs())
                    session = aiohttp.ClientSession(
                        connector=connector,
                        timeout=timeout,
                        headers=headers,
                    )
                    self._proxy_session = _ProxiedSession(session, self.proxy_url)
                else:
                    connector = ProxyConnector.from_url(
                        self.proxy_url, **self._connector_kwargs()
                    )
                    self._proxy_session = aiohttp.ClientSession(
                        connector=connector,
                        timeout=timeout,
                        headers=headers,
                    )
            except Exception:
                logger.warning("Failed to create proxy session, falling back to direct")
                return await self._get_session()
        return self._proxy_session

    async def close(self):
        """Close both HTTP sessions.

        Best effort: aiohttp can raise AttributeError while aborting SSL
        transports that the loop already tore down, which used to make the
        whole run exit non-zero *after* a successful build.
        """
        for attr in ('_proxy_session', '_session'):
            session = getattr(self, attr, None)
            if session is None:
                continue
            connector = getattr(session, 'connector', None)
            try:
                if not session.closed:
                    await session.close()
            except Exception:
                pass
            try:
                if connector is not None and not getattr(connector, 'closed', True):
                    await connector.close()
            except Exception:
                pass
            setattr(self, attr, None)

    # -----------------------------------------------------------------------
    # PRESERVED METHODS (unchanged logic)
    # -----------------------------------------------------------------------

    def normalize_channel_name(self, name: str) -> str:
        """Reduce a raw EXTINF title to a stable, comparable channel name.

        Cleaning only removes noise (resolution, source markers, country
        prefixes, duplicated brand tokens). Brand tokens are never stripped:
        'VTC 3' must become 'VTC3', not '3'. A name with no letters at all
        (pure ids, mojibake residue) normalizes to '' and is dropped upstream.
        """
        # Normalize Unicode (NFC) so decomposed characters like Ô+̣→Ộ merge correctly
        name = unicodedata.normalize('NFC', name or '')
        name = name.replace('\u00a0', ' ').replace('VIET NAM', 'VIETNAM')
        name = self._pick_name_segment(name)
        name = RE_COUNTRY_PREFIX.sub('', name)
        name = RE_PAREN_TAG.sub(self._paren_tag_repl, name)
        name = re.sub(r'\s+[\-\u2013\u2014]\s+', ' ', name)   # 'VTV1 - HD'
        name = RE_QUALITY_TOKENS.sub(' ', name)
        name = RE_MARKER_TOKENS.sub(' ', name)
        name = RE_KPLUS.sub('K+ ', name)
        name = RE_KPLUS_NUM.sub(lambda m: f'K+{int(m.group(1))}', name)
        name = RE_BRAND_NUM.sub(lambda m: f'{m.group(1)}{int(m.group(2))}', name)
        # Strip source-identifier suffixes so channels from different providers merge
        for suffix in ('vtvgo', 'tv360', 'orig', 'channel'):
            name = re.sub(rf'(?i)\s+{suffix}$', '', name)
        name = RE_SPECIAL_CHARS.sub('', name)
        name = ' '.join(name.split())
        # Collapse a duplicated brand token: 'VTV1 VTV1' -> 'VTV1'
        previous = None
        while previous != name:
            previous = name
            name = RE_DUP_TOKEN.sub(r'\1', name)
        cleaned = name.strip(' -_.').upper()
        if cleaned.startswith('VVTV'):
            cleaned = 'VTV' + cleaned[4:]
        if not RE_HAS_LETTER.search(cleaned):
            return ''
        return cleaned

    def _pick_name_segment(self, raw: str) -> str:
        """Choose the real channel name out of 'UK| BT BOX OFFICE HD' style titles.

        Some sources prefix a flag/country segment; keeping the first segment
        used to turn 150+ foreign channels into a channel literally named 'UK'.
        """
        best, best_score = '', -1
        for segment in RE_SEGMENT_SPLIT.split(raw):
            candidate = segment.strip()
            if not candidate:
                continue
            scored = RE_QUALITY_TOKENS.sub(' ', candidate).strip()
            if not RE_HAS_LETTER.search(scored):
                continue
            folded = scored.lower()
            if RE_SEGMENT_JUNK.match(scored) and not any(b in folded for b in ('vtv', 'htv', 'k+')):
                continue
            score = len(scored)
            if score > best_score:
                best, best_score = candidate, score
        return best or raw.strip()

    def _paren_tag_repl(self, match) -> str:
        """Drop '(1080p)'/'(backup)', keep '(Bangladesh)' as part of the name."""
        inner = match.group(1).strip()
        if not inner:
            return ' '
        if RE_QUALITY_TOKENS.search(' ' + inner + ' ') or RE_MARKER_TOKENS.search(inner):
            return ' '
        return ' ' + inner + ' '

    def smart_grouping(self, raw_group: str, clean_name: str, flags: dict = None) -> str:
        """Map a channel onto one of the canonical groups in GROUP_PRIORITY."""
        flat = fold_text(clean_name)
        group_flat = fold_text(raw_group)

        # Vietnam Today goes to VTV group (cuối danh sách)
        if re.search(r'\bviet\s*nam\s*today\b', flat):
            if flags is not None:
                flags['_vietnam_today'] = True
            return 'VTV'

        # --- Vietnamese brands (by channel name) ---
        # Brands are matched at the START of the name: "HTV1 HOUSTON TELEVISION"
        # and "VTV VALLE DE ACONCAGUA" are foreign channels, not HTV/VTV.
        if re.search(r'\bvtvcab\d*\b|\bcab\b', flat) or re.match(
                r'on\s+(vtv|htv|vtc|sports?|golf|movie|phim|the thao|tin tuc|kids|music|discovery|bong da)',
                flat):
            return 'VTVCAB / ON'
        if 'prime' in flat and re.match(r'^vtv\s*\d*', flat):
            return 'VTVPRIME'
        brand = re.match(r'^(vtv|htv|vtc|sctv|k\+)\s*\d*', flat)
        if brand:
            # ... but only when the name is essentially just the brand:
            # "VTV5 TÂY NGUYÊN" is VTV, "VTV VALLE DE ACONCAGUA" is not.
            remainder = flat[brand.end():].split()
            if len(remainder) <= 1 or ' '.join(remainder) in VN_BRAND_QUALIFIERS:
                return {'vtv': 'VTV', 'htv': 'HTV', 'vtc': 'VTC',
                        'sctv': 'SCTV', 'k+': 'K+'}[brand.group(1)]

        # --- Topic groups (by channel name) ---
        topic = self._topic_group(clean_name)
        if topic:
            return topic

        if RE_INTL.search(flat):
            return 'Quốc Tế'
        if re.search(r'\b(dia phuong|tinh|local|province)\b', flat) \
                or re.search(r'\b(dia phuong|tinh|local|province)\b', group_flat):
            return 'Địa Phương'

        # --- Fallback: canonicalize the source group-title ---
        canonical = self._group_from_raw(raw_group)
        if canonical != 'Khác':
            return canonical
        return self._preserve_raw_group(raw_group)

    def _preserve_raw_group(self, raw_group: str) -> str:
        """Keep the original group-title when no canonical group matches."""
        folded = fold_text(raw_group)
        if not folded or folded in GROUP_JUNK:
            return 'Khác'
        cleaned = RE_QUALITY_TOKENS.sub(' ', raw_group)
        cleaned = RE_PAREN_TAG.sub(' ', cleaned)
        cleaned = re.sub(r'[\[\(\{]\s*[\]\)\}]', ' ', cleaned)
        cleaned = ' '.join(cleaned.split()).strip(' -_|;:,')
        if not cleaned or fold_text(cleaned) in GROUP_JUNK:
            return 'Khác'
        return cleaned[:60].upper()

    def _source_group(self, raw_group: str) -> str:
        """Keep the source list's group-title verbatim (whitespace collapsed)."""
        cleaned = ' '.join((raw_group or '').split())
        if not cleaned or fold_text(cleaned) in GROUP_JUNK:
            return 'Khác'
        return cleaned[:120]

    def _topic_group(self, text: str):
        """Return the canonical topic group matching this text, or None."""
        flat = fold_text(text)
        if not flat:
            return None
        padded = f' {flat} '
        for canonical, keywords in GROUP_KEYWORDS.items():
            for keyword in keywords:
                if f' {keyword} ' in padded:
                    return canonical
        return None

    def _group_from_raw(self, raw_group: str) -> str:
        """Canonicalize an arbitrary source group-title; unknown -> 'Khác'."""
        folded = fold_text(raw_group)
        if not folded:
            return 'Khác'
        # Quality/state noise is not a category: 'India [Sd]' -> 'India'
        folded = RE_QUALITY_TOKENS.sub(' ', folded)
        folded = re.sub(r'\b(sd|hd|fhd|4k|uhd|channels?|tv|tv)\b', ' ', folded)
        folded = ' '.join(folded.split())
        if not folded or folded in GROUP_JUNK:
            return 'Khác'
        if re.search(r'\b(dia phuong|tinh|local|province|regional)\b', folded):
            return 'Địa Phương'
        topic = self._topic_group(raw_group)
        if topic:
            return topic
        if re.search(r'\b(quoc te|international|world|global|foreign)\b', folded):
            return 'Quốc Tế'
        tokens = folded.split()
        if folded in COUNTRY_TOKENS:
            return 'Quốc Tế'
        if tokens and all(t in COUNTRY_TOKENS for t in tokens):
            return 'Quốc Tế'
        if len(tokens) <= 3 and any(t in COUNTRY_TOKENS for t in tokens):
            return 'Quốc Tế'
        return 'Khác'

    def get_sort_key(self, channel):
        group = channel['group'].upper()
        group_order = fold_text(group)
        name = channel['name']
        # Vietnam Today always sorts last within its group
        if channel.get('_vietnam_today'):
            has_number = 2
        # Channels with numbers (e.g. VTV1, HTV2) sort before non-numbered
        elif any(c.isdigit() for c in name):
            has_number = 0
        else:
            has_number = 1
        nat_key = [int(c) if c.isdigit() else c.lower() for c in RE_NAT_KEY.split(name)]
        return (group_order, group, has_number, nat_key)

    def parse_url_headers(self, url: str):
        headers = {'User-Agent': 'Mozilla/5.0'}
        clean_url, pipe_headers = parse_stream_url(url)
        headers.update(pipe_headers)
        return clean_url, headers

    def get_best_id_match(self, clean_name, orig_id):
        orig_id_lower = orig_id.lower() if orig_id else ""
        cname_lower = clean_name.lower()

        for brand in ['vtv', 'htv', 'vtc', 'sctv']:
            if brand in cname_lower and brand not in orig_id_lower:
                orig_id_lower = ""
                break

        # TẦNG 1: Khớp ID gốc chuẩn trực tiếp trong EPG
        if orig_id_lower and orig_id_lower in self.epg_id_map:
            return self.epg_id_map[orig_id_lower]

        # Helper: tìm brand (vtv/htv/vtc/...) trong tên kênh
        cname_brand = None
        for b in ['vtv', 'htv', 'vtc', 'sctv', 'k+']:
            if b in cname_lower:
                cname_brand = b
                break

        # TẦNG 2: Khớp chính xác 100% theo tên đã chuẩn hóa
        numeric_fallback = None
        text_fallback = None
        if clean_name in self.xml_name_mapping:
            ch_id = self.xml_name_mapping[clean_name]
            if not ch_id.isdigit():
                # Ưu tiên ID có chứa brand (vtv1hd > TV1 cho kênh VTV)
                if cname_brand and cname_brand in ch_id.lower():
                    return ch_id
                text_fallback = ch_id  # Non-numeric, sai brand → fallback
            else:
                numeric_fallback = ch_id

        # TẦNG 3: Dò tìm Fuzzy theo ID chứa tên kênh
        if any(b in cname_lower for b in ['vtv', 'htv', 'vtc', 'sctv', 'k+']):
            for epg_id_low, actual_id in self.epg_id_map.items():
                if (epg_id_low == cname_lower
                        or epg_id_low.startswith(cname_lower + ".")
                        or epg_id_low == cname_lower + "hd"
                        or epg_id_low == cname_lower + "_hd"):
                    return actual_id
            for x_name, ch_id in self.xml_name_mapping.items():
                if cname_lower in x_name.lower() or x_name.lower() in cname_lower:
                    if not ch_id.isdigit():
                        if cname_brand and cname_brand in ch_id.lower():
                            return ch_id
                        if text_fallback is None:
                            text_fallback = ch_id

        # Fallback: ưu tiên text (dù sai brand), cuối cùng numeric
        if text_fallback:
            return text_fallback
        if numeric_fallback:
            return numeric_fallback
        return ""

    # -----------------------------------------------------------------------
    # CHANNEL PROCESSING (unchanged logic, no I/O)
    # -----------------------------------------------------------------------

    def add_channel(self, extinf: str, url: str, raw_group: str, extra_tags: list,
                    headers=None):
        comma = first_unquoted_comma(extinf)
        raw_name = extinf[comma + 1:].strip() if comma >= 0 else ''
        # Skip channels whose name looks like a URL (garbage data from malformed sources)
        if re.match(r'^https?://', raw_name, re.IGNORECASE):
            return
        clean_name = self.normalize_channel_name(raw_name)
        # Skip garbage: too short, too long (>40 chars = junk with embedded ads), or spam
        if len(clean_name) < 2 or len(clean_name) > 40 or any(spam in clean_name.lower() for spam in self.spam_keywords):
            return

        id_match = RE_TVG_ID.search(extinf)
        logo_match = RE_TVG_LOGO.search(extinf)
        found_id = id_match.group(1).strip() if id_match else ""
        found_logo = logo_match.group(1).strip() if logo_match else ""

        if url not in self.unique_links:
            flags = {}
            if self.config.get('general', {}).get('canonical_grouping', False):
                group = self.smart_grouping(raw_group, clean_name, flags)
            else:
                group = self._source_group(raw_group)
            self.unique_links[url] = {
                'url': url,
                'name': clean_name,
                'group': group,
                'tvg_id': found_id,
                'tvg_logo': found_logo,
                'extra_tags': extra_tags,
                'headers': dict(headers or {}),
                **flags,
            }

    # -----------------------------------------------------------------------
    # ASYNC I/O OPERATIONS
    # -----------------------------------------------------------------------

    @staticmethod
    def _looks_like_playlist(text):
        """Reject HTML/empty/error bodies while keeping HTML pages with embedded M3U."""
        if not text or not text.strip():
            return False
        lower = text.lower()
        if '#extinf' in lower:
            return True
        head = text.lstrip()[:256].lower()
        if head.startswith('<') or head.startswith('<!doctype'):
            return False
        if head.startswith('{'):
            try:
                data = json.loads(text)
                return isinstance(data, dict) and bool(data.get('channels'))
            except (ValueError, TypeError):
                return False
        return False

    async def _fetch_source_once(self, clean_url, headers, use_proxy=False):
        session = await self._get_proxy_session() if use_proxy else await self._get_session()
        cache_key = self.cache.make_content_hash_key(clean_url)
        if not use_proxy and self.cache_enabled:
            cached = await self.cache.get(cache_key)
            if cached is not None:
                body = cached.get('body')
                if isinstance(body, str) and self._looks_like_playlist(body):
                    return body
                await self.cache.delete(cache_key)

        async with session.get(clean_url, headers=headers,
                               timeout=aiohttp.ClientTimeout(total=self.timeout)) as res:
            if res.status >= 400:
                return None
            if hasattr(res, 'read'):
                raw = await res.read()
                charset = getattr(res, 'charset', None) or 'utf-8'
                try:
                    text = raw.decode(charset, errors='replace')
                except (LookupError, UnicodeError):
                    text = raw.decode('utf-8', errors='replace')
            else:
                text = await res.text()
            if not self._looks_like_playlist(text):
                return None
            if self.cache_enabled and not use_proxy:
                source_ttl = self.config['cache'].get('source_ttl', 300)
                await self.cache.set(cache_key, {'body': text}, ttl=source_ttl)
            return text

    async def _mark_source_failure(self, url):
        key = 'srcfail:' + url
        rec = await self.cache.get(key) if self.cache_enabled else None
        count = int((rec or {}).get('count', 0)) + 1
        if self.cache_enabled:
            await self.cache.set(key, {'count': count}, ttl=7 * 86400)
            await self.cache.delete('srcok:' + url)
        if count >= 2:
            self.source_status[url] = False

    async def _clear_source_failure(self, url):
        key = 'srcok:' + url
        rec = await self.cache.get(key) if self.cache_enabled else None
        count = int((rec or {}).get('count', 0)) + 1
        if self.cache_enabled:
            await self.cache.set(key, {'count': count}, ttl=7 * 86400)
        if count >= 2:
            if self.cache_enabled:
                await self.cache.delete('srcfail:' + url)
                await self.cache.delete(key)
            self.source_status[url] = True

    async def process_source(self, url, semaphore):
        """Fetch and parse a source M3U playlist asynchronously."""
        async with semaphore:
            clean_url, headers = self.parse_url_headers(url)
            text = None
            try:
                text = await self._fetch_source_once(clean_url, headers, use_proxy=False)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if self.proxy_enabled and self.proxy_url:
                    logger.warning("Nguồn %s lỗi trực tiếp (%s), thử qua proxy",
                                   url, type(exc).__name__)
                    try:
                        text = await self._fetch_source_once(clean_url, headers, use_proxy=True)
                    except Exception:
                        pass
            except Exception:
                pass

            if text is None:
                await self._mark_source_failure(url)
                return
            await self._clear_source_failure(url)

            try:
                if text.strip().startswith('{'):
                    data = json.loads(text)
                    if isinstance(data, dict) and 'channels' in data:
                        await self._process_json_source(data, url)
                        return
                entries, epg_urls = await asyncio.to_thread(parse_m3u, text)
                self.epg_urls.update(epg_urls)
                for entry in entries:
                    self.add_channel(entry['extinf'], entry['url'], entry['group'],
                                     entry['extra_tags'], entry['headers'])
            except Exception:
                logger.exception("Lỗi parse nguồn %s", url)

    async def _process_json_source(self, data, url):
        """Parse a JSON source in freem3u.xyz format.

        Expected structure:
        {
            "epgList": ["https://..."],
            "channels": [
                {
                    "id": "vtv1",
                    "title": "VTV1",
                    "tvgId": "vtv1hd.VN",
                    "urls": [{"url": "https://..."}, ...],
                    "thumbnail": "https://...",
                    "group": ["VTV", "Tin Tức"],
                    "channelIndex": 1
                }
            ]
        }
        """
        # Extract EPG URLs from this source
        for epg_url in data.get('epgList', []):
            if isinstance(epg_url, str) and epg_url.strip():
                self.epg_urls.add(epg_url.strip())

        import json as _json  # already imported at top

        for ch in data.get('channels', []):
            title = (ch.get('title') or '').strip()
            if not title:
                continue
            tvg_id = ch.get('tvgId') or ''
            tvg_logo = ch.get('thumbnail') or ''
            groups = ch.get('group', [])
            if isinstance(groups, list) and groups:
                raw_group = str(groups[0])
            elif isinstance(groups, str):
                raw_group = groups
            else:
                raw_group = ''

            for u in ch.get('urls', []):
                if not isinstance(u, dict):
                    continue
                stream_url = (u.get('url') or '').strip()
                if not stream_url.startswith('http'):
                    continue
                # Only keep direct stream URLs (.m3u8, .mpd, .ts)
                # Filter out: webview (shaka.html), JSON API, parser/flow URLs
                parsed = urlparse(stream_url)
                path = parsed.path.lower()
                if not (path.endswith('.m3u8') or path.endswith('.mpd') or path.endswith('.ts')):
                    continue

                extinf = (
                    f'#EXTINF:-1 tvg-id="{tvg_id}" '
                    f'tvg-logo="{tvg_logo}" '
                    f'group-title="{raw_group}",{title}'
                )
                self.add_channel(extinf, stream_url, raw_group, extra_tags=[])

    def _add_provider_channel(self, name, url, raw_group, tvg_id='', logo=''):
        if not name or not url.startswith(('http://', 'https://')):
            return
        extinf = (
            f'#EXTINF:-1 tvg-id="{_attr(tvg_id)}" '
            f'tvg-logo="{_attr(logo)}" '
            f'group-title="{_attr(raw_group)}",{_attr(name)}'
        )
        self.add_channel(extinf, url, raw_group or '', [])

    async def _fetch_provider(self, info, session):
        """Fetch a provider catalogue; return (channel rows, optional EPG URL)."""
        if info['kind'] == 'xtream':
            cats, streams, epg_url = await fetch_xtream(session, info, timeout=self.timeout)
            cat_names = {
                str(c.get('category_id')): _attr(c.get('category_name'))
                for c in cats if isinstance(c, dict)
            }
            rows = []
            for ch in streams:
                if not isinstance(ch, dict):
                    continue
                url = xtream_stream_url(info['base'], info['user'], info['password'], ch)
                gid = str(ch.get('category_id') or '')
                rows.append((
                    _attr(ch.get('name')), url, cat_names.get(gid, gid),
                    _attr(ch.get('epg_channel_id')), _attr(ch.get('stream_icon')),
                ))
            return rows, epg_url

        portal = StalkerPortal(info['portal'], info['mac'], timeout=max(self.timeout, 20))
        genres, channels = await portal.fetch_channels(session)
        rows = []
        for ch in channels:
            if not isinstance(ch, dict):
                continue
            url = stalker_stream_url(ch, info['portal'])
            gid = str(ch.get('tv_genre_id') or '')
            rows.append((
                _attr(ch.get('name')), url, genres.get(gid, gid),
                _attr(ch.get('xmltv_id')), _attr(ch.get('logo')),
            ))
        return rows, None

    def _die_cutoff(self):
        if self.die_cleanup_days <= 0:
            return None
        return date_stamp() - timedelta(days=self.die_cleanup_days)

    def _is_expired_die(self, died_on, has_die):
        cutoff = self._die_cutoff()
        return bool(has_die and cutoff is not None and
                    (died_on or date_stamp()) <= cutoff)

    def _track_die(self, key, died_on, has_die):
        if has_die:
            self._die_dates.setdefault(key, died_on or date_stamp())
            self.source_status[key] = False

    def _status_suffix(self, key):
        if self.source_status.get(key, True):
            if key in self._die_dates:
                del self._die_dates[key]
            return ''
        died_on = self._die_dates.setdefault(key, date_stamp())
        return f" [DIE {died_on.isoformat()}]"

    def _read_sources_file(self):
        """Read IPTV M3U sources, dropping [DIE] lines older than N days."""
        if not self.source_file or not os.path.exists(self.source_file):
            return [], 0
        with open(self.source_file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        unique_urls = []
        pruned = 0
        for line in lines:
            line = line.strip()
            if not line:
                continue
            clean, died_on, has_die = split_die_marker(line)
            if not clean.startswith('http'):
                continue
            if self._is_expired_die(died_on, has_die):
                pruned += 1
                continue
            self._track_die(clean, died_on, has_die)
            if clean not in unique_urls:
                unique_urls.append(clean)
        return unique_urls, pruned

    def _write_sources_file(self, unique_urls):
        with open(self.source_file, 'w', encoding='utf-8') as f:
            for url in unique_urls:
                f.write(f"{url}{self._status_suffix(url)}\n")

    def _read_provider_entries(self, path, expected):
        """Read a dedicated Xtream/Stalker source file, keeping its comments."""
        if not path or not os.path.exists(path):
            return [], {}, 0
        with open(path, 'r', encoding='utf-8') as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        kept = []
        entries = {}
        pruned = 0
        for ln in lines:
            if ln.startswith('#'):
                kept.append(ln)
                continue
            clean, died_on, has_die = split_die_marker(ln)
            if self._is_expired_die(died_on, has_die):
                pruned += 1
                continue
            self._track_die(clean, died_on, has_die)
            kept.append(clean)
            info = parse_provider_line(clean, expected)
            if info is not None:
                entries[clean] = info
            else:
                other = parse_provider_line(clean)
                if other is not None:
                    logger.warning("Bỏ qua %s trong %s (cần %s)", provider_label(other), path, expected)
        return kept, entries, pruned

    def _write_provider_entries(self, path, lines, entries):
        if not path or not lines:
            return
        with open(path, 'w', encoding='utf-8') as f:
            for ln in lines:
                if ln in entries:
                    f.write(f"{ln}{self._status_suffix(ln)}\n")
                else:
                    f.write(f"{ln}\n")

    async def process_provider(self, line, semaphore):
        """Load channels from an Xtream Codes or Stalker Portal provider entry."""
        info = parse_provider_line(line)
        if info is None:
            return
        async with semaphore:
            label = provider_label(info)
            try:
                try:
                    rows, epg_url = await self._fetch_provider(info, await self._get_session())
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                    if not (self.proxy_enabled and self.proxy_url):
                        raise
                    logger.warning("%s lỗi trực tiếp (%s), thử qua proxy", label, type(exc).__name__)
                    rows, epg_url = await self._fetch_provider(
                        info, await self._get_proxy_session())
                for name, url, raw_group, tvg_id, logo in rows:
                    self._add_provider_channel(name, url, raw_group, tvg_id, logo)
                if epg_url:
                    self.epg_urls.add(epg_url)
                await self._clear_source_failure(line)
                logger.info("Provider %s: %d kênh live", label, len(rows))
            except Exception:
                await self._mark_source_failure(line)
                logger.warning("Provider không khả dụng: %s", label)

    async def _deep_check_segment(self, session, seg_url, headers):
        """HEAD a segment URL — returns False if 404/502/521 (dead segment)."""
        try:
            async with session.head(seg_url,
                                    timeout=aiohttp.ClientTimeout(total=1.5),
                                    headers=headers) as hresp:
                return hresp.status not in _FATAL_HTTP_STATUSES
        except Exception:
            return True  # Network error on HEAD is non-fatal

    async def _deep_check_variant(self, session, var_url, headers, seg_headers):
        """Fetch a variant playlist and HEAD its first segment.

        Returns False if variant itself is 404/502/521.
        """
        try:
            async with session.get(var_url,
                                    timeout=aiohttp.ClientTimeout(total=2.5),
                                    headers=headers) as vresp:
                if vresp.status in _FATAL_HTTP_STATUSES:
                    return False
                if vresp.status == 200:
                    vchunk = await vresp.content.read(4096)
                    vtext = vchunk.decode('utf-8', errors='replace')
                    for line in vtext.split('\n'):
                        stripped = line.strip()
                        if stripped and not stripped.startswith('#'):
                            seg_url = urljoin(str(vresp.url), stripped)
                            return await self._deep_check_segment(session, seg_url, seg_headers)
                return True
        except Exception:
            return True

    async def _try_link_once(self, data, clean_url, headers, use_proxy=False, timeout=None):
        """Try fetching a stream URL once. Returns (data_or_None, retryable_bool).

        retryable=True means the failure *might* be geo-blocking and worth
        retrying via proxy. 404/502/521 are fatal; .m3u8 timeouts may be rescued.

        After basic HTTP check, also validates HLS content and verifies
        at least one segment exists (catches undead streams where
        playlists respond 200 but media segments return 404).
        """
        data['_outcome'] = 'error'
        is_hls_url = urlparse(clean_url).path.lower().endswith('.m3u8')
        try:
            if use_proxy:
                session = await self._get_proxy_session()
            else:
                session = await self._get_session()
            req_timeout = timeout or (
                max(self.stream_timeout, _HLS_CHECK_TIMEOUT)
                if is_hls_url
                else self.stream_timeout
            )
            async with session.get(clean_url, headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=req_timeout),
                                   allow_redirects=True) as res:
                # Sample the response body once for every successful response.
                # Many real streams hide behind .php / query-string URLs, so the
                # URL extension alone cannot separate HLS from an HTML page.
                chunk = b''
                if res.status < 400 and hasattr(res, 'content'):
                    try:
                        chunk = await res.content.read(4096)
                    except Exception:
                        chunk = b''
                ct = res.headers.get('Content-Type', '') if hasattr(res, 'headers') else ''
                payload = _classify_payload(ct, chunk)

                # Web pages and JSON APIs must never count as playable links.
                if res.status < 400 and payload in ('html', 'json'):
                    data['_outcome'] = 'offline'
                    return None, False

                # For HLS URLs (or HLS content served from a query-string URL),
                # validate the manifest and deep-check at least one segment.
                if is_hls_url or payload == 'hls':
                    text = chunk.decode('utf-8', errors='replace')
                    lines = text.split('\n')

                    # Validate it's real HLS content (EXTM3U header)
                    header = chunk.strip().lower()
                    if not (header.startswith(b'#extm3u') or header.startswith(b'#ext-x-')):
                        outcome = classify_status(res.status, body_valid=False)
                        data['_outcome'] = outcome
                        return None, outcome in ('blocked', 'error')

                    # Status-based filtering for HLS
                    if res.status in _FATAL_HTTP_STATUSES:
                        data['_outcome'] = 'offline'
                        return None, False  # Fatal
                    if res.status != 200:
                        outcome = classify_status(res.status, body_valid=True)
                        data['_outcome'] = outcome
                        return None, outcome in ('blocked', 'error')

                    # Deep check: verify at least one segment exists
                    # Detects "undead" streams: playlist 200, segments 404
                    try:
                        has_segments = any(l.strip().lower().startswith('#extinf') for l in lines)
                        has_variants = any('#ext-x-stream-inf' in l.lower() for l in lines)
                        base_url = str(res.url)

                        if has_segments:
                            for line in lines:
                                stripped = line.strip()
                                if stripped and not stripped.startswith('#'):
                                    seg_url = urljoin(base_url, stripped)
                                    ok = await self._deep_check_segment(session, seg_url, headers)
                                    if not ok:
                                        data['_outcome'] = 'offline'
                                        return None, True
                                    break
                        elif has_variants:
                            for line in lines:
                                stripped = line.strip()
                                if not stripped or stripped.startswith('#'):
                                    continue
                                if '=' in stripped:
                                    continue
                                var_url = urljoin(base_url, stripped)
                                ok = await self._deep_check_variant(session, var_url, headers, headers)
                                if not ok:
                                    data['_outcome'] = 'offline'
                                    return None, True
                                break
                    except Exception:
                        pass  # Can't deep-check, assume valid

                # Non-HLS URLs: fatal on dead statuses, retry on blocked
                elif res.status >= 400:
                    outcome = classify_status(res.status, body_valid=True)
                    data['_outcome'] = outcome
                    return None, outcome == 'blocked'

                data['_outcome'] = 'online'
                return data, False  # Success
        except asyncio.TimeoutError:
            data['_outcome'] = 'timeout'
            return None, is_hls_url  # HLS may be slow/geo-fenced; proxy can rescue
        except _FATAL_CONNECTOR_ERRORS:
            data['_outcome'] = 'error'
            return None, False  # DNS / connection refused: a proxy cannot fix it
        except aiohttp.ClientConnectorError:
            data['_outcome'] = 'error'
            return None, False
        except Exception:
            data['_outcome'] = 'error'
            return None, True  # Any other error, could be geo-block

    async def check_single_link(self, data, semaphore):
        """Stream link check: try direct first, retry via proxy on geo-block.

        - Definitive failures (404/502/521, HTML/JSON, segment 404, refused) → dropped
        - 403 / bad content → retry via proxy once
        - Timeout → ambiguous (geo latency): kept at low health rank; only dropped
          after _AMBIGUOUS_DIE_RUNS consecutive runs
        - Success → kept, timeout streak cleared
        """
        async with semaphore:
            clean_url, headers = self.parse_url_headers(data['url'])
            channel_headers = data.get('headers')
            if channel_headers:
                headers.update(channel_headers)

            # 1) Try direct (fast path)
            result, retryable = await self._try_link_once(data, clean_url, headers, use_proxy=False)
            if result is None and retryable and self.proxy_enabled and self.proxy_url:
                # 2) Retry via proxy if failure could be geo-blocking
                result, _ = await self._try_link_once(data, clean_url, headers, use_proxy=True)

            outcome = data.get('_outcome') or ('online' if result else 'error')
            self.health.record(data['url'], outcome)
            if result is not None:
                self._clear_timeout_streak(data['url'])
                data.pop('_ambiguous', None)
                return result
            if outcome == 'timeout':
                if not _is_ambiguous_keepable(data['url']):
                    self._clear_timeout_streak(data['url'])
                    return None
                streak = self.timeout_streaks.get(data['url'], 0) + 1
                self.timeout_streaks[data['url']] = streak
                if streak >= _AMBIGUOUS_DIE_RUNS:
                    logger.warning("Bỏ link timeout %d lần liên tiếp: %s", streak, data['url'])
                    return None
                data['_ambiguous'] = True
                return data
            self._clear_timeout_streak(data['url'])
            return None

    async def _retry_slow_hls(self, items):
        """Second pass for timed-out .m3u8 links: longer timeout, low per-host concurrency."""
        timed_out_hls = [
            item for item in items
            if item.get('_outcome') == 'timeout'
            and urlparse(item['url']).path.lower().endswith('.m3u8')
        ]
        by_host = {}
        for item in timed_out_hls:
            by_host.setdefault(urlparse(item['url']).hostname or '', []).append(item)
        candidates = []
        for depth in range(max((len(v) for v in by_host.values()), default=0)):
            for group in by_host.values():
                if depth < len(group):
                    candidates.append(group[depth])
                    if len(candidates) >= _MAX_SLOW_RETRIES:
                        break
            if len(candidates) >= _MAX_SLOW_RETRIES:
                break
        if not candidates:
            return items

        logger.info("Thử lại %d link HLS chậm với timeout %ds...",
                    len(candidates), _HLS_SLOW_TIMEOUT)
        host_sems = {}
        global_sem = asyncio.Semaphore(min(16, self.max_workers))

        async def retry_one(item):
            host = urlparse(item['url']).hostname or ''
            host_sem = host_sems.setdefault(host, asyncio.Semaphore(_SLOW_PASS_PER_HOST))
            async with global_sem, host_sem:
                clean_url, headers = self.parse_url_headers(item['url'])
                channel_headers = item.get('headers')
                if channel_headers:
                    headers.update(channel_headers)
                result, retryable = await self._try_link_once(
                    item, clean_url, headers, use_proxy=False, timeout=_HLS_SLOW_TIMEOUT
                )
                if result is None and retryable and self.proxy_enabled and self.proxy_url:
                    result, _ = await self._try_link_once(
                        item, clean_url, headers, use_proxy=True, timeout=_HLS_SLOW_TIMEOUT
                    )
                outcome = item.get('_outcome') or ('online' if result else 'error')
                self.health.record(item['url'], outcome)
                if result is not None:
                    self._clear_timeout_streak(item['url'])
                    item.pop('_ambiguous', None)
                    return result
                return item

        retried = await asyncio.gather(*(retry_one(it) for it in candidates))
        by_url = {it['url']: it for it in retried}
        return [by_url.get(it['url'], it) for it in items]

    async def _try_fetch_epg_once(self, epg_url, semaphore, window_start, window_end, use_proxy=False):
        """Try fetching and parsing a single EPG source. Returns compact entries or None."""
        async with semaphore:
            try:
                if use_proxy:
                    session = await self._get_proxy_session()
                else:
                    session = await self._get_session()
                headers = {'User-Agent': 'Mozilla/5.0'}

                # Add conditional headers from cache
                if self.cache_enabled:
                    cached_headers = await self.cache.get_headers(epg_url)
                    if cached_headers.get('etag'):
                        headers['If-None-Match'] = cached_headers['etag']
                    if cached_headers.get('last-modified'):
                        headers['If-Modified-Since'] = cached_headers['last-modified']

                async with session.get(epg_url, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=20)) as res:
                    if res.status == 304:
                        # Not modified — use cached XML data
                        cache_key = self.cache.make_content_hash_key(epg_url)
                        cached = await self.cache.get(cache_key)
                        if cached:
                            xml_data = await asyncio.to_thread(self._cached_epg_bytes, cached)
                            if not xml_data:
                                return None
                            await asyncio.to_thread(self.save_epg_raw, epg_url, xml_data)
                            return await self._parse_epg_async(xml_data, epg_url, window_start, window_end)
                        return None

                    if res.status in (404, 410, 502, 521):
                        self._epg_fatal.add(epg_url)
                        return None
                    if res.status >= 400:
                        return None

                    content = await res.read()

                    # Store ETag/Last-Modified from response
                    if self.cache_enabled:
                        new_headers = {}
                        if 'ETag' in res.headers:
                            new_headers['etag'] = res.headers['ETag']
                        if 'Last-Modified' in res.headers:
                            new_headers['last-modified'] = res.headers['Last-Modified']
                        if new_headers:
                            await self.cache.store_headers(epg_url, new_headers)

                    # Decompress if gzipped
                    if epg_url.endswith('.gz') or res.headers.get('Content-Encoding') == 'gzip':
                        def _decompress_epg(payload):
                            try:
                                return gzip.decompress(payload)
                            except (OSError, EOFError):
                                stripped = payload.lstrip()
                                if stripped.startswith(b'<?xml') or stripped.startswith(b'<tv'):
                                    return payload
                                raise
                        xml_data = await asyncio.to_thread(_decompress_epg, content)
                    else:
                        xml_data = content

                    await asyncio.to_thread(self.save_epg_raw, epg_url, xml_data)

                    # Cache the raw XML data
                    if self.cache_enabled and xml_data:
                        cache_key = self.cache.make_content_hash_key(epg_url)
                        body = await asyncio.to_thread(self._epg_cache_body, xml_data)
                        await self.cache.set(cache_key, body,
                                             ttl=self.config['cache'].get('epg_ttl', 3600))

                    return await self._parse_epg_async(xml_data, epg_url, window_start, window_end)

            except Exception:
                return None

    async def _fetch_single_epg(self, epg_url, semaphore, window_start, window_end):
        """Fetch EPG: try direct first, retry via proxy on geo-block.

        403/connection errors are retried via proxy once (common for
        region-restricted EPG sources like vnepg.site).
        """
        # 1) Try direct (fast path)
        result = await self._try_fetch_epg_once(epg_url, semaphore, window_start, window_end, use_proxy=False)
        if result is not None:
            return result
        if epg_url in self._epg_fatal:
            return None

        # 2) Retry via proxy if configured
        if self.proxy_enabled and self.proxy_url:
            result = await self._try_fetch_epg_once(epg_url, semaphore, window_start, window_end, use_proxy=True)
            return result

        return None

    def read_epg_sources(self):
        """Load external EPG sources; return locally parsed (root, ids, mapping) tuples.

        HTTP(S) URLs are added to ``self.epg_urls`` alongside X-TVG-URL/epgList
        entries. Local ``.xml`` / ``.xml.gz`` paths are parsed immediately.
        """
        local = []
        if not self.epg_source_file or not os.path.exists(self.epg_source_file):
            return local
        with open(self.epg_source_file, 'r', encoding='utf-8') as f:
            for raw in f:
                line = split_die_marker(raw)[0]
                if not line or line.startswith('#'):
                    continue
                if line.startswith('http://') or line.startswith('https://'):
                    self.epg_urls.add(line)
                elif os.path.isfile(line) and (line.endswith('.xml') or line.endswith('.gz')):
                    try:
                        if line.endswith('.gz'):
                            with gzip.open(line, 'rb') as gf:
                                data = gf.read()
                        else:
                            with open(line, 'rb') as xf:
                                data = xf.read()
                    except OSError:
                        continue
                    parsed = self._parse_epg(data, line, self._epg_window()[0], self._epg_window()[1])
                    if parsed:
                        local.append(parsed)
                else:
                    logger.warning("Bỏ qua EPG source không hợp lệ: %s", line)
        if local:
            logger.info("Đã nạp %d EPG nguồn local từ %s", len(local), self.epg_source_file)
        return local

    def _epg_window(self):
        now = datetime.now(timezone.utc)
        return now - timedelta(days=1), now + timedelta(days=self.epg_trim_days)

    def _parse_epg(self, xml_data, epg_url, window_start=None, window_end=None):
        """Extract compact XML strings without keeping full ElementTrees in RAM."""
        try:
            root = ET.fromstring(xml_data)
        except ET.ParseError:
            return None
        local_ids = {}
        local_mapping = {}
        channels = []
        for elem in root.findall('channel'):
            ch_id = elem.get('id')
            if not ch_id:
                continue
            local_ids[ch_id.lower()] = ch_id
            for dn in elem.findall('display-name'):
                if dn.text:
                    norm_name = self.normalize_channel_name(dn.text)
                    if norm_name not in local_mapping:
                        local_mapping[norm_name] = ch_id
            channels.append(ET.tostring(elem, encoding='unicode'))
        programmes = []
        if window_start is not None and window_end is not None:
            for elem in root.findall('programme'):
                if programme_in_window(elem, window_start, window_end):
                    programmes.append(ET.tostring(elem, encoding='unicode'))
        return channels, programmes, local_ids, local_mapping

    @staticmethod
    def _epg_cache_body(xml_data):
        """Store large EPG XML compressed to keep cache writes memory-bounded."""
        if len(xml_data) > 1_000_000:
            return {'body_gz': base64.b64encode(gzip.compress(xml_data, 3)).decode('ascii')}
        return {'body': xml_data.decode('utf-8', 'replace')}

    @staticmethod
    def _cached_epg_bytes(cached):
        """Decode either compressed or legacy plain-text cached EPG body."""
        if 'body_gz' in cached:
            return gzip.decompress(base64.b64decode(cached['body_gz']))
        body = cached.get('body')
        return body.encode('utf-8') if body else b''

    async def _parse_epg_async(self, xml_data, epg_url, window_start, window_end):
        """Bound concurrent XML tree construction so peak RSS stays low."""
        if self._epg_parse_sem is None:
            self._epg_parse_sem = asyncio.Semaphore(1)
        async with self._epg_parse_sem:
            return await asyncio.to_thread(self._parse_epg, xml_data, epg_url, window_start, window_end)

    # -----------------------------------------------------------------------
    # EPG RAW SAVE
    # -----------------------------------------------------------------------

    def save_epg_raw(self, url, xml_data):
        """Save raw EPG XML data to .cache/epg/ directory.

        Args:
            url: EPG source URL (used to derive filename via SHA-256).
            xml_data: Raw bytes of the EPG XML.

        Returns:
            Path to the saved file.
        """
        cache_dir = self.config['cache']['dir']
        epg_dir = os.path.join(cache_dir, 'epg')
        os.makedirs(epg_dir, exist_ok=True)
        # Use SHA-256 of URL for deterministic filename
        safe = hashlib.sha256(url.encode('utf-8')).hexdigest()
        path = os.path.join(epg_dir, f'{safe}.xml')
        with open(path, 'wb') as f:
            f.write(xml_data)
        logger.debug("Saved raw EPG to %s", path)
        return path

    async def fetch_epg_and_map_ids(self, local_roots=()):
        """Fetch all EPG sources asynchronously and build ID maps."""
        window_start, window_end = self._epg_window()
        for channels, programmes, local_ids, local_mapping in local_roots:
            self.epg_entries.append((channels, programmes))
            self.epg_id_map.update(local_ids)
            self.xml_name_mapping.update(local_mapping)
        if not self.epg_urls:
            return
        logger.info("Đang tải và xử lý EPG đồng thời... (%d nguồn)", len(self.epg_urls))
        semaphore = asyncio.Semaphore(6)
        tasks = [self._fetch_single_epg(url, semaphore, window_start, window_end)
                 for url in list(self.epg_urls)]
        results = await asyncio.gather(*tasks)
        for res in results:
            if res:
                channels, programmes, local_ids, local_mapping = res
                self.epg_entries.append((channels, programmes))
                self.epg_id_map.update(local_ids)
                self.xml_name_mapping.update(local_mapping)

    async def _check_all_links(self):
        """Lenient stream link check.

        Only filters out unreachable links. Accepts any HTTP response
        (403 etc.) to avoid geo-blocking false positives. Uses a bounded worker
        pool so 43k links do not allocate 43k coroutines/connection slots.
        """
        if not self.unique_links:
            return []
        self._load_timeout_streaks()
        items = list(self.unique_links.values())
        sem = asyncio.Semaphore(self.max_workers)
        queue = asyncio.Queue()
        for item in items:
            queue.put_nowait(item)
        results = []

        async def worker():
            while True:
                try:
                    data = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                res = await self.check_single_link(data, sem)
                if res is not None:
                    results.append(res)

        await asyncio.gather(*(worker() for _ in range(min(self.max_workers, len(items)))))
        working = await self._retry_slow_hls(results)
        ambiguous = sum(1 for item in working if item.get('_ambiguous'))
        logger.info("Link check: %d/%d links sống (%d timeout chờ pass 2)",
                    len(working), len(self.unique_links), ambiguous)
        return working

    # -----------------------------------------------------------------------
    # MAIN RUN LOOP
    # -----------------------------------------------------------------------

    async def run(self):
        """Main entry point: read sources, fetch playlists, check links, build output."""
        if not os.path.exists(self.source_file):
            logger.error("Không tìm thấy file nguồn: %s", self.source_file)
            return

        try:
            logger.info("Đang xử lý và dọn dẹp các liên kết trong sources.txt, xtream_sources.txt, stalker_sources.txt...")
            unique_urls, pruned = self._read_sources_file()
            if pruned:
                logger.info("Tự dọn %d link [DIE] quá %d ngày trong %s",
                            pruned, self.die_cleanup_days, self.source_file)

            # Phase 1: Fetch all sources concurrently
            source_sem = asyncio.Semaphore(10)
            source_tasks = [self.process_source(url, source_sem) for url in unique_urls]
            provider_files = []
            for path, kind in ((self.xtream_source_file, 'xtream'),
                               (self.stalker_source_file, 'stalker')):
                kept, entries, pruned = self._read_provider_entries(path, kind)
                if kept:
                    provider_files.append((path, kept, entries))
                if pruned:
                    logger.info("Tự dọn %d provider [DIE] quá %d ngày trong %s",
                                pruned, self.die_cleanup_days, path)
                source_tasks += [self.process_provider(ln, source_sem) for ln in entries]
            await asyncio.gather(*source_tasks)

            # Update source status file
            self._write_sources_file(unique_urls)
            for path, lines, entries in provider_files:
                self._write_provider_entries(path, lines, entries)

            # Phase 2 + 3 run concurrently: the link check never touches the EPG
            # state and the EPG fetch never touches the stream list, so there is no
            # reason to pay for them one after the other (EPG used to add minutes
            # of wall clock on top of an already long run).
            logger.info("Đang kiểm tra sơ bộ stream links (lỏng) song song với tải EPG...")
            local_epg_roots = self.read_epg_sources()
            working_links, _ = await asyncio.gather(
                self._check_all_links(),
                self.fetch_epg_and_map_ids(local_epg_roots),
            )

            # Phase 4: Group channels and build final playlist
            logger.info("Đang gộp kênh Multi-source...")
            grouped_channels = {}
            for ch in working_links:
                cname = ch['name']
                if cname not in grouped_channels:
                    grouped_channels[cname] = []
                grouped_channels[cname].append(ch)

            self.final_playlist = []
            for cname, links in grouped_channels.items():
                if len(links) > 1:
                    links = sorted(
                        links,
                        key=lambda l: self.health.rank(
                            l['url'],
                            has_referrer=bool((l.get('headers') or {}).get('Referer')),
                            has_user_agent=bool((l.get('headers') or {}).get('User-Agent')),
                        ),
                        reverse=True,
                    )
                    grouped_channels[cname] = links
                best_id = ""
                for l in links:
                    pid = self.get_best_id_match(cname, l['tvg_id'])
                    if pid:
                        best_id = pid
                        break
                best_logo = ""
                for l in links:
                    if l['tvg_logo']:
                        best_logo = l['tvg_logo']
                        break
                primary = links[0]
                primary['final_id'] = best_id
                primary['final_logo'] = best_logo
                if best_id:
                    self.final_used_ids.add(best_id)
                primary['fallback_urls'] = [l['url'] for l in links[1:]]
                self.final_playlist.append(primary)

            self.final_playlist.sort(key=self.get_sort_key)

            # Phase 5: Write output playlist
            write_m3u_playlist(self.final_playlist, self.output_file, self.epg_base_url, self.output_epg)

            # Phase 6: Write trimmed EPG with programme dedup + size safety cap
            if self.epg_entries:
                logger.info("Đang trích xuất cấu trúc EPG tinh gọn...")
                now = datetime.now(timezone.utc)
                window_start = now - timedelta(days=1)   # 1 day history
                window_end = now + timedelta(days=self.epg_trim_days)
                await asyncio.to_thread(self._write_trimmed_epg, window_start, window_end)

            # Phase 7: Generate channels.json + stats.json
            if self.final_playlist:
                generate_channels_json(self.final_playlist, self.output_channels, logger)
                write_stats_json(self.final_playlist, self.output_stats, logger)

            logger.info("Hoàn tất! Đã xử lý playlist thành công.")
        finally:
            await self.close()
            self.health.save()
            self._save_timeout_streaks()

    def _write_trimmed_epg(self, window_start, window_end):
        """Build and write the trimmed EPG window (CPU-bound, run in a thread)."""
        root_out = ET.Element("tv")
        added_ch = set()

        # --- Channel entries: only include matched channels ---
        if self.final_used_ids:
            for channels, _ in self.epg_entries:
                for ch_xml in channels:
                    elem = ET.fromstring(ch_xml)
                    ch_id = elem.get('id')
                    if ch_id in self.final_used_ids and ch_id not in added_ch:
                        root_out.append(elem)
                        added_ch.add(ch_id)

        # --- Programme entries: only for matched channels + date-window ---
        all_programmes = []
        for _, programmes in self.epg_entries:
            for prog_xml in programmes:
                elem = ET.fromstring(prog_xml)
                if elem.get('channel') in added_ch and programme_in_window(elem, window_start, window_end):
                    all_programmes.append(elem)

        logger.info(
            "EPG time window: [now - 1d, now + %dd] — collecting programmes...",
            self.epg_trim_days,
        )

        for prog in dedup_programmes(all_programmes):
            root_out.append(prog)

        tree = ET.ElementTree(root_out)
        ET.indent(tree, space="  ", level=0)
        if self.output_epg.endswith('.gz'):
            with gzip.open(self.output_epg, 'wb') as f:
                tree.write(f, encoding='utf-8', xml_declaration=True)
        else:
            tree.write(self.output_epg, encoding='utf-8', xml_declaration=True)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    """Async entry point."""
    config = load_config()
    builder = M3UBuilder(config)
    await builder.run()


if __name__ == "__main__":
    asyncio.run(main())
