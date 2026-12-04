"""Guess title / artist / album for a downloaded file.

The download filename (usually a YouTube video title) and any tags yt-dlp wrote
are cleaned into search queries for the iTunes Search API (free, no key). Each
result is scored by how well its song and artist names appear in those hints,
so a match is only taken when the filename actually backs it up. When nothing
matches well enough, falls back to splitting an "Artist - Title" filename.
"""
import os
import re
import asyncio
import logging
import unicodedata

from aiohttp import ClientSession, ClientTimeout

try:  # fold Traditional/Simplified Chinese so 小幸運 matches 小幸运
    from zhconv import convert as _zh
except ImportError:  # pragma: no cover
    def _zh(s, _locale):
        return s

log = logging.getLogger('lookup')

ITUNES_URL = 'https://itunes.apple.com/search'
# iTunes storefront(s) to search, in order (comma-separated, e.g. "us,sg,tw").
COUNTRIES = [c.strip() for c in os.environ.get('LOOKUP_COUNTRIES', 'us').split(',') if c.strip()]
ENABLED = os.environ.get('AUTO_LOOKUP', 'true').strip().lower() in ('1', 'true', 'yes', 'on')

# Words that YouTube titles add but that are never part of a song's name.
NOISE = [
    r'official\s+(music\s+)?(video|audio|mv|lyric\s+video|visualizer)', r'lyric[s]?\s+video', r'lyrics?',
    r'music\s+video', r'audio', r'video', r'visuali[sz]er', r'\bmv\b', r'\bm/v\b', r'\bhd\b', r'\bhq\b',
    r'\b4k\b', r'\b1080p\b', r'\b720p\b', r'remaster(ed)?(\s+\d{4})?', r'pinyin', r'translation',
    r'eng(lish)?\s+sub(s|titles)?', r'中字', r'歌词', r'動態歌詞', r'动态歌词', r'官方', r'完整版', r'高音質', r'高音质',
]
NOISE_RE = re.compile('|'.join(NOISE), re.I)
BRACKETS_RE = re.compile(r'[\(\[\{【〔（「『《][^\)\]\}】〕）」』》]*[\)\]\}】〕）」』》]')
FEAT_RE = re.compile(r'\s+(feat\.?|ft\.?|featuring)\s+.*$', re.I)
DASH_RE = re.compile(r'\s*[-–—|~]+\s*')
CJK_RE = re.compile(r'[぀-ヿ㐀-鿿豈-﫿가-힯]')
SUFFIX_RE = re.compile(r'\s+-\s+(single|ep)$', re.I)
# Too common to count as evidence ("The Cascades" vs "Rhythm of the Rain").
STOPWORDS = {'the', 'a', 'an', 'of', 'and', 'in', 'on', 'to', 'my', 'me', 'you', 'i', 'feat', 'ft'}
TOPIC_RE = re.compile(r'\s*-\s*topic$|vevo$|\s+official$', re.I)


