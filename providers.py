"""Xtream Codes API and Stalker/Ministra portal source clients."""
import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse, urlunparse

import aiohttp

logger = logging.getLogger(__name__)

STB_UA = (
    "Mozilla/5.0 (QtEmbedded; U; Linux; C) AppleWebKit/533.3 "
    "(KHTML, like Gecko) MAG200 stbapp ver: 2 rev: 250 Safari/533.3"
)
STB_VER = (
    "ImageDescription: 0.2.18-r23-250; ImageDate: Wed Aug 29 10:49:53 EEST 2018; "
    "PORTAL version: 5.6.9; API Version: JS API version: 343; "
    "STB API version: 146; Player Engine version: 0x58c"
)
TOKEN_TTL = 240
MAC_RE = re.compile(r'^(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$')
DIE_MARKER_RE = re.compile(r'\s*\[DIE(?:\s*[:=]?\s*(\d{4}-\d{2}-\d{2}))?\]\s*$', re.IGNORECASE)


def split_die_marker(line):
    """Strip a [DIE] / [DIE YYYY-MM-DD] suffix; return (clean_line, died_on, has_die).

    ``died_on`` is a ``date`` when the marker carries a valid date, ``None``
    for a legacy undated [DIE] marker or a live line; ``has_die`` distinguishes
    the two.
    """
    text = (line or '').strip()
    match = DIE_MARKER_RE.search(text)
    if not match:
        return text, None, False
    clean = text[:match.start()].strip()
    raw_date = match.group(1)
    if not raw_date:
        return clean, None, True
    try:
        return clean, datetime.strptime(raw_date, '%Y-%m-%d').date(), True
    except ValueError:
        return clean, None, True


def date_stamp():
    """UTC calendar date used for new [DIE YYYY-MM-DD] markers."""
    return datetime.now(timezone.utc).date()


def parse_provider_line(line, expected=None):
    """Parse a provider entry into a dict, or return None for ordinary URLs.

    ``expected`` ('xtream' or 'stalker') restricts the accepted kind so each
    dedicated source file only contains entries of its own type.

    Supported forms:
      xtream://USER:PASSWORD@HOST[:PORT][/base]   (http)
      xtreams://USER:PASSWORD@HOST[:PORT][/base]  (https)
      https://HOST/player_api.php?username=USER&password=PASS
      stalker://MAC@HOST[:PORT][/c]               (http)
      stalkers://MAC@HOST[:PORT][/c]              (https)
      http(s)://HOST[/c]|MAC=XX:XX:XX:XX:XX:XX
    """
    raw = split_die_marker(line)[0]
    if not raw or raw.startswith('#'):
        return None
    info = _parse_provider_entry(raw)
    if info is not None and expected and info['kind'] != expected:
        return None
    return info


def _parse_provider_entry(raw):
    if '|' in raw and raw.lower().startswith(('http://', 'https://')):
        base, _, tail = raw.partition('|')
        opts = dict(
            (k.lower(), v)
            for k, _, v in (part.partition('=') for part in tail.split('&'))
        )
        mac = opts.get('mac', '').strip()
        if MAC_RE.match(mac):
            return {'kind': 'stalker', 'portal': base.rstrip('/'), 'mac': mac.upper(),
                    'raw': raw}
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme in ('xtream', 'xtreams', 'stalker', 'stalkers'):
        rest = raw.split('://', 1)[1]
        userinfo, sep, hostpart = rest.rpartition('@')
        if not sep:
            return None
        hostport, slash, path = hostpart.partition('/')
        hostport = hostport.rstrip('/')
        if hostport.startswith('['):
            bracket = hostport.find(']')
            host = hostport[1:bracket]
            port_part = hostport[bracket + 1:]
            port = port_part[1:] if port_part.startswith(':') else ''
        elif ':' in hostport:
            host, _, port = hostport.rpartition(':')
        else:
            host, port = hostport, ''
        if not host:
            return None
        suffix = f':{port}' if port else ''
        base = f"{'https' if scheme in ('xtreams', 'stalkers') else 'http'}://"
        if hostport.startswith('['):
            base += f'[{host}]{suffix}'
        else:
            base += f'{host}{suffix}'
        if scheme in ('xtream', 'xtreams'):
            user, pw_sep, password = userinfo.partition(':')
            user, password = unquote(user), unquote(password)
            if not (pw_sep and user and password):
                return None
            return {'kind': 'xtream', 'base': base + ('/' + path.rstrip('/') if slash and path.strip('/') else ''),
                    'user': user, 'password': password, 'raw': raw}
        mac = unquote(userinfo).upper()
        if not MAC_RE.match(mac):
            return None
        return {'kind': 'stalker', 'portal': base + ('/' + path.rstrip('/') if slash and path.strip('/') else ''),
                'mac': mac, 'raw': raw}
    if scheme in ('http', 'https') and 'player_api.php' in parsed.path.lower():
        qs = parse_qs(parsed.query)
        user = (qs.get('username') or qs.get('user') or [''])[0]
        password = (qs.get('password') or qs.get('pass') or [''])[0]
        if user and password:
            base = urlunparse((scheme, parsed.netloc, '', '', '', ''))
            return {'kind': 'xtream', 'base': base, 'user': user,
                    'password': password, 'raw': raw}
    return None


