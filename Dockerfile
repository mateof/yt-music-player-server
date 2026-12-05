# Stage 1: ffmpeg mínimo compilado a medida (solo audio, carátulas y Chromaprint).
# El ffmpeg de Debian arrastra ~170 MB (comprimidos) de códecs de vídeo, aceleración por
# hardware, X11, etc. que la app no usa; este pesa unos pocos MB. Se cachea entre builds.
FROM python:3.12-slim AS ffmpeg

ARG FFMPEG_VERSION=7.1.1
ARG CHROMAPRINT_VERSION=1.5.1

# LAME y zlib se enlazan en estático: sin el enlace .so de desarrollo el linker usa el .a
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential nasm pkg-config cmake curl xz-utils \
       ca-certificates libmp3lame-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/* \
    && find /usr/lib \( -name 'libmp3lame.so' -o -name 'libz.so' \) -delete

WORKDIR /src
# Chromaprint (huellas para reconocer canciones) como librería estática con KissFFT
RUN curl -fsSL "https://github.com/acoustid/chromaprint/releases/download/v${CHROMAPRINT_VERSION}/chromaprint-${CHROMAPRINT_VERSION}.tar.gz" | tar xz \
    && cmake -S "chromaprint-${CHROMAPRINT_VERSION}" -B chromaprint-build -DCMAKE_BUILD_TYPE=Release \
       -DBUILD_SHARED_LIBS=OFF -DBUILD_TOOLS=OFF -DBUILD_TESTS=OFF -DFFT_LIB=kissfft \
       -DCMAKE_INSTALL_PREFIX=/opt/deps -DCMAKE_INSTALL_LIBDIR=lib \
    && cmake --build chromaprint-build -j"$(nproc)" \
    && cmake --install chromaprint-build

# Componentes: lo que usan yt-dlp (MP3 320, recorte SponsorBlock, miniatura webp->jpg
# recortada, metadatos, carátula incrustada), el reconocimiento (webm/ogg/mp4 -> wav ->
# Chromaprint) y lavfi para la prueba de humo de la CI. Sin red: yt-dlp descarga él mismo.
RUN curl -fsSL "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" | tar xJ \
    && cd "ffmpeg-${FFMPEG_VERSION}" \
    && PKG_CONFIG_PATH=/opt/deps/lib/pkgconfig ./configure \
       --prefix=/opt/ffmpeg --pkg-config-flags=--static \
       --extra-cflags=-I/opt/deps/include --extra-ldflags=-L/opt/deps/lib \
       --extra-libs="-Wl,-Bstatic -lstdc++ -Wl,-Bdynamic -lm -lpthread" \
       --disable-debug --disable-doc --disable-ffplay --disable-shared --enable-static \
       --disable-autodetect --disable-network --disable-everything \
       --enable-zlib --enable-libmp3lame --enable-chromaprint \
       --enable-protocol=file,pipe \
       --enable-indev=lavfi \
       --enable-demuxer=mov,matroska,mp3,ogg,wav,flac,aac,image2,image_jpeg_pipe,image_png_pipe,image_webp_pipe,mjpeg,ffmetadata,concat \
       --enable-muxer=mp3,mp4,ipod,mov,matroska,webm,ogg,opus,oga,wav,flac,adts,image2,mjpeg,ffmetadata,chromaprint,null \
       --enable-decoder=aac,aac_latm,mp3,mp3float,opus,vorbis,flac,alac,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8,mjpeg,png,webp,bmp \
       --enable-encoder=libmp3lame,aac,flac,pcm_s16le,mjpeg,png \
       --enable-parser=aac,aac_latm,mpegaudio,opus,vorbis,flac,mjpeg,png,webp,h264,hevc,vp8,vp9,av1 \
       --enable-bsf=aac_adtstoasc,mjpeg2jpeg,null \
       --enable-filter=aresample,aformat,anull,atrim,asetpts,concat,crop,scale,format,null,copy,volume,loudnorm,ebur128,trim,setpts,setsar,sine,anullsrc,color \
    && make -j"$(nproc)" \
    && make install \
    && strip /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe \
    && /opt/ffmpeg/bin/ffmpeg -hide_banner -muxers | grep -q chromaprint \
    && ldd /opt/ffmpeg/bin/ffmpeg \
    && ls -lh /opt/ffmpeg/bin


# Stage 2: dependencias Python
FROM python:3.12-slim AS builder

WORKDIR /app
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


# Stage 3: runtime
FROM python:3.12-slim AS runtime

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

# ffmpeg/ffprobe mínimos (conversión, etiquetas y huellas Chromaprint) y Deno (runtime JS
# que yt-dlp necesita para YouTube)
COPY --from=ffmpeg /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/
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
# X-Forwarded-For solo se cree si viene del proxy inverso. Por defecto, ninguno: pon aquí la IP exacta
# de tu proxy tal como la ve el contenedor (ver deploy/README.md). Nunca rangos enteros: con Docker,
# lo que llega de Internet puede aparecer con la IP de la red de Docker y se podría falsear la IP.
ENV FORWARDED_ALLOW_IPS="127.0.0.1,::1"
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-server-header"]
