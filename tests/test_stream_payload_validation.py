"""Tests for content-based stream/source validation and rank accuracy."""
import asyncio

import pytest

from health import HealthStore
from m3u_builder import M3UBuilder, _classify_payload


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


def _fake_session(status, content_type, body):
    class _Resp:
        def __init__(self):
            self.status = status
            self.headers = {'Content-Type': content_type}
            self.charset = 'utf-8'
            self.url = 'https://x.test/stream'
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self, _n=4096):
            return body

    class _Session:
        def get(self, *args, **kwargs):
            return _Resp()

        def head(self, *args, **kwargs):
            return _Resp()

    return _Session()


def test_classify_payload_recognises_pages_and_streams():
    assert _classify_payload('text/html; charset=utf-8', b'<html><body>VTV</body></html>') == 'html'
    assert _classify_payload('', b'<!DOCTYPE html>\n<html>') == 'html'
    assert _classify_payload('application/json', b'{"channels": []}') == 'json'
    assert _classify_payload('application/vnd.apple.mpegurl', b'#EXTM3U\n') == 'hls'
    assert _classify_payload('', b'#EXTM3U\n#EXTINF:4,\nseg.ts\n') == 'hls'
    assert _classify_payload('application/dash+xml', b'<MPD></MPD>') == 'dash'
    assert _classify_payload('video/mp2t', b'\x47\x40\x00\x10') == 'stream'


@pytest.mark.asyncio
@pytest.mark.parametrize('url,ct,body', [
    ('https://vtvgo.vn/channel/vtv1', 'text/html; charset=utf-8',
     b'<!DOCTYPE html><html><body>Next.js page</body></html>'),
    ('https://vtvgo.vn/channel/vtv3', 'application/json', b'{"error": "not a stream"}'),
    ('https://x.test/live/play.m3u8?token=abc', 'text/html', b'<html>404 page</html>'),
])
async def test_try_link_once_rejects_web_pages(tmp_path, url, ct, body):
    builder = _builder(tmp_path)
    builder._get_session = lambda: asyncio.sleep(0, result=_fake_session(200, ct, body))
    data = {'url': url}
    result, retryable = await builder._try_link_once(data, url, {})
    assert result is None
    assert retryable is False
    assert data['_outcome'] == 'offline'


@pytest.mark.asyncio
async def test_try_link_once_accepts_hls_behind_query_url(tmp_path):
    builder = _builder(tmp_path)
    m3u8 = b'#EXTM3U\n#EXTINF:4,\nseg1.ts\n'
    builder._get_session = lambda: asyncio.sleep(
        0, result=_fake_session(200, 'application/vnd.apple.mpegurl', m3u8))
    url = 'https://x.test/api/live.php?channel=vtv1'
    data = {'url': url}
    result, retryable = await builder._try_link_once(data, url, {})
    assert result is data
    assert retryable is False
    assert data['_outcome'] == 'online'


def test_rank_prefers_real_hls_over_page_with_equal_health():
    store = HealthStore('/dev/null')
    hls = 'https://vtvgolive.vtvdigital.vn/manifest/vtv1/playlist.m3u8'
    page = 'https://vtvgo.vn/channel/vtv1'
    assert store.rank(hls, has_user_agent=True) > store.rank(page)
    assert store.rank(hls) == store.rank(hls, has_user_agent=True)


@pytest.mark.asyncio
async def test_source_die_requires_two_consecutive_failures(tmp_path):
    builder = _builder(tmp_path)
    builder.cache_enabled = True
    url = 'https://flaky.test/list.m3u'
    builder._fetch_source_once = lambda *a, **kw: asyncio.sleep(0, result=None)

    await builder.process_source(url, asyncio.Semaphore(1))
    assert builder.source_status.get(url, True) is True
    await builder.process_source(url, asyncio.Semaphore(1))
    assert builder.source_status[url] is False

    builder._fetch_source_once = lambda *a, **kw: asyncio.sleep(
        0, result='#EXTM3U\n#EXTINF:-1,VTV1\nhttps://x.test/vtv1.m3u8\n')
    builder.add_channel = lambda *a, **kw: None
    await builder.process_source(url, asyncio.Semaphore(1))
    assert builder.source_status[url] is False
    await builder.process_source(url, asyncio.Semaphore(1))
    assert builder.source_status[url] is True

    builder._fetch_source_once = lambda *a, **kw: asyncio.sleep(0, result=None)
    await builder.process_source(url, asyncio.Semaphore(1))
    assert builder.source_status[url] is True
    await builder.process_source(url, asyncio.Semaphore(1))
    assert builder.source_status[url] is False


