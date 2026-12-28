"""Regression tests for bugs found while reading the repo.

(a) config.load_config used a shallow copy, so YAML overrides (including the
    SOCKS5 proxy credentials) leaked into the module-level DEFAULT_CONFIG and
    into every later M3UBuilder instance.
(b) epg.programme_in_window compared an offset-naive datetime (EPG feeds
    without a ±HHMM offset) against an aware window and raised TypeError,
    which aborted the whole EPG export.
"""
import copy
import gzip
import asyncio
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
from config import DEFAULT_CONFIG, load_config
from epg import parse_xmltv_datetime, programme_in_window, to_utc
from m3u_builder import M3UBuilder


# ---------------------------------------------------------------------------
# (a) load_config must not mutate DEFAULT_CONFIG
# ---------------------------------------------------------------------------

@pytest.fixture
def pristine_defaults():
    """Snapshot DEFAULT_CONFIG so a polluting test can't leak into others."""
    snapshot = copy.deepcopy(DEFAULT_CONFIG)
    yield snapshot
    DEFAULT_CONFIG.clear()
    DEFAULT_CONFIG.update(copy.deepcopy(snapshot))


def test_load_config_does_not_mutate_defaults(pristine_defaults):
    """Loading config.yaml must leave DEFAULT_CONFIG untouched."""
    load_config('config.yaml')
    assert DEFAULT_CONFIG == pristine_defaults


def test_load_config_proxy_credentials_stay_in_loaded_config():
    """An override present in config.yaml lives in the loaded dict only."""
    cfg = load_config('config.yaml')
    assert cfg['proxy']['socks5'] == config_module.load_config('config.yaml')['proxy']['socks5']
    # ... and never in the shared defaults.
    assert DEFAULT_CONFIG['proxy']['socks5'] == ''


def test_load_config_returns_independent_nested_dicts():
    """Mutating a loaded config must not affect defaults or other instances."""
    first = load_config('config.yaml')
    first['general']['timeout'] = 999
    first['proxy']['socks5'] = 'socks5://leak:leak@example:1080'

    second = load_config('config.yaml')
    assert second['general']['timeout'] != 999
    assert DEFAULT_CONFIG['general']['timeout'] != 999
    assert DEFAULT_CONFIG['proxy']['socks5'] == ''


def test_load_config_missing_file_uses_defaults_without_alias():
    """Falling back to defaults still yields an independent dict."""
    cfg = load_config('definitely-not-here.yaml')
    cfg['cache']['dir'] = '.cache-changed'
    assert DEFAULT_CONFIG['cache']['dir'] == '.cache'


# ---------------------------------------------------------------------------
# (b) programme_in_window must tolerate naive / aware mixes
# ---------------------------------------------------------------------------

def _prog(start):
    return ET.fromstring(f'<programme channel="x" start="{start}"><title>T</title></programme>')


def test_programme_in_window_naive_start_no_longer_raises():
    """EPG timestamps without a timezone offset must not raise TypeError."""
    now = datetime.now(timezone.utc)
    prog = _prog('20261201120000')  # no ±HHMM
    assert programme_in_window(prog, now - timedelta(days=1), now + timedelta(days=7)) is not None


def test_programme_in_window_naive_start_inside_window():
    window_start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    window_end = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
    assert programme_in_window(_prog('20261201120000'), window_start, window_end) is True


def test_programme_in_window_naive_start_outside_window():
    window_start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    window_end = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
    assert programme_in_window(_prog('20261101120000'), window_start, window_end) is False


def test_programme_in_window_aware_start_offset_is_respected():
    """+0700 at 2026-12-01 06:00 == 2026-11-30 23:00 UTC -> before the window."""
    window_start = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    window_end = datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc)
    assert programme_in_window(_prog('20261201060000 +0700'), window_start, window_end) is False
    assert programme_in_window(_prog('20261201080000 +0700'), window_start, window_end) is True


