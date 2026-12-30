import asyncio
import os
import glob
import hashlib
import time
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
import yt_dlp
import imageio_ffmpeg
import httpx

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
    fetch_n = min(max(limit * 2, 25), 55)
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

def _clean_cache():
    files = sorted(glob.glob("/tmp/*.mp3"), key=os.path.getmtime)
    if len(files) > 25:
        for f in files[:-25]:
            try:
                os.remove(f)
            except Exception:
                pass

def _download_direct_mp3(url: str, ydl_headers: dict, dest: str) -> bool:
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Referer": "https://soundcloud.com/",
    }
    for k, v in (ydl_headers or {}).items():
        if k.lower() not in ("host", "content-length", "accept-encoding"):
            headers[k] = v

    tmp = dest + ".part"
    try:
        with httpx.Client(timeout=httpx.Timeout(40.0, connect=10.0), follow_redirects=True) as client:
            with client.stream("GET", url, headers=headers) as r:
                if r.status_code >= 400:
                    return False
                ctype = r.headers.get("content-type", "").lower()
                if "mpegurl" in ctype or "text/html" in ctype:
                    return False
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(65536):
                        if chunk:
                            f.write(chunk)
        if os.path.exists(tmp) and os.path.getsize(tmp) > 1000:
            os.replace(tmp, dest)
            return True
    except Exception:
        pass
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except Exception:
                pass
    return False

def _download_track_sync(target: str) -> str:
    h = hashlib.md5(target.encode()).hexdigest()
    mp3_path = f"/tmp/{h}.mp3"

    if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
        return mp3_path

    _clean_cache()

    # 1) Intentar obtener el MP3 progresivo directo de SoundCloud (rápido, sin recodificar)
    info = None
    try:
        opts_probe = {
            **BASE_OPTS,
            "format": "http_mp3_128/bestaudio[ext=mp3]/bestaudio[protocol^=http][ext=mp3]",
        }
        with yt_dlp.YoutubeDL(opts_probe) as ydl:
            info = ydl.extract_info(target, download=False)
    except Exception:
        info = None

    if info and info.get("is_preview"):
        raise HTTPException(
            status_code=403,
            detail="Este tema es solo preview (Go+). Probá con otro resultado."
        )

    if info:
        direct_url = info.get("url")
        ydl_headers = info.get("http_headers") or {}
        ext = (info.get("ext") or "").lower()
        proto = (info.get("protocol") or "").lower()

        if not direct_url and info.get("requested_formats"):
            for f in info["requested_formats"]:
                if f.get("url"):
                    direct_url = f["url"]
                    ydl_headers = f.get("http_headers") or {}
                    ext = (f.get("ext") or "").lower()
                    proto = (f.get("protocol") or "").lower()
                    break

        if direct_url and ".m3u8" not in direct_url and "mpegurl" not in proto:
            if ext == "mp3" or "http_mp3" in proto or ".mp3" in direct_url:
                if _download_direct_mp3(direct_url, ydl_headers, mp3_path):
                    return mp3_path

    # 2) Respaldo: descargar y convertir a MP3 con FFmpeg (guardando archivo completo)
    out_base = f"/tmp/{h}"
    opts = {
        **BASE_OPTS,
        "format": "bestaudio/best",
        "outtmpl": out_base + ".%(ext)s",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "128",
        }],
    }

    with yt_dlp.YoutubeDL(opts) as ydl:
        dl_info = ydl.extract_info(target, download=True)

    if dl_info.get("is_preview"):
        if os.path.exists(mp3_path):
            try:
                os.remove(mp3_path)
            except Exception:
                pass
        raise HTTPException(
            status_code=403,
            detail="Este tema es solo preview (Go+). Probá con otro resultado."
        )

    if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
        return mp3_path

    for m in glob.glob(out_base + ".*"):
        if m.endswith(".mp3") and os.path.getsize(m) > 1000:
            try:
                os.replace(m, mp3_path)
                return mp3_path
            except Exception:
                pass

    raise HTTPException(status_code=500, detail="No se pudo preparar el MP3.")

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API (SoundCloud Full File)"}

@app.get("/status")
def status():
    return {"ok": True, "ffmpeg": bool(FFMPEG_BIN), "mode": "soundcloud_file_cache"}

@app.get("/search")
async def search(q: str = Query(..., min_length=1), limit: int = 30):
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
    try:
        path = await asyncio.to_thread(_download_track_sync, video_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error preparando tema: {e}")

    return FileResponse(
        path,
        media_type="audio/mpeg",
        filename="track.mp3",
        headers={"Accept-Ranges": "bytes", "Cache-Control": "public, max-age=86400"}
    )
