"""Tests for automatic cleanup of [DIE] sources after N days."""
from datetime import timedelta

import pytest

import m3u_builder
from providers import date_stamp, split_die_marker


@pytest.mark.parametrize('line,clean,has_die', [
    ('https://a.test/list.m3u', 'https://a.test/list.m3u', False),
    ('https://a.test/list.m3u [DIE]', 'https://a.test/list.m3u', True),
    ('https://a.test/list.m3u [DIE 2026-01-02]', 'https://a.test/list.m3u', True),
    ('https://a.test/list.m3u [DIE:2026-01-02]', 'https://a.test/list.m3u', True),
    ('https://a.test/list.m3u [DIE bad-date]', 'https://a.test/list.m3u [DIE bad-date]', False),
])
def test_split_die_marker(line, clean, has_die):
    got_clean, died_on, got_has_die = split_die_marker(line)
    assert got_clean == clean
    assert got_has_die is has_die
    if '2026-01-02' in line:
        assert died_on.isoformat() == '2026-01-02'
    else:
        assert died_on is None


def test_default_die_cleanup_days_is_30():
    assert m3u_builder.DEFAULT_CONFIG['general']['die_cleanup_days'] == 30


def _builder(tmp_path, days=30):
    cfg = m3u_builder.load_config()
    cfg['general'].update({
        'source_file': str(tmp_path / 'sources.txt'),
        'xtream_source_file': str(tmp_path / 'xtream_sources.txt'),
        'stalker_source_file': str(tmp_path / 'stalker_sources.txt'),
        'die_cleanup_days': days,
    })
    cfg['cache']['enabled'] = False
    cfg['proxy']['enabled'] = False
    return m3u_builder.M3UBuilder(cfg)


@pytest.mark.parametrize('days,expected_pruned', [
    (30, 1),
    (90, 0),
    (0, 0),
])
def test_prunes_expired_die_lines_and_stamps_new_ones(tmp_path, days, expected_pruned):
    today = date_stamp()
    old = (today - timedelta(days=45)).isoformat()
    recent = (today - timedelta(days=3)).isoformat()
    live = 'https://live.test/ok.m3u'
    expired = 'https://old.test/dead.m3u'
    fresh_dead = 'https://recent.test/dead.m3u'
    legacy_dead = 'https://legacy.test/dead.m3u'
    src = tmp_path / 'sources.txt'
    src.write_text('\n'.join([
        f'{live}',
        f'{expired} [DIE {old}]',
        f'{fresh_dead} [DIE {recent}]',
        f'{legacy_dead} [DIE]',
    ]) + '\n', encoding='utf-8')
    builder = _builder(tmp_path, days)
    urls, pruned = builder._read_sources_file()
    assert pruned == expected_pruned
    assert live in urls
    assert (expired in urls) is (expected_pruned == 0)
    assert fresh_dead in urls
    assert legacy_dead in urls

    builder.source_status[live] = True
    builder.source_status[fresh_dead] = False
    builder.source_status[legacy_dead] = False
    if expired in urls:
        builder.source_status[expired] = False
    builder._write_sources_file(urls)
    text = src.read_text(encoding='utf-8')
    assert f'{live}\n' in text
    assert f'{fresh_dead} [DIE {recent}]\n' in text
    assert f'{legacy_dead} [DIE {today.isoformat()}]\n' in text
    if expected_pruned:
        assert expired not in text
    else:
        assert f'{expired} [DIE {old}]\n' in text


def test_prunes_provider_die_entries_preserving_comments(tmp_path):
    today = date_stamp()
    old = (today - timedelta(days=31)).isoformat()
    expired = 'stalker://00:1A:79:00:13:08@old.test/c'
    alive = 'stalker://00:1A:79:00:13:08@live.test/c'
    path = tmp_path / 'stalker_sources.txt'
    path.write_text('# header\n' + f'{expired} [DIE {old}]\n{alive}\n', encoding='utf-8')
    builder = _builder(tmp_path, 30)
    kept, entries, pruned = builder._read_provider_entries(str(path), 'stalker')
    assert pruned == 1
    assert kept == ['# header', alive]
    assert list(entries) == [alive]
    builder.source_status[alive] = False
    builder._write_provider_entries(str(path), kept, entries)
    assert path.read_text(encoding='utf-8') == (
        f'# header\n{alive} [DIE {today.isoformat()}]\n'
    )


def test_recovered_link_clears_die_marker(tmp_path):
    recent = (date_stamp() - timedelta(days=2)).isoformat()
    url = 'https://recovered.test/ok.m3u'
    src = tmp_path / 'sources.txt'
    src.write_text(f'{url} [DIE {recent}]\n', encoding='utf-8')
    builder = _builder(tmp_path, 30)
    urls, pruned = builder._read_sources_file()
    assert pruned == 0 and urls == [url]
    builder.source_status[url] = True
    builder._write_sources_file(urls)
    assert src.read_text(encoding='utf-8') == f'{url}\n'
