"""Guess title / artist / album for a downloaded file.

Sources are tried in order and the first confident answer wins:

1. AcoustID    - audio fingerprint (fpcalc) -> the exact MusicBrainz recording.
2. iTunes      - search with the cleaned filename / yt-dlp tags.
3. Qwen        - (optional, local llama.cpp) splits a messy filename into song
                 and artist. It may only COPY names out of the filename: any
                 value not found verbatim in the filename/tags is discarded,
                 so it cannot invent a name. Its names are then re-searched on
                 iTunes and MusicBrainz; it never supplies the album.
4. MusicBrainz - search by song + artist.
5. Filename    - "Artist - Title" split; album left blank.

Every database result must also be backed up by the filename (song name, and
artist when the filename names one) before it is used. Covers ("... (Cover)",
"cover by X", 翻唱) are tagged "<Original Title> (Cover)" by the cover singer.
"""
import os
import re
import json
import time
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


def _env_bool(name, default):
    return os.environ.get(name, default).strip().lower() in ('1', 'true', 'yes', 'on')


ENABLED = _env_bool('AUTO_LOOKUP', 'true')
# iTunes storefront(s) to search, in order (comma-separated, e.g. "us,sg,tw").
COUNTRIES = [c.strip() for c in os.environ.get('LOOKUP_COUNTRIES', 'us').split(',') if c.strip()]
ACOUSTID_KEY = os.environ.get('ACOUSTID_KEY', '').strip()
MUSICBRAINZ = _env_bool('MUSICBRAINZ', 'true')
LLM_URL = os.environ.get('LLM_URL', '').strip().rstrip('/')
LLM_API_KEY = os.environ.get('LLM_API_KEY', '').strip()
LLM_MODEL = os.environ.get('LLM_MODEL', '').strip()
LLM_TIMEOUT = float(os.environ.get('LLM_TIMEOUT', '20'))

ITUNES_URL = 'https://itunes.apple.com/search'
ACOUSTID_URL = 'https://api.acoustid.org/v2/lookup'
MB_URL = 'https://musicbrainz.org/ws/2/recording'
USER_AGENT = 'metube-tag/1.0 ( https://github.com/therepos/metube-tag )'

# --- text helpers -----------------------------------------------------------

# Words that YouTube titles add but that are never part of a song's name.
NOISE = [
    r'official\s+(music\s+)?(video|audio|mv|lyric\s+video|visualizer)', r'lyric[s]?\s+video', r'lyrics?',
    r'music\s+video', r'audio', r'video', r'visuali[sz]er', r'\bmv\b', r'\bm/v\b', r'\bhd\b', r'\bhq\b',
    r'\b4k\b', r'\b1080p\b', r'\b720p\b', r'remaster(ed)?(\s+\d{4})?', r'pinyin', r'translation',
    r'eng(lish)?\s+sub(s|titles)?', r'中字', r'歌词', r'動態歌詞', r'动态歌词', r'官方', r'完整版', r'高音質', r'高音质',
]
NOISE_RE = re.compile('|'.join(NOISE), re.I)
OPEN, CLOSE = r'\(\[\{【〔（「『《', r'\)\]\}】〕）」』》'
BRACKETS_RE = re.compile(f'[{OPEN}][^{CLOSE}]*[{CLOSE}]')
# East-Asian titles usually put the song name in these brackets: 周杰倫【開不了口】.
TITLE_BR_RE = re.compile(r'[【《「『〔]([^】》」』〕]+)[】》」』〕]')
VERSION_RE = re.compile(r'\b(piano|instrumental|karaoke|music box|lullaby|cover|remix|live|acoustic|orchestral?|guitar|8-bit|sped up|slowed|nightcore)\b|伴奏|钢琴|鋼琴|纯音乐|純音樂|翻唱')
# "Kato Feat. Jon - Song": drop only the featured name, not the rest of the title.
FEAT_RE = re.compile(r'\s+(feat\.?|ft\.?|featuring)\s+[^-–—|｜(\[（【]*', re.I)
DASH_RE = re.compile(r'\s*[-–—|｜~]+\s*')
SPLIT_RE = re.compile(r'\s+[-–—|｜]\s+|[-–—]\s+|\s*｜\s*')
CJK_RE = re.compile(r'[぀-ヿ㐀-鿿豈-﫿가-힯]')
SUFFIX_RE = re.compile(r'\s+-\s+(single|ep)$', re.I)
TOPIC_RE = re.compile(r'\s*-\s*topic$|vevo$|\s+official$', re.I)
# Too common to count as evidence ("The Cascades" vs "Rhythm of the Rain").
STOPWORDS = {'the', 'a', 'an', 'of', 'and', 'in', 'on', 'to', 'my', 'me', 'you', 'i', 'feat', 'ft'}
# Only explicit cover markers, so a song merely named "... Cover ..." isn't caught.
COVER_RE = re.compile(
    rf'[{OPEN}][^{CLOSE}]*\bcover(ed)?\b[^{CLOSE}]*[{CLOSE}]'
    r'|\bcover(ed)?\s+by\b|\bcover\s*$|\s[-|]\s*cover\b|翻唱|カバー|커버', re.I)
