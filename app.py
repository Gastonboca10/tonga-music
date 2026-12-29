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

YDL_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "extractor_args": {
        "youtube": {
            "player_client": ["tv", "ios", "android", "web_safari"]
        }
    },
}

@app.get("/")
def root():
    return {"ok": True, "service": "Tonga Music API"}

@app.get("/search")
def search(q: str = Query(..., min_length=1), limit: int = 20):
    opts = {**YDL_OPTS, "extract_flat": True, "playlistend": limit}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{q}", download=False)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Error buscando: {e}")

    entries = info.get("entries") or []
    items = []
    for e in entries:
        if not e: continue
        vid = e.get("id")
        if not vid: continue
        items.append({
            "videoId": vid,
            "title": e.get("title") or "Sin título",
            "author": e.get("uploader") or e.get("channel") or "YouTube",
            "duration": int(e.get("duration") or 0),
            "thumb": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg",
        })
    return {"items": items}

@app.get("/stream")
async def stream(video_id: str, request: Request):
    opts = {**YDL_OPTS, "format": "bestaudio/best"}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"No se pudo obtener audio: {e}")

    url = info.get("url")
    if not url:
        raise HTTPException(status_code=404, detail="Sin URL de audio")

    headers = {"User-Agent": request.headers.get("user-agent", "Mozilla/5.0")}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]

    client = httpx.AsyncClient(timeout=60.0, follow_redirects=True)
    req = client.build_request("GET", url, headers=headers)
    upstream = await client.send(req, stream=True)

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
