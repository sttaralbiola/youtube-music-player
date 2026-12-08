import os
import hashlib
import tempfile

import yt_dlp
from flask import Flask, request, send_file, abort

app = Flask(__name__)

CACHE = os.path.join(tempfile.gettempdir(), "ytcache")
os.makedirs(CACHE, exist_ok=True)

MAX_SECONDS = 900  # skip videos longer than 15 minutes


@app.route("/audio")
def audio():
    url = request.args.get("url", "")
    if "youtube.com" not in url and "youtu.be" not in url:
        abort(400)

    key = hashlib.md5(url.encode()).hexdigest()
    path = os.path.join(CACHE, key + ".mp3")

    if not os.path.exists(path):
        opts = {
            "format": "bestaudio/best",
            "outtmpl": os.path.join(CACHE, key + ".%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "match_filter": yt_dlp.utils.match_filter_func(f"duration < {MAX_SECONDS}"),
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "128",
                }
            ],
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
        except Exception as e:
            print("Download error:", e)
            abort(500)

    if not os.path.exists(path):
        abort(404)  # filtered out (too long) or failed

    return send_file(path, mimetype="audio/mpeg")


@app.route("/health")
def health():
    return "ok"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
