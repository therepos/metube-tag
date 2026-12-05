import os
import hmac
import re
import time
import shutil
import asyncio
import logging
from aiohttp import web, ClientSession, WSMsgType
from watchfiles import awatch
from metadata import process_metadata, read_existing_tags
import lookup

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('tagger')

METUBE_URL = os.environ.get('METUBE_URL', 'http://metube:8081')
DOWNLOAD_DIR = os.environ.get('DOWNLOAD_DIR', '/downloads')
LIBRARY_DIR = os.environ.get('LIBRARY_DIR', '/music')
LISTEN_PORT = int(os.environ.get('PORT', '3010'))
AUDIO_EXTENSIONS = {'.mp3', '.m4a', '.opus', '.ogg', '.flac', '.wav'}
IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
# When the download folder lives inside a Navidrome library, drop a blank
# .ndignore in it so Navidrome skips the staging area (a blank .ndignore makes
# Navidrome ignore the folder and all subfolders). Set to false to disable.
ENSURE_NDIGNORE = os.environ.get('ENSURE_NDIGNORE', 'true').strip().lower() in ('1', 'true', 'yes', 'on')
# yt-dlp leaves a per-download thumbnail image; when the audio fails to download
# or is later deleted, that image is orphaned. Periodically remove image files
# that have no matching audio/partial sibling (and are older than the guard age,
# so a thumbnail for an in-progress download is never touched).
# PIN required to move files into the library or delete them (blank = no PIN).
# Downloading and tagging stay open; this keeps strangers out of the library.
ADMIN_PIN = os.environ.get('ADMIN_PIN', '').strip()
_pin_fails = {}          # client -> times of recent wrong PINs
PIN_MAX_FAILS, PIN_WINDOW = 10, 600   # per client: 10 wrong PINs in 10 min -> locked out
PIN_MAX_FAILS_ALL = 50                # all clients together (in case client IDs are faked)


def _client_id(request):
    # Cloudflare sets CF-Connecting-IP and overwrites any client-supplied value.
    return (request.headers.get('CF-Connecting-IP')
            or request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
            or request.remote or '?')


def check_pin(request):
    """None if allowed, else a 401/429 response. Locks a client out after
    repeated wrong PINs, so the owner isn't locked out by someone else."""
    if not ADMIN_PIN:
        return None
    now = time.time()
    for k in list(_pin_fails):
        _pin_fails[k] = [t for t in _pin_fails[k] if now - t < PIN_WINDOW]
        if not _pin_fails[k]:
            del _pin_fails[k]
    who = _client_id(request)
    if (len(_pin_fails.get(who, [])) >= PIN_MAX_FAILS
            or sum(map(len, _pin_fails.values())) >= PIN_MAX_FAILS_ALL):
        return web.json_response({'status': 'error', 'msg': 'Too many wrong PINs, try again later', 'pin': True}, status=429)
    given = request.headers.get('X-Admin-Pin', '')
    if given and hmac.compare_digest(given.encode(), ADMIN_PIN.encode()):
        return None
    if given:
        _pin_fails.setdefault(who, []).append(now)
        log.warning(f"Wrong admin PIN from {who}")
    return web.json_response({'status': 'error', 'msg': 'PIN required' if not given else 'Wrong PIN', 'pin': True}, status=401)


CLEAN_ORPHAN_THUMBS = os.environ.get('CLEAN_ORPHAN_THUMBS', 'true').strip().lower() in ('1', 'true', 'yes', 'on')
ORPHAN_AGE_SECS = int(os.environ.get('ORPHAN_AGE_SECS', '300'))
SWEEP_INTERVAL_SECS = 60

# Per-file session state, keyed by absolute path. The list of files itself is
# derived on demand from the download folder (see scan_files); this only records
# what the user has done to a file this session (tagged / skipped) plus the last
# draft they typed, so it survives refreshes.
#   path -> {'status': str, 'meta': dict, 'draft': dict}
file_state = {}

# Auto-filled title/artist/album per file path (see lookup.py), filled in the
# background so the edit form starts pre-populated instead of blank.
#   path -> {'title', 'artist', 'album', 'source'}
suggestions = {}
_lookup_pending = set()


def is_audio_file(path):
    return os.path.splitext(path)[1].lower() in AUDIO_EXTENSIONS


def is_image_file(path):
    return os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS


