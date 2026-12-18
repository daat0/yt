# -*- coding: utf-8 -*-
import asyncio
import base64
import functools
import glob
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from typing import Optional, List, Dict, Any, Tuple

import httpx
import uvicorn
import yt_dlp
import yt_dlp.version
from fastapi import FastAPI, Query, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse, Response
from ytmusicapi import YTMusic

YTM = YTMusic(language="ja", location="JP")
COOKIE_PATH = "/tmp/cookies.txt"
COOKIE_INIT_ERR = ""

STREAM_CACHE: Dict[str, Dict[str, Any]] = {}
STREAM_LOCKS: Dict[str, asyncio.Lock] = {}
HTTP_CLIENT: Optional[httpx.AsyncClient] = None
LAST_GOOD_CLIENT: Optional[Tuple[List[str], str, bool]] = None
POT_STATE: Dict[str, Any] = {"ok": False, "checked_at": 0.0}
YDL_SEMAPHORE = asyncio.Semaphore(2)


def get_http_client() -> httpx.AsyncClient:
    global HTTP_CLIENT
    if HTTP_CLIENT is None or HTTP_CLIENT.is_closed:
        HTTP_CLIENT = httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=10.0, read=45.0, write=10.0, pool=10.0),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
    return HTTP_CLIENT


def _get_video_lock(cache_key: str) -> asyncio.Lock:
    lock = STREAM_LOCKS.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        STREAM_LOCKS[cache_key] = lock
    return lock


async def _is_pot_available() -> bool:
    now = time.time()
    if now - POT_STATE["checked_at"] < 180:
        return bool(POT_STATE["ok"])
    ok = False
    try:
        r = await get_http_client().get("http://127.0.0.1:4416/ping", timeout=1.0)
        ok = r.status_code < 500
    except Exception:
        ok = False
    POT_STATE["ok"] = ok
    POT_STATE["checked_at"] = now
    return ok


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_http_client()
    await _is_pot_available()
    print(f"Metrolist Backend starting | yt-dlp={getattr(yt_dlp.version, '__version__', 'unknown')} | pot={POT_STATE['ok']} | cookies={_has_cookies()}", flush=True)
    yield
    global HTTP_CLIENT
    if HTTP_CLIENT is not None and not HTTP_CLIENT.is_closed:
        await HTTP_CLIENT.aclose()


