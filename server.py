import functools
import glob
import json
import os
import re
import shutil
import tempfile
import threading
import time
from urllib.parse import quote

import yt_dlp
from flask import Flask, Response, abort, jsonify, request, send_file

app = Flask(__name__)

CACHE = os.path.join(tempfile.gettempdir(), "ytcache")
os.makedirs(CACHE, exist_ok=True)

MAX_SECONDS = int(os.environ.get("MAX_SECONDS", 900))
MAX_CACHED_TRACKS = max(1, int(os.environ.get("MAX_CACHED_TRACKS", 40)))

# How many songs may download/convert at the same time. Every download runs
# yt-dlp + node + ffmpeg, which is too heavy to run in parallel on small hosts
# (Render free = 512 MB RAM, shared CPU) - that was the cause of the crashes.
# Extra requests now wait in line instead of killing the server.
MAX_CONCURRENT_DOWNLOADS = max(1, int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", 1)))
# search / related lookups are lighter, but still limited
MAX_CONCURRENT_LOOKUPS = max(1, int(os.environ.get("MAX_CONCURRENT_LOOKUPS", 3)))
# how long a request may wait in line before giving up (seconds)
QUEUE_TIMEOUT = int(os.environ.get("QUEUE_TIMEOUT", 240))

DOWNLOAD_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_DOWNLOADS)
LOOKUP_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_LOOKUPS)

# Final cached files only (e.g. dQw4w9WgXcQ.mp3). Skips yt-dlp temp files such
# as <id>.temp.mp3 that are still being written by ffmpeg.
TRACK_FILE_RE = re.compile(r"^[A-Za-z0-9_-]{11}\.mp3$")

_locks = {}
_locks_guard = threading.Lock()
_active_downloads = set()
_progress_guard = threading.Lock()

# Optional YouTube cookies (Netscape format). On Render, provide cookies.txt
# as a Secret File or set COOKIES_FILE to its path.
COOKIES_COPY = os.path.join(tempfile.gettempdir(), "yt_cookies.txt")
_here = os.path.dirname(os.path.abspath(__file__))
for _p in (
    os.environ.get("COOKIES_FILE", ""),
    "/etc/secrets/cookies.txt",
    os.path.join(_here, "cookies.txt"),
):
    if _p and os.path.exists(_p):
        try:
            shutil.copyfile(_p, COOKIES_COPY)
            print("Using cookies from", _p)
        except OSError as e:
            print("Can't read cookies:", e)
        break

# Use Node as the JavaScript runtime when Deno is not installed.
JS_RUNTIMES = None
if not shutil.which("deno") and shutil.which("node"):
    JS_RUNTIMES = {"node": {}}

# key -> {"stage": str, "pct": float, "t": float}
PROGRESS = {}


def set_progress(key, stage, pct=None):
    with _progress_guard:
        cur = PROGRESS.get(key, {})
        PROGRESS[key] = {
            "stage": stage,
            "pct": round(cur.get("pct", 0) if pct is None else pct, 1),
            "t": time.time(),
        }
        if len(PROGRESS) > 200:
            oldest = sorted(PROGRESS, key=lambda k: PROGRESS[k]["t"])[:100]
            for old_key in oldest:
                PROGRESS.pop(old_key, None)


def make_hooks(key):
    def download_hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            pct = (done / total * 100) if total else 0
            set_progress(key, "downloading", pct)
        elif d.get("status") == "finished":
            set_progress(key, "downloading", 100)

    def postprocess_hook(d):
        if d.get("status") == "started":
            set_progress(key, "converting", 100)

    return download_hook, postprocess_hook