def sweep_orphan_thumbnails():
    """Remove leftover thumbnail images that have no matching audio or in-progress
    download. yt-dlp names the thumbnail after the output template (`<stem>.jpg`),
    so an image is considered orphaned when no non-image sibling in the same folder
    shares its base name (i.e. no `<stem>.m4a`, no `<stem>.*.part`, etc.). An age
    guard avoids touching a thumbnail whose download is still running. Returns the
    list of removed paths."""
    if not CLEAN_ORPHAN_THUMBS or not os.path.isdir(DOWNLOAD_DIR):
        return []
    now = time.time()
    removed = []
    for root, dirs, names in os.walk(DOWNLOAD_DIR):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for name in names:
            if name.startswith('.') or not is_image_file(name):
                continue
            stem = os.path.splitext(name)[0]
            # Kept alive by any non-image sibling that belongs to the same download
            # (the final audio file, or a yt-dlp temp/partial like `<stem>.f140.m4a.part`).
            busy = any(
                other != name and not is_image_file(other) and other.startswith(stem + '.')
                for other in names
            )
            if busy:
                continue
            path = os.path.join(root, name)
            try:
                if now - os.path.getmtime(path) < ORPHAN_AGE_SECS:
                    continue
                os.remove(path)
                removed.append(path)
                log.info(f"Removed orphaned thumbnail: {path}")
            except OSError as e:
                log.warning(f"Could not remove orphaned image {path}: {e}")
    return removed


def _is_hidden(rel_path):
    """True if any path segment is a dotfile/dotdir (e.g. .metube, .part staging)."""
    return any(part.startswith('.') for part in rel_path.split(os.sep))


def _within(child, parent):
    """True if child resolves to parent or somewhere inside it."""
    parent = os.path.realpath(parent)
    child = os.path.realpath(child)
    return child == parent or child.startswith(parent + os.sep)


IN_PROGRESS_RE = re.compile(r'\.(temp|part|ytdl)(\.|$)|\.f\d+\.', re.I)


def _is_in_progress(name):
    """yt-dlp's partial/intermediate files (X.temp.m4a, X.part, X.f140.m4a):
    not finished yet, so not listed, tagged or looked up."""
    return bool(IN_PROGRESS_RE.search(name))


