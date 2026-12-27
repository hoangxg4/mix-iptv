"""Output generation functions — standalone with explicit parameters."""
import json
import os
import re

from config import GROUP_PRIORITY, GROUP_FALLBACK_PRIORITY, fold_text
from m3u_parse import parse_stream_url


def _slug(value):
    """ASCII slug for a channel/group id."""
    slug = fold_text(value).replace(' ', '-')
    slug = re.sub(r'-{2,}', '-', slug).strip('-')
    return slug or 'x'


def _stream_type(url):
    """Best-effort stream type from the URL extension."""
    path = url.split('?')[0].lower()
    if path.endswith('.mpd'):
        return 'dash'
    if path.endswith('.ts'):
        return 'ts'
    return 'hls'


def generate_channels_json(final_playlist, output_channels, logger=None):
    """Generate channels.json following iptvschema.org (Provider -> Group -> Channel -> Source -> Stream -> StreamLink).

    Args:
        final_playlist: List of channel dicts with name, group, url, final_id, final_logo, etc.
        output_channels: Path to write channels.json.
        logger: Optional logger instance for info messages.
    """
    # Channels now carry canonical group names (see M3UBuilder.smart_grouping).
    # Keep a case-insensitive safety net, but never let a merge drop a group's
    # channels — the previous implementation popped one dict entry into another
    # and silently lost the list it landed on.
    by_key = {}
    for ch in final_playlist:
        name = (ch.get('group') or 'Khác').strip() or 'Khác'
        key = name.upper()
        if key not in by_key:
            by_key[key] = [name, []]
        by_key[key][1].append(ch)

    def group_sort(item):
        display_name = item[0]
        return (GROUP_PRIORITY.get(display_name.upper(), GROUP_FALLBACK_PRIORITY), display_name)

    ordered_groups = sorted(by_key.values(), key=group_sort)

    groups = []
    for idx, (group_name, channels) in enumerate(ordered_groups):
        group_id = _slug(group_name)
        json_channels = []
        used_channel_ids = set()
        for ch in channels:
            ch_id = _slug(ch.get('name', '') or f'ch-{len(json_channels)}')
            if ch_id in used_channel_ids:
                suffix = 2
                while f'{ch_id}-{suffix}' in used_channel_ids:
                    suffix += 1
                ch_id = f'{ch_id}-{suffix}'
            used_channel_ids.add(ch_id)
            # Build stream_links: primary + fallbacks
            stream_links = []
            primary_url = ch.get('url', '')
            if primary_url:
                _, pipe_headers = parse_stream_url(primary_url)
                req_headers = dict(ch.get('headers') or {})
                req_headers.update(pipe_headers)
                stream_links.append({
                    'id': f'{ch_id}-s1',
                    'name': 'Server 1',
                    'url': primary_url,
                    'type': _stream_type(primary_url),
                    'default': True,
                    'enableP2P': False,
                    'subtitles': None,
                    'remote_data': None,
                    'request_headers': req_headers or None,
                    'comments': None,
                })
            for fb_idx, fb_url in enumerate(ch.get('fallback_urls', [])):
                _, fb_headers = parse_stream_url(fb_url)
                stream_links.append({
                    'id': f'{ch_id}-s{fb_idx + 2}',
                    'name': f'Server {fb_idx + 2}',
                    'url': fb_url,
                    'type': _stream_type(fb_url),
                    'default': False,
                    'enableP2P': False,
                    'subtitles': None,
                    'remote_data': None,
                    'request_headers': fb_headers or None,
                    'comments': None,
                })

            json_channels.append({
                'id': ch_id,
                'name': ch.get('name', ''),
                'description': None,
                'label': None,
                'image': None,
                'display': 'default',
                'type': 'single',
                'enable_detail': True,
                'tvg_id': ch.get('final_id', ch.get('tvg_id', '')),
                'tvg_logo': ch.get('final_logo', ch.get('tvg_logo', '')),
                'sources': [
                    {
                        'id': f'{ch_id}-src-1',
                        'name': 'Source 1',
                        'image': None,
                        'contents': [
                            {
                                'id': f'{ch_id}-content-1',
                                'name': 'Content 1',
                                'image': None,
                                'streams': [
                                    {
                                        'id': f'{ch_id}-stream-1',
                                        'name': 'Main',
                                        'image': None,
                                        'stream_links': stream_links,
                                    }
                                ],
                            }
                        ],
                        'remote_data': None,
                    }
                ],
            })

        groups.append({
            'id': group_id,
            'name': group_name,
            'display': 'vertical',
            'image': None,
            'grid_number': idx + 1,
            'enable_detail': True,
            'channels': json_channels,
        })

    provider = {
        'id': 'mix-iptv',
        'name': 'Mix IPTV',
        'description': 'Mixed IPTV playlist auto-generated from multiple sources',
        'url': None,
        'color': None,
        'image': None,
        'grid_number': 1,
        'groups': groups,
    }

    with open(output_channels, 'w', encoding='utf-8') as f:
        json.dump(provider, f, ensure_ascii=False, indent=2)

    if logger:
        logger.info("Đã tạo %s với %d nhóm, %d kênh",
                    output_channels, len(groups), len(final_playlist))


