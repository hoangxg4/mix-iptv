"""Tests for channel-name cleanup and canonical group mapping.

Sources are wildly inconsistent: 756 distinct group-titles across the current
source list (including Chinese placeholders like '待确认分组' and quality-noise
variants like 'India [Sd]'/'India [Hd]'), and titles such as
'UK| BT BOX OFFICE HD' where the first segment is a country flag, not a name.
"""
import pytest

from config import GROUP_KEYWORDS, GROUP_PRIORITY, fold_text
from m3u_builder import M3UBuilder


@pytest.fixture
def builder():
    return M3UBuilder()


# ---------------------------------------------------------------------------
# Channel names
# ---------------------------------------------------------------------------

class TestChannelNameCleanup:
    def test_country_segment_is_not_the_name(self, builder):
        assert builder.normalize_channel_name('UK| BT BOX OFFICE HD') == 'BT BOX OFFICE'
        assert builder.normalize_channel_name('AR| BEIN AFC 1 FHD') == 'BEIN AFC 1'

    def test_flag_section_marker_keeps_real_name(self, builder):
        assert builder.normalize_channel_name('--- |AL:🇦🇱 ALBANIA| ---') == 'ALBANIA'

    def test_country_prefix_is_dropped(self, builder):
        assert builder.normalize_channel_name('AFR: AFRIQUE FRANCOPHONE') == 'AFRIQUE FRANCOPHONE'

    def test_resolution_tokens_removed(self, builder):
        assert builder.normalize_channel_name('CCTV3 2160P') == 'CCTV3'
        assert builder.normalize_channel_name('VTV1 1080P') == 'VTV1'
        assert builder.normalize_channel_name('VTV1HD') == 'VTV1'

    def test_marker_words_removed(self, builder):
        assert builder.normalize_channel_name('VTV1 BACKUP') == 'VTV1'
        assert builder.normalize_channel_name('ATV (720p) [Not 24/7]') == 'ATV'
        assert builder.normalize_channel_name('LIRA NOT 247') == 'LIRA'

    def test_quality_parenthesis_dropped_country_parenthesis_kept(self, builder):
        # Quality tags go away, but country tags keep channels distinct.
        assert builder.normalize_channel_name('Bloomberg TV (1080p)') == 'BLOOMBERG TV'
        assert builder.normalize_channel_name('NTV (Bangladesh) (720p)') == 'NTV BANGLADESH'
        assert builder.normalize_channel_name('NTV (Brazil) (720p)') == 'NTV BRAZIL'

    def test_brand_spacing_and_leading_zero(self, builder):
        assert builder.normalize_channel_name('VTV01') == 'VTV1'
        assert builder.normalize_channel_name('SCTV 15') == 'SCTV15'
        assert builder.normalize_channel_name('HTV 7') == 'HTV7'
        assert builder.normalize_channel_name('VTVCAB 1') == 'VTVCAB1'

    def test_kplus_spacing(self, builder):
        assert builder.normalize_channel_name('K + SPORTS') == 'K+ SPORTS'
        assert builder.normalize_channel_name('K + 1') == 'K+1'
        assert builder.normalize_channel_name('KPLUS 1') == 'K+1'

    def test_duplicate_brand_token_collapsed(self, builder):
        assert builder.normalize_channel_name('VTV1 - VTV1') == 'VTV1'
        assert builder.normalize_channel_name('VTV1 VTV1') == 'VTV1'

    def test_pure_numeric_names_are_garbage(self, builder):
        # Acestream-style numeric ids must not become channels.
        assert builder.normalize_channel_name('176889218067') == ''
        assert builder.normalize_channel_name('+ 2') == ''

    def test_meaningful_names_survive(self, builder):
        for raw, expected in [
            ('VTV1', 'VTV1'),
            ('VIET NAM TODAY', 'VIETNAM TODAY'),
            ('HTV7 | VN', 'HTV7'),
            ('ON VTV', 'ON VTV'),
            ('360 KDRAMA', '360 KDRAMA'),
        ]:
            assert builder.normalize_channel_name(raw) == expected


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------

