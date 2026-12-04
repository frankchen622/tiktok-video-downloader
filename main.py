import os
import asyncio
import logging
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import yt_dlp

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

limiter = Limiter(key_func=get_remote_address)
# Starlette slash redirects build an absolute URL from the ASGI scheme.
# Behind Railway that scheme is http unless proxy headers are trusted, so
# /zh/ and /blog become 307 → http://dltk.io/... which phones/WeChat often
# fail to follow. Normalize slashes ourselves with relative Location headers.
app = FastAPI(title="TikTok Downloader API", redirect_slashes=False)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

CANONICAL_HOST = "dltk.io"
PUBLIC_HOSTS = {"dltk.io", "www.dltk.io"}
HSTS_VALUE = b"max-age=31536000; includeSubDomains"
CSP_VALUE = (
    b"default-src 'self'; "
    b"script-src 'self' 'unsafe-inline' https://www.googletagmanager.com https://www.google-analytics.com; "
    b"style-src 'self' 'unsafe-inline'; "
    b"img-src 'self' data: https:; "
    b"font-src 'self' data:; "
    b"connect-src 'self' https://www.google-analytics.com https://analytics.google.com https://www.googletagmanager.com; "
    b"frame-ancestors 'self'; "
    b"base-uri 'self'; "
    b"object-src 'none'"
)
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"SAMEORIGIN"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    (b"content-security-policy", CSP_VALUE),
]
LONG_CACHE_EXTS = (".svg", ".png", ".jpg", ".jpeg", ".webp", ".ico", ".woff2")


def _header(scope, name: bytes) -> str:
    name = name.lower()
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return ""


def _request_host(scope) -> str:
    return _header(scope, b"host").split(":")[0].strip().lower()


def _forwarded_proto(scope) -> str:
    proto = _header(scope, b"x-forwarded-proto").split(",")[0].strip().lower()
    return proto or (scope.get("scheme") or "http")


def _slash_target(path: str) -> str | None:
    """Canonicalize trailing slashes. /blog/ is the sitemap URL; everything else drops the slash."""
    if path == "/blog":
        return "/blog/"
    if len(path) > 1 and path.endswith("/") and path != "/blog/":
        return path.rstrip("/") or "/"
    return None


