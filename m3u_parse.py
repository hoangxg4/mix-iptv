"""Tolerant M3U/M3U8 playlist parsing with per-channel request headers.

Adapted from dearbulut/iptv (src/core/m3u.ts) and zhimin-dev/iptv-checker
(channel-specific User-Agent / Referer priority over global defaults).
"""

import json
import re
from urllib.parse import parse_qsl, unquote

HEADER_TAG_MAP = {
    'http-user-agent': 'User-Agent',
    'http-referrer': 'Referer',
    'http-referer': 'Referer',
    'http-origin': 'Origin',
    'http-cookie': 'Cookie',
    'http-accept-language': 'Accept-Language',
}

RE_EXTINF = re.compile(r'^#EXTINF\b', re.IGNORECASE)
RE_TVG_URL = re.compile(r'(?:url-tvg|x-tvg-url|tvg-url)="([^"]*)"', re.IGNORECASE)
RE_EXTVLCOPT = re.compile(r'^#EXTVLCOPT:(\S+?)\s*=\s*(.*)$', re.IGNORECASE)
RE_KODIPROP = re.compile(r'^#KODIPROP:(\S+?)\s*=\s*(.*)$', re.IGNORECASE)
RE_EXTGRP = re.compile(r'^#EXTGRP:(.*)$', re.IGNORECASE)
RE_EXTHTTP = re.compile(r'^#EXTHTTP:(.*)$', re.IGNORECASE)


def last_unquoted_comma(text):
    """Return index of the last comma outside single/double quotes, or -1."""
    commas = _unquoted_commas(text)
    return commas[-1] if commas else -1


def first_unquoted_comma(text):
    """Return index of the first comma outside single/double quotes, or -1."""
    commas = _unquoted_commas(text)
    return commas[0] if commas else -1


def _unquoted_commas(text):
    quote = None
    escaped = False
    commas = []
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if ch == '\\' and quote:
            escaped = True
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ',':
            commas.append(i)
    return commas


def parse_attributes(text):
    """Parse key=value pairs from an #EXTINF line, tolerating quotes and spaces."""
    attrs = {}
    i = 0
    n = len(text)
    while i < n:
        while i < n and (text[i].isspace() or text[i] == ','):
            i += 1
        start = i
        while i < n and text[i] not in ('=', ' ', '\t'):
            i += 1
        key = text[start:i].strip()
        if i < n and text[i] == '=':
            i += 1
            if i < n and text[i] in ('"', "'"):
                quote = text[i]
                i += 1
                val_start = i
                while i < n:
                    if text[i] == '\\' and i + 1 < n:
                        i += 2
                        continue
                    if text[i] == quote:
                        break
                    i += 1
                val = text[val_start:i]
                if i < n:
                    i += 1
                val = val.replace('\\"', '"').replace("\\'", "'")
            else:
                val_start = i
                while i < n and not text[i].isspace():
                    i += 1
                val = text[val_start:i]
            if key:
                attrs[key.lower()] = val
        elif key:
            attrs[key.lower()] = ''
    return attrs


def parse_stream_url(url):
    """Split Kodi pipe headers from a stream URL, unquoting encoded values."""
    if '|' not in url:
        return url, {}
    clean, _, tail = url.partition('|')
    headers = {}
    parts = [p for p in re.split(r'[|&]', tail) if p]
    for k, v in parse_qsl('&'.join(parts), keep_blank_values=True):
        if k:
            headers[k] = unquote(v)
    return clean, headers


def parse_m3u(text):
    """Parse an M3U playlist into channel entries and EPG URLs.

    Returns (entries, epg_urls) where each entry has:
        extinf, title, attributes, headers, group, url, extra_tags
    """
    entries = []
    epg_urls = []
    extinf = ''
    title = ''
    attrs = {}
    headers = {}
    group = ''
    extra_tags = []

    for raw_line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        line = raw_line.strip()
        if not line:
            continue
        if RE_EXTINF.match(line):
            extinf = line
            comma = first_unquoted_comma(line)
            if comma >= 0:
                title = line[comma + 1:].strip()
                attrs = parse_attributes(line[8:comma])
            else:
                title = ''
                attrs = parse_attributes(line[8:])
            headers = {}
            group = attrs.get('group-title', '')
            extra_tags = []
            continue
        if line.startswith('#EXTM3U'):
            for m in RE_TVG_URL.finditer(line):
                for e in m.group(1).split(','):
                    if e.strip():
                        epg_urls.append(e.strip())
            for m in re.finditer(r'#EXT-X-TVG-URL=([^\s,]+)', line, re.IGNORECASE):
                if m.group(1).strip():
                    epg_urls.append(m.group(1).strip())
            continue
        if line.startswith('#'):
            if not extinf:
                continue
            extra_tags.append(line)
            m = RE_EXTGRP.match(line)
            if m and not group and m.group(1).strip():
                group = m.group(1).strip()
            m = RE_EXTVLCOPT.match(line)
            if m:
                hname = HEADER_TAG_MAP.get(m.group(1).lower())
                if hname:
                    headers[hname] = unquote(m.group(2).strip())
            m = RE_KODIPROP.match(line)
            if m and m.group(1).lower() in HEADER_TAG_MAP:
                headers[HEADER_TAG_MAP[m.group(1).lower()]] = unquote(m.group(2).strip())
            m = RE_EXTHTTP.match(line)
            if m:
                try:
                    payload = json.loads(m.group(1))
                    if isinstance(payload, dict):
                        req = payload.get('headers', payload)
                        if isinstance(req, dict):
                            for k, v in req.items():
                                if isinstance(k, str) and isinstance(v, str):
                                    headers[k] = v
                except (ValueError, TypeError):
                    pass
            continue
        if not extinf or not line.startswith(('http://', 'https://')):
            continue
        clean_url, pipe_headers = parse_stream_url(line)
        merged_headers = dict(headers)
        merged_headers.update(pipe_headers)
        entries.append({
            'extinf': extinf,
            'title': title,
            'attributes': attrs,
            'headers': merged_headers,
            'group': group,
            'url': clean_url,
            'extra_tags': list(extra_tags),
        })
    return entries, epg_urls
