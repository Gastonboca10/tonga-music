import asyncio
import os
import shutil
import certifi
from fastapi import FastAPI, Query, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import yt_dlp
import httpx

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

app = FastAPI(title="Tonga Music API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Range", "Accept-Ranges", "Content-Length"],
)

COOKIE_CANDIDATES = [
    "/etc/secrets/cookies.txt",
    "/opt/render/project/src/cookies.txt",
    "cookies.txt",
]

FOUND_COOKIE_PATH = None
for p in COOKIE_CANDIDATES:
    if os.path.exists(p) and os.path.getsize(p) > 0:
        FOUND_COOKIE_PATH = p
        break

WRITABLE_COOKIES_PATH = "/tmp/cookies.txt"
if FOUND_COOKIE_PATH:
    shutil.copyfile(FOUND_COOKIE_PATH, WRITABLE_COOKIES_PATH)

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "nocheckcertificate": True,
    "geo_bypass": True,
    "cachedir": False,
}

if os.path.exists(WRITABLE_COOKIES_PATH):
    BASE_OPTS["cookiefile"] = WRITABLE_COOKIES_PATH

CLIENT_LISTS = [
    ["tv", "web_safari"],
    ["web", "mweb"],
    ["tv_embedded"],
    ["android_vr"],
    ["ios"],
]

def _search_sync(q: str, limit: int):
    opts = {**BASE_OPTS, "extract_flat": True, "playlistend": limit}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{q}", download=False)
    except Exception:
        opts2 = dict(opts)
        opts2.pop("cookiefile", None)
        with yt_dlp.YoutubeDL(opts2) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{q}", download=False)

    items = []
    for e in (info.get("entries") or []):
        if not e:
            continue
        vid = e.get("id")
        if not vid:
            continue
        items.append({
            "videoId": vid,
            "title": e.get("title") or "Sin título",
            "author": e.get("uploader") or e.get("channel") or "YouTube",
            "duration": int(e.get("duration") or 0),
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
    return items

def _extract_stream(video_id: str):
    last_err = None
    watch_url = f"https://www.youtube.com/watch?v={video_id}"

    for clients in CLIENT_LISTS:
        for fmt in ("bestaudio[ext=m4a]/bestaudio/best", "bestaudio/best"):
            opts = {
                **BASE_OPTS,
                "format": fmt,
                "extractor_args": {"youtube": {"player_client": clients}},
            }
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(watch_url, download=False)
                url = info.get("url")
                if url:
                    return url, info.get("http_headers") or {}
            except Exception as e:
                last_err = str(e)
                continue

    raise HTTPException(status_code=502, detail=f"No se pudo obtener audio: {last_err}")

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API"}

@app.get("/status")
def status():
    size = os.path.getsize(WRITABLE_COOKIES_PATH) if os.path.exists(WRITABLE_COOKIES_PATH) else 0
    return {
        "ok": True,
        "cookies_loaded": size > 0,
        "cookies_size": size,
        "source": FOUND_COOKIE_PATH or "ninguno",
    }

@app.get("/search")
async def search(q: str = Query(..., min_length=1), limit: int = 20):
    try:
        items = await asyncio.to_thread(_search_sync, q, limit)
        return {"items": items}
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error buscando: {e}")

@app.get("/stream")
async def stream(video_id: str, request: Request):
    url, ydl_headers = await asyncio.to_thread(_extract_stream, video_id)

    headers = {
        "User-Agent": request.headers.get("user-agent", "Mozilla/5.0"),
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    for k, v in ydl_headers.items():
        if k.lower() not in ("host", "content-length"):
            headers[k] = v

    if "range" in request.headers:
        headers["Range"] = request.headers["range"]

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(60.0, connect=15.0),
        follow_redirects=True
    )
    req = client.build_request("GET", url, headers=headers)
    upstream = await client.send(req, stream=True)

    if upstream.status_code >= 400:
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(
            status_code=upstream.status_code,
            detail=f"YouTube bloqueó la descarga ({upstream.status_code})"
        )

    resp_headers = {}
    for h in ["content-type", "content-length", "content-range", "accept-ranges"]:
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]

    resp_headers.setdefault("accept-ranges", "bytes")
    resp_headers.setdefault("content-type", "audio/mp4")

    async def gen():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        gen(),
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=resp_headers.get("content-type", "audio/mp4"),
    )
