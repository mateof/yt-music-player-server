"""Actividad de yt-dlp (v1.3.7): progreso, motivo de los fallos y diagnóstico por canción."""

import pytest

ADMIN = {"X-API-Key": "admin-token"}
VID = "abcdefghijk"


class FakeYDL:
    """Imita a yt_dlp.YoutubeDL: llama a los hooks de progreso o lanza el error indicado."""

    error: str | None = None

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        if FakeYDL.error:
            raise Exception(FakeYDL.error)
        info = {"id": VID, "title": "Canción de prueba", "ext": "m4a", "url": "https://rr1.googlevideo.com/x?sig=SECRETO",
                "acodec": "mp4a.40.2", "abr": 129.5, "filesize": 3000, "duration": 200}
        for hook in self.opts.get("progress_hooks", []):
            hook({"status": "downloading", "downloaded_bytes": 1000, "total_bytes": 3000, "speed": 500.0, "eta": 4,
                  "info_dict": info})
            hook({"status": "finished", "downloaded_bytes": 3000, "total_bytes": 3000, "info_dict": info})
        if download:
            import os

            folder = os.path.dirname(self.opts["outtmpl"])
            with open(os.path.join(folder, f"{VID}.m4a"), "wb") as f:
                f.write(b"x" * 3000)
        return info


@pytest.fixture
def env(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    from services import activity, downloader

    FakeYDL.error = None
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)
    activity.reset_state()
    return client, activity, downloader


@pytest.mark.parametrize("message,code", [
    ("ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies", "bot"),
    ("ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate", "age"),
    ("ERROR: [youtube] abc: Video unavailable", "unavailable"),
    ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access", "private"),
    ("ERROR: [youtube] abc: The uploader has not made this video available in your country", "region"),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "forbidden"),
    ("ERROR: [youtube] abc: Requested format is not available", "format"),
    ("HTTP Error 429: Too Many Requests", "ratelimit"),
    ("algo raro", "other"),
])
def test_classify(env, message, code):
    _, activity, _ = env
    assert activity.classify(message) == code


def test_download_records_progress_and_success(env):
    client, activity, downloader = env
    from config import CACHE_DIR

    seen = []
    original = activity.progress_hook

    def spy(op):
        hook = original(op)

        def wrapped(d):
            hook(d)
            seen.append((op.phase, op.downloaded, op.total, op.speed))

        return wrapped

    activity.progress_hook = spy
    try:
        path = downloader.download_audio_to(VID, CACHE_DIR)
    finally:
        activity.progress_hook = original
    assert path.exists()
    assert seen[0] == ("downloading", 1000, 3000, 500.0)
    assert seen[1][0] == "processing"

    snap = client.get("/api/admin/activity", headers=ADMIN).json()
    assert snap["active"] == []
    op = snap["recent"][0]
    assert op["kind"] == "download" and op["status"] == "done" and op["videoId"] == VID
    assert op["title"] == "Canción de prueba" and op["downloaded"] == 3000 and op["detail"] == "m4a"
    assert snap["counters"]["ok"] == 1


def test_extract_failure_is_classified_and_redacted(env):
    client, activity, downloader = env
    FakeYDL.error = "ERROR: [youtube] abc: Sign in to confirm you're not a bot https://x.com/a?sig=SECRETO"
    with pytest.raises(Exception, match="not a bot"):
        downloader.get_audio_stream_url(VID)

    body = client.get(f"/api/activity/{VID}", headers=ADMIN).json()
    failure = body["lastFailure"]
    assert failure["reason"] == "bot" and failure["kind"] == "extract"
    assert "SECRETO" not in failure["error"] and not failure["error"].startswith("ERROR")
    snap = client.get("/api/admin/activity", headers=ADMIN).json()
    assert snap["recent"][0]["status"] == "failed" and snap["counters"]["failed"] == 1 and snap["failures"] == 1


def test_check_endpoint_clears_failure_when_it_works(env):
    client, activity, downloader = env
    FakeYDL.error = "Video unavailable"
    r = client.post(f"/api/activity/{VID}/check", headers=ADMIN).json()
    assert r == {"ok": False, "videoId": VID, "reason": "unavailable", "error": "Video unavailable"}

    FakeYDL.error = None
    r = client.post(f"/api/activity/{VID}/check", headers=ADMIN).json()
    assert r["ok"] is True and r["title"] == "Canción de prueba"
    assert client.get(f"/api/activity/{VID}", headers=ADMIN).json()["lastFailure"] is None
    # La URL buscada queda en memoria: no se registra otra extracción
    downloader.get_audio_stream_url(VID)
    assert len(client.get("/api/admin/activity", headers=ADMIN).json()["recent"]) == 2


def test_stream_502_includes_reason(env, monkeypatch):
    client, activity, downloader = env
    from routers import stream

    async def no_proxy(video_id, range_header):
        raise RuntimeError("proxy rechazado")

    monkeypatch.setattr(stream, "_open_upstream", no_proxy)
    FakeYDL.error = "ERROR: [youtube] abc: Sign in to confirm your age"
    r = client.get(f"/api/stream/{VID}", headers=ADMIN)
    assert r.status_code == 502
    assert r.json()["detail"]["reason"] == "age"


def test_activity_admin_only_and_feature(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    assert "activity" in client.get("/api/health").json()["features"]
    assert client.get("/api/admin/activity").status_code == 401
