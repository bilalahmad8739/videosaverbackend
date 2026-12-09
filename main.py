# -*- coding: utf-8 -*-
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from urllib.parse import quote, urlencode, urlparse
import urllib.request
import yt_dlp
import hashlib
import ipaddress
import json
import re
import os
import shutil
import socket
import tempfile
import threading
import time
import uuid

app = FastAPI(title="VideoSaver API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# -----------------------------------------
# Supported sites (allowlist)
# -----------------------------------------
# ClipGet only works with the sites listed in the app. Every other site is
# refused, so the service can't be used to fetch adult or other unwanted content.
SUPPORTED_SITES_TEXT = (
    "TikTok, Instagram, Facebook, Pinterest, Dailymotion, Snapchat "
    "and LinkedIn"
)
UNSUPPORTED_MESSAGE = f"This site isn't supported. ClipGet works with links from {SUPPORTED_SITES_TEXT}."
YOUTUBE_MESSAGE = f"YouTube is not supported. Please use links from {SUPPORTED_SITES_TEXT}."

# Website addresses allowed (subdomains included)
SUPPORTED_DOMAINS = [
    "tiktok.com", "instagram.com", "instagr.am", "facebook.com", "fb.watch",
    "pin.it", "dailymotion.com", "dai.ly",
    "snapchat.com", "linkedin.com", "lnkd.in",
]
# Pinterest has many country addresses (pinterest.com, pinterest.co.uk, pinterest.fr ...)
PINTEREST_HOST = re.compile(r"^(?:[a-z0-9-]+\.)*pinterest\.[a-z]{2,3}(?:\.[a-z]{2})?$")

# Short links that only redirect to the real page on the same site
SHORT_LINK_DOMAINS = [
    "vt.tiktok.com", "vm.tiktok.com", "pin.it", "dai.ly", "fb.watch",
    "instagr.am", "t.snapchat.com", "lnkd.in",
]
# Links like /t/abc or /share/abc also redirect to the real page
SHARE_PATH = re.compile(r"^/(?:t|share)/")

# yt-dlp is limited to the extractors for those sites. Its "generic"
# extractor, which can read almost any website, is off.
SUPPORTED_EXTRACTORS = [
    r"tiktok.*", r"instagram.*", r"facebook.*", r"pinterest.*",
    r"dailymotion.*", r"snapchat.*", r"linkedin.*",
]

# YouTube is never allowed, even when it is reached through a redirect or embed
BLOCKED_DOMAINS = ["youtube.com", "youtu.be", "youtube-nocookie.com", "googlevideo.com"]

RESOLVE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

def is_blocked(url: str) -> bool:
    return any(domain in url.lower() for domain in BLOCKED_DOMAINS)

def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower().rstrip(".")

def _host_in(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)

def is_supported_site(url: str) -> bool:
    host = host_of(url)
    return _host_in(host, SUPPORTED_DOMAINS) or bool(PINTEREST_HOST.match(host))

def is_short_link(url: str) -> bool:
    """True for links that only redirect to the real video page."""
    return _host_in(host_of(url), SHORT_LINK_DOMAINS) or bool(
        SHARE_PATH.match(urlparse(url).path or "")
    )

def extractors_for(url: str) -> list:
    """Which yt-dlp extractors may read this link. Only a short link that could
    not be followed first may also use the generic extractor, because that is
    the only way yt-dlp can follow it; these links belong to the sites above."""
    if is_short_link(url):
        return SUPPORTED_EXTRACTORS + ["generic"]
    return SUPPORTED_EXTRACTORS

# Facebook gives link-preview crawlers the real address of a share link;
# a normal browser user agent from a server gets a login page instead
CRAWLER_USER_AGENT = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"
OG_URL_PATTERN = re.compile(
    r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']', re.I
)


def _unwrap_login(url: str) -> str:
    """facebook.com/login/?next=<real address> -> <real address>"""
    parsed = urlparse(url)
    if "login" in parsed.path or "checkpoint" in parsed.path:
        from urllib.parse import parse_qs
        nxt = parse_qs(parsed.query).get("next", [""])[0]
        if nxt.startswith("http"):
            return nxt
    return url


def resolve_short_link(url: str) -> str:
    """Follow a short link (pin.it, vt.tiktok.com, facebook.com/share/...) to
    the real page so the real address can be checked. Returns the original
    link if it can't be followed."""
    if not is_short_link(url):
        return url
    final = url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": RESOLVE_USER_AGENT})
        with open_url(req, timeout=10) as resp:
            final = _unwrap_login(resp.geturl())
    except Exception as e:
        print(f"Could not follow short link {url}: {e}")

    # Still a share/login page (Facebook): ask as a link-preview crawler
    if is_short_link(final) or final == url or "login" in urlparse(final).path:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": CRAWLER_USER_AGENT})
            with open_url(req, timeout=10) as resp:
                landed = _unwrap_login(resp.geturl())
                if not is_short_link(landed) and "login" not in urlparse(landed).path:
                    return landed
                body = resp.read(600_000).decode("utf-8", "ignore")
            match = OG_URL_PATTERN.search(body)
            if match:
                og = _unwrap_login(match.group(1).replace("&amp;", "&"))
                if not is_short_link(og):
                    return og
        except Exception as e:
            print(f"Crawler lookup failed for {url}: {e}")
    return final

def prepare_link(url: str) -> str:
    """Checks a link from the app and follows short links. Returns the address
    to use, or refuses it with a clear message."""
    if is_blocked(url):
        raise HTTPException(status_code=403, detail=YOUTUBE_MESSAGE)
    if not is_safe_url(url):
        raise HTTPException(status_code=400, detail="Please enter a valid video link (http or https).")
    if not is_supported_site(url):
        raise HTTPException(status_code=403, detail=UNSUPPORTED_MESSAGE)

    final = resolve_short_link(url)
    if final != url:
        # The real page must pass the same checks
        if is_blocked(final):
            raise HTTPException(status_code=403, detail=YOUTUBE_MESSAGE)
        if not is_supported_site(final) or not is_safe_url(final):
            raise HTTPException(status_code=403, detail=UNSUPPORTED_MESSAGE)
    return final

def is_safe_url(url: str) -> bool:
    """Only public http(s) links: stops the server being used to reach
    internal addresses (localhost, cloud metadata, private network)."""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        for info in socket.getaddrinfo(parsed.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
        return True
    except Exception:
        return False

# Cookies file: next to main.py (local runs), or a Render "Secret File"
# named cookies.txt (Render puts those in /etc/secrets/)
COOKIES_FILE = next(
    (
        path
        for path in (
            os.path.join(os.path.dirname(__file__), "cookies.txt"),
            "/etc/secrets/cookies.txt",
        )
        if os.path.exists(path)
    ),
    os.path.join(os.path.dirname(__file__), "cookies.txt"),
)

# Optional proxy for all site requests (e.g. a residential proxy), set as the
# PROXY_URL environment variable on Render: http://user:pass@host:port
# TikTok and Instagram block Render's own IP addresses, so the app reads them
# on the phone first; with a proxy the server becomes a working backup too.
PROXY_URL = os.environ.get("PROXY_URL", "").strip() or None
print(f"Proxy: {'on' if PROXY_URL else 'off'}")


def open_url(req, timeout: int):
    """urllib open that goes through PROXY_URL when one is set."""
    if PROXY_URL:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL})
        )
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)

