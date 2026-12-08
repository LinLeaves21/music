'''
Function:
    A modern web-based music search / download / player powered by musicdl.

    The hard, slow part of musicdl is search: for every track it resolves the real
    audio URL (network round-trips), which is why a naive blocking call feels frozen.
    This server never blocks on that. It drives musicdl's per-result `_search` itself,
    watches the shared result list grow, and streams every track to the browser the
    instant it is resolved (Server-Sent Events). A per-source watchdog abandons any
    source that hangs, so one stuck platform can never freeze the whole UI.

Author:
    Built on top of CharlesPikachu/musicdl.
'''
import os
import re
import time
import uuid
import json
import queue
import hashlib
import threading
import requests
from flask import Flask, request, Response, jsonify, send_from_directory, stream_with_context

from musicdl import musicdl


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(HERE, 'static')
DOWNLOAD_DIR = os.path.join(HERE, 'downloads')
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# All sources we expose. Every source is enabled by default; the chips can
# still be toggled off individually in the UI.
SUPPORTED_SOURCES = {
    'MiguMusicClient':    {'label': '咪咕音乐', 'short': 'Migu',    'default': True},
    'NeteaseMusicClient': {'label': '网易云音乐', 'short': 'Netease', 'default': True},
    'KuwoMusicClient':    {'label': '酷我音乐', 'short': 'Kuwo',    'default': True},
    'QQMusicClient':      {'label': 'QQ音乐',   'short': 'QQ',      'default': True},
}
SOURCE_ORDER = ['MiguMusicClient', 'NeteaseMusicClient', 'KuwoMusicClient', 'QQMusicClient']

SEARCH_SIZE_PER_SOURCE = 8       # how many tracks to try to resolve per source
PER_SOURCE_TIMEOUT = 35          # seconds before a hanging source is abandoned
FAVORITE_SEARCH_SIZE = 12        # wider result set when re-resolving a favorite
FAVORITE_SEARCH_PAGE_SIZE = 12
FAVORITE_RESOLVE_TIMEOUT = 30
FAVORITES_PATH = os.path.join(HERE, 'favorites.json')
RESULT_EXT_TO_MIME = {
    'mp3': 'audio/mpeg', 'flac': 'audio/flac', 'wav': 'audio/wav',
    'm4a': 'audio/mp4', 'aac': 'audio/aac', 'ape': 'audio/x-ape', 'ogg': 'audio/ogg',
}


# ---------------------------------------------------------------------------
# musicdl client manager (one MusicClient, lazily built, holds all sources)
# ---------------------------------------------------------------------------
class ClientManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._mc = None
        self._resolve_mc = None

    def _build(self, search_size=SEARCH_SIZE_PER_SOURCE, page_size=10):
        cfg = {s: {'search_size_per_source': search_size,
                   'search_size_per_page': page_size,
                   'disable_print': True}
               for s in SUPPORTED_SOURCES}
        return musicdl.MusicClient(music_sources=list(SUPPORTED_SOURCES.keys()),
                                   init_music_clients_cfg=cfg)

    def client(self, source):
        with self._lock:
            if self._mc is None:
                self._mc = self._build()
        return self._mc.music_clients[source]

    def resolve_client(self, source):
        '''A wider per-source client used only when re-resolving favorites.'''
        with self._lock:
            if self._resolve_mc is None:
                self._resolve_mc = self._build(search_size=FAVORITE_SEARCH_SIZE,
                                               page_size=FAVORITE_SEARCH_PAGE_SIZE)
        return self._resolve_mc.music_clients[source]


MANAGER = ClientManager()


# ---------------------------------------------------------------------------
# in-memory registry: token -> resolved track (so play/download need no re-search)
# ---------------------------------------------------------------------------
class TrackRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._tracks = {}

    def add(self, song_info, source):
        token = uuid.uuid4().hex[:16]
        client = MANAGER.client(source)
        headers = dict(getattr(client, 'default_download_headers', {}) or {})
        headers.update(dict(getattr(song_info, 'default_download_headers', {}) or {}))
        cookies = dict(getattr(client, 'default_download_cookies', {}) or {})
        cookies.update(dict(getattr(song_info, 'default_download_cookies', {}) or {}))
        with self._lock:
            self._tracks[token] = {
                'song_info': song_info,
                'source': source,
                'headers': headers,
                'cookies': cookies,
            }
        return token

    def get(self, token):
        with self._lock:
            return self._tracks.get(token)


