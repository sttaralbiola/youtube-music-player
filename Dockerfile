FROM python:3.12-slim

# ffmpeg: convert audio to mp3
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# deno: JS runtime that yt-dlp needs for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py .

CMD gunicorn server:app --bind 0.0.0.0:${PORT:-5000} --workers 1 --threads 4 --timeout 300
