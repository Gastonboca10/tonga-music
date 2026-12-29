import asyncio
import os
import glob
import hashlib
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
}

def _search_sync(q: str, limit: int):
    fetch_n = max(limit * 2, 30)
    opts = {**BASE_OPTS, "extract_flat": True, "playlistend": fetch_n}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{fetch_n}:{q}", download=False)

    items = []
    for e in (info.get("entries") or []):
        if not e:
            continue
        if e.get("is_preview"):
            continue
        url = e.get("url") or e.get("webpage_url")
        if not url:
            continue
        dur = int(e.get("duration") or 0)
        # Ocultar previews oficiales de 30-40s
        if 0 < dur <= 40:
            continue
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

def _download_track(target: str) -> str:
    h = hashlib.md5(target.encode()).hexdigest()
    out_base = f"/tmp/{h}"
    mp3_path = out_base + ".mp3"

    if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
        return mp3_path

    # Limpiar archivos viejos de /tmp (máximo 15 temas en caché)
    files = sorted(glob.glob("/tmp/*.mp3"), key=os.path.getmtime)
    if len(files) > 15:
        for f in files[:-15]:
            try:
                os.remove(f)
            except Exception:
                pass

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
        info = ydl.extract_info(target, download=True)

    if info.get("is_preview"):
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

    matches = glob.glob(out_base + ".*")
    if matches:
        return matches[0]

    raise HTTPException(status_code=500, detail="No se pudo convertir el audio a MP3.")

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API (SoundCloud MP3)"}

@app.get("/status")
def status():
    return {"ok": True, "ffmpeg": bool(FFMPEG_BIN), "mode": "soundcloud_no_cookies"}

@app.get("/search")
async def search(q: str = Query(..., min_length=1), limit: int = 20):
    try:
        items = await asyncio.to_thread(_search_sync, q, limit)
        return {"items": items}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error buscando: {e}")

@app.get("/stream")
async def stream(video_id: str):
    try:
        path = await asyncio.to_thread(_download_track, video_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error descargando tema: {e}")

    return FileResponse(path, media_type="audio/mpeg", filename="track.mp3")
