import asyncio
import os
import glob
import time
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, StreamingResponse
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
    "socket_timeout": 6,
    "retries": 1,
    "extractor_retries": 1,
}

SEARCH_CACHE = {}
CACHE_TTL = 600

def _search_sync(q: str, limit: int):
    fetch_n = 16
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

def _extract_direct(target: str):
    opts = {
        **BASE_OPTS,
        "format": "http_mp3_128/bestaudio[protocol^=http]/bestaudio/best",
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=False)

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

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API (Fast Redirect)"}

@app.get("/status")
def status():
    return {"ok": True, "ffmpeg": bool(FFMPEG_BIN), "mode": "soundcloud_fast_redirect"}

@app.get("/search")
async def search(q: str = Query(..., min_length=1), limit: int = 15):
    key = q.strip().lower()
    now = time.time()
    cached = SEARCH_CACHE.get(key)
    if cached and (now - cached["ts"] < CACHE_TTL):
        return {"items": cached["items"], "cached": True}

    try:
        items = await asyncio.to_thread(_search_sync, q, min(limit, 16))
        SEARCH_CACHE[key] = {"ts": now, "items": items}
        return {"items": items}
    except Exception as e:
        if cached:
            return {"items": cached["items"], "cached": True}
        raise HTTPException(status_code=502, detail=f"Error buscando: {e}")

@app.get("/stream")
async def stream(video_id: str):
    try:
        url, ydl_headers = await asyncio.to_thread(_extract_direct, video_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error obteniendo audio: {e}")

    # Si es un MP3/HTTP directo, el celular lo reproduce directo desde SoundCloud (rápido y con Range)
    if url and ".m3u8" not in url and "mpegurl" not in url.lower():
        return RedirectResponse(url=url, status_code=302)

    # Respaldo: si SoundCloud devolvió HLS, convertimos al vuelo con FFmpeg
    cmd = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-i", url, "-vn",
           "-acodec", "libmp3lame", "-b:a", "96k", "-f", "mp3", "pipe:1"]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def gen():
        try:
            while True:
                chunk = await proc.stdout.read(16384)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.returncode is None:
                try: proc.terminate()
                except Exception: pass
            try: await proc.wait()
            except Exception: pass

    return StreamingResponse(gen(), media_type="audio/mpeg")
