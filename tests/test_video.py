"""Vídeo (1.4.9): verlo mientras suena el audio y descargas en vídeo."""

import tempfile

ADMIN = {"X-API-Key": "admin-token"}
VID = "kJQP7kiw5Fk"


def _client(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    return app_env(ADMIN["X-API-Key"])


def test_pick_video_prefers_h264_up_to_720():
    from services.downloader import _pick_video

    formats = [
        {"format_id": "a", "url": "u", "vcodec": "none", "acodec": "mp4a", "ext": "m4a"},
        {"format_id": "1080", "url": "u", "vcodec": "avc1.64", "acodec": "none", "height": 1080, "ext": "mp4"},
        {"format_id": "720vp9", "url": "u", "vcodec": "vp9", "acodec": "none", "height": 720, "ext": "webm", "tbr": 900},
        {"format_id": "720", "url": "u", "vcodec": "avc1.4d", "acodec": "none", "height": 720, "ext": "mp4", "tbr": 500},
        {"format_id": "18", "url": "u", "vcodec": "avc1", "acodec": "mp4a", "height": 360, "ext": "mp4"},
    ]
    assert _pick_video(formats, 720)["format_id"] == "720"
    assert _pick_video([f for f in formats if f["format_id"] != "720"], 720)["format_id"] == "720vp9"
    assert _pick_video([formats[0]], 720) is None


def test_video_info_and_static_covers(app_env, monkeypatch):
    client, _ = _client(app_env, monkeypatch)
    from routers import stream

    infos = {VID: {"url": "u", "width": 1280, "height": 720}, "FXovf5dsRTw": {"url": "u", "width": 720, "height": 720}}
    monkeypatch.setattr(stream, "get_video_stream_url", lambda v: infos.get(v))
    assert client.get(f"/api/video/{VID}/info", headers=ADMIN).json() == {"hasVideo": True, "width": 1280, "height": 720}
    # Canción sin videoclip: «vídeo» cuadrado con la carátula
    assert client.get("/api/video/FXovf5dsRTw/info", headers=ADMIN).json() == {"hasVideo": False}
    assert client.get("/api/video/aaaaaaaaaaa/info", headers=ADMIN).json() == {"hasVideo": False}
    assert client.get("/api/video/aaaaaaaaaaa", headers=ADMIN).status_code == 404


def test_video_falls_back_to_disk(app_env, monkeypatch):
    """Si YouTube no deja reenviar el vídeo, se descarga a data/_video y se sirve con Range."""
    client, data = _client(app_env, monkeypatch)
    from routers import stream
    from services import video_cache

    monkeypatch.setattr(stream, "get_video_stream_url", lambda v: {
        "url": "https://example.invalid/v", "httpHeaders": {}, "contentType": "video/mp4", "availableAt": 0})

    async def refuse(*a, **k):
        raise OSError("sin red")

    monkeypatch.setattr(stream._http, "send", refuse)
    calls = []

    def fake_download(video_id, dest_dir):
        calls.append(video_id)
        dest_dir.mkdir(parents=True, exist_ok=True)
        p = dest_dir / f"{video_id}.mp4"
        p.write_bytes(b"0123456789")
        return p

    monkeypatch.setattr("services.downloader.download_video_to", fake_download)
    r = client.get(f"/api/video/{VID}", headers={**ADMIN, "Range": "bytes=2-5"})
    assert r.status_code == 206 and r.content == b"2345"
    # La segunda vez se sirve lo descargado
    assert client.get(f"/api/video/{VID}", headers=ADMIN).content == b"0123456789"
    assert calls == [VID]
    assert (data / "_video" / f"{VID}.mp4").exists()
    assert video_cache.cleanup(max_age_s=-1) == 1
    # Es una carpeta interna: no aparece como playlist local
    assert all(p["name"] != "_video" for p in client.get("/api/local/playlists", headers=ADMIN).json()["playlists"])


def test_media_token_works_for_video(app_env, monkeypatch):
    client, _ = _client(app_env, monkeypatch)
    from routers import stream

    monkeypatch.setattr(stream, "get_video_stream_url", lambda v: None)
    token = client.post("/api/me/media-token", headers=ADMIN).json()["token"]
    assert client.get(f"/api/video/{VID}?api_key={token}").status_code == 404  # pasa la autenticación
    assert client.get(f"/api/video/{VID}").status_code == 401


def test_download_playlist_and_schedule_as_video(app_env, monkeypatch):
    client, data = _client(app_env, monkeypatch)
    from services import jobs, schedules

    seen = []

    def fake(video_id, sponsorblock=None, media="audio", **kw):
        from services.downloader import TMP_DIR

        seen.append(media)
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        d = tempfile.mkdtemp(dir=TMP_DIR)
        ext = ".mp4" if media == "video" else ".mp3"
        p = f"{d}/{video_id}{ext}"
        open(p, "wb").write(b"x")
        return p, f"{video_id}{ext}"

    monkeypatch.setattr(jobs, "download_track", fake)
    r = client.post("/api/library/download-playlist", headers=ADMIN, json={
        "playlist_name": "Vids", "media": "video", "tracks": [{"videoId": VID, "title": "Despacito"}]})
    jobs._executor.submit(lambda: None).result(timeout=10)
    job = client.get(f"/api/jobs/{r.json()['job_id']}", headers=ADMIN).json()
    assert job["status"] == "completed" and job["media"] == "video" and seen == ["video"]
    assert (data / "Vids" / f"{VID}.mp4").exists()
    tracks = client.get("/api/local/playlist/Vids", headers=ADMIN).json()["tracks"]
    assert tracks[0]["extension"] == ".mp4"
    r = client.get(f"/api/local/stream/Vids/{VID}.mp4", headers=ADMIN)
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"

    # Programación de un podcast en vídeo
    monkeypatch.setattr(schedules, "_pending_tracks", lambda s: [jobs.Track("ccccccccccc", "C")])
    s = client.post("/api/schedules", headers=ADMIN, json={"type": "podcast", "source_id": "MPSP1", "name": "Pod",
                                                          "media": "video"}).json()
    assert s["media"] == "video"
    assert client.patch(f"/api/schedules/{s['id']}", headers=ADMIN, json={"media": "audio"}).json()["media"] == "audio"
    client.patch(f"/api/schedules/{s['id']}", headers=ADMIN, json={"media": "video"})
    run = client.post(f"/api/schedules/{s['id']}/run", headers=ADMIN).json()
    jobs._executor.submit(lambda: None).result(timeout=10)
    assert client.get(f"/api/jobs/{run['job_id']}", headers=ADMIN).json()["media"] == "video"
    assert client.post("/api/schedules", headers=ADMIN, json={"type": "podcast", "source_id": "x", "name": "y",
                                                             "media": "gif"}).status_code == 422
    # Por defecto, solo audio
    plain = client.post("/api/schedules", headers=ADMIN, json={"type": "playlist", "source_id": "PL1", "name": "P"})
    assert plain.json()["media"] == "audio"


def test_single_download_as_video(app_env, monkeypatch):
    client, _ = _client(app_env, monkeypatch)
    from routers import stream

    def fake(video_id, media="audio", **kw):
        from services.downloader import TMP_DIR

        TMP_DIR.mkdir(parents=True, exist_ok=True)
        d = tempfile.mkdtemp(dir=TMP_DIR)
        p = f"{d}/{video_id}.mp4"
        open(p, "wb").write(media.encode())
        return p, "Luis Fonsi - Despacito.mp4"

    monkeypatch.setattr(stream, "download_track", fake)
    r = client.get(f"/api/download/{VID}?media=video", headers=ADMIN)
    assert r.status_code == 200 and r.content == b"video" and r.headers["content-type"] == "video/mp4"
    assert "Despacito.mp4" in r.headers["content-disposition"]
    assert client.get(f"/api/download/{VID}?media=gif", headers=ADMIN).status_code == 422


def test_video_height_setting(app_env, monkeypatch):
    client, _ = _client(app_env, monkeypatch)
    from services.downloader import resolve_video_height

    assert client.get("/api/settings/server", headers=ADMIN).json()["download_video_height"] == 720
    assert client.put("/api/settings/server", headers=ADMIN, json={"download_video_height": 1080}).status_code == 200
    assert resolve_video_height() == 1080
    assert client.put("/api/settings/server", headers=ADMIN, json={"download_video_height": 999}).status_code == 400


def test_schedules_column_added_to_old_database(app_env, monkeypatch):
    """Bases de datos anteriores a 1.4.9: la columna `media` se añade al abrirlas."""
    import sqlite3

    client, data = _client(app_env, monkeypatch)
    import config
    import db

    db.close_conn()
    path = config.USERDATA_DIR / "app.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    for suffix in ("-wal", "-shm"):
        (config.USERDATA_DIR / f"app.db{suffix}").unlink(missing_ok=True)
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE schedules (id TEXT PRIMARY KEY, type TEXT NOT NULL, source_id TEXT NOT NULL, "
                "name TEXT NOT NULL, interval_hours INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, "
                "max_episodes INTEGER NOT NULL DEFAULT 5, owner TEXT, last_run TEXT, last_job_id TEXT, last_result TEXT)")
    old.execute("INSERT INTO schedules(id, type, source_id, name, interval_hours) VALUES('s1','playlist','PL','P',24)")
    old.commit()
    old.close()
    from services import schedules

    assert schedules.list_schedules()[0]["media"] == "audio"