class TestCanonicalGroups:
    @pytest.mark.parametrize('raw_group,expected', [
        ('待确认分组', 'Khác'),
        ('待标准化', 'Khác'),
        ('未分类', 'Khác'),
        ('undefined', 'Khác'),
        ('Other', 'Khác'),
        ('India [Sd]', 'Quốc Tế'),
        ('India [Hd]', 'Quốc Tế'),
        ('Malayalam', 'Quốc Tế'),
        ('Usa Pluto', 'Quốc Tế'),
        ('United States', 'Quốc Tế'),
        ('Entertainment', 'Giải Trí'),
        ('Radyo Kanallari  | Tv', 'Radio'),
        ('News', 'Tin Tức'),
        ('Series [Fhd]', 'Phim Truyện'),
        ('Sports', 'Thể Thao'),
        ('Kids', 'Thiếu Nhi'),
        ('Music', 'Âm Nhạc'),
        ('Religious', 'Tôn Giáo'),
        ('Discovery', 'Tài Liệu'),
        ('Kenh Trong Nuoc Dia Phuong', 'Địa Phương'),
    ])
    def test_raw_group_maps_into_canonical_set(self, builder, raw_group, expected):
        result = builder.smart_grouping(raw_group, 'SOME CHANNEL')
        assert result == expected
        assert result.upper() in {k.upper() for k in GROUP_PRIORITY}

    def test_quality_variants_merge(self, builder):
        for raw in ('India [Sd]', 'India [Hd]', 'India [Fhd]', 'India'):
            assert builder.smart_grouping(raw, 'SOME CHANNEL') == 'Quốc Tế'

    def test_brand_groups_win_over_topic(self, builder):
        assert builder.smart_grouping('Sports', 'K+ SPORTS') == 'K+'
        assert builder.smart_grouping('', 'ON SPORTS') == 'VTVCAB / ON'
        assert builder.smart_grouping('News', 'VTV1') == 'VTV'
        assert builder.smart_grouping('', 'SCTV15') == 'SCTV'

    def test_topic_beats_foreign_brand(self, builder):
        assert builder.smart_grouping('', 'FOX SPORTS') == 'Thể Thao'
        assert builder.smart_grouping('', 'CARTOON NETWORK') == 'Thiếu Nhi'
        assert builder.smart_grouping('', 'DISCOVERY CHANNEL') == 'Tài Liệu'

    def test_group_count_stays_small(self, builder):
        """Canonical groups are reused; unmapped groups keep their original title."""
        noisy = ['待确认分组', '待标准化', 'Usa Pluto', 'Malayalam', 'Egypt [Fhd]',
                 '13. |Tr|🇹🇷 Yerel - Bölgesel', 'Entertainment;Kids', 'Kids;Music',
                 'Culture;Education;News', 'Bangladesh [Fhd]', 'Live Khichvip',
                 'Kubo Network', '🏞️| Quê Hương 360']
        produced = {builder.smart_grouping(g, 'SOME CHANNEL') for g in noisy}
        produced_upper = {p.upper() for p in produced}
        assert '13. |TR|🇹🇷 YEREL - BÖLGESEL' in produced_upper
        assert 'KUBO NETWORK' in produced_upper
        assert '🏞️| QUÊ HƯƠNG 360' in produced_upper
        assert 'THIẾU NHI' in produced_upper and 'QUỐC TẾ' in produced_upper
        assert 'Khác' == builder.smart_grouping('undefined', 'SOME CHANNEL')
        assert produced_upper <= set(GROUP_PRIORITY) | {
            '13. |TR|🇹🇷 YEREL - BÖLGESEL', 'LIVE KHICHVIP', 'KUBO NETWORK',
            '🏞️| QUÊ HƯƠNG 360',
        }

    @pytest.mark.parametrize('raw_group,expected', [
        ('Kubo Network', 'KUBO NETWORK'),
        ('13. |Tr|🇹🇷 Yerel - Bölgesel', '13. |TR|🇹🇷 YEREL - BÖLGESEL'),
        ('  My Own Group [Sd]  ', 'MY OWN GROUP'),
        ('', 'Khác'),
        ('undefined', 'Khác'),
        ('Khác', 'Khác'),
    ])
    def test_raw_group_preserved_when_not_canonical(self, builder, raw_group, expected):
        assert builder.smart_grouping(raw_group, 'SOME CHANNEL') == expected
    def test_add_channel_drops_garbage_names(self, builder):
        builder.add_channel(
            '#EXTINF:-1 tvg-id="" group-title="",176889218067',
            'http://example.com/junk.m3u8', '', [])
        assert builder.unique_links == {}

    def test_add_channel_keeps_real_channel(self, builder):
        builder.add_channel(
            '#EXTINF:-1 tvg-id="vtv1" group-title="VTV",VTV1 HD',
            'http://example.com/vtv1.m3u8', 'VTV', [])
        entry = builder.unique_links['http://example.com/vtv1.m3u8']
        assert entry['name'] == 'VTV1'
        assert entry['group'] == 'VTV'
        assert entry['tvg_id'] == 'vtv1'