COVER_BY_RE = re.compile(rf'\bcover(?:ed)?\s+by\s+([^{CLOSE}\-–—|]+)', re.I)
COVER_WORDS_RE = re.compile(rf'\bcover(ed)?(\s+by\s+[^{CLOSE}\-–—|]*)?|翻唱|カバー|커버', re.I)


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


def _contains(haystack, needle):
    """True if `needle` appears verbatim in `haystack` (ignoring case, punctuation,
    spacing and Traditional/Simplified differences)."""
    n = _norm(needle).replace(' ', '')
    return bool(n) and n in _norm(haystack).replace(' ', '')


def clean(text):
    """Strip brackets, noise words, cover markers and featured artists from a video title."""
    s = unicodedata.normalize('NFKC', text or '')
    s = BRACKETS_RE.sub(' ', s)
    s = NOISE_RE.sub(' ', s)
    s = COVER_WORDS_RE.sub(' ', s)
    s = FEAT_RE.sub('', s)
    s = re.sub(r'\s+', ' ', s).strip(' -–—|~_')
    return s


def _hint_text(stem, tags):
    return ' '.join([stem, tags.get('title') or '', tags.get('artist') or ''])


def _tag_artist(tags):
    return TOPIC_RE.sub('', (tags.get('artist') or '')).strip()


def _split(stem):
    """'A - B' -> ['A', 'B'] (after cleaning), else [cleaned]."""
    return [p.strip() for p in SPLIT_RE.split(clean(stem)) if p.strip()]


def _cjk_tokens(s):
    """Only the words that contain CJK: "上海 一九四三 Shanghai 1943" -> "上海 一九四三"."""
    return ' '.join(t for t in (s or '').split() if CJK_RE.search(t))


def _bracket_title(stem):
    """Song name from 【...】/《...》-style brackets, preferring the original script
    when the brackets hold both ("開不了口 I Find It Hard To Say" -> "開不了口")."""
    for m in TITLE_BR_RE.finditer(stem):
        c = clean(m.group(1))
        if c:
            return _cjk_tokens(c) or c
    return ''


def _wanted_version(stem):
    """A version the filename asks for, e.g. "(Nightwhisper Remix)" or "(Live)"."""
    for m in BRACKETS_RE.finditer(stem):
        inner = m.group(0)[1:-1].strip()
        found = [v.group(0) for v in VERSION_RE.finditer(inner.lower())]
        if found and not all(v in ('cover', '翻唱') for v in found):
            return inner
    return ''