@pytest.mark.asyncio
async def test_existing_die_marker_survives_single_failure(tmp_path):
    builder = _builder(tmp_path)
    builder.cache_enabled = True
    url = 'https://dead.test/list.m3u'
    src = tmp_path / 'sources.txt'
    src.write_text(f'{url} [DIE 2026-12-27]\n', encoding='utf-8')
    urls, _ = builder._read_sources_file()
    assert urls == [url]
    builder._fetch_source_once = lambda *a, **kw: asyncio.sleep(0, result=None)
    await builder.process_source(url, asyncio.Semaphore(1))
    builder._write_sources_file(urls)
    assert '[DIE 2026-12-27]' in src.read_text(encoding='utf-8')

    builder._fetch_source_once = lambda *a, **kw: asyncio.sleep(
        0, result='#EXTM3U\n#EXTINF:-1,VTV1\nhttps://x.test/vtv1.m3u8\n')
    builder.add_channel = lambda *a, **kw: None
    await builder.process_source(url, asyncio.Semaphore(1))
    builder._write_sources_file(urls)
    assert '[DIE 2026-12-27]' in src.read_text(encoding='utf-8')
    await builder.process_source(url, asyncio.Semaphore(1))
    builder._write_sources_file(urls)
    assert src.read_text(encoding='utf-8') == f'{url}\n'


@pytest.mark.asyncio
async def test_fetch_source_once_rejects_html_body(tmp_path):
    builder = _builder(tmp_path)
    builder.cache_enabled = True
    builder._get_session = lambda: asyncio.sleep(
        0, result=_fake_session(200, 'text/html', b'<html>Cloudflare</html>'))
    assert await builder._fetch_source_once('https://x.test/list.m3u', {}) is None


@pytest.mark.asyncio
async def test_fetch_source_once_keeps_html_with_embedded_m3u(tmp_path):
    builder = _builder(tmp_path)
    builder.cache_enabled = True
    body = b'<html><body><pre>#EXTINF:-1,VTV1\nhttps://x.test/vtv1.m3u8\n</pre></body></html>'
    builder._get_session = lambda: asyncio.sleep(
        0, result=_fake_session(200, 'text/html', body))
    assert await builder._fetch_source_once('https://x.test/blog', {}) == body.decode()


@pytest.mark.asyncio
@pytest.mark.parametrize('url,retryable', [
    ('https://vtvgolive-sctvdrm.vtvdigital.vn/manifest/vtv1/playlist-pre_1080p.m3u8', True),
    ('https://x.test/live?name=vtv1', False),
])
async def test_hls_timeout_retries_via_proxy(tmp_path, url, retryable):
    builder = _builder(tmp_path)
    builder.proxy_enabled = True
    builder.proxy_socks5 = 'socks5://127.0.0.1:1080'

    class _TimeoutSession:
        def get(self, *args, **kwargs):
            raise asyncio.TimeoutError()

    builder._get_session = lambda: asyncio.sleep(0, result=_TimeoutSession())
    ok = _fake_session(200, 'application/vnd.apple.mpegurl',
                       b'#EXTM3U\n#EXTINF:4,\nseg1.ts\n')
    builder._get_proxy_session = lambda: asyncio.sleep(0, result=ok)
    data = {'url': url}
    result, should_retry = await builder._try_link_once(data, url, {}, use_proxy=False)
    assert should_retry is retryable
    assert data['_outcome'] == 'timeout'


@pytest.mark.asyncio
async def test_fetch_source_once_handles_non_utf8_playlist(tmp_path):
    builder = _builder(tmp_path)
    body = b'#EXTINF:-1,K\xe8n h\xf3a\nhttps://x.test/vtv1.m3u8\n'
    builder._get_session = lambda: asyncio.sleep(
        0, result=_fake_session(200, '', body))
    text = await builder._fetch_source_once('https://x.test/list.m3u', {})
    assert 'https://x.test/vtv1.m3u8' in text