def test_programme_in_window_naive_window_with_aware_start():
    """Naive window + aware programme is also a safe comparison."""
    window_start = datetime(2026, 12, 1, 0, 0)
    window_end = datetime(2026, 12, 2, 0, 0)
    assert programme_in_window(_prog('20261201120000 +0700'), window_start, window_end) is True


def test_programme_in_window_unparseable_start_is_kept():
    window_start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    window_end = datetime(2026, 12, 2, tzinfo=timezone.utc)
    assert programme_in_window(_prog(''), window_start, window_end) is True


def test_parse_xmltv_datetime_pads_short_form():
    """Date-only values are padded, not rejected."""
    assert parse_xmltv_datetime('20261201') == datetime(2026, 12, 1, 0, 0, 0)


def test_to_utc_clamps_out_of_range_positive_offset():
    dt = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=14)))
    assert to_utc(dt) == datetime.min.replace(tzinfo=timezone.utc)


def test_to_utc_clamps_out_of_range_negative_offset():
    dt = datetime(9999, 12, 31, 23, 0, tzinfo=timezone(-timedelta(hours=14)))
    assert to_utc(dt) == datetime.max.replace(tzinfo=timezone.utc)


def test_to_utc_normal_aware_conversion_is_unchanged():
    dt = datetime(2026, 12, 1, 6, 0, tzinfo=timezone(timedelta(hours=7)))
    assert to_utc(dt) == datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize('start', [
    '00010101000000 +1400',
    '99991231235959 -1400',
    '00010101000000 +2359',
    '99991231235959 -2359',
])
def test_programme_in_window_extreme_offset_dates_do_not_raise(start):
    window_start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    window_end = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert programme_in_window(_prog(start), window_start, window_end) is False


@pytest.mark.asyncio
async def test_run_closes_session_on_exception(tmp_path, monkeypatch):
    source = tmp_path / 'sources.txt'
    source.write_text('http://example.invalid/live.m3u8\n', encoding='utf-8')
    cfg = load_config('config.yaml')
    cfg['general']['source_file'] = str(source)
    cfg['cache']['enabled'] = False
    builder = M3UBuilder(cfg)
    sessions = []

    async def boom(self, url, sem):
        sessions.append(await self._get_session())
        raise RuntimeError('simulated phase failure')

    monkeypatch.setattr(M3UBuilder, 'process_source', boom)
    with pytest.raises(RuntimeError, match='simulated phase failure'):
        await builder.run()
    assert len(sessions) == 1 and sessions[0].closed
    assert builder._session is None


# ---------------------------------------------------------------------------
# config.yaml must not carry credentials, but may reference env vars
# ---------------------------------------------------------------------------

def test_env_placeholders_expand(monkeypatch, tmp_path):
    cfg_file = tmp_path / 'c.yaml'
    cfg_file.write_text("proxy:\n  enabled: true\n  socks5: ${SOCKS5_TEST_URL}\n", encoding='utf-8')
    monkeypatch.setenv('SOCKS5_TEST_URL', 'socks5://u:p@host:1080')
    assert load_config(str(cfg_file))['proxy']['socks5'] == 'socks5://u:p@host:1080'


def test_env_placeholder_missing_becomes_empty(monkeypatch, tmp_path):
    monkeypatch.delenv('SOCKS5_TEST_ABSENT', raising=False)
    cfg_file = tmp_path / 'c.yaml'
    cfg_file.write_text("proxy:\n  socks5: ${SOCKS5_TEST_ABSENT}\n", encoding='utf-8')
    monkeypatch.setenv('SOCKS5_TEST_ABSENT', '')
    assert load_config(str(cfg_file))['proxy']['socks5'] == ''


def test_repo_config_has_no_committed_credentials():
    """config.yaml must reference the proxy through an env placeholder."""
    text = open('config.yaml', encoding='utf-8').read()
    assert 'socks5://' not in text
    assert '${SOCKS5_URL}' in text


# ---------------------------------------------------------------------------
# 502 / timeout fatal, external EPG sources, async DNS
# ---------------------------------------------------------------------------