REGISTRY = TrackRegistry()


# ---------------------------------------------------------------------------
# favorites: persisted to favorites.json and re-resolved on demand after restart
# ---------------------------------------------------------------------------
FAVORITES_LOCK = threading.Lock()
FAVORITES = {}
FAVORITE_TOKENS = {}
FAVORITE_TOKENS_LOCK = threading.Lock()
FAVORITE_RESOLVE_LOCKS = {}
FAVORITE_RESOLVE_LOCKS_GUARD = threading.Lock()


def _favorite_id(source, identifier, song_name, singers):
    '''Stable id: source + platform id when available, otherwise source + title.'''
    basis = f'{source}|{identifier}' if identifier else f'{source}|{song_name}|{singers}'
    return hashlib.sha1(basis.encode('utf-8')).hexdigest()[:16]


def _favorite_lock(fav_id):
    with FAVORITE_RESOLVE_LOCKS_GUARD:
        return FAVORITE_RESOLVE_LOCKS.setdefault(fav_id, threading.Lock())


def _load_favorites():
    try:
        with open(FAVORITES_PATH, 'r', encoding='utf-8') as fp:
            raw = json.load(fp)
    except FileNotFoundError:
        return
    except Exception as err:
        print(f'[favorites] load failed: {err}', flush=True)
        return
    items = raw.get('favorites', []) if isinstance(raw, dict) else raw
    with FAVORITES_LOCK:
        for item in items:
            if isinstance(item, dict) and item.get('id'):
                FAVORITES[str(item['id'])] = item
    print(f'[favorites] loaded {len(FAVORITES)} item(s)', flush=True)


def _save_favorites_locked():
    tmp_path = FAVORITES_PATH + '.tmp'
    try:
        with open(tmp_path, 'w', encoding='utf-8') as fp:
            json.dump({'version': 1, 'favorites': list(FAVORITES.values())},
                      fp, ensure_ascii=False, indent=2)
        os.replace(tmp_path, FAVORITES_PATH)
    except Exception as err:
        print(f'[favorites] save failed: {err}', flush=True)


def _favorite_record(song_info, source):
    def s(v):
        return '' if v is None else str(v)
    ext = s(song_info.ext).lower().lstrip('.')
    identifier = s(getattr(song_info, 'identifier', ''))
    song_name = s(song_info.song_name) or '未知曲目'
    singers = s(song_info.singers) or '未知艺人'
    return {
        'id': _favorite_id(source, identifier, song_name, singers),
        'source': source,
        'identifier': identifier,
        'song_name': song_name,
        'singers': singers,
        'album': s(song_info.album),
        'ext': ext,
        'file_size': s(song_info.file_size),
        'duration': s(song_info.duration),
        'cover_url': s(song_info.cover_url),
        'has_lyric': bool(getattr(song_info, 'lyric', None)),
        'lossless': ext in {'flac', 'wav', 'ape', 'alac'},
        'added_at': time.time(),
    }


def _favorite_payload(fav):
    source = fav.get('source', '')
    meta = SUPPORTED_SOURCES.get(source, {})
    fav_id = fav.get('id')
    with FAVORITE_TOKENS_LOCK:
        token = FAVORITE_TOKENS.get(fav_id)
    if token and not REGISTRY.get(token):
        with FAVORITE_TOKENS_LOCK:
            FAVORITE_TOKENS.pop(fav_id, None)
        token = None
    ext = str(fav.get('ext') or '').lower().lstrip('.')
    return {
        'token': token,
        'favorite_id': fav_id,
        'source': meta.get('short', source),
        'source_id': source,
        'source_label': meta.get('label', source),
        'song_name': fav.get('song_name') or '未知曲目',
        'singers': fav.get('singers') or '未知艺人',
        'album': fav.get('album') or '',
        'ext': ext,
        'file_size': fav.get('file_size') or '',
        'duration': fav.get('duration') or '',
        'cover_url': fav.get('cover_url') or '',
        'has_lyric': bool(fav.get('has_lyric')),
        'lossless': bool(fav.get('lossless')) or ext in {'flac', 'wav', 'ape', 'alac'},
    }


def _get_favorite(fav_id):
    with FAVORITES_LOCK:
        fav = FAVORITES.get(fav_id)
        return dict(fav) if fav else None


_load_favorites()