# ffmpeg is needed to merge video-only + audio streams. Render's Python
# runtime has no system ffmpeg, so use the binary bundled with imageio-ffmpeg.
try:
    import imageio_ffmpeg
    FFMPEG_LOCATION = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG_LOCATION = shutil.which("ffmpeg")
print(f"Using ffmpeg: {FFMPEG_LOCATION}")

# Finished proxy downloads are cached here (one folder per video+format),
# and kept until unused for STALE_DOWNLOAD_SECONDS so paused downloads can resume
DOWNLOAD_ROOT = os.path.join(tempfile.gettempdir(), "videosaver_downloads")
STALE_DOWNLOAD_SECONDS = 60 * 60
BUILDING_PREFIX = "building-"
LAST_ACCESS_MARKER = ".last_access"
MAX_FILESIZE_BYTES = 1024 * 1024 * 1024  # 1 GB - protects Render's small disk
FORMAT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_\-+.]{1,100}$")
ANSI_PATTERN = re.compile(r"\x1b\[[0-9;]*m")


_build_locks: dict[str, threading.Lock] = {}
_build_locks_guard = threading.Lock()


def _get_build_lock(cache_key: str) -> threading.Lock:
    """One lock per video+format so two requests never build the same file at once."""
    with _build_locks_guard:
        return _build_locks.setdefault(cache_key, threading.Lock())