class CanonicalHTTPSMiddleware:
    """Force https://dltk.io, relative slash redirects, HSTS, and HEAD support."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method") or "GET"
        path = scope.get("path") or "/"
        query = scope.get("query_string") or b""
        host = _request_host(scope)
        proto = _forwarded_proto(scope)
        inner_scope = {**scope, "method": "GET"} if method == "HEAD" else scope

        public_request = host in PUBLIC_HOSTS and path != "/health"
        if public_request and (host == "www.dltk.io" or proto == "http"):
            dest = f"https://{CANONICAL_HOST}{path}"
            if query:
                dest += "?" + query.decode("latin-1")
            await RedirectResponse(url=dest, status_code=301)(inner_scope, receive, send)
            return

        slash_to = _slash_target(path)
        if slash_to is not None:
            location = slash_to
            if query:
                location += "?" + query.decode("latin-1")
            await RedirectResponse(url=location, status_code=301)(inner_scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = []
                existing_keys = set()
                for key, value in message.get("headers") or []:
                    lower_key = key.lower()
                    if lower_key == b"location" and value.lower().startswith(b"http://"):
                        value = b"https://" + value[7:]
                    headers.append((key, value))
                    existing_keys.add(lower_key)
                if proto == "https" or host in PUBLIC_HOSTS:
                    if b"strict-transport-security" not in existing_keys:
                        headers.append((b"strict-transport-security", HSTS_VALUE))
                for sec_key, sec_val in SECURITY_HEADERS:
                    if sec_key not in existing_keys:
                        headers.append((sec_key, sec_val))
                if path.startswith("/static/") and b"cache-control" not in existing_keys:
                    if path.startswith("/static/images/") or path.lower().endswith(LONG_CACHE_EXTS):
                        headers.append((b"cache-control", b"public, max-age=604800"))
                    else:
                        headers.append((b"cache-control", b"public, max-age=86400"))
                message = {**message, "headers": headers}
            elif method == "HEAD" and message["type"] == "http.response.body":
                if message.get("more_body"):
                    return
                message = {**message, "body": b""}
            await send(message)

        await self.app(inner_scope, receive, send_wrapper)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://dltk.io",
        "https://www.dltk.io",
        "http://localhost:3000",
        "http://localhost:8000",
    ],
    allow_methods=["GET", "HEAD", "POST"],
    allow_headers=["*"],
    allow_credentials=True,
)
# Compress text/HTML/CSS/JS/XML/JSON responses (>500B)
app.add_middleware(GZipMiddleware, minimum_size=500)
# Outermost: last added runs first.
app.add_middleware(CanonicalHTTPSMiddleware)

# Serve frontend static files
frontend_path = os.path.join(os.path.dirname(__file__), "frontend")
app.mount("/static", StaticFiles(directory=os.path.join(frontend_path, "static")), name="static")


class ParseRequest(BaseModel):
    url: str


def sanitize_url(url: str) -> str:
    url = url.strip()
    if not url.startswith("http"):
        raise ValueError("Invalid URL")
    return url


@app.get("/")
async def serve_index():
    return FileResponse(os.path.join(frontend_path, "index.html"))


@app.get("/health")
async def health_check():
    """Lightweight health check for Railway"""
    return {"status": "ok", "version": "1.0.0"}


@app.get("/robots.txt")
async def serve_robots():
    return FileResponse(os.path.join(frontend_path, "robots.txt"), media_type="text/plain")


@app.get("/llms.txt")
async def serve_llms_txt():
    return FileResponse(os.path.join(frontend_path, "llms.txt"), media_type="text/plain; charset=utf-8")


@app.get("/sitemap.xml")
async def serve_sitemap():
    return FileResponse(os.path.join(frontend_path, "sitemap.xml"), media_type="application/xml")


@app.get("/manifest.json")
async def serve_manifest():
    return FileResponse(os.path.join(frontend_path, "manifest.json"), media_type="application/json")


# === 旧URL → 标准URL 301重定向 ===
# 必须在各语言的 /{lang}/{page_name} 通配路由之前注册，否则会被通配路由抢先匹配
LEGACY_REDIRECTS = {
    "/mp3.html": "/mp3",
    "/thumbnail.html": "/thumbnail",
    "/story.html": "/story",
    "/es/miniatura": "/es/thumbnail",
    "/es/historia": "/es/story",
    "/pt/miniatura": "/pt/thumbnail",
    "/pt/historia": "/pt/story",
    "/fr/miniatura": "/fr/thumbnail",
    "/fr/historia": "/fr/story",
    "/fr/miniature": "/fr/thumbnail",
    "/de/miniatur": "/de/thumbnail",
    "/blog/index.html": "/blog/",
    "/pages/faq.html": "/#faq",
    "/pages/faq": "/#faq",
    "/faq": "/#faq",
    "/faq.html": "/#faq",
    "/about": "/pages/about.html",
    "/about.html": "/pages/about.html",
}


def _make_redirect(target: str):
    async def redirect(request: Request):
        query = request.url.query
        return RedirectResponse(url=f"{target}?{query}" if query else target, status_code=301)
    return redirect


for _old, _new in LEGACY_REDIRECTS.items():
    app.add_api_route(_old, _make_redirect(_new), methods=["GET", "HEAD"], include_in_schema=False)


# === 英文标准化URL路由（无.html后缀） ===
@app.get("/mp3")
async def mp3_standard():
    return FileResponse(os.path.join(frontend_path, "mp3.html"))

@app.get("/thumbnail")
async def thumbnail_standard():
    return FileResponse(os.path.join(frontend_path, "thumbnail.html"))

@app.get("/story")
async def story_standard():
    return FileResponse(os.path.join(frontend_path, "story.html"))


@app.get("/pages/{page_name}")
async def serve_page(page_name: str):
    # Serve legal/info pages
    allowed_pages = ["about.html", "contact.html", "privacy.html", "terms.html", "disclaimer.html", "dmca.html", "cookies.html"]
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Page not found")
    return FileResponse(os.path.join(frontend_path, "pages", page_name))


# ========== 中文站路由 (Chinese Localized URLs) ==========

@app.get("/zh")
async def serve_index_zh():
    """中文首页 - TikTok视频下载"""
    return FileResponse(os.path.join(frontend_path, "zh", "index.html"))


@app.get("/zh/yinpin")
async def serve_mp3_zh():
    """中文MP3转换页面"""
    return FileResponse(os.path.join(frontend_path, "zh", "yinpin.html"))


@app.get("/zh/fengmian")
async def serve_thumbnail_zh():
    """中文封面图下载页面"""
    return FileResponse(os.path.join(frontend_path, "zh", "fengmian.html"))


@app.get("/zh/kuaipai")
async def serve_story_zh():
    """中文快拍下载页面"""
    return FileResponse(os.path.join(frontend_path, "zh", "kuaipai.html"))


# 中文法律页面路由
@app.get("/zh/{page_name}")
async def serve_page_zh(page_name: str):
    """中文法律/信息页面"""
    allowed_pages = ["guanyu", "lianxi", "yinsi", "tiaokuan", "mianze", "banquan", "cookie"]
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="页面不存在")
    
    # 映射到对应的HTML文件
    page_map = {
        "guanyu": "guanyu.html",        # 关于我们
        "lianxi": "lianxi.html",      # 联系我们
        "yinsi": "yinsi.html",          # 隐私政策
        "tiaokuan": "tiaokuan.html",    # 使用条款
        "mianze": "mianze.html",        # 免责声明
        "banquan": "banquan.html",      # 版权政策
        "cookie": "cookie.html"          # Cookie政策
    }
    
    filename = page_map.get(page_name)
    if not filename:
        raise HTTPException(status_code=404, detail="页面不存在")
    
    return FileResponse(os.path.join(frontend_path, "zh", "pages", filename))


# ========== 西班牙语站路由 (Spanish Localized URLs) ==========

@app.get("/es")
async def serve_index_es():
    """西班牙语首页 - Descargador de Videos de TikTok"""
    return FileResponse(os.path.join(frontend_path, "es", "index.html"))


@app.get("/es/mp3")
async def serve_mp3_es():
    """西班牙语MP3转换页面"""
    return FileResponse(os.path.join(frontend_path, "es", "mp3.html"))


# 西班牙语标准化路由
@app.get("/es/thumbnail")
async def es_thumbnail_standard():
    return FileResponse(os.path.join(frontend_path, "es", "miniatura.html"))

@app.get("/es/story")
async def es_story_standard():
    return FileResponse(os.path.join(frontend_path, "es", "historia.html"))

# 西班牙语法律页面路由
@app.get("/es/{page_name}")
async def serve_page_es(page_name: str):
    """西班牙语法律/信息页面"""
    allowed_pages = ["acerca", "contacto", "privacidad", "terminos", "descargo", "dmca", "cookies"]
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Página no encontrada")
    
    # 映射到对应的HTML文件
    page_map = {
        "acerca": "acerca.html",           # Sobre nosotros
        "contacto": "contacto.html",       # Contacto
        "privacidad": "privacidad.html",   # Política de Privacidad
        "terminos": "terminos.html",       # Términos de Servicio
        "descargo": "descargo.html",       # Descargo de Responsabilidad
        "dmca": "dmca.html",               # DMCA
        "cookies": "cookies.html"          # Política de Cookies
    }
    
    filename = page_map.get(page_name)
    if not filename:
        raise HTTPException(status_code=404, detail="Página no encontrada")
    
    return FileResponse(os.path.join(frontend_path, "es", "pages", filename))


# 葡萄牙语首页
@app.get("/pt")
async def serve_index_pt():
    """葡萄牙语首页 - Baixar Vídeos do TikTok"""
    return FileResponse(os.path.join(frontend_path, "pt", "index.html"))


@app.get("/pt/mp3")
async def serve_mp3_pt():
    """葡萄牙语MP3转换页面"""
    return FileResponse(os.path.join(frontend_path, "pt", "mp3.html"))


# 葡萄牙语标准化路由
@app.get("/pt/thumbnail")
async def pt_thumbnail_standard():
    return FileResponse(os.path.join(frontend_path, "pt", "miniatura.html"))

@app.get("/pt/story")
async def pt_story_standard():
    return FileResponse(os.path.join(frontend_path, "pt", "historia.html"))

# 葡萄牙语法律页面路由
@app.get("/pt/{page_name}")
async def serve_page_pt(page_name: str):
    """葡萄牙语法律/信息页面"""
    allowed_pages = ["sobre", "contato", "privacidade", "termos", "aviso-legal", "dmca", "cookies"]
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Página não encontrada")
    
    # 映射到对应的HTML文件
    page_map = {
        "sobre": "sobre.html",               # Sobre nós
        "contato": "contato.html",           # Contato
        "privacidade": "privacidade.html",   # Política de Privacidade
        "termos": "termos.html",             # Termos de Serviço
        "aviso-legal": "aviso-legal.html",   # Aviso Legal
        "dmca": "dmca.html",                 # DMCA
        "cookies": "cookies.html"            # Política de Cookies
    }
    
    filename = page_map.get(page_name)
    if not filename:
        raise HTTPException(status_code=404, detail="Página não encontrada")
    
    return FileResponse(os.path.join(frontend_path, "pt", "pages", filename))


# 法语首页
@app.get("/fr")
async def serve_index_fr():
    """法语首页 - Télécharger des Vidéos TikTok"""
    return FileResponse(os.path.join(frontend_path, "fr", "index.html"))


@app.get("/fr/mp3")
async def serve_mp3_fr():
    """法语MP3转换页面"""
    return FileResponse(os.path.join(frontend_path, "fr", "mp3.html"))


# 法语标准化路由
@app.get("/fr/thumbnail")
async def fr_thumbnail_standard():
    return FileResponse(os.path.join(frontend_path, "fr", "miniatura.html"))

@app.get("/fr/story")
async def fr_story_standard():
    return FileResponse(os.path.join(frontend_path, "fr", "historia.html"))

# 法语法律页面路由
@app.get("/fr/{page_name}")
async def serve_page_fr(page_name: str):
    """法语法律/信息页面"""
    allowed_pages = ["a-propos", "contact", "confidentialite", "conditions", "avertissement", "dmca", "cookies"]
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Page non trouvée")
    
    # 映射到对应的HTML文件
    page_map = {
        "a-propos": "a-propos.html",                   # À propos
        "contact": "contact.html",                     # Contact
        "confidentialite": "confidentialite.html",     # Politique de Confidentialité
        "conditions": "conditions.html",               # Conditions de Service
        "avertissement": "avertissement.html",         # Avertissement Légal
        "dmca": "dmca.html",                           # DMCA
        "cookies": "cookies.html"                      # Politique de Cookies
    }
    
    filename = page_map.get(page_name)
    if not filename:
        raise HTTPException(status_code=404, detail="Page non trouvée")
    
    return FileResponse(os.path.join(frontend_path, "fr", "pages", filename))


# 德语首页
@app.get("/de")
async def serve_index_de():
    """德语首页 - TikTok-Videos Herunterladen"""
    return FileResponse(os.path.join(frontend_path, "de", "index.html"))


@app.get("/de/mp3")
async def serve_mp3_de():
    """德语MP3转换页面"""
    return FileResponse(os.path.join(frontend_path, "de", "mp3.html"))


@app.get("/de/story")
async def serve_story_de():
    """德语Story页面"""
    return FileResponse(os.path.join(frontend_path, "de", "story.html"))

# 德语标准化路由
@app.get("/de/thumbnail")
async def de_thumbnail_standard():
    return FileResponse(os.path.join(frontend_path, "de", "miniatur.html"))

# 德语法律页面路由
@app.get("/de/{page_name}")
async def serve_page_de(page_name: str):
    """德语法律/信息页面"""
    allowed_pages = ["ueber-uns", "kontakt", "datenschutz", "nutzungsbedingungen", "haftungsausschluss", "dmca", "cookies"]
    if page_name not in allowed_pages:
        raise HTTPException(status_code=404, detail="Seite nicht gefunden")
    
    # 映射到对应的HTML文件
    page_map = {
        "ueber-uns": "ueber-uns.html",                       # Über uns
        "kontakt": "kontakt.html",                           # Kontakt
        "datenschutz": "datenschutz.html",                   # Datenschutz
        "nutzungsbedingungen": "nutzungsbedingungen.html",   # Nutzungsbedingungen
        "haftungsausschluss": "haftungsausschluss.html",     # Haftungsausschluss
        "dmca": "dmca.html",                                 # DMCA
        "cookies": "cookies.html"                            # Cookie-Richtlinie
    }
    
    filename = page_map.get(page_name)
    if not filename:
        raise HTTPException(status_code=404, detail="Seite nicht gefunden")
    
    return FileResponse(os.path.join(frontend_path, "de", "pages", filename))


@app.post("/api/parse")
@limiter.limit("20/minute")
async def parse_video(request: Request, body: ParseRequest):
    client_ip = get_remote_address(request)
    logger.info(f"Parse request from {client_ip}: {body.url[:50]}...")
    
    try:
        url = sanitize_url(body.url)
    except ValueError:
        logger.warning(f"Invalid URL from {client_ip}: {body.url}")
        raise HTTPException(status_code=400, detail="Invalid URL format")

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": False,
        # Try no-watermark format first, fall back to best available
        "format": "download_addr-0/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best",
        # Mimic a real browser to avoid bot detection
        "http_headers": {
            "User-Agent": (
                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                "Version/17.0 Mobile/15E148 Safari/604.1"
            ),
            "Referer": "https://www.tiktok.com/",
            "Accept-Language": "en-US,en;q=0.9",
        },
        # Retry on transient failures
        "retries": 3,
        "socket_timeout": 30,
        # Suppress the "merge output format" warning
        "merge_output_format": "mp4",
    }

    loop = asyncio.get_event_loop()

    def _extract():
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(url, download=False)

    try:
        info = await loop.run_in_executor(None, _extract)
    except yt_dlp.utils.DownloadError as e:
        err = str(e)
        # Surface a cleaner message for common cases
        if "Unable to download" in err or "HTTP Error" in err:
            raise HTTPException(
                status_code=400,
                detail="TikTok blocked this request. Try again in a moment or use a different link.",
            )
        raise HTTPException(status_code=400, detail=f"Could not parse video: {err}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")

    # Collect available formats — prefer higher resolution, skip audio-only
    formats = []
    seen_urls = set()
    for f in info.get("formats") or []:
        furl = f.get("url")
        if not furl or furl in seen_urls:
            continue
        # Skip audio-only streams in the list (keep them only as MP3 option)
        if f.get("vcodec") == "none" and f.get("acodec") != "none":
            continue
        seen_urls.add(furl)
        height = f.get("height") or 0
        label = f.get("format_note") or (f"{height}p" if height else f.get("format_id", "video"))
        formats.append({
            "label": label,
            "url": furl,
            "ext": f.get("ext", "mp4"),
            "filesize": f.get("filesize"),
            "height": height,
        })

    # Sort by resolution descending
    formats.sort(key=lambda x: x.get("height") or 0, reverse=True)

    # Best single URL: prefer the top-quality format URL, fall back to info["url"]
    best_url = (formats[0]["url"] if formats else None) or info.get("url")

    # Thumbnail: prefer a high-res one if multiple are available
    thumbnails = info.get("thumbnails") or []
    thumbnail = info.get("thumbnail", "")
    if thumbnails:
        best_thumb = max(
            (t for t in thumbnails if t.get("url")),
            key=lambda t: (t.get("width") or 0) * (t.get("height") or 0),
            default=None,
        )
        if best_thumb:
            thumbnail = best_thumb["url"]

    return {
        "title": info.get("title", ""),
        "author": info.get("uploader", "") or info.get("creator", ""),
        "thumbnail": thumbnail,
        "duration": info.get("duration"),
        "video_url": best_url,
        "formats": formats[:6],
    }


# Real download endpoint using yt-dlp
import tempfile
import uuid
from pathlib import Path

@app.get("/api/download")
@limiter.limit("10/minute")
async def download_video(request: Request, url: str, format: str = "video"):
    """Download video or audio using yt-dlp and serve it"""
    client_ip = get_remote_address(request)
    logger.info(f"Download request ({format}) from {client_ip}: {url[:50]}...")
    
    try:
        url = sanitize_url(url)
    except ValueError:
        logger.warning(f"Invalid download URL from {client_ip}: {url}")
        raise HTTPException(status_code=400, detail="Invalid URL format")
    
    # Create temp directory for downloads
    temp_dir = Path(tempfile.gettempdir()) / "tiktok_downloads"
    temp_dir.mkdir(exist_ok=True)
    
    # Generate unique filename
    video_id = str(uuid.uuid4())[:8]
    output_template = str(temp_dir / f"{video_id}.%(ext)s")
    
    # Configure yt-dlp options based on format
    if format == "mp3":
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "bestaudio/best",
            "outtmpl": output_template,
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "320",
            }],
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                    "Version/17.0 Mobile/15E148 Safari/604.1"
                ),
                "Referer": "https://www.tiktok.com/",
            },
            "retries": 3,
            "socket_timeout": 30,
        }
    else:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "download_addr-0/best[ext=mp4]/best",
            "outtmpl": output_template,
            "http_headers": {
                "User-Agent": (
                    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                    "Version/17.0 Mobile/15E148 Safari/604.1"
                ),
                "Referer": "https://www.tiktok.com/",
            },
            "retries": 3,
            "socket_timeout": 30,
        }
    
    loop = asyncio.get_event_loop()
    
    def _download():
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            # Find the downloaded file
            if format == "mp3":
                ext = "mp3"
            else:
                ext = info.get("ext", "mp4")
            downloaded_file = temp_dir / f"{video_id}.{ext}"
            return downloaded_file, info.get("title", "tiktok")
    
    try:
        downloaded_file, title = await loop.run_in_executor(None, _download)
        
        if not downloaded_file.exists():
            raise HTTPException(status_code=500, detail="Download failed")
        
        # Clean filename
        safe_title = "".join(c for c in title if c.isalnum() or c in (' ', '-', '_'))[:50]
        if format == "mp3":
            filename = f"{safe_title}.mp3" if safe_title else "tiktok_audio.mp3"
            media_type = "audio/mpeg"
        else:
            filename = f"{safe_title}.mp4" if safe_title else "tiktok_video.mp4"
            media_type = "video/mp4"
        
        # Return file and schedule cleanup
        def cleanup():
            try:
                if downloaded_file.exists():
                    downloaded_file.unlink()
            except:
                pass
        
        response = FileResponse(
            path=str(downloaded_file),
            media_type=media_type,
            filename=filename,
            background=cleanup
        )
        return response
        
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(status_code=400, detail=f"Download failed: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")


# Thumbnail download endpoint
import httpx

@app.get("/api/download-thumbnail")
@limiter.limit("20/minute")
async def download_thumbnail(request: Request, url: str):
    """Download thumbnail image and serve it with proper headers for download"""
    try:
        url = sanitize_url(url)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid URL format")
    
    # Create temp directory
    temp_dir = Path(tempfile.gettempdir()) / "tiktok_downloads"
    temp_dir.mkdir(exist_ok=True)
    
    # Generate unique filename
    thumb_id = str(uuid.uuid4())[:8]
    temp_file = temp_dir / f"thumb_{thumb_id}.jpg"
    
    try:
        # Download the image
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(url, follow_redirects=True)
            response.raise_for_status()
            
            # Write to temp file
            with open(temp_file, 'wb') as f:
                f.write(response.content)
        
        # Return file and schedule cleanup
        def cleanup():
            try:
                if temp_file.exists():
                    temp_file.unlink()
            except:
                pass
        
        return FileResponse(
            path=str(temp_file),
            media_type="image/jpeg",
            filename=f"tiktok_thumbnail_{thumb_id}.jpg",
            background=cleanup
        )
        
    except httpx.HTTPError as e:
        raise HTTPException(status_code=400, detail=f"Failed to download thumbnail: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unexpected error: {str(e)}")




# === Blog Routes ===
@app.get("/blog/")
async def blog_index():
    return FileResponse(os.path.join(frontend_path, "blog", "index.html"))

@app.get("/blog/how-to-download-tiktok-videos-2026.html")
async def blog_article_1():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-videos-2026.html"))

@app.get("/blog/free-download-tiktok-without-watermark-2026.html")
async def blog_article_2():
    return FileResponse(os.path.join(frontend_path, "blog", "free-download-tiktok-without-watermark-2026.html"))

@app.get("/blog/how-to-convert-tiktok-video-to-mp3-2026.html")
async def blog_article_3():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-convert-tiktok-video-to-mp3-2026.html"))

@app.get("/blog/how-to-download-tiktok-video-on-pc-2026.html")
async def blog_article_4():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-video-on-pc-2026.html"))

@app.get("/blog/how-to-download-tiktok-videos-on-iphone-2026.html")
async def blog_article_5():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-videos-on-iphone-2026.html"))

@app.get("/blog/how-to-download-tiktok-videos-on-android-2026.html")
async def blog_article_6():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-videos-on-android-2026.html"))

@app.get("/blog/how-to-download-tiktok-videos-in-hd-2026.html")
async def blog_article_7():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-videos-in-hd-2026.html"))

@app.get("/blog/how-to-convert-tiktok-videos-to-mp4-2026.html")
async def blog_article_8():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-convert-tiktok-videos-to-mp4-2026.html"))

@app.get("/blog/why-cant-i-download-a-tiktok-video-2026.html")
async def blog_article_9():
    return FileResponse(os.path.join(frontend_path, "blog", "why-cant-i-download-a-tiktok-video-2026.html"))

@app.get("/blog/tiktok-video-downloader-vs-built-in-download-2026.html")
async def blog_article_10():
    return FileResponse(os.path.join(frontend_path, "blog", "tiktok-video-downloader-vs-built-in-download-2026.html"))

@app.get("/blog/how-to-download-tiktok-videos-online-for-free-2026.html")
async def blog_article_11():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-videos-online-for-free-2026.html"))

@app.get("/blog/how-to-download-tiktok-photo-slideshow-2026.html")
async def blog_article_12():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-photo-slideshow-2026.html"))

@app.get("/blog/how-to-save-capcut-video-without-watermark-2026.html")
async def blog_article_13():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-save-capcut-video-without-watermark-2026.html"))

@app.get("/blog/how-to-download-douyin-videos-2026.html")
async def blog_article_14():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-douyin-videos-2026.html"))

@app.get("/blog/how-to-download-tiktok-notes-photos-2026.html")
async def blog_article_15():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-notes-photos-2026.html"))

@app.get("/blog/download-tiktok-stories-by-username-2026.html")
async def blog_article_16():
    return FileResponse(os.path.join(frontend_path, "blog", "download-tiktok-stories-by-username-2026.html"))

@app.get("/blog/tiktok-downloader-browser-extension-safety-2026.html")
async def blog_article_17():
    return FileResponse(os.path.join(frontend_path, "blog", "tiktok-downloader-browser-extension-safety-2026.html"))

@app.get("/blog/how-to-download-long-tiktok-videos-2026.html")
async def blog_article_18():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-long-tiktok-videos-2026.html"))

@app.get("/blog/tiktok-link-formats-explained-2026.html")
async def blog_article_19():
    return FileResponse(os.path.join(frontend_path, "blog", "tiktok-link-formats-explained-2026.html"))

@app.get("/blog/is-it-legal-to-download-tiktok-videos-2026.html")
async def blog_article_20():
    return FileResponse(os.path.join(frontend_path, "blog", "is-it-legal-to-download-tiktok-videos-2026.html"))

@app.get("/blog/tiktok-download-telegram-bots-safety-2026.html")
async def blog_article_21():
    return FileResponse(os.path.join(frontend_path, "blog", "tiktok-download-telegram-bots-safety-2026.html"))

@app.get("/blog/tiktok-video-downloaders-feature-comparison-2026.html")
async def blog_article_22():
    return FileResponse(os.path.join(frontend_path, "blog", "tiktok-video-downloaders-feature-comparison-2026.html"))

@app.get("/blog/why-tiktok-wont-download-in-some-countries-2026.html")
async def blog_article_23():
    return FileResponse(os.path.join(frontend_path, "blog", "why-tiktok-wont-download-in-some-countries-2026.html"))

@app.get("/blog/tiktok-profile-view-history-explained-2026.html")
async def blog_article_24():
    return FileResponse(os.path.join(frontend_path, "blog", "tiktok-profile-view-history-explained-2026.html"))

@app.get("/blog/how-to-make-tiktok-sound-ringtone-2026.html")
async def blog_article_25():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-make-tiktok-sound-ringtone-2026.html"))

@app.get("/blog/how-to-download-tiktok-thumbnail-cover-2026.html")
async def blog_article_26():
    return FileResponse(os.path.join(frontend_path, "blog", "how-to-download-tiktok-thumbnail-cover-2026.html"))