class _NullProgress:
    '''A no-op stand-in for rich.Progress so we can call musicdl's `_search`
    without rendering anything to a terminal.'''
    def add_task(self, *a, **k): return 0
    def update(self, *a, **k): pass
    def advance(self, *a, **k): pass
    def __getattr__(self, _): return lambda *a, **k: None


def _track_payload(song_info, token):
    '''Serialize a SongInfo into the minimal JSON the frontend needs.'''
    def s(v):
        return '' if v is None else str(v)
    ext = s(song_info.ext).lower().lstrip('.')
    source_id = s(song_info.source)
    identifier = s(getattr(song_info, 'identifier', ''))
    song_name = s(song_info.song_name) or '未知曲目'
    singers = s(song_info.singers) or '未知艺人'
    return {
        'token': token,
        'favorite_id': _favorite_id(source_id, identifier, song_name, singers),
        'identifier': identifier,
        'source': SUPPORTED_SOURCES.get(source_id, {}).get('short', source_id),
        'source_id': source_id,
        'source_label': SUPPORTED_SOURCES.get(source_id, {}).get('label', source_id),
        'song_name': song_name,
        'singers': singers,
        'album': s(song_info.album),
        'ext': ext,
        'file_size': s(song_info.file_size),
        'duration': s(song_info.duration),
        'cover_url': s(song_info.cover_url),
        'has_lyric': bool(getattr(song_info, 'lyric', None)),
        'lossless': ext in {'flac', 'wav', 'ape', 'alac'},
    }


# ---------------------------------------------------------------------------
# streaming search: drive musicdl per result, emit each track as it resolves
# ---------------------------------------------------------------------------
def search_stream(keyword, sources):
    '''Generator yielding SSE messages. Every source runs concurrently; each
    resolved track is pushed the moment musicdl appends it to its result list.'''
    out = queue.Queue()
    seen_identifiers = set()
    seen_lock = threading.Lock()
    active = {'n': 0}

    def emit(event, data):
        out.put(f'event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n')

    def run_source(source):
        try:
            client = MANAGER.client(source)
            progress = _NullProgress()
            try:
                search_urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
            except Exception as err:
                emit('source_error', {'source': source, 'message': str(err)})
                return
            buckets = [[] for _ in search_urls]
            threads = []
            for i, url in enumerate(search_urls):
                t = threading.Thread(
                    target=_safe_search,
                    args=(client, keyword, url, buckets[i], progress),
                    daemon=True,
                )
                t.start()
                threads.append(t)

            deadline = time.time() + PER_SOURCE_TIMEOUT
            cursors = [0] * len(buckets)
            count = 0
            while True:
                drained = _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
                count += drained
                alive = any(t.is_alive() for t in threads)
                if not alive or time.time() > deadline:
                    break
                time.sleep(0.12)
            # final flush of anything that landed at the very end
            count += _drain(buckets, cursors, source, seen_identifiers, seen_lock, emit)
            timed_out = any(t.is_alive() for t in threads)
            emit('source_done', {'source': source, 'count': count, 'timed_out': timed_out})
        except Exception as err:
            emit('source_error', {'source': source, 'message': str(err)})
        finally:
            with seen_lock:
                active['n'] -= 1
                if active['n'] == 0:
                    out.put(None)  # sentinel: all sources finished

    valid = [s for s in SOURCE_ORDER if s in sources]
    if not valid:
        yield 'event: done\ndata: {"count": 0}\n\n'
        return

    active['n'] = len(valid)
    for source in valid:
        emit('source_start', {'source': source,
                              'label': SUPPORTED_SOURCES[source]['label']})
        threading.Thread(target=run_source, args=(source,), daemon=True).start()

    total = 0
    while True:
        msg = out.get()
        if msg is None:
            break
        if msg.startswith('event: result'):
            total += 1
        yield msg
    yield f'event: done\ndata: {{"count": {total}}}\n\n'


def _safe_search(client, keyword, url, bucket, progress):
    try:
        client._search(keyword=keyword, search_url=url, request_overrides={},
                        song_infos=bucket, progress=progress)
    except Exception as err:
        print(f'[{client.source}] search failed: {err}', flush=True)


def _drain(buckets, cursors, source, seen, lock, emit):
    '''Emit every newly-appeared track across all page buckets; dedup by id.'''
    emitted = 0
    for i, bucket in enumerate(buckets):
        while cursors[i] < len(bucket):
            song_info = bucket[cursors[i]]
            cursors[i] += 1
            try:
                ident = str(getattr(song_info, 'identifier', None))
                with lock:
                    if ident in seen:
                        continue
                    seen.add(ident)
                token = REGISTRY.add(song_info, source)
                emit('result', _track_payload(song_info, token))
                emitted += 1
            except Exception:
                continue
    return emitted


