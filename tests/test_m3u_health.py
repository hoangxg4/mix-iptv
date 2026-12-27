"""Tests for tolerant M3U parsing, channel headers and EMA health scoring."""
import asyncio
import gzip
import json

import pytest

from health import (
    BLOCKED_STATUSES,
    FATAL_STATUSES,
    NEW_SCORE,
    HealthStore,
    classify_status,
    ema_score,
)
from m3u_builder import M3UBuilder
from m3u_parse import (
    first_unquoted_comma,
    last_unquoted_comma,
    parse_attributes,
    parse_m3u,
    parse_stream_url,
)
from output import generate_channels_json, write_m3u_playlist


def _builder(tmp_path, **overrides):
    cfg = {
        'general': {
            'source_file': str(tmp_path / 'sources.txt'),
            'xtream_source_file': str(tmp_path / 'xtream_sources.txt'),
            'stalker_source_file': str(tmp_path / 'stalker_sources.txt'),
            'epg_source_file': str(tmp_path / 'epg_sources.txt'),
            'output_file': str(tmp_path / 'playlist.m3u'),
            'output_epg': 'epg.xml.gz',
            'output_channels': str(tmp_path / 'channels.json'),
            'output_stats': str(tmp_path / 'stats.json'),
            'timeout': 5,
            'stream_timeout': 2,
            'max_workers': 8,
            'spam_keywords': [],
            'die_cleanup_days': 30,
        },
        'cache': {'enabled': False, 'dir': str(tmp_path / '.cache'), 'epg_ttl': 3600},
        'proxy': {'enabled': False, 'socks5': ''},
    }
    cfg['general'].update(overrides)
    return M3UBuilder(cfg)


def test_last_unquoted_comma_ignores_quoted_commas():
    line = '#EXTINF:-1 tvg-name="A, B",News, HD'
    assert last_unquoted_comma(line) == line.index(', HD')
    assert first_unquoted_comma(line) == line.index(',News, HD')
    attrs = parse_attributes(line[8:first_unquoted_comma(line)])
    assert attrs['tvg-name'] == 'A, B'


def test_parse_attributes_supports_quotes_and_unquoted():
    attrs = parse_attributes('-1 tvg-id="a,b" tvg-logo=\'https://x/y.png\' group-title=News')
    assert attrs['tvg-id'] == 'a,b'
    assert attrs['tvg-logo'] == 'https://x/y.png'
    assert attrs['group-title'] == 'News'


def test_parse_stream_url_splits_pipe_and_ampersand_headers():
    url, headers = parse_stream_url('https://x/live.ts|User-Agent=My%20UA|Referer=https%3A%2F%2Fx.com')
    assert url == 'https://x/live.ts'
    assert headers == {'User-Agent': 'My UA', 'Referer': 'https://x.com'}
    url2, h2 = parse_stream_url('https://x/live.ts|User-Agent=U&Referer=R')
    assert url2 == 'https://x/live.ts'
    assert h2 == {'User-Agent': 'U', 'Referer': 'R'}


def test_parse_m3u_tolerates_crlf_and_missing_header():
    text = (
        '#EXTINF:-1 tvg-id="c1" group-title="News",CNN, International\r\n'
        '#EXTGRP:World News\r\n'
        '#EXTVLCOPT:http-user-agent=MAG250\r\n'
        '#EXTVLCOPT:http-referrer=https://ref.test/\r\n'
        'https://x.test/live.m3u8\r\n'
        'https://y.test/backup.m3u8\r\n'
    )
    entries, epg_urls = parse_m3u(text)
    assert epg_urls == []
    assert len(entries) == 2
    assert entries[0]['title'] == 'CNN, International'
    assert entries[0]['group'] == 'News'
    assert entries[0]['headers'] == {'User-Agent': 'MAG250', 'Referer': 'https://ref.test/'}
    assert entries[1]['url'] == 'https://y.test/backup.m3u8'
    assert '#EXTGRP:World News' in entries[0]['extra_tags']


