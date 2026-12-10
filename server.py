"""
Sttar YT Music Player - server

Routes used by sttar_yt_music_player.lua
    GET /health                       -> "ok"
    GET /search?q=<text>              -> [{url, title, channel, duration}, ...]
    GET /related?url=<yt>&title=<t>   -> same format, similar songs (autoplay + recommendations)
    GET /audio?url=<yt>               -> mp3 file, song info in the X-Title / X-Channel / X-Duration headers
    GET /video?url=<yt>               -> small .webm file, video only (NEW, used by the VIDEO button)

Status codes the script understands:
    413 song too long (> 15 min) or unavailable
    503 YouTube blocked this server (bot check / rate limit)
    422 (video only) no small webm version of this video

Needs: Python 3.9+, ffmpeg (for mp3), and `pip install -r requirements.txt`
    Render start command:  gunicorn server:app --workers 1 --threads 8 --timeout 180
    Termux / PC:           python server.py        (listens on port 5000)

Optional: put a cookies.txt (exported from a logged-in browser) next to this file, or set the
YT_COOKIES env var to its path. It helps when YouTube blocks the server with a bot check.
"""

import glob
import json
import os
import re
import shutil
import threading
import time
from collections import defaultdict
from urllib.parse import quote

import yt_dlp
from flask import Flask, jsonify, request, send_file

app = Flask(__name__)

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.environ.get("CACHE_DIR", os.path.join(HERE, "cache"))
os.makedirs(CACHE_DIR, exist_ok=True)

MAX_SECONDS = 15 * 60  # longest song / video we will download
MAX_VIDEO_BYTES = 40 * 1024 * 1024  # safety limit for the video file
CACHE_TTL = 45 * 60  # delete cached files after 45 minutes
COOKIES = os.environ.get("YT_COOKIES") or (os.path.join(HERE, "cookies.txt") if os.path.exists(os.path.join(HERE, "cookies.txt")) else None)

# video only, small, webm (VP9/VP8) because Roblox's VideoFrame only plays .webm / .ogv
VIDEO_FORMAT = (
    "bv*[vcodec^=vp9][ext=webm][height<=240]/"
    "bv*[vcodec^=vp9][ext=webm][height<=360]/"
    "bv*[vcodec^=vp8][ext=webm][height<=360]/"
    "bv*[ext=webm][height<=480]"
)

_locks = defaultdict(threading.Lock)


# ------------------------------------------------------------------ helpers
class TooLong(Exception):
    pass


def video_id(url):
    m = (
        re.search(r"[?&]v=([\w-]{11})", url or "")
        or re.search(r"youtu\.be/([\w-]{11})", url or "")
        or re.search(r"/shorts/([\w-]{11})", url or "")
    )
    return m.group(1) if m else None


def find_ffmpeg():
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg  # pip install imageio-ffmpeg (ships its own ffmpeg)

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = find_ffmpeg()


def base_opts(**extra):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "retries": 2,
        "nocheckcertificate": False,
    }
    if COOKIES:
        opts["cookiefile"] = COOKIES
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    opts.update(extra)
    return opts


def is_blocked(err):
    s = str(err).lower()
    return any(
        x in s
        for x in ("sign in to confirm", "not a bot", "http error 429", "too many requests", "http error 403")
    )


def is_unavailable(err):
    s = str(err).lower()
    return any(
        x in s
        for x in (
            "video unavailable",
            "private video",
            "has been removed",
            "not available",
            "age-restricted",
            "members-only",
            "requested format is not available",
        )
    )


def fail(err, unavailable_status=413):
    """Maps an exception to the status codes the Lua script understands."""
    if isinstance(err, TooLong) or (not is_blocked(err) and is_unavailable(err)):
        return "unavailable or too long", unavailable_status
    if is_blocked(err):
        return "YouTube blocked the server", 503
    return "server error: " + str(err)[:150], 500


def entries_to_list(entries, exclude=None):
    out, seen = [], set()
    for e in entries or []:
        if not e:
            continue
        vid = e.get("id") or video_id(e.get("url") or "")
        if not vid or len(vid) != 11 or vid == exclude or vid in seen:
            continue
        dur = e.get("duration")
        if dur is not None and dur > MAX_SECONDS:
            continue
        seen.add(vid)
        out.append(
            {
                "url": "https://www.youtube.com/watch?v=" + vid,
                "title": e.get("title") or "Unknown",
                "channel": e.get("channel") or e.get("uploader") or "",
                "duration": int(dur) if dur else 0,
            }
        )
    return out


def search_list(query, count=12):
    with yt_dlp.YoutubeDL(base_opts(extract_flat=True, skip_download=True)) as ydl:
        info = ydl.extract_info("ytsearch%d:%s" % (count, query), download=False)
    return entries_to_list(info.get("entries"))


def cache_path(vid, ext):
    return os.path.join(CACHE_DIR, "%s.%s" % (vid, ext))