# ---------------------------------------------------------------------------
# favorite resolution: search the original source again for a fresh audio URL
# ---------------------------------------------------------------------------
def _normalize_text(value):
    return re.sub(r'[\s\-_/·.,，。:：;；!！?？()（）\[\]【】\'"“”‘’]+', '', str(value or '')).lower()


def _pick_favorite_result(results, fav):
    identifier = str(fav.get('identifier') or '')
    if identifier:
        for song in results:
            if str(getattr(song, 'identifier', '')) == identifier:
                return song
    title = _normalize_text(fav.get('song_name'))
    singer = _normalize_text(fav.get('singers'))
    if not title:
        return None
    same_title = [s for s in results
                  if _normalize_text(getattr(s, 'song_name', '')) == title]
    if not same_title:
        return None
    if singer and singer != _normalize_text('未知艺人'):
        for song in same_title:
            song_singer = _normalize_text(getattr(song, 'singers', ''))
            if singer in song_singer or song_singer in singer:
                return song
    return same_title[0]


def _collect_search_results(client, keyword, timeout=FAVORITE_RESOLVE_TIMEOUT):
    try:
        search_urls = client._constructsearchurls(keyword=keyword, rule={},
                                                  request_overrides={})
    except Exception as err:
        print(f'[{client.source}] favorite search url failed: {err}', flush=True)
        return []
    buckets = [[] for _ in search_urls]
    progress = _NullProgress()
    threads = []
    for i, search_url in enumerate(search_urls):
        thread = threading.Thread(target=_safe_search,
                                  args=(client, keyword, search_url, buckets[i], progress),
                                  daemon=True)
        thread.start()
        threads.append(thread)
    deadline = time.time() + timeout
    while any(t.is_alive() for t in threads) and time.time() < deadline:
        time.sleep(0.1)
    return [song for bucket in buckets for song in bucket]


def _resolve_favorite(fav):
    source = fav.get('source')
    if source not in SUPPORTED_SOURCES:
        return None
    title = str(fav.get('song_name') or '').strip()
    singers = str(fav.get('singers') or '').strip()
    if not title:
        return None
    client = MANAGER.resolve_client(source)
    queries = [f'{title} {singers}'.strip() if singers and singers != '未知艺人' else title]
    if queries[0] != title:
        queries.append(title)
    deadline = time.time() + FAVORITE_RESOLVE_TIMEOUT
    for query in queries:
        remaining = deadline - time.time()
        if remaining <= 1:
            break
        results = _collect_search_results(client, query, timeout=remaining)
        song = _pick_favorite_result(results, fav)
        if song is not None:
            return song
    return None


# ---------------------------------------------------------------------------
# downloads: chunked, with live progress, using the musicdl-resolved URL
# ---------------------------------------------------------------------------
DOWNLOADS = {}
DL_LOCK = threading.Lock()


def _safe_name(name):
    name = re.sub(r'[\\/:*?"<>|]', '_', name or 'track').strip()
    return name[:120] or 'track'


def run_download(download_id, token):
    entry = REGISTRY.get(token)
    if not entry:
        _set_dl(download_id, status='error', message='曲目已过期，请重新搜索')
        return
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        _set_dl(download_id, status='error', message='该曲目没有可用的下载地址')
        return

    source = entry['source']
    sub = os.path.join(DOWNLOAD_DIR, SUPPORTED_SOURCES.get(source, {}).get('short', source))
    os.makedirs(sub, exist_ok=True)
    ext = (str(song.ext) or 'mp3').lstrip('.')
    fname = f"{_safe_name(str(song.song_name))} - {_safe_name(str(song.singers))}.{ext}"
    path = os.path.join(sub, fname)

    try:
        with requests.get(url, headers=entry['headers'], cookies=entry['cookies'],
                          stream=True, timeout=(10, 30), verify=False) as resp:
            resp.raise_for_status()
            total = int(float(resp.headers.get('Content-Length', 0) or 0))
            if total <= 0:
                total = int(getattr(song, 'file_size_bytes', 0) or 0)
            _set_dl(download_id, status='downloading', total=total, downloaded=0,
                    name=fname, path=path)
            done = 0
            last = time.time()
            last_bytes = 0
            tmp = path + '.part'
            with open(tmp, 'wb') as fp:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    fp.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last >= 0.25:
                        speed = (done - last_bytes) / (now - last)
                        _set_dl(download_id, downloaded=done, total=total, speed=speed)
                        last, last_bytes = now, done
            os.replace(tmp, path)
            _set_dl(download_id, status='done', downloaded=done,
                    total=total or done, speed=0, name=fname, path=path)
    except Exception as err:
        _set_dl(download_id, status='error', message=str(err))


