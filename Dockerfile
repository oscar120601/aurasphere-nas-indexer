FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DOCKER_NAS_ROOT=/nas \
    PORT=8765

# Install ffmpeg (only used for video thumbnails when no sidecar poster.jpg exists)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

# Pillow (fast in-process JPEG/HEIC/PNG thumbnails) + cryptography (AES-256-GCM encrypted sync)
RUN pip install --no-cache-dir pillow cryptography

WORKDIR /app
COPY fast_exif.py indexer_engine.py web_server.py /app/

EXPOSE 8765

# umask 0000 ensures sync files written by Docker remain readable/writable over SMB from your headset
CMD ["sh", "-c", "umask 0000 && exec python3 -u /app/web_server.py --bind 0.0.0.0 --port 8765 --no-browser"]