class TestFoldText:
    def test_vietnamese_diacritics_fold(self):
        assert fold_text('Thể Thao') == 'the thao'
        assert fold_text('Địa Phương') == 'dia phuong'

    def test_non_latin_group_becomes_empty(self):
        assert fold_text('待确认分组') == ''

    def test_all_topic_groups_are_reachable(self):
        """Every canonical topic keyword table maps onto a real group key."""
        for canonical in GROUP_KEYWORDS:
            assert canonical.upper() in {k.upper() for k in GROUP_PRIORITY}


# ---------------------------------------------------------------------------
# channels.json group ordering (output.py)
# ---------------------------------------------------------------------------

class TestChannelsJsonOrdering:
    def _playlist(self):
        return [
            {'name': 'Khác Channel', 'group': 'Khác', 'url': 'http://e.com/a.m3u8',
             'final_id': '', 'final_logo': '', 'extra_tags': [], 'fallback_urls': []},
            {'name': 'VTV1', 'group': 'VTV', 'url': 'http://e.com/b.m3u8',
             'final_id': 'vtv1', 'final_logo': '', 'extra_tags': [], 'fallback_urls': []},
            {'name': 'HBO', 'group': 'Quốc Tế', 'url': 'http://e.com/c.m3u8',
             'final_id': '', 'final_logo': '', 'extra_tags': [], 'fallback_urls': []},
            {'name': 'VTV2', 'group': 'vtv', 'url': 'http://e.com/d.m3u8',
             'final_id': 'vtv2', 'final_logo': '', 'extra_tags': [], 'fallback_urls': []},
        ]

    def test_groups_follow_priority_and_khac_is_last(self, tmp_path):
        import json
        from output import generate_channels_json
        out = tmp_path / 'channels.json'
        generate_channels_json(self._playlist(), str(out))
        data = json.loads(out.read_text(encoding='utf-8'))
        names = [g['name'] for g in data['groups']]
        assert names == ['VTV', 'Quốc Tế', 'Khác']
        assert [g['grid_number'] for g in data['groups']] == [1, 2, 3]

    def test_case_variants_merge_without_losing_channels(self, tmp_path):
        import json
        from output import generate_channels_json
        out = tmp_path / 'channels.json'
        generate_channels_json(self._playlist(), str(out))
        data = json.loads(out.read_text(encoding='utf-8'))
        vtv = next(g for g in data['groups'] if g['name'] == 'VTV')
        assert sorted(c['name'] for c in vtv['channels']) == ['VTV1', 'VTV2']

    def test_stream_type_from_extension(self, tmp_path):
        import json
        from output import generate_channels_json
        playlist = [
            {'name': 'A', 'group': 'VTV', 'url': 'http://e.com/a.mpd', 'final_id': '',
             'final_logo': '', 'extra_tags': [], 'fallback_urls': ['http://e.com/a.m3u8']},
        ]
        out = tmp_path / 'c.json'
        generate_channels_json(playlist, str(out))
        links = json.loads(out.read_text(encoding='utf-8'))['groups'][0]['channels'][0][
            'sources'][0]['contents'][0]['streams'][0]['stream_links']
        assert links[0]['type'] == 'dash'
        assert links[1]['type'] == 'hls'


class TestBrandAnchoring:
    """A foreign channel whose name merely contains a VN brand is not that brand."""

    def test_houston_channel_is_not_htv(self, builder):
        assert builder.smart_grouping('', 'HTV1 HOUSTON TELEVISION') == 'Khác'

    def test_chilean_channel_is_not_vtv(self, builder):
        assert builder.smart_grouping('', 'VTV VALLE DE ACONCAGUA') == 'Khác'

    def test_vietnamese_qualifier_keeps_brand(self, builder):
        assert builder.smart_grouping('', 'VTV5 TÂY NGUYÊN') == 'VTV'
        assert builder.smart_grouping('', 'VTV1 VN') == 'VTV'

    def test_real_branded_names_still_match(self, builder):
        assert builder.smart_grouping('', 'VTV1') == 'VTV'
        assert builder.smart_grouping('', 'HTV7 HD') == 'HTV'
        assert builder.smart_grouping('', 'VTV CAB 1') == 'VTVCAB / ON'


class TestM3uHeader:
    def test_header_uses_epg_basename(self, tmp_path):
        from output import write_m3u_playlist
        out = tmp_path / 'playlist.m3u'
        write_m3u_playlist(
            [{'name': 'VTV1', 'group': 'VTV', 'url': 'http://e/a.m3u8',
              'final_id': 'vtv1', 'final_logo': '', 'extra_tags': [], 'fallback_urls': []}],
            str(out), 'https://example.com/dl/', '/abs/path/epg.xml.gz')
        header = out.read_text(encoding='utf-8').splitlines()[0]
        assert 'https://example.com/dl/epg.xml.gz' in header
        assert '/abs/path' not in header