def _mark_accessed(cache_dir: str):
    # A separate marker file: touching video.mp4 itself would change its
    # mtime and therefore its ETag, which would break If-Range resumes
    marker = os.path.join(cache_dir, LAST_ACCESS_MARKER)
    with open(marker, "w"):
        pass


def cleanup_stale_downloads():
    """Remove cached videos unused for an hour, and failed/abandoned builds."""
    if not os.path.isdir(DOWNLOAD_ROOT):
        return
    now = time.time()
    for name in os.listdir(DOWNLOAD_ROOT):
        path = os.path.join(DOWNLOAD_ROOT, name)
        marker = os.path.join(path, LAST_ACCESS_MARKER)
        try:
            last_used = os.path.getmtime(marker if os.path.exists(marker) else path)
            if now - last_used > STALE_DOWNLOAD_SECONDS:
                shutil.rmtree(path, ignore_errors=True)
        except Exception:
            pass


def friendly_error(err: Exception) -> str:
    """Turn yt-dlp's technical errors into a short message for app users."""
    msg = ANSI_PATTERN.sub("", str(err))
    lower = msg.lower()
    if "unsupported url" in lower:
        return "This link is not supported. Please use a video link from a supported site."
    if "private" in lower:
        return "This video is private and cannot be downloaded."
    # Checked before "login": Instagram says "rate-limit reached or login required"
    if "rate-limit" in lower or "rate limit" in lower or "429" in lower:
        return "This app is temporarily unable to download from this site. Please try again later, or try a video from another site."
    if "unexpected response" in lower or "webpage request" in lower or "unable to download webpage" in lower:
        return "This site is temporarily blocking downloads. Please try again later, or try a video from another site."
    if any(k in lower for k in ("login", "logged-in", "authentication", "sign in")):
        return "This video needs a login to view, so it cannot be downloaded."
    if "geo" in lower or "deleted" in lower:
        return "This video was removed or is not available in our server's region."
    if "file is larger than max-filesize" in lower or "max-filesize" in lower:
        return "This video is too large to download (limit 1 GB)."
    if "404" in lower or "not available" in lower or "removed" in lower:
        return "Video not found. It may have been removed."
    # Strip "ERROR: [Extractor] id: " prefix and yt-dlp CLI advice
    msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*[^:]*:\s*)?", "", msg)
    msg = msg.split(" Use --")[0].split("; please report")[0]
    return msg.strip() or "Could not process this video."


def format_size(size_bytes) -> str:
    if not size_bytes or size_bytes <= 0:
        return "Unknown size"
    if size_bytes >= 1_000_000:
        return f"{size_bytes / 1_000_000:.1f} MB"
    if size_bytes >= 1_000:
        return f"{size_bytes / 1_000:.1f} KB"
    return f"{size_bytes} B"


def format_duration(duration_sec) -> str:
    duration_sec = duration_sec or 0
    return f"{int(duration_sec // 60)}:{int(duration_sec % 60):02d}"


# -----------------------------------------
# TikTok: blocks datacenter servers (like Render) with a bot-check page,
# which yt-dlp reports as "Unexpected response from webpage request".
# Countered with a Chrome-like TLS fingerprint, retries, and a tikwm.com
# fallback.
# -----------------------------------------
TIKTOK_ATTEMPTS = 3
TIKWM_API = "https://www.tikwm.com/api/"


