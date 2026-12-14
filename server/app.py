"""
سيفك API — يحلل رابط تيك توك أو إنستقرام ويعيد رابط الفيديو المباشر.
ويخدم الموقع نفسه من نفس الرابط، فلا حاجة إلى CORS.

الفكرة: الخادم لا ينزّل الفيديو ولا يمرره. يعيد رابط CDN المباشر فقط.
لذلك يتحمل عدداً كبيراً من الطلبات بسرعة، والملف ينتقل من خادم المنصة إلى المستخدم.

GET /api?url=<VIDEO_URL>
GET /api/health
GET /            → الموقع (index.html)
"""

import os
import re
import time
import threading
from collections import deque, OrderedDict
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from yt_dlp import YoutubeDL
from yt_dlp.networking.impersonate import ImpersonateTarget

ALLOWED_HOSTS = ("tiktok.com", "instagram.com")
# نطاقات ملفات المنصتين، مسموحة فقط لنقطة التحميل
CDN_HOSTS = (
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokv.com", "tiktok.com",
    "cdninstagram.com", "fbcdn.net", "instagram.com",
)
CACHE_TTL = int(os.getenv("CACHE_TTL", "600"))          # ثواني
CACHE_MAX = int(os.getenv("CACHE_MAX", "500"))          # عدد الروابط
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "16")) # تحليلات متزامنة
RATE_LIMIT = int(os.getenv("RATE_LIMIT", "60"))         # طلب/دقيقة لكل IP
RATE_WINDOW = 60

USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

API_DIR = os.path.dirname(os.path.abspath(__file__))
SITE_DIR = os.getenv("SITE_DIR") or os.path.dirname(API_DIR)

app = FastAPI(title="Savek API", version="1.1.0", docs_url="/api/docs", redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["*"],
)

_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT)
_cache: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_cache_lock = threading.Lock()
_hits: "dict[str, deque]" = {}
_hits_lock = threading.Lock()


def is_allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def cache_get(key: str):
    with _cache_lock:
        item = _cache.get(key)
        if not item:
            return None
        expires, payload = item
        if expires < time.time():
            _cache.pop(key, None)
            return None
        _cache.move_to_end(key)
        return payload


def cache_set(key: str, payload: dict) -> None:
    with _cache_lock:
        _cache[key] = (time.time() + CACHE_TTL, payload)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)


def rate_ok(ip: str) -> bool:
    now = time.time()
    with _hits_lock:
        bucket = _hits.get(ip)
        if bucket is None:
            bucket = deque()
            _hits[ip] = bucket
        while bucket and now - bucket[0] > RATE_WINDOW:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT:
            return False
        bucket.append(now)
        if len(_hits) > 5000:
            for key in list(_hits)[:1000]:
                if not _hits[key]:
                    _hits.pop(key, None)
        return True


def pick_streams(info: dict) -> tuple[str | None, str | None]:
    """يعيد (رابط فيديو، رابط صوت) من بيانات yt-dlp، ويفضل ملفاً واحداً بفيديو وصوت."""
    formats = [f for f in (info.get("formats") or []) if f.get("url")]
    progressive = [
        f for f in formats
        if f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none")
    ]
    video_only = [f for f in formats if f.get("vcodec") not in (None, "none")]
    audio_only = [
        f for f in formats
        if f.get("vcodec") in (None, "none") and f.get("acodec") not in (None, "none")
    ]

    def score(f: dict) -> tuple:
        return (
            f.get("height") or 0,
            f.get("tbr") or 0,
            f.get("filesize") or f.get("filesize_approx") or 0,
        )

    video = None
    pool = progressive or video_only
    if pool:
        video = max(pool, key=score).get("url")
    if not video:
        video = info.get("url")

    audio = None
    if audio_only:
        audio = max(audio_only, key=lambda f: f.get("abr") or f.get("tbr") or 0).get("url")
    if not audio:
        audio = video
    return video, audio


