# Stage 1: dependencias Python
FROM python:3.12-slim AS builder

WORKDIR /app
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


# Stage 2: runtime
FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/mateof/yt-music-player-server"
LABEL org.opencontainers.image.description="YouTube Music API Backend"
LABEL org.opencontainers.image.licenses="GPL-3.0"

ARG VERSION=dev
ENV APP_VERSION=${VERSION} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    DATA_DIR=/app/data \
    USERDATA_DIR=/app/userdata

# FFmpeg (conversión/etiquetas), fpcalc de Chromaprint (reconocer canciones) y Deno (runtime JS
# que yt-dlp necesita para YouTube)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libchromaprint-tools \
    && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY . .

# La app se ejecuta sin privilegios (PUID/PGID, por defecto 1000); ver docker-entrypoint.sh
ENV PUID=1000 PGID=1000 HOME=/tmp
RUN chmod +x /app/docker-entrypoint.sh && mkdir -p /app/data /app/userdata

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD python -c "import httpx; httpx.get('http://localhost:8000/api/health', timeout=5).raise_for_status()" || exit 1

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
