import asyncio
import os

import aiohttp
import pytest

from config import DEFAULT_CONFIG, load_config
from m3u_builder import M3UBuilder, _ProxiedSession


def _builder(tmp_path, **overrides):
    cfg = load_config('config.yaml')
    cfg['general'].update({
        'source_file': str(tmp_path / 'sources.txt'),
        'epg_source_file': str(tmp_path / 'epg_sources.txt'),
        'output_file': str(tmp_path / 'playlist.m3u'),
        'output_epg': str(tmp_path / 'epg.xml.gz'),
        'output_channels': str(tmp_path / 'channels.json'),
        'output_stats': str(tmp_path / 'stats.json'),
        'timeout': 3,
        'stream_timeout': 1,
        'max_workers': 4,
    })
    cfg['cache']['enabled'] = False
    cfg['proxy'] = {'enabled': True, 'socks5': '', 'http': ''}
    cfg.update(overrides)
    return M3UBuilder(cfg)


def test_default_config_has_http_proxy_field():
    assert DEFAULT_CONFIG['proxy']['http'] == ''
    assert load_config('config.yaml')['proxy']['http'] == os.environ.get('HTTP_PROXY', '')


def test_proxy_url_prefers_socks5_over_http(tmp_path):
    builder = _builder(tmp_path)
    assert builder.proxy_url == ''
    builder.proxy_http = 'http://127.0.0.1:8080'
    assert builder.proxy_url == 'http://127.0.0.1:8080'
    builder.proxy_socks5 = 'socks5://127.0.0.1:1080'
    assert builder.proxy_url == 'socks5://127.0.0.1:1080'


class _HlsResponse:
    status = 200
    headers = {'Content-Type': 'application/vnd.apple.mpegurl'}
    url = 'https://example.invalid/vtv1/playlist.m3u8'

    class _Content:
        async def read(self, n=4096):
            return b'#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:6,\nseg.ts\n'

    content = _Content()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_http_proxy_session_binds_proxy_to_requests(tmp_path):
    builder = _builder(tmp_path)
    builder.proxy_http = 'http://user:pass@127.0.0.1:8080'
    session = await builder._get_proxy_session()
    assert isinstance(session, _ProxiedSession)
    assert not session.closed
    assert session.connector is not None

    captured = {}

    def fake_get(*args, **kwargs):
        captured.update(kwargs)
        return _HlsResponse()

    session._session.get = fake_get
    session._session.head = fake_get
    async with session.get('http://example.invalid/live.m3u8') as resp:
        assert resp.status == 200
    assert captured['proxy'] == 'http://user:pass@127.0.0.1:8080'
    await builder.close()
    assert session.closed


@pytest.mark.asyncio
async def test_http_proxy_rescues_hls_timeout(tmp_path):
    builder = _builder(tmp_path)
    builder.proxy_http = 'http://127.0.0.1:8080'
    proxy_calls = []

    class DirectSession:
        closed = False

        def get(self, *args, **kwargs):
            raise asyncio.TimeoutError()

    class ProxySession:
        closed = False

        def get(self, *args, **kwargs):
            assert kwargs.get('proxy') == 'http://127.0.0.1:8080'
            proxy_calls.append(1)
            return _HlsResponse()

    builder._session = DirectSession()
    proxy_session = _ProxiedSession(ProxySession(), builder.proxy_url)
    builder._get_proxy_session = lambda: asyncio.sleep(0, result=proxy_session)
    result = await builder.check_single_link(
        {'url': 'https://example.invalid/vtv1/playlist.m3u8', 'name': 'VTV1'},
        asyncio.Semaphore(4),
    )
    assert result is not None
    assert proxy_calls == [1]


@pytest.mark.asyncio
async def test_hls_proxy_retry_uses_extended_timeout(tmp_path):
    builder = _builder(tmp_path)
    builder.proxy_http = 'http://127.0.0.1:8080'
    seen = []

    class DirectSession:
        closed = False

        def get(self, *args, **kwargs):
            raise asyncio.TimeoutError()

    class ProxySession:
        closed = False

        def get(self, *args, **kwargs):
            seen.append(kwargs['timeout'].total)
            return _HlsResponse()

    builder._session = DirectSession()
    builder._get_proxy_session = lambda: asyncio.sleep(
        0, result=_ProxiedSession(ProxySession(), builder.proxy_url)
    )
    result = await builder.check_single_link(
        {'url': 'https://example.invalid/vtv1/playlist.m3u8', 'name': 'VTV1'},
        asyncio.Semaphore(4),
    )
    assert result is not None
    assert seen == [10]


@pytest.mark.asyncio
async def test_hls_direct_uses_extended_timeout(tmp_path):
    builder = _builder(tmp_path)
    seen = []

    class DirectSession:
        closed = False

        def get(self, *args, **kwargs):
            seen.append(kwargs['timeout'].total)
            return _HlsResponse()

    builder._session = DirectSession()
    result = await builder.check_single_link(
        {'url': 'https://example.invalid/vtv1/playlist.m3u8', 'name': 'VTV1'},
        asyncio.Semaphore(4),
    )
    assert result is not None
    assert seen == [10]


@pytest.mark.asyncio
async def test_http_proxy_url_in_socks5_field_uses_http_transport(tmp_path):
    builder = _builder(tmp_path)
    builder.proxy_socks5 = 'http://127.0.0.1:8080'
    session = await builder._get_proxy_session()
    assert isinstance(session, _ProxiedSession)
    assert isinstance(session.connector, aiohttp.TCPConnector)
    await builder.close()