def resolve(url: str) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 2,
        "nocheckcertificate": True,
    }

    # محاكاة متصفح حقيقي. تمنع حجب تيك توك وإنستقرام لبصمة TLS الخاصة بالخادم.
    target = os.getenv("IMPERSONATE", "chrome").strip()
    gave_impersonation = False
    if target:
        try:
            opts["impersonate"] = ImpersonateTarget.from_str(target)
            gave_impersonation = True
        except Exception:  # noqa: BLE001
            pass

    # مع المحاكاة لا نرسل User-Agent يدوياً، لأن تيك توك يرفض الطلب عندها.
    if not gave_impersonation:
        opts["http_headers"] = {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
        }
    if os.getenv("COOKIES_FILE"):
        opts["cookiefile"] = os.getenv("COOKIES_FILE")

    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if info.get("entries"):
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise ValueError("لا يوجد فيديو في هذا الرابط")
        info = entries[0]

    video, audio = pick_streams(info)
    if not video:
        raise ValueError("لم أجد رابط فيديو صالح")

    return {
        "title": (info.get("title") or info.get("description") or "فيديو جاهز للتحميل")[:200],
        "author": info.get("uploader") or info.get("channel") or info.get("uploader_id") or urlparse(url).hostname,
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "width": info.get("width"),
        "height": info.get("height"),
        "video": video,
        "audio": audio,
        "source": url,
    }


def safe_name(name: str, fallback: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", name or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:80]
    return cleaned or fallback


@app.get("/api/file")
async def file(
    url: str = Query(..., min_length=8, max_length=4096),
    name: str = Query("video", max_length=120),
    kind: str = Query("video"),
):
    """ينزل الملف عبر الخادم، فيحفظه المتصفح في جهاز المستخدم."""
    host = (urlparse(url).hostname or "").lower()
    if not any(host == h or host.endswith("." + h) for h in CDN_HOSTS):
        raise HTTPException(status_code=422, detail="رابط الملف غير مسموح")

    extension = "mp3" if kind == "audio" else "mp4"
    filename = safe_name(name, "video") + "." + extension

    client = httpx.AsyncClient(timeout=httpx.Timeout(30, read=120))
    try:
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if "instagram" in host or "fbcdn" in host:
            headers["Referer"] = "https://www.instagram.com/"
        else:
            headers["Referer"] = "https://www.tiktok.com/"

        upstream = await client.send(client.build_request("GET", url, headers=headers), stream=True)
        if upstream.status_code >= 400:
            await upstream.aclose()
            raise HTTPException(status_code=502, detail="تعذّر جلب الملف من المنصة")
    except HTTPException:
        await client.aclose()
        raise
    except Exception as exc:  # noqa: BLE001
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"تعذّر الاتصال بالمنصة ({type(exc).__name__})") from exc

    async def stream():
        try:
            async for chunk in upstream.aiter_bytes(64 * 1024):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    stem = filename[: -len(extension) - 1]
    ascii_stem = stem.encode("ascii", "ignore").decode().strip(" .-_")
    ascii_name = (ascii_stem + "." + extension) if ascii_stem else "video." + extension
    disposition = (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )
    return StreamingResponse(
        stream(),
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/health")
def health():
    return {"ok": True, "cache": len(_cache), "concurrency": MAX_CONCURRENT}


@app.get("/api")
def api(request: Request, url: str = Query(..., min_length=8, max_length=2048)):
    ip = (request.headers.get("x-forwarded-for") or request.client.host or "unknown").split(",")[0].strip()

    if not rate_ok(ip):
        raise HTTPException(status_code=429, detail="طلبات كثيرة. انتظر دقيقة ثم حاول.")

    target = url.strip()
    if not is_allowed(target):
        raise HTTPException(status_code=422, detail="الرابط يجب أن يكون من تيك توك أو إنستقرام")

    cached = cache_get(target)
    if cached:
        return JSONResponse({**cached, "cached": True}, headers={"Cache-Control": "public, max-age=120"})

    if not _semaphore.acquire(timeout=25):
        raise HTTPException(status_code=503, detail="الخادم مشغول الآن. حاول بعد لحظات.")

    try:
        payload = resolve(target)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        message = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()[:300]
        raise HTTPException(
            status_code=422,
            detail=message or f"تعذّر تحليل الرابط ({type(exc).__name__})",
        ) from exc
    finally:
        _semaphore.release()

    cache_set(target, payload)
    return JSONResponse({**payload, "cached": False}, headers={"Cache-Control": "public, max-age=120"})


# الموقع نفسه من نفس الرابط (يُترك آخر شيء)
if os.path.isdir(SITE_DIR):
    app.mount("/", StaticFiles(directory=SITE_DIR, html=True), name="site")