def cleanup_loop():
    while True:
        time.sleep(600)
        try:
            now = time.time()
            for f in glob.glob(os.path.join(CACHE_DIR, "*")):
                if now - os.path.getmtime(f) > CACHE_TTL:
                    os.remove(f)
        except Exception:
            pass


threading.Thread(target=cleanup_loop, daemon=True).start()


# ------------------------------------------------------------------ routes
@app.route("/")
def index():
    return "Sttar YT Music Player server is running"


@app.route("/health")
def health():
    return "ok"


@app.route("/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify([])
    try:
        return jsonify(search_list(q))
    except Exception as e:
        msg, code = fail(e)
        return jsonify({"error": msg}), code


@app.route("/related")
def related():
    url = request.args.get("url") or ""
    title = (request.args.get("title") or "").strip()
    vid = video_id(url)
    items = []
    if vid:
        # YouTube "Mix" for this song = similar songs (same idea as autoplay on YouTube)
        try:
            opts = base_opts(extract_flat=True, skip_download=True, noplaylist=False, playlistend=25)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info("https://www.youtube.com/watch?v=%s&list=RD%s" % (vid, vid), download=False)
            items = entries_to_list(info.get("entries"), exclude=vid)
        except Exception:
            items = []
    if len(items) < 3 and title and title.lower() != "loading...":
        try:
            extra = [t for t in search_list(title, 15) if video_id(t["url"]) != vid]
            have = {t["url"] for t in items}
            items += [t for t in extra if t["url"] not in have]
        except Exception as e:
            if not items:
                msg, code = fail(e)
                return jsonify({"error": msg}), code
    return jsonify(items[:20])


@app.route("/audio")
def audio():
    url = request.args.get("url") or ""
    vid = video_id(url)
    if not vid:
        return jsonify({"error": "bad url"}), 400

    mp3, meta_file = cache_path(vid, "mp3"), cache_path(vid, "json")
    with _locks["a" + vid]:
        if not (os.path.exists(mp3) and os.path.exists(meta_file)):
            try:
                opts = base_opts(
                    format="bestaudio/best",
                    outtmpl=os.path.join(CACHE_DIR, vid + ".%(ext)s"),
                    postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "128"}],
                )
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info("https://www.youtube.com/watch?v=" + vid, download=False)
                    if info.get("is_live") or (info.get("duration") or 0) > MAX_SECONDS:
                        raise TooLong()
                    ydl.process_ie_result(info, download=True)
                with open(meta_file, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "title": info.get("title") or "Unknown",
                            "channel": info.get("channel") or info.get("uploader") or "",
                            "duration": int(info.get("duration") or 0),
                        },
                        f,
                    )
            except Exception as e:
                msg, code = fail(e)
                return jsonify({"error": msg}), code
        if not os.path.exists(mp3):
            return jsonify({"error": "no audio file (is ffmpeg installed?)"}), 500
        with open(meta_file, encoding="utf-8") as f:
            meta = json.load(f)

    resp = send_file(mp3, mimetype="audio/mpeg", conditional=True)
    resp.headers["X-Title"] = quote(meta.get("title", ""))
    resp.headers["X-Channel"] = quote(meta.get("channel", ""))
    resp.headers["X-Duration"] = str(meta.get("duration", 0))
    return resp


# ============================================================================
# /video  (NEW) - paste only this block into your own server.py if you keep it.
# It needs the helpers above: video_id, base_opts, fail, cache_path, _locks, TooLong
# ============================================================================
@app.route("/video")
def video():
    url = request.args.get("url") or ""
    vid = video_id(url)
    if not vid:
        return jsonify({"error": "bad url"}), 400

    webm = cache_path(vid, "webm")
    with _locks["v" + vid]:
        if not os.path.exists(webm):
            try:
                opts = base_opts(
                    format=VIDEO_FORMAT,
                    outtmpl=os.path.join(CACHE_DIR, vid + ".video.%(ext)s"),
                    max_filesize=MAX_VIDEO_BYTES,
                )
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info("https://www.youtube.com/watch?v=" + vid, download=False)
                    if info.get("is_live") or (info.get("duration") or 0) > MAX_SECONDS:
                        raise TooLong()
                    done = ydl.process_ie_result(info, download=True)
                path = None
                for d in (done or {}).get("requested_downloads") or []:
                    if d.get("filepath") and os.path.exists(d["filepath"]):
                        path = d["filepath"]
                if not path:
                    found = glob.glob(os.path.join(CACHE_DIR, vid + ".video.*"))
                    path = found[0] if found else None
                if not path or not path.endswith(".webm"):
                    return jsonify({"error": "no webm version"}), 422
                os.replace(path, webm)
            except Exception as e:
                msg, code = fail(e, unavailable_status=422)
                return jsonify({"error": msg}), code

    return send_file(webm, mimetype="video/webm", conditional=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
