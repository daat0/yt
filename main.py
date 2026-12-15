import os
import re
import glob
import json
import subprocess
import asyncio
from urllib.parse import quote
from typing import Optional, Dict, Any, List
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
import httpx
from ytmusicapi import YTMusic

app = FastAPI(title="Metrolist YTM + Soundcloak Hybrid Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ytm = YTMusic(language="ja")

COOKIE_PATH = "/tmp/cookies.txt"
CACHE_DIR = "/tmp/ytm_cache"
MAX_CACHE_FILES = 15
SOUNDCLOAK_URL = os.environ.get("SOUNDCLOAK_URL", "https://soundcloak-e584.onrender.com").rstrip("/")
os.makedirs(CACHE_DIR, exist_ok=True)

IN_FLIGHT: Dict[str, asyncio.Task] = {}


def upgrade_art_url(thumbnails) -> str:
    if not thumbnails:
        return ""
    url = thumbnails[-1].get("url", "")
    return re.sub(r"=w\d+-h\d+.*$", "=w544-h544-l90-rj", url)


def parse_duration_sec(dur_str: Optional[str], dur_sec: Optional[int]) -> int:
    if dur_sec:
        return int(dur_sec)
    if not dur_str:
        return 0
    parts = [int(p) for p in dur_str.split(":") if p.isdigit()]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return 0


def format_lrc_time(ms: int) -> str:
    total_sec = max(0, ms) / 1000.0
    m = int(total_sec // 60)
    s = int(total_sec % 60)
    cs = int((total_sec - int(total_sec)) * 100)
    return f"[{m:02d}:{s:02d}.{cs:02d}]"


def cleanup_cache():
    files = sorted(glob.glob(f"{CACHE_DIR}/*.m4a"), key=os.path.getmtime)
    while len(files) > MAX_CACHE_FILES:
        old = files.pop(0)
        try:
            os.remove(old)
        except OSError:
            pass


def _run_ytdlp_cli(source_video_id: str, save_as_id: str, clients: Optional[List[str]], fmt: str) -> str:
    final_path = f"{CACHE_DIR}/{save_as_id}.m4a"
    part_prefix = f"{CACHE_DIR}/{save_as_id}.part"

    for f in glob.glob(f"{part_prefix}*"):
        try:
            os.remove(f)
        except OSError:
            pass

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-warnings",
        "--js-runtimes", "node",
        "--remote-components", "ejs:github",
        "--extractor-args", "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
        "-f", fmt,
        "-x", "--audio-format", "m4a", "--audio-quality", "192K",
        "-o", f"{part_prefix}.%(ext)s",
    ]
    if clients:
        cmd.extend(["--extractor-args", f"youtube:player_client={','.join(clients)}"])

    if os.path.exists(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 0:
        cmd.extend(["--cookies", COOKIE_PATH])

    proxy_url = os.environ.get("YT_PROXY", "").strip()
    if proxy_url:
        cmd.extend(["--proxy", proxy_url])

    cmd.append(f"https://www.youtube.com/watch?v={source_video_id}")

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    downloaded_m4a = f"{part_prefix}.m4a"

    if proc.returncode != 0 or not os.path.exists(downloaded_m4a) or os.path.getsize(downloaded_m4a) < 1024:
        err_msg = (proc.stderr or proc.stdout or "unknown error").strip().splitlines()
        tail = " / ".join(err_msg[-2:]) if err_msg else "failed"
        raise RuntimeError(tail[:200])

    os.replace(downloaded_m4a, final_path)
    cleanup_cache()
    return final_path


def _try_all_clients(source_video_id: str, save_as_id: str, errors: List[str]) -> Optional[str]:
    attempts = [
        (None, "18/bestaudio[ext=m4a]/bestaudio/best"),
        (["mweb", "web"], "bestaudio[ext=m4a]/bestaudio/18/best"),
        (["android_vr"], "18/bestaudio/best"),
        (["tv"], "18/bestaudio/best"),
    ]
    for clients, fmt in attempts:
        try:
            return _run_ytdlp_cli(source_video_id, save_as_id, clients, fmt)
        except Exception as e:
            label = ",".join(clients) if clients else "auto"
            errors.append(f"[{source_video_id}:{label}] {e}")
    return None


def _search_normal_youtube(query: str, original_id: str, target_dur: int) -> List[str]:
    cmd = ["yt-dlp", "--flat-playlist", "--dump-single-json", "--no-warnings", f"ytsearch5:{query}"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0 or not proc.stdout:
        return []
    try:
        data = json.loads(proc.stdout)
        entries = data.get("entries") or []
        out = []
        for e in entries:
            vid = e.get("id")
            dur = int(e.get("duration") or 0)
            if not vid or vid == original_id:
                continue
            if target_dur > 0 and dur > 0 and abs(dur - target_dur) > 60:
                continue
            out.append(vid)
        return out[:2]
    except Exception:
        return []


def _extract_sc_slug(item: Dict[str, Any]) -> str:
    perm = item.get("permalink_url", "")
    m = re.search(r"soundcloud\.com/([^/?#]+/[^/?#]+)", perm, re.I)
    if m:
        return m.group(1)
    user = (item.get("user") or {}).get("permalink", "")
    track = item.get("permalink", "")
    return f"{user}/{track}" if user and track else ""


def _download_from_soundcloak(title: str, artist: str, target_dur: int, save_as_id: str, errors: List[str]) -> Optional[str]:
    if not SOUNDCLOAK_URL or not title:
        return None
    clean_title = re.sub(r"【.*?】|\[.*?\]|\(.*?\)", " ", title).strip()
    clean_artist = artist.split(",")[0].strip() if artist and artist != "Unknown Artist" else ""
    queries = [f"{clean_title} {clean_artist}".strip(), clean_title]

    slug = ""
    try:
        with httpx.Client(timeout=45.0) as client:
            for q in queries:
                if not q:
                    continue
                r = client.get(f"{SOUNDCLOAK_URL}/_/api/v2/search/tracks", params={"q": q, "limit": 10})
                if r.status_code != 200:
                    errors.append(f"[sc-search] HTTP {r.status_code}")
                    continue
                col = r.json().get("collection") or []
                if not col:
                    continue

                # 曲名と再生時間が一番近いトラックを選ぶ
                best_item = None
                best_score = -999
                title_words = [w.lower() for w in re.split(r"\s+", clean_title) if len(w) >= 2]
                for item in col:
                    s = _extract_sc_slug(item)
                    if not s:
                        continue
                    score = 0
                    it_title = (item.get("title") or "").lower()
                    for w in title_words:
                        if w in it_title:
                            score += 20
                    it_dur = round((item.get("duration") or 0) / 1000)
                    if target_dur > 0 and it_dur > 0:
                        diff = abs(it_dur - target_dur)
                        if diff <= 10:
                            score += 40
                        elif diff <= 30:
                            score += 15
                        else:
                            score -= 25
                    if score > best_score:
                        best_score = score
                        best_item = item

                if best_item and best_score >= 0:
                    slug = _extract_sc_slug(best_item)
                    break
    except Exception as e:
        errors.append(f"[sc-search-err] {e}")
        return None

    if not slug:
        errors.append("[sc] 一致する曲なし")
        return None

    final_path = f"{CACHE_DIR}/{save_as_id}.m4a"
    part_m4a = f"{CACHE_DIR}/{save_as_id}.sc.m4a"

    for endpoint in (f"{SOUNDCLOAK_URL}/_/api/hls/{slug}", f"{SOUNDCLOAK_URL}/_/api/restream/{slug}"):
        try:
            if os.path.exists(part_m4a):
                os.remove(part_m4a)
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", endpoint,
                "-vn", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
                part_m4a,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if proc.returncode == 0 and os.path.exists(part_m4a) and os.path.getsize(part_m4a) > 4096:
                os.replace(part_m4a, final_path)
                cleanup_cache()
                return final_path
            errors.append(f"[sc-ffmpeg] rc={proc.returncode} {proc.stderr[:120]}")
        except Exception as e:
            errors.append(f"[sc-ffmpeg-err] {e}")
    return None


def download_audio_sync(video_id: str) -> str:
    final_path = f"{CACHE_DIR}/{video_id}.m4a"
    if os.path.exists(final_path) and os.path.getsize(final_path) > 4096:
        os.utime(final_path, None)
        return final_path

    errors: List[str] = []

    # 1. 指定された YouTube ID で直接取得
    res = _try_all_clients(video_id, video_id, errors)
    if res:
        return res

    # メタ情報取得（フォールバック検索用）
    title, artist, dur_target = "", "", 0
    try:
        watch = ytm.get_watch_playlist(videoId=video_id, limit=3)
        tracks = watch.get("tracks") or []
        cur = next((t for t in tracks if t.get("videoId") == video_id), tracks[0] if tracks else None)
        if cur:
            title = cur.get("title", "")
            artist = ", ".join(a.get("name", "") for a in (cur.get("artists") or []) if a.get("name"))
            dur_target = parse_duration_sec(cur.get("length"), None)
    except Exception:
        pass

    # 2. 通常の YouTube 検索 (MV・非DRM動画版)
    if title:
        for alt_id in _search_normal_youtube(f"{title} {artist}".strip(), video_id, dur_target):
            res_alt = _try_all_clients(alt_id, video_id, errors)
            if res_alt:
                return res_alt

    # 3. 最終保証：Soundcloak (Render) から同名曲を自動取得して変換配信
    if title:
        res_sc = _download_from_soundcloak(title, artist, dur_target, video_id, errors)
        if res_sc:
            return res_sc

    raise RuntimeError(" | ".join(errors[-5:]))


async def ensure_audio_cached(video_id: str) -> str:
    final_path = f"{CACHE_DIR}/{video_id}.m4a"
    if os.path.exists(final_path) and os.path.getsize(final_path) > 4096:
        os.utime(final_path, None)
        return final_path

    if video_id in IN_FLIGHT:
        return await IN_FLIGHT[video_id]

    task = asyncio.create_task(asyncio.to_thread(download_audio_sync, video_id))
    IN_FLIGHT[video_id] = task
    try:
        return await task
    finally:
        IN_FLIGHT.pop(video_id, None)


@app.get("/health")
def health():
    return {"status": "ok", "has_cookies": os.path.exists(COOKIE_PATH)}


@app.get("/api/debug/{video_id}")
async def debug_stream(video_id: str):
    pot_ok = False
    try:
        async with httpx.AsyncClient(timeout=2.0) as c:
            r = await c.get("http://127.0.0.1:4416/ping")
            pot_ok = r.status_code < 500
    except Exception:
        pass

    try:
        path = await ensure_audio_cached(video_id)
        return {
            "ok": True,
            "pot_server": pot_ok,
            "file_size_bytes": os.path.getsize(path),
            "has_cookies": os.path.exists(COOKIE_PATH),
        }
    except Exception as e:
        return {
            "ok": False,
            "pot_server": pot_ok,
            "has_cookies": os.path.exists(COOKIE_PATH),
            "error": str(e),
        }


@app.get("/api/search")
def search_songs(q: str, limit: int = 20):
    if not q.strip():
        return []
    results = ytm.search(q.strip(), filter="songs", limit=limit)
    if len(results) < 5:
        results += ytm.search(q.strip(), filter="videos", limit=10)

    seen = set()
    items = []
    for r in results:
        vid = r.get("videoId")
        if not vid or vid in seen:
            continue
        seen.add(vid)
        raw_artists = r.get("artists") or []
        artists = ", ".join(a.get("name", "") for a in raw_artists if a.get("name")) or "Unknown Artist"
        artist_id = next((a.get("id") for a in raw_artists if a.get("id")), "")
        items.append({
            "trackPath": vid,
            "title": r.get("title", "Unknown Title"),
            "artist": artists,
            "artistId": artist_id,
            "durationSec": parse_duration_sec(r.get("duration"), r.get("duration_seconds")),
            "artworkUrl": upgrade_art_url(r.get("thumbnails")),
        })
    return items[:limit]


@app.get("/api/search_artists")
def search_artists(q: str, limit: int = 6):
    if not q.strip():
        return []
    results = ytm.search(q.strip(), filter="artists", limit=limit)
    out = []
    for r in results:
        bid = r.get("browseId")
        if not bid:
            continue
        out.append({
            "artistId": bid,
            "name": r.get("artist") or "Unknown",
            "artworkUrl": upgrade_art_url(r.get("thumbnails")),
        })
    return out


@app.get("/api/artist")
def get_artist(id: str):
    data = ytm.get_artist(id)
    songs_sec = data.get("songs") or {}
    raw_songs = songs_sec.get("results") or []

    songs = []
    for s in raw_songs:
        vid = s.get("videoId")
        if not vid:
            continue
        raw_artists = s.get("artists") or []
        artists = ", ".join(a.get("name", "") for a in raw_artists if a.get("name")) or data.get("name", "")
        songs.append({
            "trackPath": vid,
            "title": s.get("title", ""),
            "artist": artists,
            "artistId": id,
            "durationSec": parse_duration_sec(s.get("duration"), None),
            "artworkUrl": upgrade_art_url(s.get("thumbnails")),
        })

    def map_releases(sec_key: str):
        sec = data.get(sec_key) or {}
        out = []
        for a in (sec.get("results") or []):
            if not a.get("browseId"):
                continue
            out.append({
                "albumId": a.get("browseId"),
                "title": a.get("title", ""),
                "year": str(a.get("year") or ""),
                "artworkUrl": upgrade_art_url(a.get("thumbnails")),
            })
        return out

    return {
        "artistId": id,
        "name": data.get("name", "Unknown Artist"),
        "subscribers": data.get("subscribers") or "",
        "description": data.get("description") or "",
        "artworkUrl": upgrade_art_url(data.get("thumbnails")),
        "songs": songs,
        "albums": map_releases("albums"),
        "singles": map_releases("singles"),
    }


@app.get("/api/album")
def get_album(id: str):
    data = ytm.get_album(id)
    art = upgrade_art_url(data.get("thumbnails"))
    raw_artists = data.get("artists") or []
    album_artist = ", ".join(a.get("name", "") for a in raw_artists if a.get("name")) or "Unknown Artist"
    album_artist_id = next((a.get("id") for a in raw_artists if a.get("id")), "")

    tracks = []
    for t in (data.get("tracks") or []):
        vid = t.get("videoId")
        if not vid:
            continue
        t_artists = t.get("artists") or raw_artists
        artists_str = ", ".join(a.get("name", "") for a in t_artists if a.get("name")) or album_artist
        tracks.append({
            "trackPath": vid,
            "title": t.get("title", ""),
            "artist": artists_str,
            "artistId": album_artist_id,
            "durationSec": parse_duration_sec(t.get("duration"), t.get("duration_seconds")),
            "artworkUrl": art,
        })

    return {
        "albumId": id,
        "title": data.get("title", ""),
        "artist": album_artist,
        "artistId": album_artist_id,
        "year": str(data.get("year") or ""),
        "artworkUrl": art,
        "tracks": tracks,
    }


@app.get("/api/track")
async def get_track(id: str):
    if id not in IN_FLIGHT and not os.path.exists(f"{CACHE_DIR}/{id}.m4a"):
        asyncio.create_task(ensure_audio_cached(id))

    watch = await asyncio.to_thread(ytm.get_watch_playlist, videoId=id, limit=15)
    tracks = watch.get("tracks") or []
    current = next((t for t in tracks if t.get("videoId") == id), tracks[0] if tracks else {})

    raw_artists = current.get("artists") or []
    artists = ", ".join(a.get("name", "") for a in raw_artists if a.get("name")) or "Unknown Artist"
    artist_id = next((a.get("id") for a in raw_artists if a.get("id")), "")
    artwork = upgrade_art_url(current.get("thumbnail"))
    dur_sec = parse_duration_sec(current.get("length"), None)

    synced_lyrics = ""
    plain_lyrics = ""
    lyrics_source = ""
    lyrics_id = watch.get("lyrics")
    if lyrics_id:
        try:
            lrc_data = await asyncio.to_thread(ytm.get_lyrics, lyrics_id)
            if lrc_data:
                lyrics_source = lrc_data.get("source") or "YouTube Music"
                if lrc_data.get("hasTimestamps") and isinstance(lrc_data.get("lyrics"), list):
                    lines = []
                    for line in lrc_data["lyrics"]:
                        txt = (line.text if hasattr(line, "text") else line.get("text", "")).strip()
                        start = line.start_time if hasattr(line, "start_time") else line.get("start_time", 0)
                        if txt:
                            lines.append(f"{format_lrc_time(int(start))} {txt}")
                    synced_lyrics = "\n".join(lines)
                elif isinstance(lrc_data.get("lyrics"), str):
                    plain_lyrics = lrc_data["lyrics"]
        except Exception:
            pass

    return {
        "trackPath": id,
        "title": current.get("title") or "Unknown Title",
        "artist": artists,
        "artistId": artist_id,
        "durationSec": dur_sec,
        "artworkUrl": artwork,
        "syncedLyrics": synced_lyrics,
        "plainLyrics": plain_lyrics,
        "lyricsSource": lyrics_source,
    }


@app.api_route("/api/stream/{video_id}", methods=["GET", "HEAD"])
async def stream_audio(video_id: str):
    try:
        file_path = await ensure_audio_cached(video_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"音声取得失敗: {e}")

    return FileResponse(
        path=file_path,
        media_type="audio/mp4",
        headers={"Access-Control-Allow-Origin": "*"},
        )
