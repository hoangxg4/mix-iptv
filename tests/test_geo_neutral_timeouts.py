"""Ambiguous-timeout retention and adaptive second pass for geo-skewed runners."""
import asyncio

import pytest

from m3u_builder import M3UBuilder, _HLS_SLOW_TIMEOUT, _AMBIGUOUS_DIE_RUNS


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
            'output_stats': str(tmp_path / 'docs' / 'stats.json'),
            'timeout': 5,
            'stream_timeout': 2,
            'max_workers': 8,
            'spam_keywords': [],
            'die_cleanup_days': 30,
        },
        'cache': {'enabled': False, 'dir': str(tmp_path / '.cache'), 'epg_ttl': 3600},
        'proxy': {'enabled': False, 'socks5': '', 'http': ''},
    }
    cfg['general'].update(overrides)
    return M3UBuilder(cfg)


class _Resp:
    def __init__(self, status=200, body=b'#EXTM3U\n#EXTINF:4,\nseg.ts\n',
                 ct='application/vnd.apple.mpegurl'):
        self.status = status
        self.headers = {'Content-Type': ct}
        self.url = 'https://x.test/vtv1/playlist-pre_1080p.m3u8'
        self.body = body
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def read(self, _n=4096):
        return self.body


class _TimeoutSession:
    closed = False

    def get(self, *args, **kwargs):
        raise asyncio.TimeoutError()


class _StatusSession:
    closed = False

    def __init__(self, status):
        self.status = status

    def get(self, *args, **kwargs):
        if self.status == 200:
            return _Resp()
        return _Resp(self.status, b'', 'text/html')


@pytest.mark.asyncio
async def test_timeout_link_kept_until_three_consecutive_runs(tmp_path):
    url = 'https://x.test/vtv1/playlist-pre_1080p.m3u8'
    for run in range(1, _AMBIGUOUS_DIE_RUNS + 1):
        builder = _builder(tmp_path)
        builder._load_timeout_streaks()
        builder._session = _TimeoutSession()
        data = {'url': url, 'name': 'VTV1'}
        result = await builder.check_single_link(data, asyncio.Semaphore(2))
        builder._save_timeout_streaks()
        if run < _AMBIGUOUS_DIE_RUNS:
            assert result is data
            assert result['_ambiguous'] is True
            assert result['_outcome'] == 'timeout'
        else:
            assert result is None
    assert builder.timeout_streaks == {url: _AMBIGUOUS_DIE_RUNS}


@pytest.mark.asyncio
async def test_definitive_failure_and_online_clear_timeout_streak(tmp_path):
    url = 'https://x.test/vtv1/playlist-pre_1080p.m3u8'
    builder = _builder(tmp_path)
    builder._session = _TimeoutSession()
    await builder.check_single_link({'url': url, 'name': 'VTV1'}, asyncio.Semaphore(2))
    assert builder.timeout_streaks[url] == 1

    builder._session = _StatusSession(404)
    assert await builder.check_single_link({'url': url, 'name': 'VTV1'}, asyncio.Semaphore(2)) is None
    assert url not in builder.timeout_streaks

    builder._session = _TimeoutSession()
    result = await builder.check_single_link({'url': url, 'name': 'VTV1'}, asyncio.Semaphore(2))
    assert result is not None
    assert builder.timeout_streaks[url] == 1

    builder._session = _StatusSession(200)
    ok = await builder.check_single_link({'url': url, 'name': 'VTV1'}, asyncio.Semaphore(2))
    assert ok is not None and ok['_outcome'] == 'online'
    assert builder.timeout_streaks == {}
    builder._save_timeout_streaks()
    assert builder._load_timeout_streaks() is None
    assert builder.timeout_streaks == {}