def provider_label(info):
    """Safe display label without credentials."""
    if info['kind'] == 'xtream':
        return f"Xtream {urlparse(info['base']).netloc} (user={info['user']})"
    return f"Stalker {urlparse(info['portal']).netloc} (mac={info['mac']})"


def _json_body(text):
    """Stalker returns text/javascript; always json.loads the decoded text."""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _rows(data):
    """Normalize list payloads: array, {'data': [...]}, or keyed {'0': ..., '1': ...}."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        inner = data.get('data')
        if isinstance(inner, list):
            return inner
        if isinstance(inner, dict):
            data = inner
        return [v for k, v in data.items() if k.isdigit() and isinstance(v, dict)]
    return []


def _str(value):
    if value is None:
        return ''
    return str(value).strip()


def _extract_js(payload):
    if isinstance(payload, dict) and 'js' in payload:
        return payload['js']
    return payload


def xtream_stream_url(base, user, password, row):
    """Build the playable URL for an Xtream live stream row."""
    direct = _str(row.get('direct_source'))
    if direct.startswith(('http://', 'https://')):
        return direct
    stream_id = _str(row.get('stream_id'))
    if not stream_id:
        return ''
    ext = 'm3u8' if _str(row.get('stream_type')).lower() == 'm3u8' else 'ts'
    return f"{base}/live/{quote(user, safe='')}/{quote(password, safe='')}/{quote(stream_id, safe='')}.{ext}"


def xtream_epg_url(base, user, password):
    return f"{base}/xmltv.php?{urlencode({'username': user, 'password': password})}"


async def _get_json(session, url, params=None, headers=None, timeout=20):
    async with session.get(url, params=params, headers=headers,
                           timeout=aiohttp.ClientTimeout(total=timeout)) as res:
        if res.status != 200:
            return None, res.status
        text = await res.text()
        return _json_body(text), 200


async def fetch_xtream(session, info, timeout=20):
    """Authenticate and fetch live categories + streams from Xtream Codes API.

    Returns (categories, streams, epg_url) or raises ValueError on auth failure.
    """
    base, user, password = info['base'], info['user'], info['password']
    common = {'username': user, 'password': password}
    auth, status = await _get_json(session, f'{base}/player_api.php', common, timeout=timeout)
    if not isinstance(auth, dict):
        raise ValueError(f'Xtream auth HTTP {status}')
    user_info = auth.get('user_info') or {}
    auth_ok = str(user_info.get('auth', '')).strip() in ('1', 'True', 'true')
    active = _str(user_info.get('status')).lower() in ('active', 'trial')
    if not (auth_ok and active):
        raise ValueError('Xtream auth rejected or account inactive')
    cats, _ = await _get_json(session, f'{base}/player_api.php',
                              {**common, 'action': 'get_live_categories'}, timeout=timeout)
    streams, status = await _get_json(session, f'{base}/player_api.php',
                                      {**common, 'action': 'get_live_streams'}, timeout=timeout)
    if streams is None:
        raise ValueError(f'Xtream get_live_streams HTTP {status}')
    return _rows(cats), _rows(streams), xtream_epg_url(base, user, password)


class StalkerPortal:
    """Minimal MAG250-compatible Stalker/Ministra portal client."""

    def __init__(self, portal, mac, timeout=20):
        self.portal = portal.rstrip('/')
        self.mac = mac.upper()
        self.timeout = timeout
        self.endpoint = None
        self.token = None
        self.expires_at = 0.0
        self.random = ''
        dev = hashlib.sha256(self.mac.upper().encode()).hexdigest().upper()
        self.sn = hashlib.md5(self.mac.encode()).hexdigest().upper()[:13]
        self.device_id = dev
        self.adid = hashlib.sha256(self.mac.lower().encode()).hexdigest()

    def _candidate_endpoints(self):
        raw = self.portal
        root = raw[:-2].rstrip('/') if raw.endswith('/c') else raw
        return [
            f'{raw}/portal.php',
            f'{root}/portal.php',
            f'{root}/c/portal.php',
            f'{root}/server/load.php',
            f'{root}/stalker_portal/server/load.php',
            f'{root}/magLoad.php',
        ]

    def _headers(self, token=None):
        cookie = (
            f'mac={quote(self.mac)}; stb_lang=en; timezone=Europe/London; '
            f'adid={self.adid}'
        )
        token = token or self.token
        if token:
            cookie += f'; token={token}'
        headers = {
            'User-Agent': STB_UA,
            'X-User-Agent': 'Model: MAG250; Link: WiFi',
            'Referer': f'{urlparse(self.portal).scheme}://{urlparse(self.portal).netloc}/c/',
            'Cookie': cookie,
        }
        if token:
            headers['Authorization'] = f'Bearer {token}'
        return headers

    async def _call(self, session, type_, action, params=None, endpoint=None, token=None):
        ep = endpoint or self.endpoint
        if not ep:
            return None
        query = {'type': type_, 'action': action, 'JsHttpRequest': '1-xml'}
        if params:
            query.update(params)
        payload, _ = await _get_json(session, ep, query, self._headers(token), self.timeout)
        if payload is None:
            return None
        return _extract_js(payload)

    async def _get_profile(self, session, endpoint, token, random_):
        params = {
            'hd': '1', 'ver': STB_VER, 'num_banks': '2', 'sn': self.sn,
            'stb_type': 'MAG250', 'client_type': 'STB', 'image_version': '218',
            'video_out': 'hdmi', 'device_id': self.device_id,
            'device_id2': self.device_id,
            'signature': hashlib.sha256(f'{self.sn}{self.mac}{random_}'.encode()).hexdigest().upper(),
            'auth_second_step': '0', 'hw_version': '1.7-BD-00',
            'hw_version_2': hashlib.sha1(self.mac.encode()).hexdigest().upper(),
            'not_valid_token': '0', 'api_signature': '262',
            'metrics': json.dumps({
                'mac': self.mac, 'sn': self.sn, 'model': 'MAG250',
                'type': 'STB', 'uid': self.device_id, 'random': random_,
            }),
            'timestamp': str(int(time.time())), 'prehash': '',
        }
        try:
            await self._call(session, 'stb', 'get_profile', params, endpoint, token)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass

    async def handshake(self, session):
        """Find a working API endpoint and obtain a short-lived token."""
        now = time.monotonic()
        if self.endpoint and self.token and now < self.expires_at:
            return True
        for endpoint in self._candidate_endpoints():
            try:
                js = await self._call(session, 'stb', 'handshake', {'token': ''},
                                      endpoint, None)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                continue
            token = _str(js.get('token')) if isinstance(js, dict) else ''
            if not token:
                continue
            self.endpoint = endpoint
            self.token = token
            self.expires_at = now + TOKEN_TTL
            self.random = _str(js.get('random')) if isinstance(js, dict) else ''
            await self._get_profile(session, endpoint, token, self.random)
            return True
        return False

    async def fetch_channels(self, session):
        """Return (genres_by_id, channel_rows)."""
        if not await self.handshake(session):
            raise ValueError('Stalker handshake failed')
        genres_raw = await self._call(session, 'itv', 'get_genres')
        genres = {}
        for row in _rows(genres_raw):
            gid = _str(row.get('id'))
            if gid and gid != '*':
                genres[gid] = _str(row.get('title')) or gid
        channels_raw = await self._call(session, 'itv', 'get_all_channels')
        if isinstance(channels_raw, dict):
            channels_raw = channels_raw.get('data')
        return genres, _rows(channels_raw)

    async def create_link(self, session, cmd):
        """Mint a short-lived playback URL for a channel cmd."""
        if not await self.handshake(session):
            return ''
        js = await self._call(session, 'itv', 'create_link', {
            'cmd': cmd, 'forced_storage': '0', 'disable_ad': '0',
        })
        raw = _str(js.get('cmd')) if isinstance(js, dict) else ''
        idx = raw.find('http')
        return raw[idx:].strip() if idx >= 0 else ''


def stalker_stream_url(row, portal):
    """Resolve a channel's playable URL from its cmd field."""
    cmd = _str(row.get('cmd'))
    idx = cmd.find('http')
    if idx >= 0:
        return cmd[idx:].strip()
    return ''
