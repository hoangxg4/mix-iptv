"""Tests for Xtream Codes and Stalker Portal provider support."""
import asyncio
import json

import aiohttp
import pytest
from aiohttp import web

import m3u_builder
from providers import (
    StalkerPortal, fetch_xtream, parse_provider_line, provider_label,
    stalker_stream_url, xtream_epg_url, xtream_stream_url,
)


@pytest.mark.parametrize('line,expected', [
    ('xtream://alice:secret@example.com:8080', {
        'kind': 'xtream', 'base': 'http://example.com:8080',
        'user': 'alice', 'password': 'secret',
    }),
    ('xtreams://alice:s%40cret@example.com/base/', {
        'kind': 'xtream', 'base': 'https://example.com/base',
        'user': 'alice', 'password': 's@cret',
    }),
    ('https://example.com/player_api.php?username=a&password=b', {
        'kind': 'xtream', 'base': 'https://example.com',
        'user': 'a', 'password': 'b',
    }),
    ('stalker://00:1A:79:00:13:08@7le.pro/c', {
        'kind': 'stalker', 'portal': 'http://7le.pro/c',
        'mac': '00:1A:79:00:13:08',
    }),
    ('http://dinomultiservice.online:80/c|MAC=00:1A:79:AE:6A:F7 [DIE]', {
        'kind': 'stalker', 'portal': 'http://dinomultiservice.online:80/c',
        'mac': '00:1A:79:AE:6A:F7',
    }),
])
def test_parse_provider_line(line, expected):
    info = parse_provider_line(line)
    assert info is not None
    for key, value in expected.items():
        assert info[key] == value
    assert 'secret' not in provider_label(info)
    assert 's@cret' not in provider_label(info)


@pytest.mark.parametrize('line', [
    '', '# comment', 'https://example.com/list.m3u',
    'xtream://onlyuser@example.com', 'stalker://BADMAC@example.com/c',
])
def test_parse_provider_line_rejects_non_providers(line):
    assert parse_provider_line(line) is None


@pytest.mark.parametrize('line,kind', [
    ('xtream://alice:secret@example.com', 'xtream'),
    ('stalker://00:1A:79:00:13:08@7le.pro/c', 'stalker'),
    ('http://example.com/c|MAC=00:1A:79:AE:6A:F7', 'stalker'),
])
def test_parse_provider_line_expected_kind(line, kind):
    assert parse_provider_line(line, kind)['kind'] == kind
    assert parse_provider_line(line, 'stalker' if kind == 'xtream' else 'xtream') is None


def test_split_provider_files_keep_comments_and_filter_kind(tmp_path):
    xtream = tmp_path / 'xtream_sources.txt'
    stalker = tmp_path / 'stalker_sources.txt'
    xtream.write_text('# xtream list\nxtream://u:p@x.test\nstalker://00:1A:79:00:13:08@y.test/c\n',
                      encoding='utf-8')
    stalker.write_text('# stalker list\nstalker://00:1A:79:00:13:08@y.test/c [DIE]\n',
                       encoding='utf-8')
    cfg = m3u_builder.load_config()
    cfg['general'].update({
        'xtream_source_file': str(xtream),
        'stalker_source_file': str(stalker),
        'source_file': str(tmp_path / 'sources.txt'),
    })
    cfg['cache']['enabled'] = False
    cfg['proxy']['enabled'] = False
    builder = m3u_builder.M3UBuilder(cfg)
    xlines, xentries, xpruned = builder._read_provider_entries(str(xtream), 'xtream')
    slines, sentries, spruned = builder._read_provider_entries(str(stalker), 'stalker')
    assert list(xentries) == ['xtream://u:p@x.test']
    assert list(sentries) == ['stalker://00:1A:79:00:13:08@y.test/c']
    assert xpruned == spruned == 0
    builder.source_status['stalker://00:1A:79:00:13:08@y.test/c'] = False
    builder._write_provider_entries(str(stalker), slines, sentries)
    assert stalker.read_text(encoding='utf-8') == (
        f'# stalker list\nstalker://00:1A:79:00:13:08@y.test/c [DIE {m3u_builder.date_stamp().isoformat()}]\n'
    )
    assert xtream.read_text(encoding='utf-8').startswith('# xtream list\n')


def test_stream_url_helpers():
    base, user, password = 'http://x.test', 'u', 'p@ss'
    row = {'stream_id': 42, 'stream_type': 'm3u8'}
    assert xtream_stream_url(base, user, password, row) == (
        'http://x.test/live/u/p%40ss/42.m3u8'
    )
    assert xtream_stream_url(base, user, password, {
        'stream_id': '7', 'direct_source': 'http://cdn.test/s.ts'
    }) == 'http://cdn.test/s.ts'
    assert xtream_epg_url(base, user, password) == (
        'http://x.test/xmltv.php?username=u&password=p%40ss'
    )
    assert stalker_stream_url({'cmd': 'ffmpeg http://p.test/live?mac=AA'}, '') == (
        'http://p.test/live?mac=AA'
    )
    assert stalker_stream_url({'cmd': 'ffmpeg 794073'}, 'http://p.test/c') == ''
    assert 460 in m3u_builder._FATAL_HTTP_STATUSES