def is_tiktok(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def _detect_impersonate_target():
    # Needs curl_cffi; without it yt-dlp would fail every TikTok request
    try:
        from yt_dlp.networking.impersonate import ImpersonateTarget
        target = ImpersonateTarget("chrome")
        with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
            if ydl._impersonate_target_available(target):
                return target
    except Exception as e:
        print(f"Impersonation check failed: {e}")
    return None


IMPERSONATE_TARGET = _detect_impersonate_target()
print(f"Browser impersonation: {'on' if IMPERSONATE_TARGET else 'off (curl_cffi not usable)'}")


def site_opts(url: str) -> dict:
    """Extra yt-dlp options for sites that block plain server requests."""
    if is_tiktok(url) and IMPERSONATE_TARGET:
        return {"impersonate": IMPERSONATE_TARGET}
    return {}


def run_ydl(ydl_opts: dict, url: str, download: bool):
    """Run yt-dlp, retrying TikTok a few times: its bot check often lets a
    later attempt through."""
    attempts = TIKTOK_ATTEMPTS if is_tiktok(url) else 1
    for attempt in range(attempts):
        try:
            opts = {**ydl_opts, **site_opts(url), "allowed_extractors": extractors_for(url)}
            if PROXY_URL:
                opts["proxy"] = PROXY_URL
            with yt_dlp.YoutubeDL(opts) as ydl:
                if download:
                    ydl.download([url])
                    return None
                return ydl.extract_info(url, download=False)
        except yt_dlp.utils.DownloadError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(1 + attempt)


def extract_tiktok_fallback(url: str):
    """Get a TikTok video from tikwm.com when TikTok blocks this server.
    Returns direct CDN links that the app downloads itself (no proxy), or
    None if tikwm can't help either."""
    try:
        req = urllib.request.Request(
            TIKWM_API,
            data=urlencode({"url": url, "hd": 1}).encode(),
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with open_url(req, timeout=20) as resp:
            payload = json.load(resp)
    except Exception as e:
        print(f"tikwm fallback failed for {url}: {e}")
        return None

    data = payload.get("data") if payload.get("code") == 0 else None
    if not isinstance(data, dict):
        print(f"tikwm fallback gave no data for {url}: {payload.get('msg')}")
        return None
    if data.get("images"):
        raise HTTPException(
            status_code=400,
            detail="This TikTok is a photo post, not a video.",
        )

    def absolute(link):
        if isinstance(link, str) and link.startswith("/"):
            return f"https://www.tikwm.com{link}"
        return link if isinstance(link, str) and link.startswith("http") else None

    hd_url, hd_size = absolute(data.get("hdplay")), data.get("hd_size")
    sd_url, sd_size = absolute(data.get("play")), data.get("size")
    # "play" is often the very same file as "hdplay"; offer it only if it differs
    if hd_url and sd_url and (sd_url == hd_url or (sd_size and sd_size == hd_size)):
        sd_url = None

    candidates = [
        ("hd", hd_url, hd_size),
        ("sd" if hd_url else "hd", sd_url, sd_size),
        ("watermarked", absolute(data.get("wmplay")), data.get("wm_size")),
    ]
    formats = [
        VideoFormat(quality=q, url=link, ext="mp4", filesize=format_size(size))
        for q, link, size in candidates
        if link
    ]
    if not formats:
        return None

    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    return VideoResponse(
        title=data.get("title") or "TikTok Video",
        thumbnail=absolute(data.get("cover")) or "",
        duration=format_duration(data.get("duration")),
        uploader=author.get("nickname") or author.get("unique_id") or "Unknown",
        platform="TikTok",
        video_url=url,
        formats=formats,
    )

# -----------------------------------------
# Request / Response models
# -----------------------------------------
class ExtractRequest(BaseModel):
    url: str

class VideoFormat(BaseModel):
    quality: str
    url: str
    ext: str
    filesize: str

class VideoResponse(BaseModel):
    title: str
    thumbnail: str
    duration: str
    uploader: str
    platform: str
    video_url: str
    formats: list[VideoFormat]


# -----------------------------------------
# Health check
# -----------------------------------------
@app.get("/")
def root():
    return {"status": "ok", "message": "VideoSaver API is running"}

@app.get("/ping")
def ping():
    return {"status": "alive"}


# -----------------------------------------
# Stream / M3U8 / Protected CDN Download Proxy
# -----------------------------------------
@app.get("/download-proxy")
def download_proxy(video_url: str, format_id: str = "best"):
    video_url = prepare_link(video_url)
    if format_id and format_id != "best" and not FORMAT_ID_PATTERN.match(format_id):
        raise HTTPException(status_code=400, detail="Invalid format.")

    cleanup_stale_downloads()

    # The finished file is cached per (video, format) so a paused download
    # can resume: the next request gets the exact same bytes (and ETag)
    # instead of a freshly rebuilt file that would differ.
    cache_key = hashlib.sha256(f"{video_url}|{format_id}".encode()).hexdigest()[:32]
    cache_dir = os.path.join(DOWNLOAD_ROOT, cache_key)
    cached_file = os.path.join(cache_dir, "video.mp4")

    with _get_build_lock(cache_key):
        if not os.path.exists(cached_file):
            _build_video(video_url, format_id, cache_dir, cached_file)
        _mark_accessed(cache_dir)

    # FileResponse serves Range requests (206) and honours If-Range with the
    # ETag, so a client resuming against a rebuilt file gets the full file
    return FileResponse(cached_file, media_type="video/mp4", filename="video.mp4")


def _build_video(video_url: str, format_id: str, cache_dir: str, cached_file: str):
    # Build in a private folder so yt-dlp's partial/intermediate files
    # (.part, .f137.mp4 before merging) never appear in the cache
    work_dir = os.path.join(DOWNLOAD_ROOT, f"{BUILDING_PREFIX}{uuid.uuid4().hex}")
    os.makedirs(work_dir, exist_ok=True)
    out_file = os.path.join(work_dir, "video.mp4")

    def cleanup():
        shutil.rmtree(work_dir, ignore_errors=True)

    fmt = f"{format_id}/bestvideo+bestaudio/best" if format_id and format_id != "best" else "bestvideo+bestaudio/best"

    ydl_opts = {
        "format": fmt,
        "outtmpl": out_file,
        # Video-only + audio-only streams get merged; keep the result as .mp4
        "merge_output_format": "mp4",
        "max_filesize": MAX_FILESIZE_BYTES,
        "quiet": True,
        "no_warnings": True,
    }
    if FFMPEG_LOCATION:
        ydl_opts["ffmpeg_location"] = FFMPEG_LOCATION
    if os.path.exists(COOKIES_FILE):
        ydl_opts["cookiefile"] = COOKIES_FILE

    try:
        run_ydl(ydl_opts, video_url, download=True)
    except Exception as e:
        cleanup()
        raise HTTPException(status_code=500, detail=f"Download failed: {friendly_error(e)}")

    # yt-dlp skips (without raising) files over max_filesize
    if not os.path.exists(out_file):
        cleanup()
        raise HTTPException(
            status_code=500,
            detail="Downloaded video file could not be created. It may be larger than 1 GB.",
        )

    os.makedirs(cache_dir, exist_ok=True)
    os.replace(out_file, cached_file)
    cleanup()


# -----------------------------------------
# Main extract endpoint
# -----------------------------------------
@app.post("/extract", response_model=VideoResponse)
def extract_video(request: ExtractRequest):
    # Only the supported sites are accepted; short links are followed first
    url = prepare_link(request.url.strip())

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": False,
        "skip_download": True,
    }

    # Use cookies file if it exists
    if os.path.exists(COOKIES_FILE):
        ydl_opts["cookiefile"] = COOKIES_FILE
        print(f"Using cookies from: {COOKIES_FILE}")
    else:
        print("No cookies.txt found - running without cookies")

    try:
        info = run_ydl(ydl_opts, url, download=False)
    except yt_dlp.utils.DownloadError as e:
        if is_tiktok(url):
            fallback = extract_tiktok_fallback(url)
            if fallback:
                return fallback
        raise HTTPException(status_code=400, detail=friendly_error(e))
    except Exception as e:
        print(f"Extract failed for {url}: {e}")
        raise HTTPException(status_code=500, detail="Server error. Please try again.")

    if is_blocked(info.get("webpage_url") or "") or "youtube" in (info.get("extractor_key") or "").lower():
        raise HTTPException(status_code=403, detail="YouTube is not supported.")

    # Profile/story links come back as a playlist with no video of their own
    if info.get("_type") == "playlist" or (info.get("entries") and not info.get("formats")):
        raise HTTPException(
            status_code=400,
            detail="This link is a profile or playlist. Please share a single video link.",
        )

    # Some extractors (e.g. Snapchat Spotlight) return one direct video URL
    # on the result itself instead of a formats list
    raw_formats = info.get("formats") or ([info] if info.get("url") else [])
    formats = []
    heights = {}  # format url -> pixel height, used for sorting
    seen_qualities = set()

    # Size of the audio track that gets merged into video-only formats
    audio_sizes = [
        a.get("filesize") or a.get("filesize_approx") or 0
        for a in raw_formats
        if a.get("vcodec") == "none" and a.get("acodec") not in (None, "none")
    ]
    best_audio_size = max(audio_sizes, default=0)

    for f in raw_formats:
        raw_url = f.get("url")
        if not raw_url:
            continue
        if f.get("vcodec") == "none":
            continue

        quality = f.get("format_note") or f.get("height") or "Unknown"
        quality = str(quality)
        ext = f.get("ext", "mp4")
        filesize_bytes = f.get("filesize") or f.get("filesize_approx") or 0
        format_id = f.get("format_id", "")

        # Higher qualities are often video-only (DASH) with audio in a separate
        # stream. Ask yt-dlp to merge the best audio in, or the file is silent.
        if format_id and f.get("acodec") == "none":
            format_id = f"{format_id}+bestaudio"
            ext = "mp4"  # merged output is always mp4 (merge_output_format)
            if filesize_bytes:
                filesize_bytes += best_audio_size

        filesize = format_size(filesize_bytes)

        key = f"{quality}-{ext}"
        if key in seen_qualities:
            continue
        seen_qualities.add(key)

        # Route through backend download proxy so all platforms (TikTok, Dailymotion, Instagram, etc.)
        # are downloaded with the exact cookies/headers/muxing without 403 Forbidden errors
        download_url = f"/download-proxy?video_url={quote(url)}&format_id={quote(str(format_id))}"

        formats.append(VideoFormat(
            quality=quality,
            url=download_url,
            ext=ext,
            filesize=filesize,
        ))
        heights[download_url] = f.get("height") or 0

    if not formats:
        fallback = extract_tiktok_fallback(url) if is_tiktok(url) else None
        if fallback:
            return fallback
        raise HTTPException(status_code=404, detail="No downloadable video formats found.")

    def quality_sort_key(f: VideoFormat):
        # Prefer the real pixel height; parsing "1080p60" as text gives 108060
        if heights.get(f.url):
            return heights[f.url]
        match = re.search(r"\d+", f.quality)
        return int(match.group()) if match else 0

    formats.sort(key=quality_sort_key, reverse=True)

    duration_str = format_duration(info.get("duration"))

    # `or` (not a .get default): sites often return these keys set to None,
    # which would fail response validation with a 500
    return VideoResponse(
        title=info.get("title") or "Unknown Title",
        thumbnail=info.get("thumbnail") or "",
        duration=duration_str,
        uploader=info.get("uploader") or "Unknown",
        platform=info.get("extractor_key") or "Unknown",
        video_url=url,
        formats=formats,
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
