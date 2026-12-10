import os
import re
import json
import time
import shutil
import tempfile
import threading
from urllib.parse import quote

import yt_dlp
from flask import Flask, Response, abort, jsonify, request, send_file

app = Flask(__name__)

CACHE = os.path.join(tempfile.gettempdir(), "ytcache")
os.makedirs(CACHE, exist_ok=True)

MAX_SECONDS = int(os.environ.get("MAX_SECONDS", 900))  # skip videos longer than 15 min
MAX_CACHED_TRACKS = 40

_locks = {}
_locks_guard = threading.Lock()

# Optional: YouTube cookies (Netscape format). On Render, upload them as a Secret File
# named cookies.txt. They are copied to /tmp because yt-dlp writes to the cookie file.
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

# yt-dlp uses deno by default. If only node is installed (e.g. Termux), use node.
JS_RUNTIMES = None
if not shutil.which("deno") and shutil.which("node"):
    JS_RUNTIMES = {"node": {}}

# ---------------------------------------------------------------- progress ---
# key -> {"stage": "starting|downloading|converting|done|error", "pct": 0-100}
PROGRESS = {}


def set_progress(key, stage, pct=None):
    cur = PROGRESS.get(key, {})
    PROGRESS[key] = {
        "stage": stage,
        "pct": round(cur.get("pct", 0) if pct is None else pct, 1),
        "t": time.time(),
    }
    if len(PROGRESS) > 200:  # keep the dict small
        for k in sorted(PROGRESS, key=lambda k: PROGRESS[k]["t"])[:100]:
            PROGRESS.pop(k, None)


def make_hooks(key):
    def download_hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            set_progress(key, "downloading", (done / total * 100) if total else 0)
        elif d.get("status") == "finished":
            set_progress(key, "downloading", 100)

    def postprocess_hook(d):
        if d.get("status") == "started":
            set_progress(key, "converting", 100)

    return download_hook, postprocess_hook


# ----------------------------------------------------------------- helpers ---
def _lock_for(key):
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


def is_youtube(url):
    return bool(re.match(r"^https?://([\w-]+\.)?(youtube\.com|youtu\.be)/", url))


def video_id(url):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


def looks_blocked(msg):
    msg = msg.lower()
    return "sign in" in msg or "confirm you" in msg or "not a bot" in msg


def prune_cache():
    files = [os.path.join(CACHE, f) for f in os.listdir(CACHE)]
    files = [f for f in files if os.path.isfile(f)]
    files.sort(key=os.path.getmtime, reverse=True)
    for f in files[MAX_CACHED_TRACKS * 3:]:
        try:
            os.remove(f)
        except OSError:
            pass


def base_opts(key=None):
    """yt-dlp options for the audio download."""
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 2,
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
    """Drop (Official Video), [Lyrics], etc. so the fallback search stays broad."""
    t = re.sub(r"[\(\[].*?[\)\]]", " ", title)
    t = re.sub(r"(?i)\b(official|video|audio|lyrics?|music video|hd|4k)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()[:100]


def pick_entries(entries, seen, limit=12):
    out = []
    for e in entries or []:
        if len(out) >= limit:
            break
        if not e or not e.get("id") or e["id"] in seen:
            continue
        dur = e.get("duration") or 0
        if dur and dur > MAX_SECONDS:
            continue
        seen.add(e["id"])
        out.append(
            {
                "title": e.get("title") or "Unknown",
                "channel": e.get("channel") or e.get("uploader") or "",
                "duration": dur,
                "url": "https://www.youtube.com/watch?v=" + e["id"],
            }
        )
    return out


FLAT = {
    "quiet": True,
    "no_warnings": True,
    "extract_flat": True,
    "skip_download": True,
}


# ------------------------------------------------------------------ routes ---
@app.route("/")
def index():
    return "Sttar YT Music Player server online"


@app.route("/health")
def health():
    return "ok"


@app.route("/progress")
def progress():
    key = request.args.get("id", "")[:40]
    info = PROGRESS.get(key)
    if not info:
        return jsonify({"stage": "unknown", "pct": 0})
    return jsonify({"stage": info["stage"], "pct": info["pct"]})


@app.route("/search")
def search():
    q = request.args.get("q", "").strip()
    if not q or len(q) > 200:
        abort(400)
    try:
        with yt_dlp.YoutubeDL(FLAT) as ydl:
            data = ydl.extract_info("ytsearch10:" + q, download=False)
    except Exception as e:
        print("Search error:", e)
        if looks_blocked(str(e)):
            return Response("blocked", status=503)
        return Response("error", status=500)
    return jsonify(pick_entries((data or {}).get("entries"), set(), 10))


@app.route("/related")
def related():
    url = request.args.get("url", "")
    vid = video_id(url) if is_youtube(url) else None
    if not vid:
        abort(400)
    title = clean_title(request.args.get("title", ""))

    seen = {vid}
    out = []

    # 1) YouTube Mix (radio) built from this video: same style / genre / vibe
    try:
        with yt_dlp.YoutubeDL({**FLAT, "playlistend": 25}) as ydl:
            data = ydl.extract_info(
                f"https://www.youtube.com/watch?v={vid}&list=RD{vid}", download=False
            )
        out = pick_entries((data or {}).get("entries"), seen)
    except Exception as e:
        print("Mix error:", e)
        if looks_blocked(str(e)):
            return Response("blocked", status=503)

    # 2) Fallback: search using the song title
    if len(out) < 3 and title:
        try:
            with yt_dlp.YoutubeDL(FLAT) as ydl:
                data = ydl.extract_info("ytsearch12:" + title, download=False)
            out += pick_entries((data or {}).get("entries"), seen, 12 - len(out))
        except Exception as e:
            print("Related search error:", e)

    return jsonify(out)


@app.route("/audio")
def audio():
    url = request.args.get("url", "")
    vid = video_id(url) if is_youtube(url) else None
    if not vid:
        abort(400)

    canonical = "https://www.youtube.com/watch?v=" + vid
    mp3 = os.path.join(CACHE, vid + ".mp3")
    meta_path = os.path.join(CACHE, vid + ".json")

    with _lock_for(vid):
        if os.path.exists(mp3):
            set_progress(vid, "done", 100)
        else:
            set_progress(vid, "starting", 0)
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
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(canonical, download=True)
            except Exception as e:
                print("Download error:", e)
                set_progress(vid, "error")
                if looks_blocked(str(e)):
                    return Response("blocked", status=503)
                return Response("error", status=500)

            if not info or not os.path.exists(mp3):
                set_progress(vid, "error")
                return Response("too long or unavailable", status=413)

            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "title": info.get("title") or "Unknown",
                        "channel": info.get("channel") or info.get("uploader") or "",
                        "duration": info.get("duration") or 0,
                    },
                    f,
                )
            set_progress(vid, "done", 100)
            prune_cache()

    meta = {}
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception:
        pass

    resp = send_file(mp3, mimetype="audio/mpeg")
    resp.headers["X-Title"] = quote(str(meta.get("title", "")))
    resp.headers["X-Channel"] = quote(str(meta.get("channel", "")))
    resp.headers["X-Duration"] = str(meta.get("duration", 0))
    resp.headers["Access-Control-Expose-Headers"] = "X-Title, X-Channel, X-Duration"
    return resp


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True)