@pytest.fixture
async def provider_server():
    async def xtream(request):
        params = request.rel_url.query
        if params.get('username') != 'demo' or params.get('password') != 'pass':
            return web.json_response({'user_info': {'auth': 0, 'status': 'Banned'}})
        action = params.get('action')
        if action == 'get_live_categories':
            return web.json_response([
                {'category_id': '1', 'category_name': 'News'},
                {'category_id': '2', 'category_name': 'Sports'},
            ])
        if action == 'get_live_streams':
            return web.json_response({'data': [
                {'stream_id': 101, 'name': 'Demo News', 'category_id': '1',
                 'epg_channel_id': 'demo.news', 'stream_icon': '',
                 'stream_type': 'm3u8'},
                {'stream_id': '102', 'name': 'Demo Sports', 'category_id': '2',
                 'direct_source': 'http://cdn.test/sports.ts'},
            ]})
        return web.json_response({'user_info': {'auth': 1, 'status': 'Active'}})

    async def stalker_api(request):
        assert 'MAG200' in request.headers.get('User-Agent', '')
        assert 'mac=00%3A1A%3A79%3A00%3A13%3A08' in request.headers.get('Cookie', '')
        action = request.rel_url.query.get('action')
        if action == 'handshake':
            return web.Response(
                text=json.dumps({'js': {'token': 'TOK123', 'random': 'RND'}}),
                content_type='text/javascript',
            )
        assert 'Bearer TOK123' == request.headers.get('Authorization')
        if action == 'get_profile':
            return web.Response(text=json.dumps({'js': {'id': 1}}),
                                content_type='text/javascript')
        if action == 'get_genres':
            return web.Response(
                text=json.dumps({'js': [
                    {'id': '*', 'title': 'All'}, {'id': '10', 'title': 'News'},
                ]}),
                content_type='text/javascript',
            )
        if action == 'get_all_channels':
            return web.Response(text=json.dumps({'js': {'data': [
                {'id': '55', 'name': 'Stalker News', 'tv_genre_id': '10',
                 'xmltv_id': 'stalker.news',
                 'cmd': 'ffmpeg http://portal.test/play/live.php?stream=55'},
                {'id': '56', 'name': 'Stalker NoUrl', 'tv_genre_id': '10',
                 'cmd': 'ffmpeg 56'},
            ]}}), content_type='text/javascript')
        if action == 'create_link':
            return web.Response(
                text=json.dumps({'js': {'cmd': 'ffmpeg http://portal.test/minted/56.ts'}}),
                content_type='text/javascript',
            )
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get('/player_api.php', xtream)
    app.router.add_get('/c/portal.php', stalker_api)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    server = site._server
    server.port = server.sockets[0].getsockname()[1]
    try:
        yield server
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_xtream_auth_and_catalogue(provider_server):
    base = f'http://127.0.0.1:{provider_server.port}'
    info = {'kind': 'xtream', 'base': base, 'user': 'demo', 'password': 'pass'}
    async with aiohttp.ClientSession() as session:
        cats, streams, epg = await fetch_xtream(session, info)
        assert [c['category_name'] for c in cats] == ['News', 'Sports']
        assert len(streams) == 2
        assert epg == f'{base}/xmltv.php?username=demo&password=pass'
        bad = dict(info, password='wrong')
        with pytest.raises(ValueError, match='auth rejected'):
            await fetch_xtream(session, bad)


@pytest.mark.asyncio
async def test_stalker_handshake_and_channels(provider_server):
    base = f'http://127.0.0.1:{provider_server.port}'
    portal = StalkerPortal(f'{base}/c', '00:1A:79:00:13:08', timeout=5)
    async with aiohttp.ClientSession() as session:
        genres, channels = await portal.fetch_channels(session)
        assert genres == {'10': 'News'}
        assert len(channels) == 2
        assert stalker_stream_url(channels[0], f'{base}/c') == (
            'http://portal.test/play/live.php?stream=55'
        )
        assert await portal.create_link(session, '56') == 'http://portal.test/minted/56.ts'


@pytest.mark.asyncio
async def test_process_provider_adds_channels_and_epg(provider_server, tmp_path):
    base = f'http://127.0.0.1:{provider_server.port}'
    cfg = m3u_builder.load_config()
    cfg['general'].update({
        'source_file': str(tmp_path / 'sources.txt'),
        'xtream_source_file': str(tmp_path / 'xtream_sources.txt'),
        'stalker_source_file': str(tmp_path / 'stalker_sources.txt'),
        'output_file': str(tmp_path / 'playlist.m3u'),
        'output_epg': str(tmp_path / 'epg.xml.gz'),
        'output_channels': str(tmp_path / 'channels.json'),
        'output_stats': str(tmp_path / 'stats.json'),
        'timeout': 5,
    })
    cfg['cache']['enabled'] = False
    cfg['proxy']['enabled'] = False
    builder = m3u_builder.M3UBuilder(cfg)
    sem = asyncio.Semaphore(10)
    await builder.process_provider(f'xtream://demo:pass@127.0.0.1:{provider_server.port}', sem)
    await builder.process_provider(
        f'stalker://00:1A:79:00:13:08@127.0.0.1:{provider_server.port}/c', sem)
    await builder.close()

    names = {item['name'] for item in builder.unique_links.values()}
    assert {'DEMO NEWS', 'DEMO SPORTS', 'STALKER NEWS'} <= names
    assert f'{base}/xmltv.php?username=demo&password=pass' in builder.epg_urls
    by_name = {item['name']: item for item in builder.unique_links.values()}
    assert by_name['DEMO NEWS']['group'] == 'Tin Tức'
    assert by_name['STALKER NEWS']['tvg_id'] == 'stalker.news'