def scan_files():
    """List audio files currently in the download folder, newest first,
    merged with any per-file session state."""
    items = []
    if not os.path.isdir(DOWNLOAD_DIR):
        return items
    for root, dirs, names in os.walk(DOWNLOAD_DIR):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for name in names:
            if name.startswith('.') or _is_in_progress(name):
                continue
            path = os.path.join(root, name)
            if not is_audio_file(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            rel = os.path.relpath(path, DOWNLOAD_DIR)
            if _is_hidden(rel):
                continue
            state = file_state.get(path, {})
            existing = read_existing_tags(path)
            items.append({
                'filename': name,
                'rel_path': rel,
                'path': path,
                'size': st.st_size,
                'mtime': st.st_mtime,
                'status': state.get('status', 'new'),
                'meta': state.get('meta', {}),
                'draft': state.get('draft', {}),
                # Tags actually on the file, so the edit form can prefill them.
                'tags': {k: existing[k] or '' for k in ('title', 'artist', 'album')},
                'suggest': suggestions.get(path),
            })
    items.sort(key=lambda x: x['mtime'], reverse=True)
    return items


async def notify_refresh(app):
    """Tell every connected client to re-fetch the file list."""
    for ws in list(app.get('ws_clients', [])):
        try:
            await ws.send_json({'type': 'refresh'})
        except Exception:
            pass


async def watch_downloads(app):
    """Background task: nudge clients to refresh whenever an audio file appears
    or disappears in the download folder. No stability polling / no delayed push —
    the client pulls the current listing itself."""
    log.info(f"Watching {DOWNLOAD_DIR} for audio file changes")
    try:
        async for changes in awatch(DOWNLOAD_DIR, recursive=True):
            if any(is_audio_file(p) for _, p in changes):
                await notify_refresh(app)
    except asyncio.CancelledError:
        log.info("File watcher stopped")
    except Exception as e:
        log.error(f"File watcher error: {e}")


def ensure_ndignore():
    """Ensure a blank .ndignore exists in the download folder so Navidrome, which
    shares this tree as its music library, ignores the staging area. Without it,
    Navidrome indexes raw downloads and, on tag/rename, leaves 'missing' ghosts."""
    if not ENSURE_NDIGNORE:
        return
    try:
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        marker = os.path.join(DOWNLOAD_DIR, '.ndignore')
        if not os.path.exists(marker):
            with open(marker, 'a'):
                pass
            log.info(f"Created {marker} so Navidrome skips the downloads folder")
    except Exception as e:
        log.warning(f"Could not create .ndignore in {DOWNLOAD_DIR}: {e}")


async def sweep_loop(app):
    """Background task: periodically remove orphaned thumbnail images."""
    if not CLEAN_ORPHAN_THUMBS:
        return
    loop = asyncio.get_running_loop()
    try:
        while True:
            await asyncio.sleep(SWEEP_INTERVAL_SECS)
            removed = await loop.run_in_executor(None, sweep_orphan_thumbnails)
            if removed:
                await notify_refresh(app)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error(f"Orphan sweep error: {e}")


async def start_watcher(app):
    app['ws_clients'] = []
    ensure_ndignore()
    sweep_orphan_thumbnails()
    app['watcher_task'] = asyncio.create_task(watch_downloads(app))
    app['sweep_task'] = asyncio.create_task(sweep_loop(app))
    app['lookup_queue'] = asyncio.Queue()
    app['lookup_task'] = asyncio.create_task(lookup_worker(app))


async def stop_watcher(app):
    for key in ('watcher_task', 'sweep_task', 'lookup_task'):
        task = app.get(key)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


# --- API routes ---

def queue_lookups(app, items):
    """Queue a background title/artist/album lookup for files that don't have one."""
    queue = app.get('lookup_queue')
    if queue is None:
        return
    for item in items:
        path = item['path']
        if path in suggestions or path in _lookup_pending:
            continue
        _lookup_pending.add(path)
        queue.put_nowait((path, item['tags']))


async def lookup_worker(app):
    """Background task: resolve queued lookups one at a time, then refresh clients."""
    queue = app['lookup_queue']
    try:
        while True:
            path, tags = await queue.get()
            try:
                if os.path.isfile(path) and path not in suggestions:
                    suggestions[path] = await lookup.suggest(path, tags)
                    await notify_refresh(app)
            except Exception as e:
                log.warning(f"Lookup error for {path}: {e}")
            finally:
                _lookup_pending.discard(path)
    except asyncio.CancelledError:
        pass


async def api_files(request):
    """Return the current download-folder listing."""
    items = scan_files()
    queue_lookups(request.app, items)
    return web.json_response(items)


async def api_tag(request):
    """Apply metadata tags (and optional rename) to a file in the download folder."""
    data = await request.json()
    path = data.get('path')
    if not path:
        return web.json_response({'status': 'error', 'msg': 'Missing path'}, status=400)

    if not _within(path, DOWNLOAD_DIR):
        return web.json_response({'status': 'error', 'msg': 'Invalid path'}, status=400)
    if not os.path.isfile(path):
        return web.json_response({'status': 'error', 'msg': 'File not found'}, status=404)

    custom_filename = data.get('custom_filename') or None
    artist = data.get('artist') or None
    album = data.get('album') or None
    use_default_cover = data.get('use_default_cover', True)
    custom_cover_data = data.get('custom_cover_data') or None

    draft = {
        'custom_filename': custom_filename or '',
        'artist': artist or '',
        'album': album or '',
        'use_default_cover': use_default_cover,
    }
    file_state[path] = {'status': 'processing', 'meta': {}, 'draft': draft}

    try:
        new_path = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: process_metadata(
                path,
                custom_filename=custom_filename,
                artist=artist,
                album=album,
                use_default_cover=use_default_cover,
                custom_cover_data=custom_cover_data,
            )
        )

        meta = {
            'custom_filename': custom_filename,
            'artist': artist,
            'album': album,
            'use_default_cover': use_default_cover,
        }
        # The file may have been renamed, so re-key the state onto the new path.
        file_state.pop(path, None)
        file_state[new_path] = {'status': 'tagged', 'meta': meta, 'draft': draft}
        # Re-editing should start from what's now on the file, not a fresh guess.
        suggestions.pop(path, None)
        written = read_existing_tags(new_path)
        suggestions[new_path] = {
            'title': os.path.splitext(os.path.basename(new_path))[0] if custom_filename else (written['title'] or ''),
            'artist': written['artist'] or '',
            'album': written['album'] or '',
            'source': 'tagged',
        }

        await notify_refresh(request.app)
        log.info(f"Tagged: {path} -> {new_path}")
        return web.json_response({'status': 'ok', 'new_path': new_path})

    except Exception as e:
        log.error(f"Tagging failed for {path}: {e}")
        file_state[path] = {'status': 'error', 'meta': {}, 'draft': draft}
        return web.json_response({'status': 'error', 'msg': str(e)}, status=500)


