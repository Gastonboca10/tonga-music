import asyncio
import os
import glob
import hashlib
import time
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
import yt_dlp
import imageio_ffmpeg

FFMPEG_BIN = imageio_ffmpeg.get_ffmpeg_exe()

app = FastAPI(title="Tonga Music API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Range", "Accept-Ranges", "Content-Length"],
)

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "nocheckcertificate": True,
    "geo_bypass": True,
    "cachedir": False,
    "ffmpeg_location": FFMPEG_BIN,
    "socket_timeout": 10,
    "retries": 1,
    "extractor_retries": 1,
}

SEARCH_CACHE = {}
CACHE_TTL = 600

def _search_sync(q: str, limit: int):
    fetch_n = 22
    opts = {**BASE_OPTS, "extract_flat": True, "playlistend": fetch_n}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{fetch_n}:{q}", download=False)

    items = []
    seen = set()
    for e in (info.get("entries") or []):
        if not e:
            continue
        if e.get("is_preview"):
            continue
        url = e.get("url") or e.get("webpage_url")
        if not url or url in seen:
            continue
        dur = int(e.get("duration") or 0)
        if 0 < dur <= 40:
            continue
        seen.add(url)
        thumbs = e.get("thumbnails") or []
        thumb = thumbs[-1].get("url") if thumbs else (e.get("thumbnail") or "")
        items.append({
            "videoId": url,
            "title": e.get("title") or "Sin título",
            "author": e.get("uploader") or "SoundCloud",
            "duration": dur,
            "thumb": thumb or "",
        })
        if len(items) >= limit:
            break
    return items

def _extract_stream(video_id: str):
    opts = {**BASE_OPTS, "format": "bestaudio/best"}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(video_id, download=False)

    if info.get("is_preview"):
        raise HTTPException(
            status_code=403,
            detail="Este tema es solo preview (Go+). Probá con otro resultado."
        )

    url = info.get("url")
    headers = info.get("http_headers") or {}

    if not url and info.get("requested_formats"):
        for f in info["requested_formats"]:
            if f.get("url"):
                url = f["url"]
                headers = f.get("http_headers") or {}
                break

    if not url:
        raise HTTPException(status_code=404, detail="Sin URL de audio")

    return url, headers

def _clean_cache():
    files = sorted(glob.glob("/tmp/*.mp3"), key=os.path.getmtime)
    if len(files) > 20:
        for f in files[:-20]:
            try:
                os.remove(f)
            except Exception:
                pass

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API (Fast Stream)"}

@app.get("/status")
def status():
    return {"ok": True, "ffmpeg": bool(FFMPEG_BIN), "mode": "soundcloud_stream_fast"}

@app.get("/search")
async def search(q: str = Query(..., min_length=1), limit: int = 15):
    key = q.strip().lower()
    now = time.time()
    cached = SEARCH_CACHE.get(key)
    if cached and (now - cached["ts"] < CACHE_TTL):
        return {"items": cached["items"], "cached": True}

    try:
        items = await asyncio.to_thread(_search_sync, q, limit)
        SEARCH_CACHE[key] = {"ts": now, "items": items}
        return {"items": items}
    except Exception as e:
        if cached:
            return {"items": cached["items"], "cached": True}
        raise HTTPException(status_code=502, detail=f"Error buscando: {e}")

@app.get("/stream")
async def stream(video_id: str):
    h = hashlib.md5(video_id.encode()).hexdigest()
    mp3_path = f"/tmp/{h}.mp3"

    # Si ya suena una vez, queda en caché: arranca al instante y permite adelantar
    if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
        return FileResponse(
            mp3_path,
            media_type="audio/mpeg",
            filename="track.mp3",
            headers={"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=86400"}
        )

    _clean_cache()

    try:
        url, ydl_headers = await asyncio.to_thread(_extract_stream, video_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error obteniendo audio: {e}")

    part_path = f"/tmp/{h}.part.mp3"

    cmd = [
        FFMPEG_BIN,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "2",
    ]

    ua = ydl_headers.get("User-Agent") or ydl_headers.get("user-agent")
    if ua:
        cmd += ["-user_agent", ua]

    extra = "".join(
        f"{k}: {v}\r\n"
        for k, v in ydl_headers.items()
        if k.lower() not in ("user-agent", "host", "content-length", "accept-encoding")
    )
    if extra:
        cmd += ["-headers", extra]

    cmd += [
        "-i", url,
        "-vn",
        "-acodec", "libmp3lame",
        "-b:a", "96k",
        "-compression_level", "0",
        "-flush_packets", "1",
        "-f", "mp3",
        "pipe:1",
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    f = open(part_path, "wb")

    async def gen():
        try:
            while True:
                chunk = await proc.stdout.read(16384)
                if not chunk:
                    break
                f.write(chunk)
                yield chunk
        finally:
            try:
                f.close()
            except Exception:
                pass

            if proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                await proc.wait()
            except Exception:
                pass

            if proc.returncode == 0 and os.path.exists(part_path) and os.path.getsize(part_path) > 1000:
                try:
                    os.replace(part_path, mp3_path)
                except Exception:
                    pass
            elif os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except Exception:
                    pass

    return StreamingResponse(gen(), media_type="audio/mpeg")
