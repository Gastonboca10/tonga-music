import asyncio
import os
import glob
import hashlib
import time
import mimetypes
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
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

def _find_cached_file(h: str):
    for ext in ("mp3", "m4a", "webm", "ogg", "opus", "aac", "wav"):
        p = f"/tmp/{h}.{ext}"
        if os.path.exists(p) and os.path.getsize(p) > 1000:
            return p
    return None

def _clean_cache():
    now = time.time()
    for f in glob.glob("/tmp/*.part"):
        try:
            if now - os.path.getmtime(f) > 600:
                os.remove(f)
        except Exception:
            pass

    files = []
    for ext in ("mp3", "m4a", "webm", "ogg", "opus", "aac", "wav"):
        files.extend(glob.glob(f"/tmp/*.{ext}"))
    files.sort(key=os.path.getmtime)
    if len(files) > 20:
        for f in files[:-20]:
            try:
                os.remove(f)
            except Exception:
                pass

def _download_track(target: str) -> str:
    h = hashlib.md5(target.encode()).hexdigest()
    cached = _find_cached_file(h)
    if cached:
        return cached

    _clean_cache()
    out_base = f"/tmp/{h}"

    # 1) Preferir MP3 directo de SoundCloud (rápido, sin recodificar)
    try:
        opts = {
            **BASE_OPTS,
            "format": "http_mp3_128/bestaudio[protocol^=http]/bestaudio/best",
            "outtmpl": out_base + ".%(ext)s",
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(target, download=True)

        if info.get("is_preview"):
            raise HTTPException(
                status_code=403,
                detail="Este tema es solo preview (Go+). Probá con otro resultado."
            )

        cached = _find_cached_file(h)
        if cached:
            return cached
    except HTTPException:
        raise
    except Exception:
        pass

    # 2) Respaldo con mejor audio disponible
    try:
        opts2 = {
            **BASE_OPTS,
            "format": "bestaudio/best",
            "outtmpl": out_base + ".%(ext)s",
        }
        with yt_dlp.YoutubeDL(opts2) as ydl:
            info = ydl.extract_info(target, download=True)

        if info.get("is_preview"):
            raise HTTPException(
                status_code=403,
                detail="Este tema es solo preview (Go+). Probá con otro resultado."
            )

        cached = _find_cached_file(h)
        if cached:
            return cached
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error descargando tema: {e}")

    raise HTTPException(status_code=500, detail="No se pudo preparar el audio.")

def _media_type_for(path: str) -> str:
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if ext == "mp3":
        return "audio/mpeg"
    if ext in ("m4a", "mp4", "aac"):
        return "audio/mp4"
    if ext == "webm":
        return "audio/webm"
    if ext in ("ogg", "opus"):
        return "audio/ogg"
    if ext == "wav":
        return "audio/wav"
    mt, _ = mimetypes.guess_type(path)
    return mt or "audio/mpeg"

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API (Fast File Cache)"}

@app.get("/status")
def status():
    return {"ok": True, "ffmpeg": bool(FFMPEG_BIN), "mode": "soundcloud_fast_file_cache"}

@app.get("/search")
async def search(q: str = Query(..., min_length=1), limit: int = 15):
    key = q.strip().lower()
    now = time.time()
    cached = SEARCH_CACHE.get(key)
    if cached and (now - cached["ts"] < CACHE_TTL):
        return {"items": cached["items"], "cached": True}

    try:
        items = await asyncio.to_thread(_search_sync, q, min(limit, 20))
        SEARCH_CACHE[key] = {"ts": now, "items": items}
        return {"items": items}
    except Exception as e:
        if cached:
            return {"items": cached["items"], "cached": True}
        raise HTTPException(status_code=502, detail=f"Error buscando: {e}")

@app.get("/stream")
async def stream(video_id: str):
    try:
        path = await asyncio.to_thread(_download_track, video_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error preparando tema: {e}")

    return FileResponse(
        path,
        media_type=_media_type_for(path),
        headers={"Cache-Control": "public, max-age=86400"}
    )