async def api_move(request):
    """Move a file out of the download folder into the music library."""
    denied = check_pin(request)
    if denied:
        return denied
    data = await request.json()
    path = data.get('path')
    if not path:
        return web.json_response({'status': 'error', 'msg': 'Missing path'}, status=400)

    if not _within(path, DOWNLOAD_DIR):
        return web.json_response({'status': 'error', 'msg': 'Invalid path'}, status=400)
    if not os.path.isfile(path):
        return web.json_response({'status': 'error', 'msg': 'File not found'}, status=404)

    # Optional destination subfolder within the library (empty = library root).
    subdir = (data.get('subdir') or '').strip().strip('/')
    target_dir = os.path.join(LIBRARY_DIR, subdir) if subdir else LIBRARY_DIR
    if not _within(target_dir, LIBRARY_DIR):
        return web.json_response({'status': 'error', 'msg': 'Invalid destination'}, status=400)
    # Refuse to "move" back into the staging folder — that's a no-op that would
    # just re-list the file.
    if _within(target_dir, DOWNLOAD_DIR):
        return web.json_response({'status': 'error', 'msg': 'Destination is inside downloads'}, status=400)

    try:
        os.makedirs(target_dir, exist_ok=True)
        name = os.path.basename(path)
        stem, ext = os.path.splitext(name)
        dest = os.path.join(target_dir, name)
        counter = 1
        while os.path.exists(dest):
            dest = os.path.join(target_dir, f"{stem} ({counter}){ext}")
            counter += 1

        await asyncio.get_running_loop().run_in_executor(None, lambda: shutil.move(path, dest))
        file_state.pop(path, None)
        suggestions.pop(path, None)

        await notify_refresh(request.app)
        log.info(f"Moved to library: {path} -> {dest}")
        return web.json_response({'status': 'ok', 'dest': dest})

    except Exception as e:
        log.error(f"Move failed for {path}: {e}")
        return web.json_response({'status': 'error', 'msg': str(e)}, status=500)


async def api_skip(request):
    """Mark a file as skipped (kept in the list, but flagged as handled)."""
    data = await request.json()
    path = data.get('path')
    if path and _within(path, DOWNLOAD_DIR):
        prev = file_state.get(path, {})
        file_state[path] = {'status': 'skipped', 'meta': prev.get('meta', {}), 'draft': prev.get('draft', {})}
    return web.json_response({'status': 'ok'})


async def api_lookup(request):
    """Run a fresh title/artist/album lookup for one file (the Auto-fill button)."""
    data = await request.json()
    path = data.get('path')
    if not path or not _within(path, DOWNLOAD_DIR) or not os.path.isfile(path):
        return web.json_response({'error': 'File not found'}, status=404)
    existing = read_existing_tags(path)
    tags = {k: existing[k] or '' for k in ('title', 'artist', 'album')}
    result = await lookup.suggest(path, tags)
    suggestions[path] = result
    return web.json_response(result)


async def api_reset(request):
    """Clear session state for a file so it shows up as 'new' / editable again."""
    data = await request.json()
    path = data.get('path')
    file_state.pop(path, None)
    return web.json_response({'status': 'ok'})


async def api_delete(request):
    """Delete a file from the download folder, plus any stray same-name thumbnail."""
    denied = check_pin(request)
    if denied:
        return denied
    data = await request.json()
    path = data.get('path')
    if not path:
        return web.json_response({'status': 'error', 'msg': 'Missing path'}, status=400)
    if not _within(path, DOWNLOAD_DIR):
        return web.json_response({'status': 'error', 'msg': 'Invalid path'}, status=400)
    if not os.path.isfile(path):
        return web.json_response({'status': 'error', 'msg': 'File not found'}, status=404)

    try:
        os.remove(path)
        file_state.pop(path, None)
        suggestions.pop(path, None)
        # Remove a leftover thumbnail sharing the base name (yt-dlp writes <stem>.jpg).
        directory = os.path.dirname(path)
        stem = os.path.splitext(os.path.basename(path))[0]
        for sibling in os.listdir(directory):
            if is_image_file(sibling) and os.path.splitext(sibling)[0] == stem:
                try:
                    os.remove(os.path.join(directory, sibling))
                except OSError:
                    pass

        await notify_refresh(request.app)
        log.info(f"Deleted: {path}")
        return web.json_response({'status': 'ok'})
    except Exception as e:
        log.error(f"Delete failed for {path}: {e}")
        return web.json_response({'status': 'error', 'msg': str(e)}, status=500)


