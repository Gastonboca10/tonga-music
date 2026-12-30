import asyncio
import os
import glob
import hashlib
import time
from fastapi import FastAPI, Query, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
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

def _get_stream_info(target: str):
    # Preferir MP3 progresivo HTTP (permite Range, duración real y controles en pantalla bloqueada)
    opts = {
        **BASE_OPTS,
        "format": "http_mp3_128/bestaudio[protocol^=http][ext=mp3]/bestaudio[protocol^=http]/bestaudio/best",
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
    ext = (info.get("ext") or "").lower()
    proto = (info.get("protocol") or "").lower()

    if not url and info.get("requested_formats"):
        for f in info["requested_formats"]:
            if f.get("url"):
                url = f["url"]
                headers = f.get("http_headers") or {}
                ext = (f.get("ext") or "").lower()
                proto = (f.get("protocol") or "").lower()
                break

    if not url:
        raise HTTPException(status_code=404, detail="Sin URL de audio")

    is_progressive_mp3 = ("http" in proto) and (".m3u8" not in url) and (ext in ("mp3", "m4a", "aac", "opus", "") or "mp3" in url)
    return url, headers, is_progressive_mp3

def _clean_cache():
    files = sorted(glob.glob("/tmp/*.mp3"), key=os.path.getmtime)
    if len(files) > 25:
        for f in files[:-25]:
            try:
                os.remove(f)
            except Exception:
                pass

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API (SoundCloud Stream + Range)"}

@app.get("/status")
def status():
    return {"ok": True, "ffmpeg": bool(FFMPEG_BIN), "mode": "soundcloud_range_mediasession"}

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
async def stream(video_id: str, request: Request):
    h = hashlib.md5(video_id.encode()).hexdigest()
    mp3_path = f"/tmp/{h}.mp3"

    # Si ya está convertido en caché, FileResponse ya soporta Range y Content-Length
    if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
        return FileResponse(mp3_path, media_type="audio/mpeg", filename="track.mp3")

    _clean_cache()

    try:
        url, ydl_headers, is_progressive = await asyncio.to_thread(_get_stream_info, video_id)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error obteniendo audio: {e}")

    # 1) Si es MP3 progresivo HTTP, hacemos proxy con soporte Range (arranca al toque y permite adelantar en pantalla bloqueada)
    if is_progressive:
        headers = {
            "User-Agent": request.headers.get("user-agent", "Mozilla/5.0"),
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": "https://soundcloud.com/",
        }
        for k, v in ydl_headers.items():
            if k.lower() not in ("host", "content-length", "accept-encoding"):
                headers[k] = v
        if "range" in request.headers:
            headers["Range"] = request.headers["range"]

        client = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=10.0), follow_redirects=True)
        try:
            req = client.build_request("GET", url, headers=headers)
            upstream = await client.send(req, stream=True)
        except Exception as e:
            await client.aclose()
            raise HTTPException(status_code=502, detail=f"Error conectando a SoundCloud: {e}")

        ctype = upstream.headers.get("content-type", "audio/mpeg")
        if upstream.status_code >= 400 or "mpegurl" in ctype:
            await upstream.aclose()
            await client.aclose()
            # Cae al plan B (FFmpeg) si SoundCloud devolvió error o HLS disfrazado
        else:
            resp_headers = {}
            for hd in ["content-type", "content-length", "content-range", "accept-ranges"]:
                if hd in upstream.headers:
                    resp_headers[hd] = upstream.headers[hd]
            resp_headers.setdefault("accept-ranges", "bytes")
            resp_headers.setdefault("content-type", "audio/mpeg")
            resp_headers["Cache-Control"] = "no-store"

            async def gen_proxy():
                try:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
                finally:
                    await upstream.aclose()
                    await client.aclose()

            return StreamingResponse(
                gen_proxy(),
                status_code=upstream.status_code,
                headers=resp_headers,
                media_type=resp_headers.get("content-type", "audio/mpeg"),
            )

    # 2) Plan B: convertir al vuelo con FFmpeg y guardar en caché para la próxima
    part_path = f"/tmp/{h}.part.mp3"

    cmd = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y"]

    ua = ydl_headers.get("User-Agent") or ydl_headers.get("user-agent")
    if ua:
        cmd += ["-user_agent", ua]

    extra = "".join(
        f"{k}: {v}\r\n"
        for k, v in ydl_headers.items()
        if k.lower() not in ("user-agent", "host", "content-length")
    )
    if extra:
        cmd += ["-headers", extra]

    cmd += [
        "-i", url,
        "-vn",
        "-acodec", "libmp3lame",
        "-b:a", "128k",
        "-compression_level", "0",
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
            f.close()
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