def _set_dl(download_id, **fields):
    with DL_LOCK:
        rec = DOWNLOADS.setdefault(download_id, {})
        rec.update(fields)
        rec['updated'] = time.time()


def _get_dl(download_id):
    with DL_LOCK:
        return dict(DOWNLOADS.get(download_id, {}))


# ---------------------------------------------------------------------------
# Flask app + routes
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=None)
requests.packages.urllib3.disable_warnings()


@app.route('/')
def index():
    return send_from_directory(STATIC_DIR, 'index.html')


@app.route('/static/<path:fname>')
def static_files(fname):
    return send_from_directory(STATIC_DIR, fname)


@app.route('/api/sources')
def api_sources():
    return jsonify([
        {'id': sid, 'label': SUPPORTED_SOURCES[sid]['label'],
         'short': SUPPORTED_SOURCES[sid]['short'], 'default': SUPPORTED_SOURCES[sid]['default']}
        for sid in SOURCE_ORDER
    ])


@app.route('/api/favorites')
def api_favorites():
    with FAVORITES_LOCK:
        items = sorted(FAVORITES.values(), key=lambda f: f.get('added_at', 0), reverse=True)
    return jsonify([_favorite_payload(item) for item in items])


@app.route('/api/favorites', methods=['POST'])
def api_favorites_add():
    data = request.get_json(force=True, silent=True) or {}
    token = data.get('token')
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'error': '曲目已过期，请重新搜索'}), 404
    record = _favorite_record(entry['song_info'], entry['source'])
    existing = None
    with FAVORITES_LOCK:
        existing = FAVORITES.get(record['id'])
        if existing is None:
            FAVORITES[record['id']] = record
            _save_favorites_locked()
        else:
            record = dict(existing)
    with FAVORITE_TOKENS_LOCK:
        FAVORITE_TOKENS[record['id']] = token
    return jsonify({'favorite': _favorite_payload(record), 'created': existing is None})


@app.route('/api/favorites/<fav_id>', methods=['DELETE'])
def api_favorites_delete(fav_id):
    with FAVORITES_LOCK:
        item = FAVORITES.pop(fav_id, None)
        if item:
            _save_favorites_locked()
    with FAVORITE_TOKENS_LOCK:
        FAVORITE_TOKENS.pop(fav_id, None)
    return jsonify({'ok': bool(item)})


@app.route('/api/favorites/<fav_id>/resolve', methods=['POST'])
def api_favorites_resolve(fav_id):
    fav = _get_favorite(fav_id)
    if not fav:
        return jsonify({'error': '收藏不存在'}), 404
    refresh = bool((request.get_json(force=True, silent=True) or {}).get('refresh'))
    with _favorite_lock(fav_id):
        if not refresh:
            with FAVORITE_TOKENS_LOCK:
                token = FAVORITE_TOKENS.get(fav_id)
            if token:
                entry = REGISTRY.get(token)
                if entry:
                    return jsonify({'token': token,
                                    'track': _track_payload(entry['song_info'], token)})
        song = _resolve_favorite(fav)
        if song is None:
            return jsonify({'error': '未能重新解析该歌曲，可能已下架或音乐源暂时不可用'}), 404
        token = REGISTRY.add(song, fav['source'])
        with FAVORITE_TOKENS_LOCK:
            FAVORITE_TOKENS[fav_id] = token
        return jsonify({'token': token, 'track': _track_payload(song, token)})


@app.route('/api/favorites/<fav_id>/cover')
def api_favorites_cover(fav_id):
    fav = _get_favorite(fav_id)
    if not fav:
        return '', 404
    url = fav.get('cover_url')
    if not isinstance(url, str) or not url.startswith('http'):
        return '', 404
    try:
        up = requests.get(url, headers={'User-Agent': 'Mozilla/5.0'},
                          timeout=(10, 20), verify=False)
        if up.status_code != 200:
            return '', up.status_code
        return Response(up.content,
                        headers={'Content-Type': up.headers.get('Content-Type', 'image/jpeg'),
                                 'Cache-Control': 'public, max-age=86400'})
    except Exception:
        return '', 502