def write_stats_json(final_playlist, path='docs/stats.json', logger=None):
    """Write a tiny stats.json for the web UI (local, no CORS needed).

    Args:
        final_playlist: List of channel dicts from M3UBuilder.
        path: Output path for stats.json.
        logger: Optional logger.
    """
    from datetime import datetime, timezone

    groups = {}
    for ch in final_playlist:
        g = ch.get('group', 'Khác')
        groups.setdefault(g, {})[ch['name']] = ch

    total_links = sum(
        len(ch.get('fallback_urls', [])) + 1
        for ch in final_playlist
    )

    import os
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)

    stats = {
        'groups': len(groups),
        'channels': len(final_playlist),
        'links': total_links,
        'updated': datetime.now(timezone.utc).isoformat(),
    }

    with open(path, 'w', encoding='utf-8') as f:
        json.dump(stats, f, ensure_ascii=False)

    if logger:
        logger.info("Đã tạo %s: %d nhóm, %d kênh, %d links",
                    path, stats['groups'], stats['channels'], stats['links'])


def write_m3u_playlist(final_playlist, output_file, epg_base_url, output_epg):
    """Write the final M3U playlist to disk.

    Args:
        final_playlist: List of channel dicts.
        output_file: Path to the output .m3u file.
        epg_base_url: Base URL for the EPG guide.
        output_epg: EPG filename appended to epg_base_url in the header.
    """
    with open(output_file, 'w', encoding='utf-8') as f:
        # The header advertises the published EPG *name*, never a local path
        epg_url = f'{epg_base_url.rstrip("/")}/{os.path.basename(output_epg)}'
        f.write(f'#EXTM3U url-tvg="{epg_url}" x-tvg-url="{epg_url}"\n')
        for ch in final_playlist:
            line = (
                f'#EXTINF:-1 tvg-id="{ch["final_id"]}" '
                f'tvg-name="{ch["name"]}" '
                f'tvg-logo="{ch["final_logo"]}" '
                f'group-title="{ch["group"]}",{ch["name"]}'
            )
            f.write(line + "\n")
            f.write(f"#EXTGRP:{ch['group']}\n")
            for t in ch['extra_tags']:
                f.write(t + "\n")
            self_headers = ch.get('headers') or {}
            existing = set(ch['extra_tags'])
            for url in [ch['url'], *ch.get('fallback_urls', [])]:
                clean_url, pipe_headers = parse_stream_url(url)
                merged = dict(self_headers)
                merged.update(pipe_headers)
                for tag, hname in (('#EXTVLCOPT:http-user-agent=', 'User-Agent'),
                                   ('#EXTVLCOPT:http-referrer=', 'Referer')):
                    if hname in merged and tag not in existing:
                        f.write(f'{tag}{merged[hname]}\n')
                f.write(clean_url + "\n")
