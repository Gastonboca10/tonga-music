import asyncio
from fastapi import FastAPI, Query, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import yt_dlp
import httpx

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
}

CLIENT_LISTS = [
    ["android_vr", "tv"],
    ["ios", "mweb"],
    ["tv_simply", "web_safari"],
    ["android", "web"],
]

def _search_sync(q: str, limit: int):
    opts = {**BASE_OPTS, "extract_flat": True, "playlistend": limit}
    with yt_dlp.YoutubeDL(opts) as ydl:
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
    for clients in CLIENT_LISTS:
        for fmt in ["bestaudio[ext=m4a]/bestaudio/best", "bestaudio/best"]:
            opts = {
                **BASE_OPTS,
                "format": fmt,
                "extractor_args": {"youtube": {"player_client": clients}},
            }
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(
                        f"https://www.youtube.com/watch?v={video_id}",
                        download=False
                    )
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
        "User-Agent": request.headers.get(
            "user-agent",
            "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36"
        ),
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
            detail="YouTube bloqueó la descarga del audio"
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