def _norm(s):
    s = _zh(unicodedata.normalize('NFKC', s or '').lower(), 'zh-hans')
    s = re.sub(r'[^\w\s]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _units(s):
    """Comparable pieces of a name: each CJK character, and each Latin word."""
    s = _norm(s)
    cjk = CJK_RE.findall(s)
    latin = [w for w in CJK_RE.sub(' ', s).split() if w not in STOPWORDS]
    return cjk + latin


def _coverage(name, hint_units):
    """Fraction of `name`'s pieces that appear in the hints (0..1)."""
    units = _units(name)
    if not units:
        return 0.0
    return sum(1 for u in units if u in hint_units) / len(units)


def clean(text):
    """Strip brackets, noise words and featured artists from a video title."""
    s = unicodedata.normalize('NFKC', text or '')
    s = BRACKETS_RE.sub(' ', s)
    s = NOISE_RE.sub(' ', s)
    s = FEAT_RE.sub('', s)
    s = re.sub(r'\s+', ' ', s).strip(' -–—|~_')
    return s


def _queries(stem, tags):
    """A few search strings, most specific first."""
    base = clean(stem)
    flat = DASH_RE.sub(' ', base).strip()
    out = [flat]
    if CJK_RE.search(flat):
        # Mixed titles ("小幸运 Xiao Xingyun - 田馥甄 Hebe Tian") search best by script.
        cjk_only = re.sub(r'\s+', ' ', re.sub(r'[A-Za-z0-9\'’.,&]+', ' ', flat)).strip()
        latin_only = re.sub(r'\s+', ' ', CJK_RE.sub(' ', flat)).strip()
        out += [cjk_only, latin_only]
    artist = TOPIC_RE.sub('', (tags.get('artist') or '')).strip()
    title = clean(tags.get('title') or '')
    if artist and title:
        out.append(f'{artist} {DASH_RE.sub(" ", title)}')
    seen, uniq = set(), []
    for q in out:
        if len(q) >= 2 and q.lower() not in seen:
            seen.add(q.lower())
            uniq.append(q)
    return uniq[:4]


def _album(r):
    return SUFFIX_RE.sub('', r.get('collectionName') or '').strip()


def pick(results, stem, tags):
    """Best-scoring iTunes song result for these hints, or None if none fits."""
    hint_units = set(_units(' '.join([stem, tags.get('title') or '', tags.get('artist') or ''])))
    # An "X - Y" filename or an artist tag names the artist; then a result by
    # someone else (a same-titled song by another artist) is never taken.
    has_artist_hint = bool(re.search(r'\s[-–—]\s|[-–—]\s', clean(stem))) or bool(tags.get('artist'))
    best, best_score = None, 0.0
    for rank, r in enumerate(results):
        if r.get('kind') not in (None, 'song'):
            continue
        title_cov = _coverage(clean(r.get('trackName', '')), hint_units)
        artist_cov = _coverage(r.get('artistName', ''), hint_units)
        if title_cov < 0.6:
            continue
        score = 2 * title_cov + 1.5 * artist_cov
        name = (r.get('collectionName') or '').lower()
        coll_artist = r.get('collectionArtistName')
        if coll_artist and coll_artist != r.get('artistName'):
            score -= 0.6  # compilation / soundtrack
        if re.search(r'karaoke|tribute|instrumental|cover|made famous|in the style', name):
            score -= 1.5
        if SUFFIX_RE.search(name):
            score -= 0.2  # prefer the album over the single when both exist
        score -= rank * 0.02
        # Without any artist evidence, only trust an exact title on a top result.
        if artist_cov < 0.5 and (has_artist_hint or not (title_cov == 1.0 and rank < 3)):
            continue
        if score > best_score:
            best, best_score = r, score
    return best


def from_filename(stem, tags):
    """Fallback guess from an "Artist - Title" filename and yt-dlp's tags."""
    base = clean(stem)
    parts = [p.strip() for p in re.split(r'\s+[-–—]\s+', base) if p.strip()]
    artist = TOPIC_RE.sub('', (tags.get('artist') or '')).strip()
    if len(parts) >= 2:
        return {'title': parts[1], 'artist': artist or parts[0], 'album': tags.get('album') or '', 'source': 'filename'}
    return {'title': base, 'artist': artist, 'album': tags.get('album') or '', 'source': 'filename'}


async def _search(session, term, country):
    params = {'term': term, 'entity': 'song', 'limit': '15', 'country': country}
    async with session.get(ITUNES_URL, params=params) as resp:
        if resp.status != 200:
            raise RuntimeError(f'iTunes HTTP {resp.status}')
        data = await resp.json(content_type=None)
        return data.get('results', [])


async def suggest(filepath, tags):
    """Return {'title','artist','album','source'} for a file. Never raises."""
    stem = os.path.splitext(os.path.basename(filepath))[0]
    if ENABLED:
        try:
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                for country in COUNTRIES:
                    results = []
                    for q in _queries(stem, tags):
                        results += await _search(session, q, country)
                        hit = pick(results, stem, tags)
                        if hit:
                            log.info(f"Lookup {stem!r} -> {hit.get('artistName')} / {hit.get('trackName')} / {hit.get('collectionName')}")
                            return {
                                'title': hit.get('trackName', ''),
                                'artist': hit.get('artistName', ''),
                                'album': _album(hit),
                                'source': 'itunes',
                            }
                        await asyncio.sleep(0.5)  # stay well under iTunes' rate limit
        except Exception as e:
            log.warning(f'Lookup failed for {stem!r}: {e}')
    return from_filename(stem, tags)