def _builder(tmp_path, **general):
    cfg = load_config('config.yaml')
    cfg['general'].update({'source_file': str(tmp_path / 'sources.txt'),
                           'epg_source_file': str(tmp_path / 'epg_sources.txt'),
                           'output_file': str(tmp_path / 'playlist.m3u'),
                           'output_epg': str(tmp_path / 'epg.xml.gz'),
                           'output_channels': str(tmp_path / 'channels.json'),
                           'output_stats': str(tmp_path / 'stats.json')})
    cfg['general'].update(general)
    cfg['cache']['enabled'] = False
    cfg['proxy']['enabled'] = False
    return M3UBuilder(cfg)


class _FakeResponse:
    def __init__(self, status):
        self.status = status
        self.url = 'http://example.invalid/stream.m3u8'
        self.headers = {}
        self.content = self

    async def read(self, n=4096):
        return b''

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [502, 404, 521])
async def test_fatal_status_is_dropped_without_proxy_retry(tmp_path, monkeypatch, status):
    builder = _builder(tmp_path)
    builder.proxy_enabled = True
    builder.proxy_socks5 = 'socks5://127.0.0.1:1080'
    proxy_calls = []

    class Session:
        closed = False

        def get(self, *args, **kwargs):
            return _FakeResponse(status)

    builder._session = Session()

    async def proxy_session():
        proxy_calls.append(1)
        return Session()

    monkeypatch.setattr(builder, '_get_proxy_session', proxy_session)
    result = await builder.check_single_link(
        {'url': 'http://example.invalid/stream.m3u8', 'name': 'T'},
        asyncio.Semaphore(4),
    )
    assert result is None
    assert proxy_calls == []


@pytest.mark.asyncio
async def test_non_hls_timeout_does_not_trigger_proxy_retry(tmp_path, monkeypatch):
    builder = _builder(tmp_path)
    builder.proxy_enabled = True
    builder.proxy_socks5 = 'socks5://127.0.0.1:1080'
    proxy_calls = []

    class Session:
        closed = False

        def get(self, *args, **kwargs):
            raise asyncio.TimeoutError()

    builder._session = Session()

    async def proxy_session():
        proxy_calls.append(1)
        return Session()

    monkeypatch.setattr(builder, '_get_proxy_session', proxy_session)
    result = await builder.check_single_link(
        {'url': 'http://example.invalid/stream.php?id=1', 'name': 'T'},
        asyncio.Semaphore(4),
    )
    assert result is not None
    assert result['_outcome'] == 'timeout'
    assert proxy_calls == []


@pytest.mark.asyncio
async def test_connector_kwargs_uses_async_dns_and_scaled_limits(tmp_path):
    builder = _builder(tmp_path, max_workers=384)
    kwargs = builder._connector_kwargs()
    assert kwargs['limit'] == 768
    assert kwargs['limit_per_host'] == 96
    assert kwargs['enable_cleanup_closed'] is True
    assert kwargs['resolver'] is not None


@pytest.mark.asyncio
async def test_read_epg_sources_adds_urls_and_local_xml(tmp_path):
    local_xml = tmp_path / 'extra.xml.gz'
    xml = (b'<tv><channel id="ext1.VN"><display-name>EXT1</display-name></channel>'
           b'<programme channel="ext1.VN" start="20261226100000 +0700">'
           b'<title>External</title></programme></tv>')
    with gzip.open(local_xml, 'wb') as f:
        f.write(xml)
    epg_sources = tmp_path / 'epg_sources.txt'
    epg_sources.write_text(
        '# comment\nhttps://example.invalid/epg.xml.gz [DIE]\n'
        f'{local_xml}\n',
        encoding='utf-8',
    )
    builder = _builder(tmp_path)
    roots = builder.read_epg_sources()
    assert builder.epg_urls == {'https://example.invalid/epg.xml.gz'}
    assert len(roots) == 1
    await builder.fetch_epg_and_map_ids(roots)
    assert builder.epg_id_map.get('ext1.vn') == 'ext1.VN'
    assert builder.xml_name_mapping.get('EXT1') == 'ext1.VN'
    await builder.close()