def test_parse_m3u_extgrp_and_exthttp_and_kodiprop():
    text = (
        '#EXTM3U url-tvg="https://epg.test/a.xml.gz,https://epg.test/b.xml.gz" '
        'x-tvg-url="https://epg.test/c.xml.gz"\n'
        '#EXTINF:-1,Channel A\n'
        '#EXTGRP:My Custom Group\n'
        '#EXTHTTP:{"headers":{"User-Agent":"UA-HTTP","Origin":"https://o.test"}}\n'
        '#KODIPROP:http-referrer=https://kodi.test/\n'
        'https://x.test/a.ts|User-Agent=UA-PIPE\n'
    )
    entries, epg_urls = parse_m3u(text)
    assert len(entries) == 1
    assert entries[0]['group'] == 'My Custom Group'
    assert entries[0]['headers'] == {
        'User-Agent': 'UA-PIPE',
        'Origin': 'https://o.test',
        'Referer': 'https://kodi.test/',
    }
    assert len(epg_urls) == 3


@pytest.mark.asyncio
async def test_process_source_parses_headers_and_quoted_title(tmp_path):
    builder = _builder(tmp_path)
    text = (
        '#EXTM3U\n'
        '#EXTINF:-1 tvg-id="cnn.id" group-title="News",CNN, HD\n'
        '#EXTVLCOPT:http-user-agent=ChannelUA\n'
        '#EXTVLCOPT:http-referrer=https://ref.test/\n'
        'https://x.test/cnn.m3u8\n'
    )

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self):
            return text

    class _Session:
        def get(self, *args, **kwargs):
            return _Resp()

    builder._get_session = lambda: asyncio.sleep(0, result=_Session())
    await builder.process_source('https://src.test/list.m3u', asyncio.Semaphore(2))
    assert len(builder.unique_links) == 1
    link = builder.unique_links['https://x.test/cnn.m3u8']
    assert link['headers'] == {'User-Agent': 'ChannelUA', 'Referer': 'https://ref.test/'}
    assert link['tvg_id'] == 'cnn.id'


@pytest.mark.asyncio
async def test_check_single_link_channel_ua_overrides_default(tmp_path, monkeypatch):
    builder = _builder(tmp_path)
    seen = []

    async def _fake_try_once(data, clean_url, headers, use_proxy=False):
        seen.append(dict(headers))
        data['_outcome'] = 'online'
        return data, False

    monkeypatch.setattr(builder, '_try_link_once', _fake_try_once)
    data = {
        'url': 'https://x.test/a.m3u8',
        'headers': {'User-Agent': 'ChannelUA', 'Referer': 'https://ref.test/'},
    }
    await builder.check_single_link(data, asyncio.Semaphore(2))
    assert seen[0]['User-Agent'] == 'ChannelUA'
    assert seen[0]['Referer'] == 'https://ref.test/'
    assert builder.health.score('https://x.test/a.m3u8') == ema_score(NEW_SCORE, 100)


def test_classify_status_and_ema_scoring():
    assert classify_status(200) == 'online'
    assert classify_status(200, body_valid=False) == 'error'
    for s in (401, 403, 429, 451):
        assert classify_status(s) == 'blocked'
    for s in (404, 410, 460, 502, 521, 503):
        assert classify_status(s) == 'offline'
    assert BLOCKED_STATUSES == frozenset((401, 403, 429, 451))
    assert FATAL_STATUSES == frozenset((404, 410, 460, 502, 521))
    assert ema_score(50, None) == 50
    assert ema_score(50, 100, 0.3) == pytest.approx(65.0)


