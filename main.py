import os
import re
import time
import asyncio
from typing import Optional, Dict, Any
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import httpx
from ytmusicapi import YTMusic
import yt_dlp

app = FastAPI(title="Metrolist YTM Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ytm = YTMusic(language="ja")

# 抽出した音声URLの短時間キャッシュ { video_id: { "url": ..., "mime": ..., "headers": ..., "exp": ... } }
STREAM_CACHE: Dict[str, Dict[str, Any]] = {}
COOKIE_PATH = "/tmp/cookies.txt"


def upgrade_art_url(thumbnails) -> str:
    if not thumbnails:
        return ""
    url = thumbnails[-1].get("url", "")
    # YouTube Music のサムネを高画質正方形 (544x544) に変換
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


def extract_audio_sync(video_id: str) -> Dict[str, Any]:
    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["mweb", "web"],
            },
            "youtubepot-bgutilhttp": {
                "base_url": ["http://127.0.0.1:4416"],
            },
        },
    }
    if os.path.exists(COOKIE_PATH) and os.path.getsize(COOKIE_PATH) > 0:
        ydl_opts["cookiefile"] = COOKIE_PATH

    proxy_url = os.environ.get("YT_PROXY", "").strip()
    if proxy_url:
        ydl_opts["proxy"] = proxy_url

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        stream_url = info.get("url")
        if not stream_url:
            raise RuntimeError("音声URLを抽出できませんでした")
        ext = info.get("ext", "m4a")
        mime = "audio/mp4" if ext in ("m4a", "mp4") else ("audio/webm" if ext == "webm" else "audio/mpeg")
        return {
            "url": stream_url,
            "mime": mime,
            "headers": info.get("http_headers") or {},
            "title": info.get("title", ""),
            "durationSec": int(info.get("duration") or 0),
            "exp": time.time() + 1800,
        }


async def get_stream_info(video_id: str, force_refresh: bool = False) -> Dict[str, Any]:
    cached = STREAM_CACHE.get(video_id)
    if not force_refresh and cached and cached["exp"] > time.time():
        return cached
    data = await asyncio.to_thread(extract_audio_sync, video_id)
    STREAM_CACHE[video_id] = data
    return data


@app.get("/health")
def health():
    return {"status": "ok", "has_cookies": os.path.exists(COOKIE_PATH)}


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
        artists = ", ".join(a.get("name", "") for a in (r.get("artists") or []) if a.get("name")) or "Unknown Artist"
        items.append({
            "trackPath": vid,
            "title": r.get("title", "Unknown Title"),
            "artist": artists,
            "durationSec": parse_duration_sec(r.get("duration"), r.get("duration_seconds")),
            "artworkUrl": upgrade_art_url(r.get("thumbnails")),
        })
    return items[:limit]


@app.get("/api/track")
def get_track(id: str):
    watch = ytm.get_watch_playlist(videoId=id, limit=15)
    tracks = watch.get("tracks") or []
    current = next((t for t in tracks if t.get("videoId") == id), tracks[0] if tracks else {})

    artists = ", ".join(a.get("name", "") for a in (current.get("artists") or []) if a.get("name")) or "Unknown Artist"
    artwork = upgrade_art_url(current.get("thumbnail"))
    dur_sec = parse_duration_sec(current.get("length"), None)

    # YouTube Music 公式の歌詞を取得
    synced_lyrics = ""
    plain_lyrics = ""
    lyrics_source = ""
    lyrics_id = watch.get("lyrics")
    if lyrics_id:
        try:
            lrc_data = ytm.get_lyrics(lyrics_id)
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
        "durationSec": dur_sec,
        "artworkUrl": artwork,
        "syncedLyrics": synced_lyrics,
        "plainLyrics": plain_lyrics,
        "lyricsSource": lyrics_source,
    }


@app.get("/api/stream/{video_id}")
async def stream_audio(video_id: str, request: Request):
    try:
        info = await get_stream_info(video_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"音声抽出失敗: {e}")

    req_headers = dict(info["headers"])
    range_header = request.headers.get("range")
    if range_header:
        req_headers["Range"] = range_header

    client = httpx.AsyncClient(follow_redirects=True, timeout=30.0)
    upstream = await client.send(client.build_request("GET", info["url"], headers=req_headers), stream=True)

    # 期限切れ等で403なら1回だけ再抽出してリトライ
    if upstream.status_code in (403, 410):
        await upstream.aclose()
        info = await get_stream_info(video_id, force_refresh=True)
        req_headers = dict(info["headers"])
        if range_header:
            req_headers["Range"] = range_header
        upstream = await client.send(client.build_request("GET", info["url"], headers=req_headers), stream=True)

    if upstream.status_code not in (200, 206):
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(status_code=upstream.status_code, detail="上流ストリームエラー")

    resp_headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": upstream.headers.get("content-type", info["mime"]),
        "Access-Control-Allow-Origin": "*",
    }
    for h in ("content-length", "content-range"):
        if h in upstream.headers:
            resp_headers[h.title()] = upstream.headers[h]

    async def iter_chunks():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(upstream.aiter_bytes(65536) if False else iter_chunks(), status_code=upstream.status_code, headers=resp_headers)
