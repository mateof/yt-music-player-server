import json


def test_health_public_and_token_required(app_env):
    client, _ = app_env("secreto")
    r = client.get("/api/health")
    assert r.status_code == 200 and r.json()["auth_required"] is True
    assert client.get("/api/local/playlists").status_code == 401
    assert client.get("/api/local/playlists", headers={"X-API-Key": "secreto"}).status_code == 200
    # 1.4.23: el token de verdad ya no vale en la URL de la API (solo en rutas de medios)
    assert client.get("/api/local/playlists?api_key=secreto").status_code == 401
    assert client.get("/api/local/playlists", headers={"X-API-Key": "secreto"}).status_code == 200
    assert client.get("/api/local/playlists?api_key=malo").status_code == 401


def test_open_api_without_token(app_env):
    client, _ = app_env("")
    assert client.get("/api/health").json()["auth_required"] is False
    assert client.get("/api/local/playlists").status_code == 200


def test_local_traversal_blocked(app_env):
    client, data = app_env("")
    (data / "pl").mkdir(parents=True)
    for url in ("/api/local/playlist/%2e%2e", "/api/local/download/%2e%2e/main.py",
                "/api/local/stream/pl/%2e%2e"):
        assert client.get(url).status_code in (400, 404), url
    assert client.delete("/api/local/playlist/%2e%2e").status_code in (400, 404)
    assert client.delete("/api/local/playlist/_cache").status_code == 404


def test_local_listing_hides_internal_and_unicode_download(app_env):
    client, data = app_env("")
    (data / "_cache").mkdir(parents=True)
    pl = data / "Mi lista"
    pl.mkdir()
    (pl / "曲 – uno.mp3").write_bytes(b"ID3" + b"\0" * 100)
    names = [p["name"] for p in client.get("/api/local/playlists").json()["playlists"]]
    assert names == ["Mi lista"]
    r = client.get("/api/local/download/Mi lista/曲 – uno.mp3")
    assert r.status_code == 200 and "filename*=UTF-8''" in r.headers["content-disposition"]
    r = client.get("/api/local/stream/Mi lista/曲 – uno.mp3", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and len(r.content) == 10


def test_zip_streaming(app_env):
    import io
    import zipfile

    client, data = app_env("")
    pl = data / "z"
    pl.mkdir(parents=True)
    (pl / "a.mp3").write_bytes(b"a" * 3000)
    (pl / "b.m4a").write_bytes(b"b" * 5000)
    r = client.get("/api/local/download-zip/z")
    assert r.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(zf.namelist()) == ["a.mp3", "b.m4a"]
    assert zf.read("b.m4a") == b"b" * 5000


def test_auth_status_without_cookie(app_env):
    client, data = app_env("")
    userdata = data.parent / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    (userdata / "browser.json").write_text(json.dumps({"accept": "*/*"}))
    assert client.get("/api/auth/status").json()["authenticated"] is False
    assert client.get("/api/library/playlists").status_code == 401


def test_cache_settings_roundtrip(app_env):
    client, _ = app_env("")
    r = client.post("/api/cache/settings", json={"retention_days": 5, "enabled": True, "max_size_mb": 100})
    assert r.json()["settings"] == {"retention_days": 5, "enabled": True, "max_size_mb": 100}
    assert client.get("/api/cache/stats").json()["settings"]["max_size_mb"] == 100


def test_jobs_endpoints(app_env, monkeypatch):
    client, data = app_env("")
    from services import jobs

    calls = []

    def fake_mp3(video_id):
        import tempfile

        from services.downloader import TMP_DIR

        TMP_DIR.mkdir(parents=True, exist_ok=True)
        d = tempfile.mkdtemp(dir=TMP_DIR)
        p = f"{d}/{video_id}.mp3"
        open(p, "wb").write(b"x")
        calls.append(video_id)
        return p, f"[Live] Canción {video_id}.mp3"

    monkeypatch.setattr(jobs, "download_track", fake_mp3)
    body = {"playlist_name": "Test", "tracks": [{"videoId": "aaaaaaaaaaa", "title": "A"},
                                                 {"videoId": "bbbbbbbbbbb", "title": "B"},
                                                 {"videoId": "aaaaaaaaaaa", "title": "A"}]}
    r = client.post("/api/library/download-playlist", json=body)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    jobs._executor.submit(lambda: None).result(timeout=10)
    job = client.get(f"/api/jobs/{job_id}").json()
    assert job["status"] == "completed" and job["success"] == 2 and job["total"] == 2

    # Segunda vez: todo se salta por el manifiesto (aunque el nombre tenga corchetes)
    r = client.post("/api/library/download-playlist", json=body)
    jobs._executor.submit(lambda: None).result(timeout=10)
    job = client.get(f"/api/jobs/{r.json()['job_id']}").json()
    assert job["skipped"] == 2 and sorted(calls) == ["aaaaaaaaaaa", "bbbbbbbbbbb"]  # en paralelo: el orden varía
    assert len(client.get("/api/jobs").json()["jobs"]) == 2
    tracks = client.get("/api/local/playlist/Test").json()["tracks"]
    assert {t["videoId"] for t in tracks} == {"aaaaaaaaaaa", "bbbbbbbbbbb"}
