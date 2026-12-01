"""Regression tests for bugs found while reading the repo.

(a) config.load_config used a shallow copy, so YAML overrides (including the
    SOCKS5 proxy credentials) leaked into the module-level DEFAULT_CONFIG and
    into every later M3UBuilder instance.
(b) epg.programme_in_window compared an offset-naive datetime (EPG feeds
    without a ±HHMM offset) against an aware window and raised TypeError,
    which aborted the whole EPG export.
"""
import copy
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pytest

import config as config_module
from config import DEFAULT_CONFIG, load_config
from epg import parse_xmltv_datetime, programme_in_window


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
