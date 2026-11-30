"""Formato de descarga configurable y descargas en paralelo (1.4.3)."""

import tempfile
import threading
import time

ADMIN = {"X-API-Key": "admin-token-0123456789abcdef"}


def test_resolve_format_defaults_and_bitrates():
    from services.downloader import resolve_format

    assert resolve_format("mp3", 192) == ("mp3", 192)
    assert resolve_format("mp3", 999) == ("mp3", 320)
    assert resolve_format("aac", None) == ("aac", 192)
    assert resolve_format("m4a", 320) == ("m4a", None)
    assert resolve_format("opus", 128) == ("opus", None)
    assert resolve_format("flac", 320) == ("mp3", 320)


def test_server_settings_validation(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env(ADMIN["X-API-Key"])
    s = client.get("/api/settings/server", headers=ADMIN).json()
    assert (s["download_format"], s["download_bitrate"], s["parallel_downloads"]) == ("mp3", 320, 2)
    r = client.put("/api/settings/server", json={"download_format": "aac", "download_bitrate": 128}, headers=ADMIN)
    assert r.status_code == 200 and (r.json()["download_format"], r.json()["download_bitrate"]) == ("aac", 128)
    # Cambiar a un formato sin bitrate lo quita; volver a mp3 sin bitrate usa el de por defecto
    assert client.put("/api/settings/server", json={"download_format": "m4a"}, headers=ADMIN).json()["download_bitrate"] is None
    assert client.put("/api/settings/server", json={"download_format": "mp3"}, headers=ADMIN).json()["download_bitrate"] == 320
    assert client.put("/api/settings/server", json={"download_format": "flac"}, headers=ADMIN).status_code == 400
    assert client.put("/api/settings/server", json={"download_bitrate": 100}, headers=ADMIN).status_code == 400
    assert client.put("/api/settings/server", json={"parallel_downloads": 7}, headers=ADMIN).json()["parallel_downloads"] == 4


def test_jobs_download_in_parallel(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, data = app_env(ADMIN["X-API-Key"])
    from services import jobs

    client.put("/api/settings/server", json={"parallel_downloads": 3}, headers=ADMIN)
    active, peak, lock = [0], [0], threading.Lock()

    def fake(video_id, sponsorblock=None, **kw):
        from services.downloader import TMP_DIR

        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.3)
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        d = tempfile.mkdtemp(dir=TMP_DIR)
        p = f"{d}/{video_id}.m4a"
        open(p, "wb").write(b"x")
        with lock:
            active[0] -= 1
        return p, "Misma canción.m4a"  # mismo nombre: no deben pisarse

    monkeypatch.setattr(jobs, "download_track", fake)
    tracks = [{"videoId": f"vid{i:08d}", "title": f"T{i}"} for i in range(6)]
    r = client.post("/api/library/download-playlist", json={"playlist_name": "Par", "tracks": tracks}, headers=ADMIN)
    jobs._executor.submit(lambda: None).result(timeout=30)
    job = client.get(f"/api/jobs/{r.json()['job_id']}", headers=ADMIN).json()
    assert job["status"] == "completed" and job["success"] == 6 and job["done"] == 6
    assert peak[0] == 3
    files = sorted(p.name for p in (data / "Par").iterdir() if p.suffix == ".m4a")
    assert len(files) == 6 and len(set(files)) == 6
    assert len(jobs.load_manifest(data / "Par")) == 6
