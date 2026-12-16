# ==================================================================
# ストリーム抽出 & Range対応プロキシ (HLS対応 + 全クライアント実疎通チェック)
# ==================================================================
STREAM_CACHE: Dict[str, Dict[str, Any]] = {}
CLIENT_CANDIDATES = [["mweb"], ["android_vr"], ["web_safari"], ["tv"], ["ios"]]


def _run_ydl_with_clients(video_id: str, clients: List[str]) -> Dict[str, Any]:
    ydl_opts: Dict[str, Any] = {
        "format": "bestaudio[protocol^=http][ext=m4a]/bestaudio[protocol^=http]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "js_runtimes": {"node": {}},
        "remote_components": {"ejs:github"},
        "extractor_args": {
            "youtube": {"player_client": clients},
            "youtubepot-bgutilhttp": {"base_url": ["http://127.0.0.1:4416"]},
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
            raise RuntimeError("No stream URL")
        ext = info.get("ext", "m4a")
        proto = info.get("protocol", "")
        is_hls = ("m3u8" in proto) or (".m3u8" in stream_url)
        mime = "audio/mp4" if ext in ("m4a", "mp4") else ("audio/webm" if ext == "webm" else "audio/mpeg")
        return {
            "url": stream_url,
            "mime": mime,
            "ext": ext,
            "protocol": proto,
            "is_hls": is_hls,
            "client": ",".join(clients),
            "headers": info.get("http_headers") or {},
            "exp": time.time() + 1800,
        }


def extract_audio_sync(video_id: str) -> Dict[str, Any]:
    errors = []
    for clients in CLIENT_CANDIDATES:
        try:
            return _run_ydl_with_clients(video_id, clients)
        except Exception as e:
            errors.append(f"[{','.join(clients)}] {str(e)[:120]}")
    raise RuntimeError(" | ".join(errors))


async def get_stream_info(video_id: str, force_refresh: bool = False) -> Dict[str, Any]:
    cached_item = STREAM_CACHE.get(video_id)
    if not force_refresh and cached_item and cached_item["exp"] > time.time():
        return cached_item
    data = await asyncio.to_thread(extract_audio_sync, video_id)
    STREAM_CACHE[video_id] = data
    return data


@app.get("/api/debug/{video_id}")
async def debug_stream(video_id: str):
    pot_ok = False
    try:
        async with httpx.AsyncClient(timeout=2.0) as c:
            await c.get("http://127.0.0.1:4416/ping")
            pot_ok = True
    except Exception:
        pass

    results = []
    async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as hc:
        for clients in CLIENT_CANDIDATES:
            cname = ",".join(clients)
            try:
                info = await asyncio.to_thread(_run_ydl_with_clients, video_id, clients)
                hdrs = dict(info["headers"] or {})
                if not info["is_hls"]:
                    hdrs["Range"] = "bytes=0-1"
                r = await hc.get(info["url"], headers=hdrs)
                results.append({"client": cname, "extract": "ok", "is_hls": info["is_hls"], "get_status": r.status_code})
            except Exception as e:
                results.append({"client": cname, "extract": "err", "error": str(e)[:140]})

    return {"pot_server": pot_ok, "has_cookies": os.path.exists(COOKIE_PATH), "clients": results}


async def _ffmpeg_mp3_response(info: Dict[str, Any], method: str):
    if method == "HEAD":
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


@app.api_route("/api/stream/{video_id}", methods=["GET", "HEAD"])
async def api_stream(video_id: str, request: Request, format: Optional[str] = None):
    try:
        info = await get_stream_info(video_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"音声抽出失敗: {e}")

    client = httpx.AsyncClient(follow_redirects=True, timeout=30.0)
    upstream = None
    trace = []

    for idx in range(len(CLIENT_CANDIDATES) + 1):
        if idx > 0:
            if idx - 1 >= len(CLIENT_CANDIDATES):
                break
            cand = CLIENT_CANDIDATES[idx - 1]
            if ",".join(cand) == info.get("client") and idx == 1:
                continue
            try:
                info = await asyncio.to_thread(_run_ydl_with_clients, video_id, cand)
                STREAM_CACHE[video_id] = info
            except Exception as e:
                trace.append(f"{','.join(cand)}:extract_err")
                continue

        # HLS(.m3u8)しか取れないクライアントや ?format=mp3 の場合は ffmpeg で MP3 配信
        if info.get("is_hls") or format == "mp3":
            probe_hdrs = dict(info["headers"] or {})
            try:
                pr = await client.get(info["url"], headers=probe_hdrs)
                trace.append(f"{info['client']}:hls_or_mp3={pr.status_code}")
                if pr.status_code in (200, 206):
                    await client.aclose()
                    return await _ffmpeg_mp3_response(info, request.method)
            except Exception:
                trace.append(f"{info['client']}:hls_err")
            continue

        req_headers = dict(info["headers"] or {})
        if request.method == "HEAD":
            req_headers["Range"] = "bytes=0-0"
        elif request.headers.get("range"):
            req_headers["Range"] = request.headers["range"]

        try:
            upstream = await client.send(client.build_request("GET", info["url"], headers=req_headers), stream=True)
            trace.append(f"{info['client']}:{upstream.status_code}")
            if upstream.status_code in (200, 206):
                break
            await upstream.aclose()
            upstream = None
        except Exception:
            trace.append(f"{info['client']}:net_err")
            upstream = None

    if not upstream:
        await client.aclose()
        STREAM_CACHE.pop(video_id, None)
        raise HTTPException(status_code=502, detail=f"上流ストリームエラー: {', '.join(trace)}")

    ct = upstream.headers.get("content-type", info["mime"])
    resp_headers = {"Accept-Ranges": "bytes", "Content-Type": ct, "Access-Control-Allow-Origin": "*"}

    if request.method == "HEAD":
        total_len = None
        cr = upstream.headers.get("content-range", "")
        if "/" in cr:
            total_len = cr.split("/")[-1]
        elif "content-length" in upstream.headers:
            total_len = upstream.headers["content-length"]
        if total_len and total_len.isdigit():
            resp_headers["Content-Length"] = total_len
        await upstream.aclose()
        await client.aclose()
        return Response(status_code=200, headers=resp_headers)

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

    return StreamingResponse(iter_chunks(), status_code=upstream.status_code, headers=resp_headers)
