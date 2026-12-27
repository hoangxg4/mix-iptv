"""Configuration loading and constants for mix-iptv."""
import copy
import logging
import os
import re
import unicodedata
import yaml

# Logging configuration
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default configuration
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    'general': {
        'source_file': 'sources.txt',
        'xtream_source_file': 'xtream_sources.txt',
        'stalker_source_file': 'stalker_sources.txt',
        'epg_source_file': 'epg_sources.txt',
        'output_file': 'playlist.m3u',
        'output_epg': 'epg.xml.gz',
        'output_channels': 'channels.json',
        'output_stats': 'docs/stats.json',
        'epg_base_url': 'https://github.com/hoangxg4/mix-iptv/releases/latest/download',
        'timeout': 10,
        'stream_timeout': 3,
        'max_workers': 64,
        'spam_keywords': [],
        'epg_trim_days': 7,
        'die_cleanup_days': 30,
        'canonical_grouping': False,
    },
    'cache': {
        'enabled': True,
        'dir': '.cache',
        'epg_ttl': 3600,
        'source_ttl': 300,
    },
    'proxy': {
        'enabled': True,
        'socks5': '',
        'http': '',
    },
}


_ENV_VAR_RE = re.compile(r'\$\{([A-Za-z0-9_]+)\}')


def _expand_env(value):
    """Expand ${VAR} placeholders from the environment (unset -> empty string).

    Keeps credentials such as the SOCKS5/HTTP proxy URL out of the repository while
    still allowing config.yaml to reference them.
    """
    if isinstance(value, str):
        return _ENV_VAR_RE.sub(lambda m: os.environ.get(m.group(1), ''), value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def load_config(path='config.yaml'):
    """Load YAML config, merging with defaults.

    Deep-copies the defaults: a shallow copy would let a per-call override
    (e.g. the SOCKS5 credentials from config.yaml) leak into the module-level
    DEFAULT_CONFIG and into every later M3UBuilder instance.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if os.path.exists(path):
        try:
            with open(path, 'r') as f:
                overrides = yaml.safe_load(f) or {}
            overrides = _expand_env(overrides)
            # Deep merge
            for section, values in overrides.items():
                if section in cfg and isinstance(cfg[section], dict):
                    cfg[section].update(values)
                else:
                    cfg[section] = values
        except Exception as e:
            logger.warning("Failed to load config %s: %s", path, e)
    return cfg


# ---------------------------------------------------------------------------
# Regex patterns (parsing helpers)
# ---------------------------------------------------------------------------

SPAM_KEYWORDS = DEFAULT_CONFIG['general']['spam_keywords']

GROUP_PRIORITY = {
    'VTV': 1, 'HTV': 2, 'VTC': 3, 'VTVCAB / ON': 4, 'VTVPRIME': 5, 'K+': 6,
    'SCTV': 7, 'THỂ THAO': 8, 'PHIM TRUYỆN': 9, 'TIN TỨC': 10,
    'THIẾU NHI': 11, 'ÂM NHẠC': 12, 'TÀI LIỆU': 13, 'GIẢI TRÍ': 14,
    'QUỐC TẾ': 15, 'ĐỊA PHƯƠNG': 16, 'RADIO': 17, 'TÔN GIÁO': 18, 'KHÁC': 99,
}

# Canonical display order for groups that are not in GROUP_PRIORITY.
GROUP_FALLBACK_PRIORITY = 90


def fold_text(value):
    """Fold text for matching: strip accents/diacritics, lowercase, squash.

    'Thể Thao' -> 'the thao', 'Địa Phương' -> 'dia phuong', '待确认分组' -> ''.
    """
    if not value:
        return ''
    s = unicodedata.normalize('NFD', value)
    s = ''.join(c for c in s if unicodedata.category(c) != 'Mn')
    s = s.replace('đ', 'd').replace('Đ', 'D').lower()
    s = re.sub(r'[^a-z0-9+\s]+', ' ', s)
    return ' '.join(s.split())


# ---------------------------------------------------------------------------
# Canonical group mapping
# ---------------------------------------------------------------------------
# Sources ship wildly inconsistent group-titles (756 distinct groups across the
# current source list: '待确认分组', '待标准化', 'Usa Pluto', 'India [Sd]',
# 'Egypt [Fhd]', ...). Everything is folded and mapped onto this closed set so
# the playlist keeps a stable, small group list.

GROUP_KEYWORDS = {
    'Thể Thao': (
        'the thao', 'sports', 'sport', 'bong da', 'football', 'soccer', 'futbol',
        'bein', 'espn', 'dazn', 'eurosport', 'sky sport', 'arena sport', 'supersport',
        'nba', 'nfl', 'mlb', 'nhl', 'ufc', 'wwe', 'boxing', 'quyen anh', 'vo thuat',
        'f1', 'motogp', 'tennis', 'golf', 'cricket', 'kabaddi', 'fight', 'ppv',
        'billiards', 'sportv', 'sportsnet', 'bong ro', 'bong chuyen',
    ),
    'Phim Truyện': (
        'phim', 'phim truyen', 'movie', 'movies', 'cinema', 'film', 'films',
        'series', 'serie', 'drama', 'kdrama', 'k-drama', 'hollywood', 'bollywood',
        'thriller', 'horror', 'comedy', 'romance', 'sci-fi', 'western', 'action',
        'phim le', 'phim bo', 'dien anh',
    ),
    'Thiếu Nhi': (
        'thieu nhi', 'kids', 'kid', 'cartoon', 'animation', 'anime', 'junior',
        'baby', 'toon', 'boomerang', 'thieu nien', 'nhi dong',
    ),
    'Âm Nhạc': (
        'am nhac', 'music', 'musica', 'muzik', 'mtv', 'vevo', 'karaoke', 'hits',
        'nhac', 'viva', 'bolero', 'nhac tre',
    ),
    'Tài Liệu': (
        'tai lieu', 'documentary', 'documentaries', 'discovery', 'nat geo',
        'natgeo', 'national geographic', 'history', 'science', 'animal planet',
        'nature', 'wild', 'curiosity', 'smithsonian', 'khoa hoc', 'kham pha',
    ),
    'Tin Tức': (
        'tin tuc', 'thoi su', 'news', 'noticias', 'info', 'headlines', 'cnn',
        'bbc', 'aljazeera', 'al jazeera', 'euronews', 'sky news', 'ndtv',
        'aaj tak', 'abc news', 'fox news', 'msnbc', 'cnbc', 'ban tin',
    ),
    'Tôn Giáo': (
        'ton giao', 'religious', 'religion', 'church', 'faith', 'islam',
        'christian', 'quran', 'bible', 'gospel', 'spiritual', 'bhakti',
        'satsang', 'islamic', 'muslim', 'phat giao', 'cong giao',
    ),
    'Radio': ('radio', 'radyo', 'fm', 'am band', 'karaoke radio'),
    'Giải Trí': (
        'giai tri', 'entertainment', 'show', 'shows', 'reality', 'variety',
        'talkshow', 'giai tri tong hop',
    ),
}

# Country / language / region names: any group made only of these is "Quốc Tế".
COUNTRY_TOKENS = frozenset({
    # countries & regions
    'usa', 'us', 'uk', 'gb', 'england', 'scotland', 'wales', 'ireland', 'india',
    'united states', 'united kingdom', 'great britain', 'united arab emirates',
    'spain', 'italy', 'germany', 'france', 'russia', 'romania', 'canada', 'turkey',
    'turkiye', 'brazil', 'guam', 'maldives', 'pakistan', 'bangladesh', 'nepal',
    'sri lanka', 'indonesia', 'thailand', 'philippines', 'malaysia', 'singapore',
    'japan', 'korea', 'south korea', 'north korea', 'china', 'taiwan', 'hongkong',
    'hong kong', 'portugal', 'netherlands', 'belgium', 'switzerland', 'austria',
    'poland', 'sweden', 'norway', 'denmark', 'finland', 'greece', 'hungary',
    'czech', 'czechia', 'slovakia', 'slovenia', 'croatia', 'serbia', 'bulgaria',
    'ukraine', 'belarus', 'lithuania', 'latvia', 'estonia', 'moldova', 'israel',
    'saudi arabia', 'saudi', 'uae', 'qatar', 'kuwait', 'bahrain', 'oman', 'jordan',
    'lebanon', 'syria', 'iraq', 'iran', 'egypt', 'morocco', 'algeria', 'tunisia',
    'libya', 'sudan', 'nigeria', 'ghana', 'kenya', 'ethiopia', 'tanzania',
    'uganda', 'south africa', 'senegal', 'cameroon', 'zimbabwe', 'australia',
    'new zealand', 'mexico', 'argentina', 'chile', 'colombia', 'peru', 'venezuela',
    'ecuador', 'uruguay', 'paraguay', 'bolivia', 'costa rica', 'panama',
    'dominican', 'dominican republic', 'cuba', 'jamaica', 'haiti', 'honduras',
    'guatemala', 'salvador', 'nicaragua', 'albania', 'armenia', 'azerbaijan',
    'georgia', 'kazakhstan', 'uzbekistan', 'tajikistan', 'mongolia', 'myanmar',
    'cambodia', 'laos', 'brunei', 'afghanistan', 'iraqi', 'kurdistan', 'kurdish',
    'europe', 'asia', 'africa', 'america', 'latin america', 'middle east',
    'balkan', 'nordic', 'arab', 'arabic',
    # languages / ethnic channel categories
    'malayalam', 'hindi', 'tamil', 'telugu', 'kannada', 'bengali', 'marathi',
    'punjabi', 'urdu', 'gujarati', 'sinhala', 'nepali', 'pashto', 'persian',
    'farsi', 'turkish', 'russian', 'spanish', 'portuguese', 'italian', 'german',
    'french', 'dutch', 'polish', 'romanian', 'hungarian', 'czech', 'greek',
    'swedish', 'norwegian', 'danish', 'finnish', 'thai', 'khmer', 'burmese',
    'malay', 'filipino', 'tagalog', 'indonesian', 'vietnamese', 'exyu', 'yu',
})

# Raw group names that carry no information at all.
# Vietnamese qualifiers that may follow a brand token: 'VTV5 TÂY NGUYÊN' is VTV,
# 'VTV VALLE DE ACONCAGUA' is not.
VN_BRAND_QUALIFIERS = frozenset({
    'vn', 'vietnam', 'viet', 'tay nguyen', 'nam bo', 'bac bo', 'trung bo',
    'mien tay', 'mien trung', 'mien bac', 'ha noi', 'sai gon', 'hcm', 'tphcm',
    'da nang', 'hue', 'can tho', 'quoc hoi', 'tin tuc', 'thoi su', 'the thao',
    'phim', 'thieu nhi', 'am nhac', 'khmer', 'campuchia', 'lao',
})


GROUP_JUNK = frozenset({
    '', 'undefined', 'other', 'others', 'khac', 'misc', 'general', 'test',
    '待确认分组', '待标准化', '未分类', '分组', '其他', 'unknown', 'n a', 'na',
    'channels', 'channel', 'tv', 'live', 'truyen hinh', 'kenh', 'iptv',
    'kenh dac sac', 'dac sac', 'truyenhinh 2', 'truyenhinh 3', 'truyenhinh',
})



RE_SPECIAL_CHARS = re.compile(r'[^\w\s\+]')

# ---------------------------------------------------------------------------
# Channel-name cleanup
# ---------------------------------------------------------------------------
# The old RE_CLEAN_TAGS removed brand tokens too ('VTC 3' -> '3'), which split
# every branded channel apart. The rules below only touch true noise.

# Resolution / codec / framerate noise: 'CCTV3 2160P' -> 'CCTV3', 'VTV1HD' -> 'VTV1'.
# Lookaround is letter-based so a suffixed token still matches ('VTV1HD') while
# words that merely start with it do not ('HDNET').
RE_QUALITY_TOKENS = re.compile(
    r'(?i)(?<![a-z])(fhd|fullhd|full\s*hd|uhd|hd|sd|4k|8k|2k|2160p|1080p|1080i'
    r'|720p|576p|576i|480p|480i|360p|240p|hevc|h264|h265|x264|x265|avc|hq|lq'
    r'|50fps|60fps|25fps|30fps)(?![a-z])'
)

# Source / state markers: 'VTV1 BACKUP' -> 'VTV1', 'ATV [Not 24/7]' -> 'ATV'
RE_MARKER_TOKENS = re.compile(
    r'(?i)(?<![a-z])(backup|server\s*\d+|server|vip|raw|orig|offline|online'
    r'|not\s*24/?7|24/?7|geo|vn|vie|fpt|clip|chính|phụ|chinh|phu|local)(?![a-z])'
)

# Bracketed tags: keep meaningful content, drop quality/marker content.
RE_PAREN_TAG = re.compile(r'[\[\(\{]([^\]\)\}]{0,18})[\]\)\}]')

# 'AFR: ...' country/region prefixes used by world playlists
RE_COUNTRY_PREFIX = re.compile(r'^[A-Z]{2,3}\s*:\s*')

# 'UK| BT BOX OFFICE HD' — the country segment is not the channel name
RE_SEGMENT_SPLIT = re.compile(r'[_\|]')
RE_SEGMENT_JUNK = re.compile(r'^[A-Z0-9\-:\s]{1,4}$')

# Brand + number: 'VTV 01'/'VTV01' -> 'VTV1', 'vtvcab 1' -> 'VTVCAB1'
RE_BRAND_NUM = re.compile(r'(?i)\b(vtv|htv|vtc|sctv|vtvcab|cab)\s*0*(\d+)')
RE_KPLUS = re.compile(r'(?i)\bk\s*\+\s*|\bkplus\b')  # 'K +', 'KPLUS' -> 'K+ '
RE_KPLUS_NUM = re.compile(r'(?i)\bK\+\s*0*(\d+)')
RE_DUP_TOKEN = re.compile(r'(?i)\b([\w+]{2,})\s+\1\b')
RE_HAS_LETTER = re.compile(r'[^\W\d_]', re.UNICODE)

RE_INTL = re.compile(r'\b(hbo|cinemax|axn|discovery|disney|cartoon|fox|warner|paramount|nat geo|fashion|fon|cnbc|cnn|bbc)\b')
RE_TVG_ID = re.compile(r'tvg-id=["\']([^"\']+)["\']', re.I)
RE_TVG_LOGO = re.compile(r'tvg-logo=["\']([^"\']+)["\']', re.I)
RE_GROUP_TITLE = re.compile(r'group-title="([^"]*)"')
RE_TVG_URL = re.compile(r'(?:x-tvg-url|url-tvg|tvg-url)=["\']([^"\']+)["\']', re.I)
RE_NAT_KEY = re.compile(r'(\d+)')