def _lock_for(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def _mark_active(key, active):
    with _locks_guard:
        if active:
            _active_downloads.add(key)
        else:
            _active_downloads.discard(key)


def limit_lookups(fn):
    """Limit how many search/related requests run at once."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if not LOOKUP_SLOTS.acquire(timeout=20):
            return Response("busy, retry", status=429)
        try:
            return fn(*args, **kwargs)
        finally:
            LOOKUP_SLOTS.release()

    return wrapper


def is_youtube(url):
    return bool(re.match(r"^https?://([\w-]+\.)?(youtube\.com|youtu\.be)/", url, re.I))


def video_id(url):
    match = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})(?:[^A-Za-z0-9_-]|$)", url)
    return match.group(1) if match else None


def looks_blocked(msg):
    msg = str(msg).lower()
    return "sign in" in msg or "confirm you" in msg or "not a bot" in msg


def _remove_video_files(vid):
    # Only call while holding this video's lock and after marking it inactive.
    for path in glob.glob(os.path.join(CACHE, vid + ".*")):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def prune_cache(protected_ids=None):
    """Prune completed tracks only; never delete another download's temp/.part files."""
    protected_ids = set(protected_ids or ())
    try:
        audio_files = [
            os.path.join(CACHE, name)
            for name in os.listdir(CACHE)
            if TRACK_FILE_RE.match(name) and os.path.isfile(os.path.join(CACHE, name))
        ]
    except OSError:
        return

    def mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return 0

    audio_files.sort(key=mtime, reverse=True)
    keep_ids = {os.path.basename(path)[:-4] for path in audio_files[:MAX_CACHED_TRACKS]}

    cutoff = None
    if len(audio_files) >= MAX_CACHED_TRACKS:
        cutoff = mtime(audio_files[MAX_CACHED_TRACKS - 1])

    for mp3 in audio_files[MAX_CACHED_TRACKS:]:
        vid = os.path.basename(mp3)[:-4]
        if vid in keep_ids or vid in protected_ids:
            continue
        # Take this video's lock and re-check before removing anything. This
        # avoids racing a request that has just started using the old cache.
        with _lock_for(vid):
            with _locks_guard:
                is_active = vid in _active_downloads
            if is_active or not os.path.exists(mp3):
                continue
            if cutoff is not None and mtime(mp3) >= cutoff:
                continue
            _remove_video_files(vid)


def base_opts(key=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 25,
        "retries": 3,
        "fragment_retries": 3,
        "match_filter": yt_dlp.utils.match_filter_func(f"duration < {MAX_SECONDS}"),
    }
    if key:
        dl_hook, pp_hook = make_hooks(key)
        opts["progress_hooks"] = [dl_hook]
        opts["postprocessor_hooks"] = [pp_hook]
    if os.path.exists(COOKIES_COPY):
        opts["cookiefile"] = COOKIES_COPY
    if JS_RUNTIMES:
        opts["js_runtimes"] = JS_RUNTIMES
    return opts


def clean_title(title):
    title = re.sub(r"[\(\[].*?[\)\]]", " ", title or "")
    title = re.sub(r"(?i)\b(official|video|audio|lyrics?|music video|hd|4k)\b", " ", title)
    return re.sub(r"\s+", " ", title).strip()[:100]


def pick_entries(entries, seen, limit=12):
    out = []
    for entry in entries or []:
        if len(out) >= limit:
            break
        if not entry or not entry.get("id") or entry["id"] in seen:
            continue
        duration = entry.get("duration") or 0
        if duration and duration > MAX_SECONDS:
            continue
        seen.add(entry["id"])
        out.append(
            {
                "title": entry.get("title") or "Unknown",
                "channel": entry.get("channel") or entry.get("uploader") or "",
                "duration": duration,
                "url": "https://www.youtube.com/watch?v=" + entry["id"],
            }
        )
    return out


FLAT = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": True,
    "skip_download": True,
    "noplaylist": True,
    "socket_timeout": 20,
    "retries": 2,
}
if JS_RUNTIMES:
    FLAT["js_runtimes"] = JS_RUNTIMES
if os.path.exists(COOKIES_COPY):
    FLAT["cookiefile"] = COOKIES_COPY


@app.route("/")
def index():
    return "Sttar YT Music Player server online"


@app.route("/health")
def health():
    return "ok"


@app.route("/progress")
def progress():
    key = request.args.get("id", "")[:40]
    with _progress_guard:
        info = PROGRESS.get(key)
        if not info:
            return jsonify({"stage": "unknown", "pct": 0})
        return jsonify({"stage": info["stage"], "pct": info["pct"]})


@app.route("/search")
@limit_lookups
def search():
    query = request.args.get("q", "").strip()
    if not query or len(query) > 200:
        abort(400)
    try:
        with yt_dlp.YoutubeDL(FLAT) as ydl:
            data = ydl.extract_info("ytsearch10:" + query, download=False)
    except Exception as exc:
        print("Search error:", exc)
        if looks_blocked(exc):
            return Response("blocked", status=503)
        return Response("error", status=500)
    return jsonify(pick_entries((data or {}).get("entries"), set(), 10))


@app.route("/related")
@limit_lookups
def related():
    url = request.args.get("url", "")
    vid = video_id(url) if is_youtube(url) else None
    if not vid:
        abort(400)

    title = clean_title(request.args.get("title", ""))
    seen = {vid}
    results = []

    # Try YouTube Mix first.
    try:
        with yt_dlp.YoutubeDL({**FLAT, "playlistend": 25, "noplaylist": False}) as ydl:
            data = ydl.extract_info(
                f"https://www.youtube.com/watch?v={vid}&list=RD{vid}",
                download=False,
            )
        results = pick_entries((data or {}).get("entries"), seen)
    except Exception as exc:
        print("Mix error:", exc)
        if looks_blocked(exc):
            return Response("blocked", status=503)

    # Fallback search when Mix returns too few tracks.
    if len(results) < 3 and title:
        try:
            with yt_dlp.YoutubeDL(FLAT) as ydl:
                data = ydl.extract_info("ytsearch12:" + title, download=False)
            results += pick_entries((data or {}).get("entries"), seen, 12 - len(results))
        except Exception as exc:
            print("Related search error:", exc)

    return jsonify(results)


