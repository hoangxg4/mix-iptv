"""Tests for source group-title preservation and A-Z group ordering."""
import json

from config import load_config
from m3u_builder import M3UBuilder
from output import generate_channels_json, write_m3u_playlist


def _builder(tmp_path, **overrides):
    cfg = load_config()
    cfg['general'].update({
        'source_file': str(tmp_path / 'sources.txt'),
        'xtream_source_file': str(tmp_path / 'xtream_sources.txt'),
        'stalker_source_file': str(tmp_path / 'stalker_sources.txt'),
        'output_file': str(tmp_path / 'playlist.m3u'),
        'output_epg': 'epg.xml.gz',
        'output_channels': str(tmp_path / 'channels.json'),
        'output_stats': str(tmp_path / 'stats.json'),
        'die_cleanup_days': 30,
    })
    cfg['general'].update(overrides)
    cfg['cache']['enabled'] = False
    cfg['proxy']['enabled'] = False
    return M3UBuilder(cfg)


def test_default_keeps_source_group_title_verbatim(tmp_path):
    builder = _builder(tmp_path)
    assert builder.config['general']['canonical_grouping'] is False
    builder.add_channel(
        '#EXTINF:-1 tvg-id="vtv1" group-title="CS| CHRISTMAS ᴿᴬᵂ",VTV1',
        'https://x.test/vtv1.m3u8',
        'CS| CHRISTMAS ᴿᴬᵂ',
        [],
    )
    assert builder.unique_links['https://x.test/vtv1.m3u8']['group'] == 'CS| CHRISTMAS ᴿᴬᵂ'


def test_canonical_grouping_opt_in_still_works(tmp_path):
    builder = _builder(tmp_path, canonical_grouping=True)
    builder.add_channel(
        '#EXTINF:-1 tvg-id="vtv1" group-title="News",VTV1',
        'https://x.test/vtv1.m3u8',
        'News',
        [],
    )
    assert builder.unique_links['https://x.test/vtv1.m3u8']['group'] == 'VTV'


def test_groups_sorted_az_in_playlist_and_channels_json(tmp_path):
    builder = _builder(tmp_path)
    rows = [
        ('VTV1', 'VTV', 'https://x.test/vtv1.m3u8'),
        ('HBO', 'Quốc Tế', 'https://x.test/hbo.m3u8'),
        ('Alpha', 'Giải Trí', 'https://x.test/alpha.m3u8'),
        ('Beta', 'Địa Phương', 'https://x.test/beta.m3u8'),
        ('Gamma', 'Khác', 'https://x.test/gamma.m3u8'),
    ]
    for name, group, url in rows:
        builder.add_channel(
            f'#EXTINF:-1 tvg-id="" group-title="{group}",{name}',
            url,
            group,
            [],
        )
    playlist = [
        {
            **item,
            'final_id': '',
            'final_logo': '',
            'fallback_urls': [],
        }
        for item in builder.unique_links.values()
    ]
    playlist.sort(key=builder.get_sort_key)
    groups_in_m3u = []
    for ch in playlist:
        if not groups_in_m3u or groups_in_m3u[-1] != ch['group']:
            groups_in_m3u.append(ch['group'])
    assert groups_in_m3u == ['Địa Phương', 'Giải Trí', 'Khác', 'Quốc Tế', 'VTV']

    write_m3u_playlist(playlist, str(tmp_path / 'playlist.m3u'), 'https://epg', 'epg.xml.gz')
    generate_channels_json(playlist, str(tmp_path / 'channels.json'))
    data = json.loads((tmp_path / 'channels.json').read_text(encoding='utf-8'))
    assert [g['name'] for g in data['groups']] == groups_in_m3u