async def websocket_handler(request):
    """WebSocket for real-time refresh nudges."""
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    request.app['ws_clients'].append(ws)
    try:
        async for msg in ws:
            if msg.type == WSMsgType.CLOSE:
                break
    finally:
        request.app['ws_clients'].remove(ws)
    return ws


# --- MeTube proxy ---

async def proxy_metube(request):
    """Proxy all requests to MeTube."""
    path = request.match_info.get('path', '')
    url = f"{METUBE_URL}/{path}"
    if request.query_string:
        url += f"?{request.query_string}"

    async with ClientSession() as session:
        try:
            method = request.method.lower()
            headers = {}
            for h in ('content-type', 'accept', 'accept-encoding'):
                if h in request.headers:
                    headers[h] = request.headers[h]

            body = await request.read() if request.can_read_body else None

            async with session.request(method, url, headers=headers, data=body) as resp:
                response_headers = {}
                for h in ('content-type', 'cache-control', 'etag'):
                    if h in resp.headers:
                        response_headers[h] = resp.headers[h]

                data = await resp.read()
                return web.Response(body=data, status=resp.status, headers=response_headers)
        except Exception as e:
            log.error(f"Proxy error: {e}")
            return web.Response(text=f"Proxy error: {e}", status=502)


async def proxy_metube_ws(request):
    """Proxy WebSocket connections to MeTube's socket.io."""
    path = request.match_info.get('path', '')
    url = f"{METUBE_URL}/{path}"
    if request.query_string:
        url += f"?{request.query_string}"

    ws_client = web.WebSocketResponse()
    await ws_client.prepare(request)

    ws_url = url.replace('http://', 'ws://').replace('https://', 'wss://')

    async with ClientSession() as session:
        try:
            async with session.ws_connect(ws_url) as ws_server:
                async def forward_to_client():
                    async for msg in ws_server:
                        if msg.type == WSMsgType.TEXT:
                            await ws_client.send_str(msg.data)
                        elif msg.type == WSMsgType.BINARY:
                            await ws_client.send_bytes(msg.data)
                        elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                            break

                async def forward_to_server():
                    async for msg in ws_client:
                        if msg.type == WSMsgType.TEXT:
                            await ws_server.send_str(msg.data)
                        elif msg.type == WSMsgType.BINARY:
                            await ws_server.send_bytes(msg.data)
                        elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                            break

                await asyncio.gather(forward_to_client(), forward_to_server())
        except Exception as e:
            log.debug(f"WS proxy ended: {e}")

    return ws_client


# --- Main page ---

async def index(request):
    """Serve the unified wrapper page."""
    html_path = os.path.join(os.path.dirname(__file__), 'index.html')
    # Always revalidate, so phones pick up a new version right after a redeploy
    # instead of showing a cached copy of the old page.
    return web.FileResponse(html_path, headers={'Cache-Control': 'no-cache'})


# --- App setup ---

app = web.Application()

# Tagger routes
app.router.add_get('/', index)
app.router.add_get('/tagger/ws', websocket_handler)
app.router.add_get('/tagger/files', api_files)
app.router.add_post('/tagger/tag', api_tag)
app.router.add_post('/tagger/move', api_move)
app.router.add_post('/tagger/skip', api_skip)
app.router.add_post('/tagger/reset', api_reset)
app.router.add_post('/tagger/lookup', api_lookup)
app.router.add_post('/tagger/delete', api_delete)

# MeTube socket.io proxy (must come before general proxy)
app.router.add_get('/socket.io/{path:.*}', proxy_metube_ws)
app.router.add_post('/socket.io/{path:.*}', proxy_metube)

# MeTube proxy (catch-all, must be last)
app.router.add_route('*', '/metube/{path:.*}', proxy_metube)
app.router.add_route('*', '/metube', proxy_metube)

app.on_startup.append(start_watcher)
app.on_cleanup.append(stop_watcher)

if __name__ == '__main__':
    log.info(f"Starting tagger on port {LISTEN_PORT}, proxying MeTube at {METUBE_URL}")
    log.info(f"Download folder: {DOWNLOAD_DIR}  |  Library root: {LIBRARY_DIR}")
    web.run_app(app, host='0.0.0.0', port=LISTEN_PORT)