@app.route("/audio")
def audio():
    url = request.args.get("url", "")
    vid = video_id(url) if is_youtube(url) else None
    if not vid:
        abort(400)

    canonical = "https://www.youtube.com/watch?v=" + vid
    mp3 = os.path.join(CACHE, vid + ".mp3")
    meta_path = os.path.join(CACHE, vid + ".json")

    should_prune = False
    metadata = {}
    audio_file = None
    # Per-video lock: two requests for the SAME song share one download.
    with _lock_for(vid):
        # Ignore empty/corrupt cache entries instead of repeatedly serving them.
        if os.path.isfile(mp3) and os.path.getsize(mp3) > 1024:
            set_progress(vid, "done", 100)
            try:
                os.utime(mp3, None)  # LRU: recently requested tracks stay cached
            except OSError:
                pass
        else:
            try:
                if os.path.exists(mp3):
                    os.remove(mp3)
            except OSError:
                pass

            # Shown as "Starting download..." in the player while waiting in line.
            set_progress(vid, "starting", 0)

            # Global limit: only MAX_CONCURRENT_DOWNLOADS songs download at once.
            # Different songs wait here for their turn instead of overloading
            # the server (this is what used to crash it).
            if not DOWNLOAD_SLOTS.acquire(timeout=QUEUE_TIMEOUT):
                set_progress(vid, "error")
                return Response("server busy, retry", status=429)

            opts = base_opts(vid)
            opts.update(
                {
                    "format": "bestaudio/best",
                    "outtmpl": os.path.join(CACHE, vid + ".%(ext)s"),
                    "postprocessors": [
                        {
                            "key": "FFmpegExtractAudio",
                            "preferredcodec": "mp3",
                            "preferredquality": "128",
                        }
                    ],
                }
            )

            info = None
            error = None
            _mark_active(vid, True)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(canonical, download=True)
            except Exception as exc:
                error = exc
            finally:
                _mark_active(vid, False)
                DOWNLOAD_SLOTS.release()  # always free the slot for the next song

            if error is not None:
                print("Download error:", error)
                set_progress(vid, "error")
                _remove_video_files(vid)
                if looks_blocked(error):
                    return Response("blocked", status=503)
                return Response("error", status=500)

            if not info or not os.path.isfile(mp3) or os.path.getsize(mp3) <= 1024:
                set_progress(vid, "error")
                _remove_video_files(vid)
                return Response("too long or unavailable", status=413)

            metadata = {
                "title": info.get("title") or "Unknown",
                "channel": info.get("channel") or info.get("uploader") or "",
                "duration": info.get("duration") or 0,
            }
            temp_meta = meta_path + ".tmp"
            try:
                with open(temp_meta, "w", encoding="utf-8") as file:
                    json.dump(metadata, file)
                os.replace(temp_meta, meta_path)
            except OSError as exc:
                print("Metadata cache error:", exc)
                try:
                    if os.path.exists(temp_meta):
                        os.remove(temp_meta)
                except OSError:
                    pass

            set_progress(vid, "done", 100)
            should_prune = True

        try:
            with open(meta_path, encoding="utf-8") as file:
                metadata = json.load(file)
        except (OSError, ValueError):
            metadata = {}

        # Open while holding this track's lock so an LRU prune cannot remove
        # the file between the existence check and opening the response.
        try:
            audio_file = open(mp3, "rb")
        except OSError:
            return Response("audio cache unavailable; retry", status=503)

    if should_prune:
        # Prune in the background so it never delays (or blocks) the response.
        threading.Thread(
            target=prune_cache,
            kwargs={"protected_ids": {vid}},
            daemon=True,
        ).start()

    response = send_file(
        audio_file,
        mimetype="audio/mpeg",
        as_attachment=False,
        conditional=False,
    )
    response.call_on_close(audio_file.close)
    response.headers["X-Title"] = quote(str(metadata.get("title", "")), safe="")
    response.headers["X-Channel"] = quote(str(metadata.get("channel", "")), safe="")
    response.headers["X-Duration"] = str(metadata.get("duration", 0))
    response.headers["Access-Control-Expose-Headers"] = "X-Title, X-Channel, X-Duration"
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True)