app = FastAPI(title="Metrolist Ultra Backend", version="3.12", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


def _cookie_header_to_netscape(raw: str) -> str:
    s = raw.strip()
    if s.lower().startswith("cookie:"):
        s = s[7:].strip()
    lines = ["# Netscape HTTP Cookie File", "# Converted from Cookie header"]
    for part in s.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        name, val = part.split("=", 1)
        name, val = name.strip(), val.strip()
        if not name:
            continue
        if name.startswith("__Host-"):
            lines.append(f"www.youtube.com\tFALSE\t/\tTRUE\t2147483647\t{name}\t{val}")
        else:
            lines.append(f".youtube.com\tTRUE\t/\tTRUE\t2147483647\t{name}\t{val}")
    return "\n".join(lines) + "\n"


def _init_cookies():
    global COOKIE_INIT_ERR
    COOKIE_INIT_ERR = ""
    b64 = re.sub(r"\s+", "", os.environ.get("YT_COOKIES_B64", ""))
    raw = os.environ.get("YT_COOKIES", "").strip()
    if b64:
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            with open(COOKIE_PATH, "wb") as f:
                f.write(base64.b64decode(padded))
            return
        except Exception as e:
            COOKIE_INIT_ERR = f"b64_err: {e}"
    if raw:
        try:
            content = raw if ("\t" in raw or "# Netscape" in raw) else _cookie_header_to_netscape(raw)
            with open(COOKIE_PATH, "w", encoding="utf-8") as f:
                f.write(content)
            return
        except Exception as e:
            COOKIE_INIT_ERR = f"raw_err: {e}"


_init_cookies()


def run_sync(fn, *args, **kwargs):
    return asyncio.to_thread(fn, *args, **kwargs)


def parse_duration(s) -> int:
    if not s:
        return 0
    if isinstance(s, (int, float)):
        return int(s)
    parts = str(s).split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        return int(float(parts[0]))
    except Exception:
        return 0


def art_of(thumbs) -> str:
    if not thumbs:
        return ""
    url = thumbs[-1].get("url", "")
    return re.sub(r"=w\d+-h\d+.*$", "=w544-h544-l90-rj", url)


def format_lrc_time(ms: int) -> str:
    total_sec = max(0, ms) / 1000.0
    m = int(total_sec // 60)
    s = int(total_sec % 60)
    cs = int((total_sec - int(total_sec)) * 100)
    return f"[{m:02d}:{s:02d}.{cs:02d}]"


def map_song(s: dict) -> dict:
    if not s:
        return {}
    artists = s.get("artists") or []
    if not artists and s.get("author"):
        if isinstance(s["author"], dict):
            artists = [{"name": s["author"].get("name", ""), "id": s["author"].get("id", "")}]
        else:
            artists = [{"name": str(s["author"]), "id": ""}]
    album = s.get("album") or {}
    return {
        "trackPath": s.get("videoId") or s.get("id") or "",
        "title": s.get("title", ""),
        "artist": ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")),
        "artistId": (artists[0].get("id") if artists and isinstance(artists[0], dict) else "") or "",
        "artworkUrl": art_of(s.get("thumbnails") or s.get("thumbnail")),
        "durationSec": parse_duration(s.get("duration") or s.get("length") or s.get("duration_seconds")),
        "albumId": album.get("id") or "",
        "albumName": album.get("name") or "",
        "isExplicit": bool(s.get("isExplicit")),
    }


def map_artist(a: dict) -> dict:
    return {
        "artistId": a.get("browseId") or a.get("id") or "",
        "name": a.get("name") or a.get("artist") or a.get("title") or "",
        "artworkUrl": art_of(a.get("thumbnails")),
        "subscribers": a.get("subscribers") or "",
    }


def err(msg: str, code: int = 200):
    return JSONResponse({"error": msg}, status_code=code)


class TTLCache:
    def __init__(self):
        self._d: Dict[str, tuple] = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            v = self._d.get(key)
            if not v:
                return None
            val, exp = v
            if time.time() > exp:
                del self._d[key]
                return None
            return val

    def set(self, key, val, ttl=300):
        with self._lock:
            self._d[key] = (val, time.time() + ttl)


CACHE = TTLCache()


async def cached(key, ttl, producer):
    hit = CACHE.get(key)
    if hit is not None:
        return hit
    val = await producer()
    CACHE.set(key, val, ttl)
    return val


# ==================================================================
# 検索 / アーティスト / アルバム
# ==================================================================
@app.get("/api/search")
async def api_search(q: str = Query(..., min_length=1), limit: int = 25):
    try:
        res = await run_sync(YTM.search, q, filter="songs", limit=min(limit, 40))
        tracks = [map_song(s) for s in res if s and (s.get("videoId") or s.get("id"))]
        return JSONResponse(tracks)
    except Exception as e:
        return err(f"search error: {e}")


@app.get("/api/search_artists")
async def api_search_artists(q: str = Query(...), limit: int = 8):
    try:
        res = await run_sync(YTM.search, q, filter="artists", limit=min(limit, 15))
        return JSONResponse([map_artist(a) for a in res if a and (a.get("browseId") or a.get("id"))])
    except Exception as e:
        return err(f"artist search error: {e}")


@app.get("/api/search_all")
async def api_search_all(q: str = Query(...), limit: int = 25):
    async def safe_songs():
        try:
            res = await run_sync(YTM.search, q, filter="songs", limit=min(limit, 40))
            return [map_song(s) for s in res if s and (s.get("videoId") or s.get("id"))]
        except Exception:
            return []

    async def safe_artists():
        try:
            res = await run_sync(YTM.search, q, filter="artists", limit=10)
            return [map_artist(a) for a in res if a and (a.get("browseId") or a.get("id"))]
        except Exception:
            return []

    tracks, artists = await asyncio.gather(safe_songs(), safe_artists())
    return JSONResponse({"tracks": tracks, "artists": artists})


@app.get("/api/artist")
async def api_artist(id: str = Query(...)):
    try:
        data = await cached(f"ar:{id}", 900, functools.partial(run_sync, YTM.get_artist, id))
        songs = []
        songs_sec = data.get("songs") or {}
        raw_songs = songs_sec.get("results") or []
        if not raw_songs and isinstance(songs_sec.get("contents"), dict):
            raw_songs = [{"videoId": k, **v} for k, v in songs_sec["contents"].items() if isinstance(v, dict)]
        for s in raw_songs:
            m = map_song(s)
            if m.get("trackPath"):
                if not m["artistId"]:
                    m["artistId"] = id
                songs.append(m)

        def releases(key):
            out = []
            sec = data.get(key) or {}
            raw = sec.get("results") or []
            if not raw and isinstance(sec.get("contents"), dict):
                raw = [v for v in sec["contents"].values() if isinstance(v, dict)]
            for v in raw:
                if v.get("browseId"):
                    out.append({
                        "albumId": v.get("browseId", ""),
                        "title": v.get("title", ""),
                        "year": str(v.get("year", "")),
                        "artworkUrl": art_of(v.get("thumbnails")),
                    })
            return out[:20]

        related = []
        rel_sec = data.get("related") or {}
        for a in (rel_sec.get("results") or [])[:10]:
            if a.get("browseId"):
                related.append(map_artist(a))

        return JSONResponse({
            "artistId": id,
            "name": data.get("name", ""),
            "artworkUrl": art_of(data.get("thumbnails")),
            "subscribers": data.get("subscribers", ""),
            "songs": songs[:20],
            "albums": releases("albums"),
            "singles": releases("singles"),
            "related": related,
            "radioId": (data.get("radioId") or {}).get("playlistId", "") if isinstance(data.get("radioId"), dict) else (data.get("radioId") or ""),
        })
    except Exception as e:
        return err(f"artist error: {e}")


@app.get("/api/album")
async def api_album(id: str = Query(...)):
    try:
        data = await cached(f"al:{id}", 900, functools.partial(run_sync, YTM.get_album, id))
        album_art = art_of(data.get("thumbnails"))
        raw_artists = data.get("artists") or []
        tracks = []
        for t in data.get("tracks", []):
            m = map_song(t)
            m["artworkUrl"] = m["artworkUrl"] or album_art
            if not m["artist"] and raw_artists:
                m["artist"] = ", ".join(a.get("name", "") for a in raw_artists)
            if not m["artistId"] and raw_artists:
                m["artistId"] = raw_artists[0].get("id") or ""
            tracks.append(m)
        return JSONResponse({
            "albumId": id,
            "title": data.get("title", ""),
            "artist": ", ".join(a.get("name", "") for a in raw_artists),
            "artistId": (raw_artists[0].get("id") if raw_artists else "") or "",
            "year": str(data.get("year", "")),
            "artworkUrl": album_art,
            "tracks": tracks,
        })
    except Exception as e:
        return err(f"album error: {e}")


# ==================================================================
# トラック解決 (並列プリフェッチ + 公式歌詞パース)
# ==================================================================
async def _prefetch_stream(video_id: str):
    try:
        await get_working_stream_info(video_id, prefer="m4a")
    except Exception:
        pass


@app.get("/api/track")
async def api_track(id: str = Query(...)):
    if not id:
        return err("missing id", 400)
    asyncio.create_task(_prefetch_stream(id))
    try:
        meta = await cached(f"tr:{id}", 3600, lambda: _track_meta(id))
        return JSONResponse(meta)
    except Exception as e:
        return err(f"track error: {e}")


async def _track_meta(video_id: str) -> dict:
    lyrics_id = None
    related = []
    current_mapped = {}

    try:
        wp = await run_sync(YTM.get_watch_playlist, video_id, limit=25)
        lyrics_id = wp.get("lyrics")
        for t in (wp.get("tracks") or [])[:26]:
            if not t or not t.get("videoId"):
                continue
            if t["videoId"] == video_id and not current_mapped:
                current_mapped = map_song(t)
            elif t["videoId"] != video_id:
                related.append(map_song(t))
    except Exception:
        pass

    title = current_mapped.get("title", "")
    artist = current_mapped.get("artist", "")
    artist_id = current_mapped.get("artistId", "")
    artwork = current_mapped.get("artworkUrl", "")
    duration = current_mapped.get("durationSec", 0)

    if not title or not duration:
        try:
            details = await run_sync(YTM.get_song, video_id)
            sd = (details or {}).get("videoDetails") or {}
            title = title or sd.get("title", "")
            artist = artist or sd.get("author", "")
            if not artwork and sd.get("thumbnail"):
                artwork = art_of(sd["thumbnail"].get("thumbnails"))
            duration = duration or int(sd.get("lengthSeconds", 0) or 0)
        except Exception:
            pass

    synced, plain, source = "", "", ""
    if lyrics_id:
        try:
            lyr = await run_sync(YTM.get_lyrics, lyrics_id)
            if lyr:
                source = lyr.get("source") or "YouTube Music (公式)"
                if lyr.get("hasTimestamps") and isinstance(lyr.get("lyrics"), list):
                    lines = []
                    for line in lyr["lyrics"]:
                        txt = (line.text if hasattr(line, "text") else line.get("text", "")).strip()
                        start = line.start_time if hasattr(line, "start_time") else line.get("start_time", 0)
                        if txt:
                            lines.append(f"{format_lrc_time(int(start))} {txt}")
                    synced = "\n".join(lines)
                elif isinstance(lyr.get("lyrics"), str):
                    plain = lyr["lyrics"]
        except Exception:
            pass

    return {
        "trackPath": video_id,
        "title": title or "Unknown Title",
        "artist": artist or "Unknown Artist",
        "artistId": artist_id,
        "artworkUrl": artwork,
        "durationSec": duration,
        "streamUrl": f"/api/stream/{video_id}",
        "syncedLyrics": synced,
        "plainLyrics": plain,
        "lyricsSource": source,
        "related": related[:20],
    }


# ==================================================================
# 関連曲 / ラジオ / ホーム / チャート / ムード / プレイリスト
# ==================================================================
@app.get("/api/related")
async def api_related(id: str = Query(...), limit: int = 20):
    try:
        async def _load():
            wp = await run_sync(YTM.get_watch_playlist, id, limit=min(limit + 5, 40))
            return [map_song(t) for t in (wp.get("tracks") or []) if t and t.get("videoId") and t["videoId"] != id][:limit]
        return JSONResponse(await cached(f"rel:{id}", 600, _load))
    except Exception as e:
        return err(f"related error: {e}")


@app.get("/api/radio")
async def api_radio(id: str = Query(default=""), artist_id: str = Query(default=""),
                    artist_name: str = Query(default=""), limit: int = 25):
    try:
        seeds: List[dict] = []
        if id:
            wp = await run_sync(YTM.get_watch_playlist, id, limit=30)
            seeds = [map_song(t) for t in (wp.get("tracks") or []) if t and t.get("videoId")]
        if not seeds and artist_id:
            ar = await cached(f"ar:{artist_id}", 900, functools.partial(run_sync, YTM.get_artist, artist_id))
            raw_s = (ar.get("songs") or {}).get("results") or []
            seeds = [map_song(s) for s in raw_s if isinstance(s, dict)]
        if not seeds and artist_name:
            res = await run_sync(YTM.search, artist_name, filter="songs", limit=15)
            seeds = [map_song(s) for s in res if s]
        seen, out = set(), []
        for t in seeds:
            if t.get("trackPath") and t["trackPath"] not in seen and t["trackPath"] != id:
                seen.add(t["trackPath"])
                out.append(t)
            if len(out) >= limit:
                break
        return JSONResponse(out)
    except Exception as e:
        return err(f"radio error: {e}")


@app.get("/api/charts")
async def api_charts():
    async def _load():
        songs, videos, artists = [], [], []
        try:
            ch = await run_sync(YTM.get_charts, country="JP")
            if isinstance(ch, dict):
                songs = [map_song(t) for t in (ch.get("songs", {}).get("items") or []) if t]
                videos = [map_song(t) for t in (ch.get("videos", {}).get("items") or []) if t]
                artists = [map_artist(a) for a in (ch.get("artists", {}).get("items") or []) if a]
        except Exception:
            pass
        if not songs:
            try:
                res = await run_sync(YTM.search, "top hits japan", filter="songs", limit=20)
                songs = [map_song(s) for s in res if s and s.get("videoId")]
            except Exception:
                pass
        if not videos:
            try:
                res = await run_sync(YTM.search, "japan trending music", filter="songs", limit=20)
                videos = [map_song(s) for s in res if s and s.get("videoId")]
            except Exception:
                pass
        return {"songs": songs[:30], "videos": videos[:20], "artists": artists[:10]}

    try:
        return JSONResponse(await cached("charts:jp", 1800, _load))
    except Exception as e:
        return err(f"charts error: {e}")


@app.get("/api/moods")
async def api_moods():
    async def _load():
        cats = []
        try:
            res = await run_sync(YTM.get_mood_categories)
            for cat_name, items in (res or {}).items():
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and item.get("params"):
                            cats.append({"name": item.get("title", ""), "params": item["params"], "category": str(cat_name)})
                elif isinstance(items, dict):
                    for name, params in items.items():
                        cats.append({"name": str(name), "params": params, "category": str(cat_name)})
        except Exception:
            pass
        if not cats:
            for label, q in [("Energize", "energetic"), ("Relax", "relax"), ("Feel good", "feel good"), ("Party", "party")]:
                cats.append({"name": label, "query": q, "category": "Fallback"})
        return cats[:15]

    try:
        return JSONResponse(await cached("moods", 3600, _load))
    except Exception as e:
        return err(f"moods error: {e}")


@app.get("/api/mood_playlists")
async def api_mood_playlists(params: str = Query(default=""), q: str = Query(default="")):
    try:
        out = []
        clean_params = params.strip().strip('"')
        if clean_params:
            try:
                pls = await run_sync(YTM.get_mood_playlists, clean_params)
                for p in pls[:12]:
                    out.append({
                        "playlistId": p.get("playlistId") or p.get("browseId") or "",
                        "title": p.get("title", ""),
                        "artworkUrl": art_of(p.get("thumbnails")),
                        "description": (p.get("description") or "")[:80],
                    })
            except Exception:
                pass
        if not out and q:
            res = await run_sync(YTM.search, q + " music", filter="songs", limit=20)
            out = [map_song(s) for s in res if s and s.get("videoId")]
        return JSONResponse(out)
    except Exception as e:
        return err(f"mood playlists error: {e}")


@app.get("/api/home_feed")
async def api_home_feed():
    async def _load():
        sections = []
        try:
            feed = await run_sync(YTM.get_home, limit=8)
            for sec in feed[:10]:
                contents = []
                for c in sec.get("contents", [])[:12]:
                    if not isinstance(c, dict):
                        continue
                    if c.get("videoId"):
                        contents.append({"type": "song", **map_song(c)})
                    elif c.get("browseId") and str(c.get("browseId")).startswith("MPRE"):
                        contents.append({"type": "album", "albumId": c["browseId"], "title": c.get("title", ""), "artworkUrl": art_of(c.get("thumbnails"))})
                    elif c.get("playlistId"):
                        contents.append({"type": "playlist", "playlistId": c["playlistId"], "title": c.get("title", ""), "artworkUrl": art_of(c.get("thumbnails"))})
                if contents:
                    sections.append({"title": sec.get("title", "おすすめ"), "contents": contents})
        except Exception:
            pass
        return sections

    try:
        return JSONResponse(await cached("homefeed", 600, _load))
    except Exception as e:
        return err(f"home feed error: {e}")


@app.get("/api/playlist")
async def api_playlist(id: str = Query(...)):
    try:
        data = await cached(f"pl:{id}", 900, functools.partial(run_sync, YTM.get_playlist, id, 40))
        pl_art = art_of(data.get("thumbnails"))
        tracks = []
        for t in data.get("tracks", []):
            m = map_song(t)
            if m.get("trackPath"):
                m["artworkUrl"] = m["artworkUrl"] or pl_art
                tracks.append(m)
        return JSONResponse({
            "playlistId": id,
            "title": data.get("title", "プレイリスト"),
            "artworkUrl": pl_art,
            "tracks": tracks,
        })
    except Exception as e:
        return err(f"playlist error: {e}")


# ==================================================================
# ストリーム抽出 & 高安定プロキシ (Cookie干渉回避: Cookie無しPOT優先)
# ==================================================================
class _DebugLogger:
    def __init__(self):
        self.lines: List[str] = []

    def debug(self, msg: str):
        self._keep(msg)

    def info(self, msg: str):
        self._keep(msg)

    def warning(self, msg: str):
        self._keep("WARN: " + msg)

    def error(self, msg: str):
        self._keep("ERR: " + msg)

    def _keep(self, msg: str):
        keys = ("JS runtimes", "yt_dlp_ejs", "PO Token", "pot", "Challenge", "WARN:", "ERR:", "nsig", "player JS", "SABR")
        if any(k in msg for k in keys) and len(self.lines) < 25:
            self.lines.append(msg[:200])


def _has_cookies() -> bool:
    return os.path.exists(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 0


def _get_stream_attempts() -> List[Tuple[List[str], str, bool]]:
    # (clients, fetch_pot, use_cookies)
    # ※ Cookieとbgutil PO Tokenの併用はYouTube側でSABR/フォーマット欠落の原因になるため、
    #   まずCookieなし(use_cookies=False) + POT優先で試し、Cookieありは年齢制限等の保険として最後に回す。
    base: List[Tuple[List[str], str, bool]] = [
        (["android_vr"], "auto", False),
        (["default"], "auto", False),
        (["tv"], "auto", False),
        (["web_embedded"], "auto", False),
        (["visionos"], "auto", False),
        (["mweb", "web"], "auto", False),
        (["android"], "auto", False),
        (["ios"], "auto", False),
    ]
    if _has_cookies():
        base.extend([
            (["default"], "auto", True),
            (["web_creator"], "auto", True),
            (["mweb"], "auto", True),
            (["default"], "never", True),
        ])

    if LAST_GOOD_CLIENT is not None:
        ordered = [LAST_GOOD_CLIENT]
        for item in base:
            if item != LAST_GOOD_CLIENT:
                ordered.append(item)
        return ordered
    return base


def _cleanup_old_hls_files(max_keep: int = 12):
    try:
        files = sorted(glob.glob("/tmp/hls_*"), key=os.path.getmtime)
        for old in files[:-max_keep]:
            try:
                os.remove(old)
            except Exception:
                pass
    except Exception:
        pass


async def _materialize_hls(video_id: str, hls_info: Dict[str, Any]) -> Dict[str, Any]:
    _cleanup_old_hls_files()
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "", video_id)
    out_m4a = f"/tmp/hls_{safe_id}.m4a"
    out_mp3 = f"/tmp/hls_{safe_id}.mp3"

    for existing, mime, ext in ((out_m4a, "audio/mp4", "m4a"), (out_mp3, "audio/mpeg", "mp3")):
        if os.path.exists(existing) and os.path.getsize(existing) > 8192:
            return {
                "url": f"file://{existing}",
                "local_path": existing,
                "mime": mime,
                "ext": ext,
                "protocol": "file",
                "total_size": os.path.getsize(existing),
                "client": hls_info.get("client", "hls-cache"),
                "headers": {},
                "created_at": time.time(),
                "exp": time.time() + 1800,
            }

    ua = (hls_info.get("headers") or {}).get("User-Agent", "Mozilla/5.0")
    cmd1 = [
        "ffmpeg", "-y", "-user_agent", ua, "-i", hls_info["url"],
        "-vn", "-c:a", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", out_m4a
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd1, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout=25.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()

    if proc.returncode == 0 and os.path.exists(out_m4a) and os.path.getsize(out_m4a) > 8192:
        chosen, mime, ext = out_m4a, "audio/mp4", "m4a"
    else:
        try:
            if os.path.exists(out_m4a):
                os.remove(out_m4a)
        except Exception:
            pass
        cmd2 = [
            "ffmpeg", "-y", "-user_agent", ua, "-i", hls_info["url"],
            "-vn", "-c:a", "libmp3lame", "-b:a", "192k", out_mp3
        ]
        proc2 = await asyncio.create_subprocess_exec(
            *cmd2, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc2.wait(), timeout=35.0)
        except asyncio.TimeoutError:
            proc2.kill()
            await proc2.wait()
            raise RuntimeError("HLS transcode timeout")
        if proc2.returncode != 0 or not os.path.exists(out_mp3) or os.path.getsize(out_mp3) < 8192:
            raise RuntimeError("HLS ffmpeg conversion failed")
        chosen, mime, ext = out_mp3, "audio/mpeg", "mp3"

    return {
        "url": f"file://{chosen}",
        "local_path": chosen,
        "mime": mime,
        "ext": ext,
        "protocol": "file",
        "total_size": os.path.getsize(chosen),
        "client": f"{hls_info.get('client', 'hls')}+ffmpeg",
        "headers": {},
        "created_at": time.time(),
        "exp": time.time() + 1800,
    }


def _extract_sibling_candidate(raw_info: Dict[str, Any], target_ext: str, main_headers: Dict[str, str], client_label: str) -> Optional[Dict[str, Any]]:
    formats = raw_info.get("formats") or []
    best_f = None
    best_abr = -1.0
    for f in formats:
        if not isinstance(f, dict):
            continue
        if f.get("ext") != target_ext:
            continue
        if f.get("vcodec") != "none":
            continue
        proto = f.get("protocol", "")
        if proto not in ("http", "https") or f.get("fragments"):
            continue
        if not f.get("url"):
            continue
        abr = float(f.get("abr") or f.get("tbr") or 0)
        if abr >= best_abr:
            best_abr = abr
            best_f = f
    if not best_f:
        return None
    now = time.time()
    mime = "audio/webm" if target_ext == "webm" else "audio/mp4"
    return {
        "url": best_f["url"],
        "mime": mime,
        "ext": target_ext,
        "protocol": best_f.get("protocol", "https"),
        "is_hls": False,
        "total_size": int(best_f.get("filesize") or best_f.get("filesize_approx") or 0),
        "client": client_label,
        "headers": best_f.get("http_headers") or main_headers or {},
        "created_at": now,
        "exp": now + 900,
    }


def _run_ydl_with_clients(
    video_id: str,
    clients: List[str],
    fetch_pot: str = "auto",
    allow_hls: bool = True,
    capture_debug: bool = False,
    prefer: str = "m4a",
    use_pot: bool = True,
    use_cookies: bool = False,
) -> Dict[str, Any]:
    yt_args: Dict[str, Any] = {"fetch_pot": [fetch_pot if use_pot else "never"]}
    if clients != ["default"]:
        yt_args["player_client"] = clients

    extractor_args: Dict[str, Any] = {"youtube": yt_args}
    if use_pot:
        extractor_args["youtubepot-bgutilhttp"] = {"base_url": ["http://127.0.0.1:4416"]}

    if prefer == "webm":
        fmt = (
            "bestaudio[vcodec=none][protocol^=http][protocol!=http_dash_segments][ext=webm]/"
            "bestaudio[vcodec=none][protocol^=http][protocol!=http_dash_segments][ext=m4a]/"
            "bestaudio[vcodec=none][protocol^=http][protocol!=http_dash_segments]/"
            "best[acodec!=?none][protocol^=http][protocol!=http_dash_segments][ext=mp4]/"
            "bestaudio/best"
        )
    else:
        fmt = (
            "bestaudio[vcodec=none][protocol^=http][protocol!=http_dash_segments][ext=m4a]/"
            "bestaudio[vcodec=none][protocol^=http][protocol!=http_dash_segments]/"
            "best[acodec!=?none][protocol^=http][protocol!=http_dash_segments][ext=mp4]/"
            "bestaudio/best"
        )

    logger = _DebugLogger() if capture_debug else None
    ydl_opts: Dict[str, Any] = {
        "format": fmt,
        "quiet": not capture_debug,
        "verbose": capture_debug,
        "no_warnings": not capture_debug,
        "noplaylist": True,
        "socket_timeout": 10,
        "retries": 1,
        "js_runtimes": {"deno": {}, "node": {}},
        "remote_components": ["ejs:github"],
        "extractor_args": extractor_args,
    }
    if logger:
        ydl_opts["logger"] = logger
    ck_active = bool(use_cookies and _has_cookies())
    if ck_active:
        ydl_opts["cookiefile"] = COOKIE_PATH
    proxy_url = os.environ.get("YT_PROXY", "").strip()
    if proxy_url:
        ydl_opts["proxy"] = proxy_url

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
            stream_url = info.get("url")
            if not stream_url:
                raise RuntimeError("No stream URL")
            ext = info.get("ext", "m4a")
            proto = info.get("protocol", "")
            is_hls = bool(info.get("fragments") or "dash" in proto or "m3u8" in proto or ".m3u8" in stream_url)
            if is_hls and not allow_hls:
                raise RuntimeError(f"Unsupported HLS/segmented protocol ({proto})")
            mime = "audio/mp4" if ext in ("m4a", "mp4") else ("audio/webm" if ext == "webm" else "audio/mpeg")
            now = time.time()
            label = f"{','.join(clients)}(pot={fetch_pot},ck={int(ck_active)})"
            hdrs = info.get("http_headers") or {}
            sibling_ext = "m4a" if prefer == "webm" else "webm"
            sibling = None if is_hls else _extract_sibling_candidate(info, sibling_ext, hdrs, label)
            return {
                "url": stream_url,
                "mime": mime,
                "ext": ext,
                "protocol": proto,
                "is_hls": is_hls,
                "total_size": int(info.get("filesize") or info.get("filesize_approx") or 0),
                "client": label,
                "headers": hdrs,
                "sibling": sibling,
                "sibling_ext": sibling_ext,
                "created_at": now,
                "exp": now + 900,
                "debug_logs": logger.lines if logger else [],
            }
    except Exception as e:
        if logger:
            e._debug_logs = logger.lines  # type: ignore[attr-defined]
        raise


async def _probe_stream(info: Dict[str, Any]) -> Tuple[int, int]:
    req_headers = dict(info["headers"] or {})
    if not info.get("is_hls"):
        req_headers["Range"] = "bytes=0-0"
    req_headers["Accept-Encoding"] = "identity"
    c = get_http_client()
    r = await c.get(info["url"], headers=req_headers)
    total = 0
    cr = r.headers.get("content-range", "")
    if "/" in cr and cr.split("/")[-1].isdigit():
        total = int(cr.split("/")[-1])
    elif r.status_code == 200 and r.headers.get("content-length", "").isdigit():
        total = int(r.headers["content-length"])
    return r.status_code, total


async def _cache_sibling_if_valid(video_id: str, sibling_ext: str, sibling: Optional[Dict[str, Any]]):
    if not sibling:
        return
    sib_key = f"{video_id}:{sibling_ext}"
    if sib_key in STREAM_CACHE and STREAM_CACHE[sib_key]["exp"] > time.time():
        return
    try:
        st, tot = await _probe_stream(sibling)
        if st in (200, 206):
            if tot > 0:
                sibling["total_size"] = tot
            if sibling["total_size"] == 0 or sibling["total_size"] >= 8192:
                STREAM_CACHE[sib_key] = sibling
    except Exception:
        pass


async def get_working_stream_info(video_id: str, force_refresh: bool = False, prefer: str = "m4a") -> Dict[str, Any]:
    global LAST_GOOD_CLIENT
    cache_key = f"{video_id}:{prefer}"
    if not force_refresh:
        cached_item = STREAM_CACHE.get(cache_key)
        if cached_item and cached_item["exp"] > time.time():
            return cached_item

    pot_ok = await _is_pot_available()
    async with _get_video_lock(video_id):
        cached_item = STREAM_CACHE.get(cache_key)
        if cached_item and cached_item["exp"] > time.time():
            if not force_refresh or (time.time() - cached_item.get("created_at", 0) < 15):
                return cached_item

        errors = []
        hls_candidate: Optional[Dict[str, Any]] = None

        async with YDL_SEMAPHORE:
            for clients, fetch_pot, use_ck in _get_stream_attempts():
                label = f"{','.join(clients)}(pot={fetch_pot},ck={int(use_ck and _has_cookies())})"
                try:
                    info = await asyncio.to_thread(
                        _run_ydl_with_clients, video_id, clients, fetch_pot, True, False, prefer, pot_ok, use_ck
                    )
                    status, probed_total = await _probe_stream(info)
                    if status not in (200, 206):
                        errors.append(f"[{label}] upstream HTTP {status}")
                        continue

                    if info.get("is_hls"):
                        if hls_candidate is None:
                            hls_candidate = info
                        errors.append(f"[{label}] HLS-only({info['protocol']})")
                        continue

                    if probed_total > 0:
                        info["total_size"] = probed_total
                    if info["total_size"] > 0 and info["total_size"] < 8192:
                        errors.append(f"[{label}] file too small ({info['total_size']}B)")
                        continue

                    sibling = info.pop("sibling", None)
                    sibling_ext = info.pop("sibling_ext", "")
                    LAST_GOOD_CLIENT = (clients, fetch_pot, use_ck)
                    STREAM_CACHE[cache_key] = info
                    print(f"[STREAM OK] {video_id} ({prefer}) -> {label} ext={info['ext']} size={info['total_size']}", flush=True)
                    if sibling and sibling_ext:
                        asyncio.create_task(_cache_sibling_if_valid(video_id, sibling_ext, sibling))
                    return info
                except Exception as e:
                    errors.append(f"[{label}] {str(e)[:120]}")

        if hls_candidate is not None:
            try:
                mat = await _materialize_hls(video_id, hls_candidate)
                STREAM_CACHE[cache_key] = mat
                print(f"[STREAM HLS->FILE] {video_id} ({prefer}) -> {mat['client']} ext={mat['ext']}", flush=True)
                return mat
            except Exception as he:
                errors.append(f"[hls-remux] {str(he)[:120]}")

        print(f"[STREAM FAIL] {video_id} ({prefer}): {' | '.join(errors)[:1000]}", flush=True)
        raise RuntimeError(" | ".join(errors))


@app.get("/api/debug/{video_id}")
async def debug_stream(video_id: str):
    pot_ok = await _is_pot_available()
    results = []
    verbose_sample: List[str] = []
    for idx, (clients, fetch_pot, use_ck) in enumerate(_get_stream_attempts()):
        label = f"{','.join(clients)}(pot={fetch_pot},ck={int(use_ck and _has_cookies())})"
        cap = (idx == 0)
        try:
            info = await asyncio.to_thread(
                _run_ydl_with_clients, video_id, clients, fetch_pot, True, cap, "m4a", pot_ok, use_ck
            )
            if cap:
                verbose_sample = info.get("debug_logs", [])
            status, total = await _probe_stream(info)
            results.append({
                "client": label,
                "extract": "ok",
                "http_status": status,
                "total_size": total,
                "is_hls": info.get("is_hls", False),
                "ext": info["ext"],
                "protocol": info["protocol"],
                "mime": info["mime"],
            })
        except Exception as e:
            if cap:
                verbose_sample = getattr(e, "_debug_logs", [])
            results.append({"client": label, "extract": "fail", "error": str(e)[:160]})

    return {
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
        "pot_server": pot_ok,
        "last_good_client": LAST_GOOD_CLIENT,
        "has_cookies": _has_cookies(),
        "cookie_file_size": os.path.getsize(COOKIE_PATH) if os.path.exists(COOKIE_PATH) else 0,
        "cookie_init_err": COOKIE_INIT_ERR,
        "yt_env_keys": [k for k in os.environ.keys() if "COOKIE" in k.upper() or k.upper().startswith("YT_")],
        "verbose_sample": verbose_sample,
        "results": results,
    }


def _parse_range_header(range_hdr: Optional[str]) -> Tuple[int, Optional[int]]:
    if not range_hdr:
        return 0, None
    m = re.match(r"bytes=(\d+)-(\d*)", range_hdr.strip())
    if not m:
        return 0, None
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else None
    return start, end


@app.api_route("/api/stream/{video_id}", methods=["GET", "HEAD"])
async def api_stream(video_id: str, request: Request, format: Optional[str] = None, prefer: Optional[str] = None):
    pref = "webm" if prefer == "webm" else "m4a"
    try:
        info = await get_working_stream_info(video_id, prefer=pref)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"全クライアント失敗: {e}")

    req_range = request.headers.get("range")
    req_start, req_end = _parse_range_header(req_range)

    if info.get("local_path") and os.path.exists(info["local_path"]):
        fpath = info["local_path"]
        fsize = os.path.getsize(fpath)
        if request.method == "HEAD":
            return Response(status_code=200, headers={
                "Accept-Ranges": "bytes", "Content-Type": info["mime"],
                "Content-Length": str(fsize), "Access-Control-Allow-Origin": "*",
                "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
            })
        if req_start >= fsize:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{fsize}", "Access-Control-Allow-Origin": "*"})
        end = min(req_end, fsize - 1) if req_end is not None else fsize - 1
        length = end - req_start + 1
        hdrs = {
            "Accept-Ranges": "bytes", "Content-Type": info["mime"],
            "Content-Length": str(length), "Access-Control-Allow-Origin": "*",
            "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
        }
        if req_range:
            hdrs["Content-Range"] = f"bytes {req_start}-{end}/{fsize}"

        async def iter_file():
            with open(fpath, "rb") as fp:
                fp.seek(req_start)
                rem = length
                while rem > 0:
                    data = fp.read(min(65536, rem))
                    if not data:
                        break
                    rem -= len(data)
                    yield data

        return StreamingResponse(iter_file(), status_code=206 if req_range else 200, headers=hdrs)

    if format == "mp3":
        if request.method == "HEAD":
            return Response(status_code=200, headers={"Content-Type": "audio/mpeg", "Access-Control-Allow-Origin": "*"})
        ua = (info["headers"] or {}).get("User-Agent", "Mozilla/5.0")
        cmd = [
            "ffmpeg", "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-user_agent", ua, "-i", info["url"], "-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", "pipe:1"
        ]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)

        async def iter_mp3():
            try:
                while True:
                    chunk = await proc.stdout.read(32768)
                    if not chunk:
                        break
                    yield chunk
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()

        return StreamingResponse(iter_mp3(), media_type="audio/mpeg", headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})

    client = get_http_client()
    total_size = int(info.get("total_size") or 0)

    async def _open_range(cur_info: Dict[str, Any], s: int, e: Optional[int]):
        hdrs = dict(cur_info["headers"] or {})
        hdrs["Accept-Encoding"] = "identity"
        hdrs["Range"] = f"bytes={s}-{e}" if e is not None else f"bytes={s}-"
        return await client.send(client.build_request("GET", cur_info["url"], headers=hdrs), stream=True)

    if request.method == "HEAD":
        upstream = await _open_range(info, 0, 0)
        if upstream.status_code not in (200, 206):
            await upstream.aclose()
            info = await get_working_stream_info(video_id, force_refresh=True, prefer=pref)
            upstream = await _open_range(info, 0, 0)
        ct = upstream.headers.get("content-type", info["mime"])
        cr = upstream.headers.get("content-range", "")
        t_len = cr.split("/")[-1] if ("/" in cr and cr.split("/")[-1].isdigit()) else upstream.headers.get("content-length", "")
        await upstream.aclose()
        hdrs = {"Accept-Ranges": "bytes", "Content-Type": ct, "Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges"}
        if t_len.isdigit():
            hdrs["Content-Length"] = t_len
        return Response(status_code=200, headers=hdrs)

    if total_size > 0 and req_start >= total_size:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{total_size}", "Access-Control-Allow-Origin": "*"})

    chunk_sz = 4194304
    use_resilient_chunking = (req_end is None and total_size > 0)
    first_end = min(req_start + chunk_sz - 1, total_size - 1) if use_resilient_chunking else req_end

    upstream = None
    try:
        upstream = await _open_range(info, req_start, first_end)
        if upstream.status_code not in (200, 206):
            code = upstream.status_code
            await upstream.aclose()
            upstream = None
            if code == 416:
                return Response(status_code=416, headers={"Access-Control-Allow-Origin": "*"})
            info = await get_working_stream_info(video_id, force_refresh=True, prefer=pref)
            total_size = int(info.get("total_size") or 0)
            if use_resilient_chunking and total_size > 0:
                first_end = min(req_start + chunk_sz - 1, total_size - 1)
            upstream = await _open_range(info, req_start, first_end)

        if upstream.status_code not in (200, 206):
            code = upstream.status_code
            await upstream.aclose()
            upstream = None
            raise HTTPException(status_code=502, detail=f"上流ストリームエラー: HTTP {code} (client={info['client']})")
    except HTTPException:
        raise
    except Exception as e:
        if upstream is not None:
            await upstream.aclose()
        raise HTTPException(status_code=502, detail=f"ストリーム接続エラー: {e}")

    ct = upstream.headers.get("content-type", info["mime"])
    resp_headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": ct,
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
    }

    if use_resilient_chunking:
        resp_status = 206 if req_range else 200
        resp_headers["Content-Length"] = str(total_size - req_start)
        if req_range:
            resp_headers["Content-Range"] = f"bytes {req_start}-{total_size - 1}/{total_size}"
        first_was_full = (upstream.status_code == 200 and req_start == 0)

        async def iter_resilient_chunks():
            cur_up = upstream
            cur_info = info
            pos = req_start
            try:
                sent_first = 0
                try:
                    async for chunk in cur_up.aiter_bytes(chunk_size=65536):
                        sent_first += len(chunk)
                        yield chunk
                except httpx.HTTPError:
                    pass
                finally:
                    await cur_up.aclose()
                    cur_up = None

                pos += sent_first
                if first_was_full or pos >= total_size:
                    return

                while pos < total_size:
                    end = min(pos + chunk_sz - 1, total_size - 1)
                    opened = False
                    for attempt in range(3):
                        try:
                            if attempt > 0:
                                cur_info = await get_working_stream_info(video_id, force_refresh=True, prefer=pref)
                                if cur_info.get("total_size") and cur_info["total_size"] != total_size:
                                    return
                            cur_up = await _open_range(cur_info, pos, end)
                            if cur_up.status_code not in (200, 206):
                                await cur_up.aclose()
                                cur_up = None
                                continue
                            opened = True
                            sent_here = 0
                            async for chunk in cur_up.aiter_bytes(chunk_size=65536):
                                sent_here += len(chunk)
                                yield chunk
                            await cur_up.aclose()
                            cur_up = None
                            pos += sent_here
                            if sent_here == 0:
                                return
                            break
                        except httpx.HTTPError:
                            if cur_up is not None:
                                await cur_up.aclose()
                                cur_up = None
                            if attempt == 2:
                                return
                    if not opened:
                        return
            finally:
                if cur_up is not None:
                    await cur_up.aclose()

        return StreamingResponse(iter_resilient_chunks(), status_code=resp_status, headers=resp_headers)

    for h in ("content-length", "content-range"):
        if h in upstream.headers:
            resp_headers[h.title()] = upstream.headers[h]

    async def iter_single():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                yield chunk
        except httpx.HTTPError:
            pass
        finally:
            await upstream.aclose()

    return StreamingResponse(iter_single(), status_code=upstream.status_code, headers=resp_headers)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
        "has_cookies": _has_cookies(),
        "cookie_init_err": COOKIE_INIT_ERR,
        "last_good_client": LAST_GOOD_CLIENT,
        "yt_env_keys": [k for k in os.environ.keys() if "COOKIE" in k.upper() or k.upper().startswith("YT_")],
        "time": time.time(),
    }


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), http="h11", log_level="info")
