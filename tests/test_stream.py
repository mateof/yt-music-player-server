"""Streaming: si YouTube rechaza el proxy, el audio se sirve mientras se descarga."""

import os
import shutil
import threading
import time

import pytest

ADMIN = {"X-API-Key": "admin-token"}
VID = "abcdefghijk"


@pytest.fixture
def stream_env(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    from routers import stream
    from services import downloader

    async def no_proxy(video_id, range_header):
        raise RuntimeError("proxy rechazado")

    monkeypatch.setattr(stream, "_open_upstream", no_proxy)
    monkeypatch.setattr(stream, "_TAIL_POLL", 0.02)
    return client, stream, downloader


def _slow_downloader(downloader, chunks, delay, started: threading.Event, ext="m4a"):
    """Imita a yt-dlp: escribe <id>.<ext>.part poco a poco, renombra y mueve al destino."""

    def fake(video_id, dest_dir):
        temp_dir = downloader._tmp_dir()
        with downloader._active_lock:
            downloader._active_downloads[video_id] = temp_dir
        try:
            part = os.path.join(temp_dir, f"{video_id}.{ext}.part")
            for i, chunk in enumerate(chunks):
                with open(part, "ab") as f:
                    f.write(chunk)
                if i == 0:
                    started.set()
                time.sleep(delay)
            final = os.path.join(temp_dir, f"{video_id}.{ext}")
            os.replace(part, final)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"{video_id}.{ext}"
            shutil.move(final, dest)
            return dest
        finally:
            with downloader._active_lock:
                downloader._active_downloads.pop(video_id, None)
            shutil.rmtree(temp_dir, ignore_errors=True)

    return fake


def test_plan_b_streams_while_downloading(stream_env, monkeypatch):
    client, stream, downloader = stream_env
    chunks = [bytes([i]) * 300_000 for i in range(5)]
    started = threading.Event()
    monkeypatch.setattr(stream, "download_audio_to", _slow_downloader(downloader, chunks, 0.15, started))

    # (TestClient acumula la respuesta entera, así que aquí solo se comprueba el contenido)
    r = client.get(f"/api/stream/{VID}", headers=ADMIN)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/mp4")
    assert "content-length" not in r.headers
    assert r.content == b"".join(chunks)

    # Al acabar queda en caché y se sirve con Range
    r = client.get(f"/api/stream/{VID}", headers={**ADMIN, "Range": "bytes=10-19"})
    assert r.status_code == 206
    assert r.content == chunks[0][10:20]


def test_plan_b_seek_waits_for_full_download(stream_env, monkeypatch):
    client, stream, downloader = stream_env
    chunks = [b"a" * 1000, b"b" * 1000]
    started = threading.Event()
    monkeypatch.setattr(stream, "download_audio_to", _slow_downloader(downloader, chunks, 0.05, started))

    r = client.get(f"/api/stream/{VID}", headers={**ADMIN, "Range": "bytes=1500-1509"})
    assert r.status_code == 206
    assert r.content == b"b" * 10


def test_plan_b_download_failure_returns_502(stream_env, monkeypatch):
    client, stream, _ = stream_env

    def broken(video_id, dest_dir):
        raise RuntimeError("yt-dlp falló")

    monkeypatch.setattr(stream, "download_audio_to", broken)
    r = client.get(f"/api/stream/{VID}", headers=ADMIN)
    assert r.status_code == 502


def test_tail_yields_before_download_finishes(stream_env, monkeypatch):
    """El generador entrega audio mientras la descarga sigue en marcha."""
    import asyncio

    _, stream, downloader = stream_env
    from services import cache

    chunks = [bytes([i]) * 100_000 for i in range(6)]
    started = threading.Event()
    fake = _slow_downloader(downloader, chunks, 0.2, started)
    finished = threading.Event()

    def run():
        cache.ensure_cached(VID, fake)
        finished.set()

    threading.Thread(target=run, daemon=True).start()
    assert started.wait(5)

    async def consume():
        got, before_end = [], 0
        async for chunk in stream._tail_download(VID):
            got.append(chunk)
            if not finished.is_set():
                before_end += len(chunk)
        return b"".join(got), before_end

    body, before_end = asyncio.run(consume())
    assert body == b"".join(chunks)
    assert before_end >= len(chunks[0])  # se sirvió audio antes de terminar la descarga
