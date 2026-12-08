"""DeltaTune API server.

Compatible with the endpoints and response format used by deltatune.lua:
  GET /health
  GET /search?q=<song name>
  GET /audio?url=<YouTube URL>

Only YouTube URLs are accepted by /audio. Use this only for audio you are
allowed to download or use. The server does not store downloaded files.
"""

from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote, urlparse

from flask import Flask, Response, jsonify, make_response, request
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

try:
    import imageio_ffmpeg
except ImportError:  # pragma: no cover - covered by requirements.txt
    imageio_ffmpeg = None


app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # API requests are tiny

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("deltatune")

MAX_DURATION = int(os.getenv("MAX_DURATION_SECONDS", "900"))  # 15 minutes
MAX_AUDIO_BYTES = int(os.getenv("MAX_AUDIO_BYTES", str(20 * 1024 * 1024)))
SEARCH_LIMIT = int(os.getenv("SEARCH_LIMIT", "10"))
AUDIO_SLOTS = max(1, int(os.getenv("AUDIO_SLOTS", "2")))
_AUDIO_SEMAPHORE = threading.BoundedSemaphore(AUDIO_SLOTS)


def _ffmpeg_location() -> str | None:
    """Return a usable FFmpeg binary path, preferring a system installation."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg

    if imageio_ffmpeg is not None:
        try:
            bundled_ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            if bundled_ffmpeg and os.path.isfile(bundled_ffmpeg):
                return bundled_ffmpeg
        except Exception:
            log.exception("Could not locate the bundled FFmpeg binary")

    return None


FFMPEG_LOCATION = _ffmpeg_location()


def _base_ydl_options() -> dict:
    """Options shared by search and download operations."""
    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": 25,
        "retries": 2,
        "extractor_retries": 2,
        "cachedir": False,
        "logger": _YTDLPLogger(),
    }

    # Deno is the recommended YouTube JS runtime. The Render start command
    # below adds ~/.deno/bin to PATH, so yt-dlp can find it automatically.
    return options


class _YTDLPLogger:
    def debug(self, message: str) -> None:
        # yt-dlp sends routine progress details here; keep Render logs clean.
        pass

    def warning(self, message: str) -> None:
        log.warning("yt-dlp: %s", message)

    def error(self, message: str) -> None:
        log.error("yt-dlp: %s", message)


def _is_youtube_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        allowed_hosts = {
            "youtube.com",
            "www.youtube.com",
            "m.youtube.com",
            "music.youtube.com",
            "youtu.be",
            "www.youtu.be",
            "youtube-nocookie.com",
            "www.youtube-nocookie.com",
        }
        return parsed.scheme == "https" and host in allowed_hosts
    except Exception:
        return False


def _youtube_watch_url(entry: dict) -> str | None:
    video_id = str(entry.get("id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,20}", video_id):
        webpage_url = str(entry.get("webpage_url") or entry.get("url") or "")
        return webpage_url if _is_youtube_url(webpage_url) else None
    return f"https://www.youtube.com/watch?v={video_id}"


def _error(message: str, status: int):
    response = make_response(jsonify({"error": message}), status)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.after_request
def _add_api_headers(response: Response) -> Response:
    # The Roblox executor makes direct HTTP requests; these headers also make
    # the endpoints usable from a browser-based test page.
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/", methods=["GET"])
def index():
    return jsonify({
        "name": "DeltaTune API",
        "status": "online",
        "endpoints": ["/health", "/search?q=song", "/audio?url=YOUTUBE_URL"],
    })


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "DeltaTune API"}), 200


@app.route("/search", methods=["GET"])
def search():
    query = (request.args.get("q") or "").strip()
    if not query:
        return jsonify([]), 200
    if len(query) > 150:
        return _error("Search query is too long", 400)

    limit = min(max(1, SEARCH_LIMIT), 15)
    ydl_options = _base_ydl_options()
    ydl_options.update({
        "extract_flat": "in_playlist",
        "playlistend": limit,
    })

    try:
        with YoutubeDL(ydl_options) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)

        entries = (info or {}).get("entries") or []
        results = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue

            video_url = _youtube_watch_url(entry)
            title = str(entry.get("title") or "Untitled").strip()
            channel = str(
                entry.get("channel") or entry.get("uploader") or "YouTube"
            ).strip()
            duration = entry.get("duration")
            try:
                duration = int(float(duration)) if duration is not None else 0
            except (TypeError, ValueError, OverflowError):
                duration = 0

            if not video_url or not title:
                continue

            results.append({
                "url": video_url,
                "title": title[:250],
                "channel": channel[:150],
                "duration": max(0, duration),
            })

        return jsonify(results), 200

    except Exception as exc:
        log.exception("YouTube search failed")
        # Lua expects a 503 when YouTube cannot be reached.
        return _error("YouTube search is temporarily unavailable", 503)


@app.route("/audio", methods=["GET"])
def audio():
    youtube_url = (request.args.get("url") or "").strip()
    if not youtube_url or not _is_youtube_url(youtube_url):
        return _error("A valid HTTPS YouTube URL is required", 400)

    if FFMPEG_LOCATION is None:
        log.error("FFmpeg is unavailable; install ffmpeg or imageio-ffmpeg")
        return _error("Audio conversion is unavailable on this server", 503)

    # Avoid overloading a small Render instance with parallel conversions.
    if not _AUDIO_SEMAPHORE.acquire(blocking=False):
        return _error("Server is busy; try again shortly", 503)

    try:
        with tempfile.TemporaryDirectory(prefix="deltatune_") as temp_dir:
            output_template = str(Path(temp_dir) / "%(id)s.%(ext)s")
            ydl_options = _base_ydl_options()
            ydl_options.update({
                "skip_download": False,
                "format": "bestaudio/best",
                "outtmpl": output_template,
                "ffmpeg_location": FFMPEG_LOCATION,
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "128",
                }],
                "keepvideo": False,
                "max_filesize": MAX_AUDIO_BYTES,
            })

            try:
                with YoutubeDL(ydl_options) as ydl:
                    info = ydl.extract_info(youtube_url, download=False)
                    if not isinstance(info, dict):
                        return _error("YouTube did not return track information", 503)

                    duration = info.get("duration")
                    try:
                        duration = float(duration) if duration is not None else 0
                    except (TypeError, ValueError, OverflowError):
                        duration = 0

                    if duration > MAX_DURATION:
                        return _error("Track exceeds the 15-minute limit", 413)
                    if info.get("is_live"):
                        return _error("Live streams are not supported", 413)

                    # Download using the already-validated video URL.
                    ydl.download([youtube_url])

            except DownloadError as exc:
                message = str(exc).lower()
                if "max-filesize" in message or "file is larger" in message:
                    return _error("Audio file is too large", 413)
                log.warning("yt-dlp download failed: %s", exc)
                return _error("YouTube could not provide this audio", 503)

            mp3_files = glob.glob(os.path.join(temp_dir, "*.mp3"))
            if not mp3_files:
                log.error("yt-dlp completed without producing an MP3 file")
                return _error("Audio conversion failed", 503)

            audio_path = max(mp3_files, key=os.path.getsize)
            file_size = os.path.getsize(audio_path)
            if file_size < 1000:
                return _error("Downloaded audio is invalid", 503)
            if file_size > MAX_AUDIO_BYTES:
                return _error("Audio file is too large", 413)

            audio_data = Path(audio_path).read_bytes()
            title = str(info.get("title") or "Unknown").replace("\r", " ").replace("\n", " ")
            channel = str(
                info.get("channel") or info.get("uploader") or "YouTube"
            ).replace("\r", " ").replace("\n", " ")

            response = make_response(audio_data, 200)
            response.headers["Content-Type"] = "audio/mpeg"
            response.headers["Content-Length"] = str(len(audio_data))
            # Lua reads these custom headers and URL-decodes the values.
            response.headers["X-Title"] = quote(title[:250], safe="")
            response.headers["X-Channel"] = quote(channel[:150], safe="")
            response.headers["X-Duration"] = str(int(duration or 0))
            response.headers["Cache-Control"] = "no-store"
            return response

    except Exception:
        log.exception("Audio endpoint failed")
        return _error("Audio download failed", 503)
    finally:
        _AUDIO_SEMAPHORE.release()


@app.errorhandler(413)
def request_too_large(_error):
    return _error("Request is too large", 413)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