def test_health_store_never_retires_blocked_and_persists(tmp_path):
    path = str(tmp_path / 'health.json')
    store = HealthStore(path)
    for _ in range(15):
        store.record('https://blocked.test/a', 'blocked')
    assert store.score('https://blocked.test/a') == NEW_SCORE
    assert not store.is_retired('https://blocked.test/a')

    for _ in range(15):
        store.record('https://dead.test/a', 'offline')
    assert store.score('https://dead.test/a') < 5
    assert store.is_retired('https://dead.test/a')
    assert store.uptime_ratio('https://dead.test/a') == 0.0
    store.save()

    reloaded = HealthStore(path)
    assert reloaded.score('https://dead.test/a') == pytest.approx(store.score('https://dead.test/a'), abs=0.01)
    assert reloaded.is_retired('https://dead.test/a')
    assert reloaded.rank('https://blocked.test/a') > reloaded.rank('https://dead.test/a')


@pytest.mark.asyncio
async def test_try_link_once_records_outcomes(tmp_path, monkeypatch):
    builder = _builder(tmp_path)

    class _Resp:
        def __init__(self, status):
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _Session:
        def __init__(self, status):
            self.status = status

        def get(self, *args, **kwargs):
            return _Resp(self.status)

    builder._get_session = lambda: asyncio.sleep(0, result=_Session(403))
    data = {'url': 'https://x.test/blocked.ts'}
    result, retryable = await builder._try_link_once(data, data['url'], {})
    assert result is None and retryable is True
    assert data['_outcome'] == 'blocked'

    builder._get_session = lambda: asyncio.sleep(0, result=_Session(404))
    result, retryable = await builder._try_link_once(data, data['url'], {})
    assert result is None and retryable is False
    assert data['_outcome'] == 'offline'

    builder._get_session = lambda: asyncio.sleep(0, result=_Session(200))
    result, retryable = await builder._try_link_once(data, data['url'], {})
    assert result is data and retryable is False
    assert data['_outcome'] == 'online'


@pytest.mark.asyncio
async def test_epg_gzip_fallback_to_raw_xml(tmp_path, monkeypatch):
    builder = _builder(tmp_path)
    xml = b'<tv><channel id="c1"/></tv>'

    class _Resp:
        status = 200
        headers = {'Content-Encoding': 'gzip'}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return xml

    class _Session:
        def get(self, *args, **kwargs):
            return _Resp()

    builder._get_session = lambda: asyncio.sleep(0, result=_Session())
    seen = []

    async def _fake_parse(xml_data, epg_url, ws, we):
        seen.append(xml_data)
        return ([], [], {}, {})

    monkeypatch.setattr(builder, '_parse_epg_async', _fake_parse)
    await builder._try_fetch_epg_once('https://x.test/epg.xml.gz',
                                      asyncio.Semaphore(1), None, None)
    assert seen == [xml]


def test_output_emits_vlcoopt_and_request_headers(tmp_path):
    ch = {
        'url': 'https://x.test/a.m3u8',
        'fallback_urls': ['https://y.test/b.m3u8|Referer=https%3A%2F%2Fy.test%2F'],
        'headers': {'User-Agent': 'ChannelUA'},
        'extra_tags': [],
        'name': 'CNN',
        'final_id': 'cnn.id',
        'final_logo': '',
        'group': 'News',
    }
    write_m3u_playlist([ch], str(tmp_path / 'out.m3u'), 'https://epg', 'epg.xml.gz')
    m3u = (tmp_path / 'out.m3u').read_text(encoding='utf-8')
    assert '#EXTVLCOPT:http-user-agent=ChannelUA\nhttps://x.test/a.m3u8' in m3u
    assert '#EXTVLCOPT:http-referrer=https://y.test/\nhttps://y.test/b.m3u8' in m3u

    generate_channels_json([ch], str(tmp_path / 'channels.json'))
    data = json.loads((tmp_path / 'channels.json').read_text(encoding='utf-8'))
    links = data['groups'][0]['channels'][0]['sources'][0]['contents'][0]['streams'][0]['stream_links']
    assert links[0]['request_headers'] == {'User-Agent': 'ChannelUA'}
    assert links[1]['request_headers'] == {'Referer': 'https://y.test/'}