def _segments(stem):
    """Pieces of the filename that each name one thing (artist part, title part)."""
    segs = [clean(m.group(0)[1:-1]) for m in BRACKETS_RE.finditer(stem)]
    segs += _split(stem) + [clean(stem)]
    return [x for x in segs if x]


def localize(hit, stem):
    """Use the filename's own (e.g. Chinese) spelling of the title and artist.
    The database may return "Shanghai 1943 / Jay Chou" or Simplified 开不了口
    while the filename says 上海 一九四三 / 周杰倫 / 開不了口. A name is only swapped
    for words that sit right next to it in the filename, so nothing is invented."""
    if not CJK_RE.search(stem):
        return hit
    segs = _segments(stem)
    out = dict(hit)
    for key in ('title', 'artist'):
        val = clean(out.get(key) or '') if key == 'title' else (out.get(key) or '')
        if not val:
            continue
        if CJK_RE.search(val) and re.search(r'[A-Za-z]', val):
            out[key] = _cjk_tokens(val)  # "周杰倫 Jay Chou" -> "周杰倫"
            continue
        for seg in segs:
            cjk = _cjk_tokens(seg)
            if not cjk:
                continue
            if _norm(cjk).replace(' ', '') == _norm(val).replace(' ', ''):
                out[key] = cjk  # same name, filename's spelling (Traditional vs Simplified)
                break
            latin = [u for u in _units(seg) if not CJK_RE.search(u)]
            if not CJK_RE.search(val) and latin and sorted(latin) == sorted(_units(val)):
                out[key] = cjk  # the segment is exactly "<Chinese name> <this English name>"
                break
    return out


def _queries(stem, tags):
    """A few search strings, most specific first."""
    flat = DASH_RE.sub(' ', clean(stem)).strip()
    out = [flat]
    br = _bracket_title(stem)
    if br:
        out = [f'{flat} {br}'.strip(), br] + out
    if CJK_RE.search(flat):
        # Mixed titles ("小幸运 Xiao Xingyun - 田馥甄 Hebe Tian") search best by script.
        out.append(re.sub(r'\s+', ' ', re.sub(r'[A-Za-z0-9\'’.,&]+', ' ', flat)).strip())
        out.append(re.sub(r'\s+', ' ', CJK_RE.sub(' ', flat)).strip())
    artist, title = _tag_artist(tags), clean(tags.get('title') or '')
    if artist and title:
        out.append(f'{artist} {DASH_RE.sub(" ", title)}')
    seen, uniq = set(), []
    for q in out:
        if len(q) >= 2 and q.lower() not in seen:
            seen.add(q.lower())
            uniq.append(q)
    return uniq[:5]


# --- choosing a database result ---------------------------------------------
# Results from every source are normalised to iTunes-style dicts:
#   {'trackName', 'artistName', 'collectionName', 'collectionArtistName'?}

def pick(results, stem, tags):
    """Best-scoring result that the filename backs up, or None."""
    hint_units = set(_units(_hint_text(stem, tags)))
    # An "X - Y" filename or an artist tag names the artist; then a result by
    # someone else (a same-titled song by another artist) is never taken.
    has_artist_hint = (len(_split(stem)) >= 2 or bool(tags.get('artist'))
                       or bool(_bracket_title(stem) and clean(stem)))  # 周杰倫【開不了口】
    hint_text = _norm(_hint_text(stem, tags))
    wanted = _wanted_version(stem)
    best, best_score = None, 0.0
    for rank, r in enumerate(results):
        if r.get('kind') not in (None, 'song'):
            continue
        title_cov = _coverage(clean(r.get('trackName', '')), hint_units)
        artist_cov = _coverage(r.get('artistName', ''), hint_units)
        if title_cov < 0.6:
            continue
        # A different version (piano, karaoke, live, remix...) the filename doesn't ask for.
        extra = ' '.join(BRACKETS_RE.findall(r.get('trackName', ''))) + ' ' + \
            ' '.join(SPLIT_RE.split(r.get('trackName', ''))[1:])
        if any(_norm(m.group(0)) not in hint_text for m in VERSION_RE.finditer(extra.lower())):
            continue
        # ...and the version the filename does ask for (a remix needs that remix).
        if wanted and _coverage(wanted, set(_units(r.get('trackName', '')))) < 1.0:
            continue
        if artist_cov < 0.5 and (has_artist_hint or not (title_cov == 1.0 and rank < 3)):
            continue
        score = 2 * title_cov + 1.5 * artist_cov
        name = (r.get('collectionName') or '').lower()
        coll_artist = r.get('collectionArtistName')
        if coll_artist and coll_artist != r.get('artistName'):
            score -= 0.6  # compilation / soundtrack
        if re.search(r'karaoke|tribute|instrumental|cover|made famous|in the style|piano|lullaby|music box', name):
            score -= 1.5
        if SUFFIX_RE.search(name):
            score -= 0.2  # prefer the album over the single when both exist
        score -= rank * 0.02
        if score > best_score:
            best, best_score = r, score
    return best