@app.route('/api/search')
def api_search():
    keyword = (request.args.get('q') or '').strip()
    raw_sources = (request.args.get('sources') or '').strip()
    sources = [s for s in raw_sources.split(',') if s in SUPPORTED_SOURCES]
    if not sources:
        sources = [s for s in SOURCE_ORDER if SUPPORTED_SOURCES[s]['default']]
    if not keyword:
        return jsonify({'error': '请输入搜索关键词'}), 400

    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        for msg in search_stream(keyword, sources):
            yield msg

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/stream/<token>')
def api_stream(token):
    '''Proxy the upstream audio with Range support so <audio> can seek.'''
    entry = REGISTRY.get(token)
    if not entry:
        return 'expired', 404
    song = entry['song_info']
    url = getattr(song, 'download_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return 'no audio url', 404

    upstream_headers = dict(entry['headers'])
    range_header = request.headers.get('Range')
    if range_header:
        upstream_headers['Range'] = range_header

    try:
        up = requests.get(url, headers=upstream_headers, cookies=entry['cookies'],
                          stream=True, timeout=(10, 30), verify=False)
    except Exception as err:
        return f'upstream error: {err}', 502

    ext = (str(song.ext) or 'mp3').lstrip('.').lower()
    resp_headers = {
        'Content-Type': RESULT_EXT_TO_MIME.get(ext, 'application/octet-stream'),
        'Accept-Ranges': 'bytes',
        'Cache-Control': 'no-cache',
    }
    for h in ('Content-Length', 'Content-Range'):
        if h in up.headers:
            resp_headers[h] = up.headers[h]

    def generate():
        try:
            for chunk in up.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return Response(stream_with_context(generate()), status=up.status_code,
                    headers=resp_headers)


@app.route('/api/cover/<token>')
def api_cover(token):
    '''Proxy cover art (some hosts block hotlinking / need referer).'''
    entry = REGISTRY.get(token)
    if not entry:
        return '', 404
    url = getattr(entry['song_info'], 'cover_url', None)
    if not isinstance(url, str) or not url.startswith('http'):
        return '', 404
    try:
        up = requests.get(url, headers={'User-Agent': entry['headers'].get('User-Agent', 'Mozilla/5.0')},
                          timeout=(10, 20), verify=False)
        return Response(up.content, status=up.status_code,
                        headers={'Content-Type': up.headers.get('Content-Type', 'image/jpeg'),
                                 'Cache-Control': 'public, max-age=86400'})
    except Exception:
        return '', 502


@app.route('/api/lyric/<token>')
def api_lyric(token):
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'lyric': ''})
    return jsonify({'lyric': getattr(entry['song_info'], 'lyric', '') or ''})


@app.route('/api/download', methods=['POST'])
def api_download():
    data = request.get_json(force=True, silent=True) or {}
    token = data.get('token')
    entry = REGISTRY.get(token)
    if not entry:
        return jsonify({'error': '曲目已过期，请重新搜索'}), 404
    download_id = uuid.uuid4().hex[:16]
    _set_dl(download_id, status='starting', downloaded=0, total=0,
            name=str(entry['song_info'].song_name))
    threading.Thread(target=run_download, args=(download_id, token), daemon=True).start()
    return jsonify({'download_id': download_id})


@app.route('/api/download/<download_id>/progress')
def api_download_progress(download_id):
    @stream_with_context
    def generate():
        yield 'retry: 10000\n\n'
        while True:
            rec = _get_dl(download_id)
            if not rec:
                yield 'event: error\ndata: {"message":"unknown download"}\n\n'
                return
            yield f'event: progress\ndata: {json.dumps(rec, ensure_ascii=False)}\n\n'
            if rec.get('status') in ('done', 'error'):
                return
            time.sleep(0.3)

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.route('/api/file/<download_id>')
def api_file(download_id):
    rec = _get_dl(download_id)
    if not rec or rec.get('status') != 'done' or not rec.get('path'):
        return 'not ready', 404
    path = rec['path']
    return send_from_directory(os.path.dirname(path), os.path.basename(path), as_attachment=True)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f'\n  🎵  Music player running at  http://127.0.0.1:{port}\n')
    app.run(host=os.environ.get('HOST', '127.0.0.1'), port=port, threaded=True, debug=False)
