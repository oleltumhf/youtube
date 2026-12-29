# MOVIE MAX music server: yt-dlp + ffmpeg + YouTube proof-of-origin helper in one image.
# The base image already holds the helper (/app) and Deno, which yt-dlp needs to read YouTube.
FROM docker.io/brainicism/bgutil-ytdlp-pot-provider:2.0.2-deno

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv ffmpeg ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir "aiohttp>=3.10,<4" "yt-dlp[default]" "bgutil-ytdlp-pot-provider==2.0.2"

WORKDIR /srv
COPY server.py start.sh setup.html ./

# Hosts mount volumes as root, so the service runs as root inside its own container.
ENV PATH=/opt/venv/bin:$PATH DATA_DIR=/data PORT=8080 PYTHONUNBUFFERED=1
RUN mkdir -p /data
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "-g", "--"]
CMD ["sh", "/srv/start.sh"]