def pick_original(results, stem, tags):
    """For a cover: the original song whose full name appears in the filename
    (longest such name wins, so "Midnight City" beats "City")."""
    hint_units = set(_units(_hint_text(stem, tags)))
    best, best_len = None, 0
    for r in results:
        units = _units(clean(r.get('trackName', '')))
        if units and all(u in hint_units for u in units) and len(units) > best_len:
            best, best_len = r, len(units)
    return best


def _result(r, source):
    return {
        'title': r.get('trackName', ''),
        'artist': r.get('artistName', ''),
        'album': SUFFIX_RE.sub('', r.get('collectionName') or '').strip(),
        'source': source,
    }


# --- iTunes -----------------------------------------------------------------

# iTunes allows roughly 20 searches a minute; space every call (all files share it).
ITUNES_INTERVAL = float(os.environ.get('ITUNES_INTERVAL', '3'))
_itunes_last = 0.0
_itunes_lock = asyncio.Lock()


async def _itunes(session, term, country):
    global _itunes_last
    params = {'term': term, 'entity': 'song', 'limit': '15', 'country': country}
    async with _itunes_lock:
        wait = ITUNES_INTERVAL - (time.monotonic() - _itunes_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with session.get(ITUNES_URL, params=params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f'iTunes HTTP {resp.status}')
                data = await resp.json(content_type=None)
        finally:
            _itunes_last = time.monotonic()
    return data.get('results', [])


HANGUL_RE = re.compile(r'[\uac00-\ud7af]')
KANA_RE = re.compile(r'[\u3040-\u30ff]')


def _stores(text):
    """iTunes storefronts to search: for Chinese/Japanese/Korean names, the store
    that lists the artist in that language comes first (the US store has
    "Jay Chou / Fantasy", the Taiwan store 周杰倫 / 范特西)."""
    first = []
    if HANGUL_RE.search(text):
        first = ['kr']
    elif KANA_RE.search(text):
        first = ['jp']
    elif CJK_RE.search(text):
        first = ['tw', 'hk']
    out = []
    for c in first + COUNTRIES:
        if c not in out:
            out.append(c)
    return out


async def _itunes_all(session, queries):
    results = []
    for country in _stores(' '.join(queries)):
        for q in queries:
            try:
                results += await _itunes(session, q, country)
            except Exception as e:
                log.warning(f'iTunes search failed for {q!r}: {e}')
    return results


async def itunes_lookup(session, stem, tags, queries=None):
    results, fallback = [], None
    want_cjk = bool(CJK_RE.search(stem))
    for country in _stores(_hint_text(stem, tags)):
        for q in queries or _queries(stem, tags):
            try:
                results += await _itunes(session, q, country)
            except Exception as e:
                log.warning(f'iTunes search failed for {q!r}: {e}')
                continue
            cjk_results = [r for r in results if CJK_RE.search(r.get('trackName', '') + r.get('artistName', ''))]
            cjk_album = [r for r in cjk_results if CJK_RE.search(r.get('collectionName', ''))]
            hit = (want_cjk and (pick(cjk_album, stem, tags) or pick(cjk_results, stem, tags))) \
                or pick(results, stem, tags)
            if not hit:
                continue
            # For a Chinese/Japanese/Korean filename keep looking for a result in
            # that script (other queries / storefronts) before settling for English.
            if want_cjk and not CJK_RE.search(hit.get('trackName', '') + hit.get('artistName', '')):
                fallback = fallback or hit
                continue
            return _result(hit, 'itunes')
    return _result(fallback, 'itunes') if fallback else None


# --- AcoustID (audio fingerprint) -------------------------------------------

_RG_RANK = {'Album': 0, 'EP': 1, 'Single': 2}


def _best_release_group(groups):
    """Prefer a studio album, then EP, then single; compilations/live last."""
    def rank(g):
        return (1 if g.get('secondarytypes') else 0, _RG_RANK.get(g.get('type'), 3))
    groups = [g for g in groups or [] if g.get('title')]
    return min(groups, key=rank) if groups else None


def _credit(artists):
    """Join an artist credit list into one name ("A feat. B")."""
    out = ''
    for a in artists or []:
        name = a.get('name') or (a.get('artist') or {}).get('name', '')
        out += name + (a.get('joinphrase') or '')
    return out.strip()


async def _fingerprint(filepath):
    proc = await asyncio.create_subprocess_exec(
        'fpcalc', '-json', filepath, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except asyncio.TimeoutError:
        proc.kill()  # don't leave a stuck fpcalc behind
        await proc.wait()
        raise RuntimeError('fpcalc timed out')
    data = json.loads(out or b'{}')
    return int(data.get('duration') or 0), data.get('fingerprint')


async def acoustid_lookup(session, filepath, stem, tags):
    if not ACOUSTID_KEY:
        return None
    try:
        duration, fp = await _fingerprint(filepath)
    except FileNotFoundError:
        log.warning('fpcalc not installed; skipping AcoustID')
        return None
    if not fp or not duration:
        return None
    form = {'client': ACOUSTID_KEY, 'duration': str(duration), 'fingerprint': fp,
            'meta': 'recordings releasegroups', 'format': 'json'}
    async with session.post(ACOUSTID_URL, data=form) as resp:
        data = await resp.json(content_type=None)
    if data.get('status') != 'ok':
        raise RuntimeError(f"AcoustID: {(data.get('error') or {}).get('message', data)}")
    return pick_acoustid(data.get('results', []), stem, tags)


def pick_acoustid(results, stem, tags):
    """The fingerprint identifies the audio itself. Prefer a recording whose
    title the filename backs up; with no such recording, only trust a very
    strong match (the filename may simply be in another language)."""
    hint_units = set(_units(_hint_text(stem, tags)))
    consistent, strong = None, None
    for res in results:
        score = res.get('score', 0)
        if score < 0.8:
            continue
        for rec in res.get('recordings') or []:
            if not rec.get('title') or not rec.get('artists'):
                continue
            rg = _best_release_group(rec.get('releasegroups'))
            cand = {'trackName': rec['title'], 'artistName': _credit(rec['artists']),
                    'collectionName': rg['title'] if rg else ''}
            if consistent is None and _coverage(rec['title'], hint_units) >= 0.6:
                consistent = cand
            if strong is None and score >= 0.9:
                strong = cand
    hit = consistent or strong
    return _result(hit, 'acoustid') if hit else None


# --- MusicBrainz ------------------------------------------------------------

_mb_last = 0.0
_mb_lock = asyncio.Lock()


async def _musicbrainz(session, title, artist):
    global _mb_last

    def q(s):
        return '"' + s.replace('\\', ' ').replace('"', ' ') + '"'
    query = f'recording:{q(title)}' + (f' AND artist:{q(artist)}' if artist else '')
    async with _mb_lock:  # MusicBrainz allows ~1 request/second
        wait = 1.1 - (time.monotonic() - _mb_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with session.get(MB_URL, params={'query': query, 'fmt': 'json', 'limit': '10'}) as resp:
                if resp.status != 200:
                    raise RuntimeError(f'MusicBrainz HTTP {resp.status}')
                data = await resp.json(content_type=None)
        finally:
            _mb_last = time.monotonic()
    return [mb_to_result(r) for r in data.get('recordings', [])]


def mb_to_result(rec):
    """MusicBrainz recording -> iTunes-style dict, with its best official release."""
    def rank(rel):
        rg = rel.get('release-group') or {}
        return (0 if rel.get('status') == 'Official' else 1,
                1 if rg.get('secondary-types') else 0,
                _RG_RANK.get(rg.get('primary-type'), 3),
                rel.get('date') or '9999')
    releases = sorted(rec.get('releases') or [], key=rank)
    out = {'trackName': rec.get('title', ''), 'artistName': _credit(rec.get('artist-credit'))}
    if releases:
        rel = releases[0]
        out['collectionName'] = rel.get('title', '')
        coll_artist = _credit(rel.get('artist-credit'))
        if coll_artist:
            out['collectionArtistName'] = coll_artist
    return out


async def musicbrainz_lookup(session, pairs, stem, tags):
    if not MUSICBRAINZ:
        return None
    results = []
    for title, artist in pairs:
        try:
            results += await _musicbrainz(session, title, artist)
        except Exception as e:
            log.warning(f'MusicBrainz search failed for {title!r}/{artist!r}: {e}')
            continue
        hit = pick(results, stem, tags)
        if hit:
            return _result(hit, 'musicbrainz')
    return None


# --- local LLM (llama.cpp, OpenAI-compatible) -------------------------------

LLM_SYSTEM = (
    "You split a downloaded music video's filename into its parts. "
    "Copy names EXACTLY as they are written in the input: never translate, "
    "romanize, correct, complete or invent a name. If a name is given both in its "
    "original script and in romanized/English form, return only the original-script form. "
    "title: the song's name, without words like Official Video, Lyrics, HD, Cover, but keep a "
    "version label such as (XYZ Remix), (Live) or (Acoustic) if the input has one. "
    "artist: who performs THIS recording (for a cover, the cover singer). "
    "original_artist: for a cover, the original artist if the input names one. "
    "is_cover: true only if the input says it is a cover. Use \"\" for anything not in the input."
)
LLM_SCHEMA = {
    'type': 'object',
    'properties': {
        'title': {'type': 'string'},
        'artist': {'type': 'string'},
        'original_artist': {'type': 'string'},
        'is_cover': {'type': 'boolean'},
    },
    'required': ['title', 'artist', 'original_artist', 'is_cover'],
}


async def llm_extract(session, stem, tags):
    """Ask the local model to split the filename. Every name it returns must
    appear in the filename/tags, or it is dropped."""
    if not LLM_URL:
        return None
    user = f'Filename: {stem}'
    if tags.get('title') and tags['title'] != stem:
        user += f"\nVideo title: {tags['title']}"
    if tags.get('artist'):
        user += f"\nUploader/artist tag: {tags['artist']}"
    body = {
        'messages': [{'role': 'system', 'content': LLM_SYSTEM}, {'role': 'user', 'content': user}],
        'temperature': 0,
        'max_tokens': 200,
        'response_format': {'type': 'json_schema', 'json_schema': {'name': 'song', 'schema': LLM_SCHEMA}},
        'chat_template_kwargs': {'enable_thinking': False},  # Qwen: answer directly, no reasoning
    }
    if LLM_MODEL:
        body['model'] = LLM_MODEL
    headers = {'Authorization': f'Bearer {LLM_API_KEY}'} if LLM_API_KEY else {}
    url = LLM_URL + ('/chat/completions' if LLM_URL.endswith('/v1') else '/v1/chat/completions')
    timeout = ClientTimeout(total=LLM_TIMEOUT)
    async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
        status = resp.status
        data = await resp.json(content_type=None)
    if status == 400:  # older server without json_schema support: plain request
        body.pop('response_format')
        async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
            status = resp.status
            data = await resp.json(content_type=None)
    if status != 200:
        raise RuntimeError(f'LLM HTTP {status}: {str(data)[:200]}')
    content = data['choices'][0]['message'].get('content') or ''
    m = re.search(r'\{.*\}', content, re.S)
    if not m:
        raise RuntimeError(f'LLM gave no JSON: {content[:120]!r}')
    return verify_extraction(json.loads(m.group(0)), stem, tags)


def _balance(s):
    """Drop brackets left empty or unmatched, keeping "Song (XYZ Remix)" intact."""
    s = re.sub(r'\(\s*\)|\[\s*\]|（\s*）|【\s*】', ' ', s)
    for o, c in (('(', ')'), ('[', ']'), ('（', '）'), ('【', '】')):
        while s.count(o) > s.count(c) and s.rstrip().endswith(o):
            s = s.rstrip()[:-1]
        if s.count(o) > s.count(c):
            s = s.rstrip() + c
        while s.count(c) > s.count(o) and s.lstrip().startswith(c):
            s = s.lstrip()[1:]
    return re.sub(r'\s+', ' ', s).strip()


def verify_extraction(raw, stem, tags):
    """Keep only names that literally appear in the filename/tags."""
    hints = _hint_text(stem, tags)
    out = {}
    for key in ('title', 'artist', 'original_artist'):
        val = str(raw.get(key) or '').strip()
        if key == 'title':
            val = _balance(COVER_WORDS_RE.sub(' ', val).strip(' -–—|'))
        if val and _contains(hints, val):
            out[key] = val
        elif val:
            log.info(f'Dropped LLM {key} {val!r}: not in filename')
    out['is_cover'] = bool(raw.get('is_cover'))
    return out if out.get('title') else None


# --- putting it together ----------------------------------------------------

def _pairs(stem, tags, llm):
    """(title, artist) pairs to search MusicBrainz with, most trusted first."""
    pairs = []
    if llm and llm.get('artist'):
        pairs.append((llm['title'], llm['artist']))
    parts = _split(stem)
    br = _bracket_title(stem)
    if br and len(parts) < 2:
        pairs.append((br, clean(stem)))
    if len(parts) >= 2:
        pairs += [(parts[1], parts[0]), (parts[0], parts[1])]  # "Artist - Title" or "Title - Artist"
    if _tag_artist(tags):
        pairs.append((parts[-1] if len(parts) >= 2 else clean(stem), _tag_artist(tags)))
    seen, out = set(), []
    for p in pairs:
        if p[0] and p not in seen:
            seen.add(p)
            out.append(p)
    return out[:3]


def from_filename(stem, tags, llm=None):
    """Last resort: the verified LLM split, else an "Artist - Title" split."""
    album = tags.get('album') or ''
    if llm and llm.get('title'):
        return {'title': llm['title'], 'artist': llm.get('artist') or _tag_artist(tags),
                'album': album, 'source': 'qwen'}
    parts = _split(stem)
    artist = _tag_artist(tags)
    br = _bracket_title(stem)
    wanted = _wanted_version(stem)
    if br and len(parts) < 2:
        title, artist = br, artist or clean(stem)
    elif len(parts) >= 2:
        title, artist = parts[1], artist or parts[0]
    else:
        title = clean(stem)
    if wanted and not _contains(title, wanted):
        title = f'{title} ({wanted})'  # keep "(Nightwhisper Remix)", "(Live)"...
    return {'title': title, 'artist': artist, 'album': album, 'source': 'filename'}


async def cover_lookup(session, stem, tags, llm):
    """'<Original Title> (Cover)' by the cover singer; album left blank."""
    m = COVER_BY_RE.search(stem)
    performer = (llm or {}).get('artist') or (m.group(1).strip() if m else '') or _tag_artist(tags)
    title = (llm or {}).get('title') or ''
    # Confirm the original song exists and take its proper spelling.
    hit = pick_original(await _itunes_all(session, _queries(stem, tags)[:2]), stem, tags)
    if hit:
        title = clean(hit['trackName'])
    if not title:
        parts = [p for p in _split(stem) if not (performer and _contains(performer, p))]
        title = parts[-1] if parts else clean(stem)
    return {'title': f'{title} (Cover)', 'artist': performer, 'album': '', 'source': 'cover'}


# One lookup at a time: bounds load on AcoustID / iTunes / MusicBrainz / the
# local model, however many files arrive or however often Auto-fill is pressed.
_lookup_lock = asyncio.Lock()


async def suggest(filepath, tags):
    """Return {'title','artist','album','source'} for a file. Never raises."""
    async with _lookup_lock:
        return await _suggest(filepath, tags)


async def _suggest(filepath, tags):
    stem = os.path.splitext(os.path.basename(filepath))[0]
    if not ENABLED:
        return from_filename(stem, tags)
    llm = None
    try:
        async with ClientSession(timeout=ClientTimeout(total=15), headers={'User-Agent': USER_AGENT}) as session:
            try:
                hit = await acoustid_lookup(session, filepath, stem, tags)
                if hit:
                    # MusicBrainz often lists a hits compilation first; iTunes usually
                    # has the original album, so use its album when it has this song.
                    # The fingerprint already proved the song, so it counts as evidence here.
                    known = {**tags, 'title': hit['title'], 'artist': hit['artist']}
                    alt = await itunes_lookup(session, stem, known, [f"{hit['artist']} {clean(hit['title'])}"])
                    if alt and alt['album'] and _norm(clean(alt['title'])) == _norm(clean(hit['title'])):
                        hit = {**hit, 'album': alt['album']}
                        # Prefer the store's Chinese/Japanese/Korean spelling when it has one.
                        for key in ('title', 'artist'):
                            if CJK_RE.search(alt[key]) and _norm(alt[key]) == _norm(hit[key]):
                                hit[key] = alt[key]
                    return _log(stem, hit)
            except Exception as e:
                log.warning(f'AcoustID failed for {stem!r}: {e}')

            is_cover = bool(COVER_RE.search(_hint_text(stem, tags)))
            if not is_cover:
                hit = await itunes_lookup(session, stem, tags)
                if hit:
                    return _log(stem, hit)

            try:
                llm = await llm_extract(session, stem, tags)
            except Exception as e:
                log.warning(f'LLM extraction failed for {stem!r}: {e}')

            if is_cover:
                return _log(stem, await cover_lookup(session, stem, tags, llm))

            if llm and llm.get('artist'):
                hit = await itunes_lookup(session, stem, tags, [f"{llm['artist']} {llm['title']}"])
                if hit:
                    return _log(stem, hit)

            hit = await musicbrainz_lookup(session, _pairs(stem, tags, llm), stem, tags)
            if hit:
                return _log(stem, hit)
    except Exception as e:
        log.warning(f'Lookup failed for {stem!r}: {e}')
    return _log(stem, from_filename(stem, tags, llm))


def _log(stem, hit):
    try:
        hit = localize(hit, stem)
    except Exception as e:  # never lose a result over spelling
        log.warning(f'Localize failed for {stem!r}: {e}')
    log.info(f"Lookup {stem!r} -> [{hit['source']}] {hit['artist']} / {hit['title']} / {hit['album']}")
    return hit