@pytest.mark.asyncio
async def test_slow_hls_second_pass_rescues_timeout_with_low_concurrency(tmp_path):
    url = 'https://x.test/vtv1/playlist-pre_1080p.m3u8'
    builder = _builder(tmp_path)
    seen = []
    active = 0
    peak = 0

    class _SlowSession:
        closed = False

        def get(self, *args, **kwargs):
            nonlocal active, peak
            total = kwargs['timeout'].total
            seen.append(total)
            active += 1
            peak = max(peak, active)
            if total < _HLS_SLOW_TIMEOUT:
                active -= 1
                raise asyncio.TimeoutError()
            active -= 1
            return _Resp()

    builder._get_session = lambda: asyncio.sleep(0, result=_SlowSession())
    builder.unique_links = {
        url: {'url': url, 'name': 'VTV1'},
        'https://x.test/dead.m3u8': {'url': 'https://x.test/dead.m3u8', 'name': 'DEAD'},
    }

    orig_try = builder._try_link_once

    async def try_once(data, clean_url, headers, use_proxy=False, timeout=None):
        if 'dead.m3u8' in clean_url:
            return None, False
        return await orig_try(data, clean_url, headers, use_proxy=use_proxy, timeout=timeout)

    builder._try_link_once = try_once
    working = await builder._check_all_links()
    assert len(working) == 1
    assert working[0]['_outcome'] == 'online'
    assert '_ambiguous' not in working[0]
    assert 10 in seen and _HLS_SLOW_TIMEOUT in seen
    assert peak <= 3
    assert builder.timeout_streaks == {}


@pytest.mark.asyncio
async def test_slow_second_pass_only_retries_hls(tmp_path):
    url = 'https://x.test/live?channel=vtv1'
    builder = _builder(tmp_path)
    seen = []

    class _SlowSession:
        closed = False

        def get(self, *args, **kwargs):
            seen.append(kwargs['timeout'].total)
            raise asyncio.TimeoutError()

    builder._get_session = lambda: asyncio.sleep(0, result=_SlowSession())
    builder.unique_links = {url: {'url': url, 'name': 'VTV1'}}
    working = await builder._check_all_links()
    assert len(working) == 1
    assert seen == [2]


def test_timeout_streak_rank_below_online(tmp_path):
    builder = _builder(tmp_path)
    url = 'https://x.test/vtv1/playlist-pre_1080p.m3u8'
    builder.health.record(url, 'timeout')
    assert builder.health.rank(url) < builder.health.rank('https://x.test/healthy.m3u8')


@pytest.mark.asyncio
async def test_slow_second_pass_spreads_across_hosts(tmp_path, monkeypatch):
    monkeypatch.setattr('m3u_builder._MAX_SLOW_RETRIES', 3)
    builder = _builder(tmp_path)
    seen = []

    class _SlowSession:
        closed = False

        def get(self, *args, **kwargs):
            seen.append((kwargs['timeout'].total, args[0]))
            if kwargs['timeout'].total < _HLS_SLOW_TIMEOUT:
                raise asyncio.TimeoutError()
            return _Resp()

    builder._get_session = lambda: asyncio.sleep(0, result=_SlowSession())
    builder.unique_links = {
        f'https://bulk.test/ch{i}.m3u8': {'url': f'https://bulk.test/ch{i}.m3u8', 'name': f'C{i}'}
        for i in range(5)
    }
    builder.unique_links['https://vtv.test/vtv1.m3u8'] = {
        'url': 'https://vtv.test/vtv1.m3u8', 'name': 'VTV1'
    }
    working = await builder._check_all_links()
    slow_urls = [u for t, u in seen if t == _HLS_SLOW_TIMEOUT]
    assert 'https://vtv.test/vtv1.m3u8' in slow_urls


@pytest.mark.asyncio
@pytest.mark.parametrize('url,keep', [
    ('https://vtvgo.vn/channel/vtv1', False),
    ('https://x.test/watch/vtv1.html', False),
    ('https://x.test/tv/', False),
    ('https://vtvgolive-sctvdrm.vtvdigital.vn/manifest/vtv1/playlist-pre_1080p.m3u8', True),
    ('https://vmttv.dpdns.org/tv360/?id=vtv2', True),
])
async def test_web_page_timeouts_are_never_retained(tmp_path, url, keep):
    builder = _builder(tmp_path)
    builder._session = _TimeoutSession()
    data = {'url': url, 'name': 'T'}
    result = await builder.check_single_link(data, asyncio.Semaphore(2))
    assert (result is data) is keep
    assert (url in builder.timeout_streaks) is keep
