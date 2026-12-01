import hashlib
import shutil
import subprocess

import pytest

ADMIN = {"X-API-Key": "admin-token"}


@pytest.fixture
def client(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, data = app_env("admin-token")
    return c, data


def test_me_and_multiuser(client):
    c, _ = client
    me = c.get("/api/me", headers=ADMIN).json()
    assert me["name"] == "admin" and me["is_admin"] and me["auth_mode"] == "token"

    r = c.post("/api/users", json={"name": "ana"}, headers=ADMIN)
    assert r.status_code == 201
    token = r.json()["token"]
    ana = {"X-API-Key": token}
    assert c.get("/api/me", headers=ana).json()["name"] == "ana"
    # no admin
    assert c.get("/api/users", headers=ana).status_code == 403
    assert c.post("/api/schedules", json={"type": "playlist", "source_id": "x", "name": "x"},
                  headers=ana).status_code == 403
    # datos separados por usuario (el contextvar llega a los endpoints síncronos)
    c.put("/api/me/positions/aaaaaaaaaaa", json={"position": 42, "duration": 100}, headers=ana)
    assert c.get("/api/me/positions", headers=ana).json()["positions"]["aaaaaaaaaaa"]["position"] == 42
    assert c.get("/api/me/positions", headers=ADMIN).json()["positions"] == {}
    # regenerar token invalida el anterior
    uid = r.json()["user"]["id"]
    new = c.post(f"/api/users/{uid}/token", headers=ADMIN).json()["token"]
    assert c.get("/api/me", headers=ana).status_code == 401
    assert c.get("/api/me", headers={"X-API-Key": new}).status_code == 200
    assert c.delete(f"/api/users/{uid}", headers=ADMIN).json()["success"]
    assert c.get("/api/me", headers={"X-API-Key": new}).status_code == 401


def test_users_require_api_token(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env("")
    assert c.get("/api/me").json()["auth_mode"] == "open"
    r = c.post("/api/users", json={"name": "ana"})
    assert r.status_code == 400 and "API_TOKEN" in r.json()["detail"]


def test_history_and_state(client):
    c, _ = client
    for i in range(3):
        c.post("/api/me/history", json={"videoId": f"vid{i:08d}", "title": f"T{i}", "artist": "A"}, headers=ADMIN)
    # duplicado inmediato ignorado
    c.post("/api/me/history", json={"videoId": "vid00000002", "title": "T2", "artist": "A"}, headers=ADMIN)
    h = c.get("/api/me/history?limit=2", headers=ADMIN).json()
    assert h["total"] == 3 and [i["title"] for i in h["items"]] == ["T2", "T1"]
    assert c.put("/api/me/state", json={"state": {"queue": [1, 2], "index": 1}}, headers=ADMIN).json()["success"]
    assert c.get("/api/me/state", headers=ADMIN).json()["state"] == {"queue": [1, 2], "index": 1}
    big = {"state": {"x": "a" * 300_000}}
    assert c.put("/api/me/state", json=big, headers=ADMIN).status_code == 413
    c.delete("/api/me/history", headers=ADMIN)
    assert c.get("/api/me/history", headers=ADMIN).json()["total"] == 0


def test_notifications_never_return_secret(client):
    c, _ = client
    r = c.put("/api/settings/notifications", json={"ntfy_topic": "t", "telegram_bot_token": "123:secret",
                                                    "telegram_chat_id": "42"}, headers=ADMIN)
    body = r.json()
    assert "telegram_bot_token" not in body and body["telegram_configured"] is True
    assert "secret" not in c.get("/api/settings/notifications", headers=ADMIN).text


def test_schedules_crud_and_run(client, monkeypatch):
    c, data = client
    from services import jobs, schedules

    monkeypatch.setattr(schedules, "_pending_tracks", lambda s: [jobs.Track("ccccccccccc", "C")])

    def fake_mp3(video_id, sponsorblock=None, **kw):
        import tempfile

        from services.downloader import TMP_DIR

        TMP_DIR.mkdir(parents=True, exist_ok=True)
        d = tempfile.mkdtemp(dir=TMP_DIR)
        p = f"{d}/{video_id}.mp3"
        open(p, "wb").write(b"x")
        return p, f"{video_id}.mp3"

    monkeypatch.setattr(jobs, "download_track", fake_mp3)
    monkeypatch.setattr(jobs, "_store_loudness", lambda v: None)
    r = c.post("/api/schedules", json={"type": "podcast", "source_id": "MPSP1", "name": "Pod",
                                       "interval_hours": 12}, headers=ADMIN)
    assert r.status_code == 201
    sid = r.json()["id"]
    assert c.patch(f"/api/schedules/{sid}", json={"interval_hours": 6}, headers=ADMIN).json()["interval_hours"] == 6
    run = c.post(f"/api/schedules/{sid}/run", headers=ADMIN).json()
    jobs._executor.submit(lambda: None).result(timeout=10)
    job = c.get(f"/api/jobs/{run['job_id']}", headers=ADMIN).json()
    assert job["status"] == "completed" and job["source"] == {"type": "schedule", "schedule_id": sid}
    assert job["user"] == "admin"
    s = c.get("/api/schedules", headers=ADMIN).json()["schedules"][0]
    assert s["last_job_id"] == run["job_id"] and s["last_result"].startswith("completed")
    assert c.delete(f"/api/schedules/{sid}", headers=ADMIN).json()["success"]


def test_jobs_persist_and_resume(client, monkeypatch):
    c, data = client
    import db
    from services import jobs

    # Simula un job que quedó "running" antes de reiniciar
    job = jobs.Job(id="resume12345", type="download", playlist_name="R", folder=str(data / "R"),
                   status="running", total=1, user="admin")
    jobs._tracks[job.id] = [jobs.Track("ddddddddddd", "D")]
    jobs._persist(job)
    jobs.reset_state()
    calls = []

    def fake_mp3(video_id, sponsorblock=None, **kw):
        import tempfile

        from services.downloader import TMP_DIR

        TMP_DIR.mkdir(parents=True, exist_ok=True)
        d = tempfile.mkdtemp(dir=TMP_DIR)
        p = f"{d}/{video_id}.mp3"
        open(p, "wb").write(b"x")
        calls.append(video_id)
        return p, f"{video_id}.mp3"

    monkeypatch.setattr(jobs, "download_track", fake_mp3)
    monkeypatch.setattr(jobs, "_store_loudness", lambda v: None)
    assert jobs.resume_pending() == 1
    jobs._executor.submit(lambda: None).result(timeout=10)
    assert calls == ["ddddddddddd"]
    assert c.get("/api/jobs/resume12345", headers=ADMIN).json()["status"] == "completed"
    assert db.query_one("SELECT 1 FROM jobs WHERE id='resume12345'") is not None


def test_cookie_expiry_detection(client, monkeypatch):
    c, _ = client
    import json

    import config
    from services import auth, notify

    config.AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.AUTH_FILE.write_text(json.dumps({"cookie": "SAPISID=x", "authorization": "x"}))

    class FakeYT:
        def get_library_playlists(self, limit=1):
            raise Exception("Server returned HTTP 401: Unauthorized")

    sent = []
    monkeypatch.setattr(auth, "get_authenticated_ytmusic", lambda user=None: FakeYT())
    monkeypatch.setattr(notify, "send_event", lambda *a: sent.append(a))
    status = c.post("/api/auth/check", headers=ADMIN).json()
    assert status["expired"] is True and status["last_check"]
    assert sent and sent[0][0] == "cookies_expired"
    # sólo se notifica en la transición
    c.post("/api/auth/check", headers=ADMIN)
    assert len(sent) == 1


def _make_mp3(path, title, artist, album, with_cover=True):
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-q:a", "9",
         "-metadata", f"title={title}", "-metadata", f"artist={artist}", "-metadata", f"album={album}",
         str(path)],
        check=True,
    )
    if with_cover:
        from mutagen.id3 import APIC, ID3

        tags = ID3(path)
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=b"\xff\xd8\xff\xe0fakejpeg"))
        tags.save(path)


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg no disponible")


@needs_ffmpeg
def test_local_tags_and_cover(client):
    c, data = client
    pl = data / "Lista"
    pl.mkdir(parents=True)
    _make_mp3(pl / "x.mp3", "Canción Ñ", "Artista", "Disco")
    detail = c.get("/api/local/playlist/Lista", headers=ADMIN).json()
    t = detail["tracks"][0]
    assert (t["title"], t["artist"], t["album"], t["hasCover"]) == ("Canción Ñ", "Artista", "Disco", True)
    assert t["durationSeconds"] and t["durationSeconds"] > 0.5
    lists = c.get("/api/local/playlists", headers=ADMIN).json()["playlists"]
    assert lists[0]["cover"] == "/api/local/cover/Lista/x.mp3"
    r = c.get("/api/local/cover/Lista/x.mp3?api_key=admin-token")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"


@needs_ffmpeg
def test_subsonic(client):
    c, data = client
    pl = data / "Favoritas"
    pl.mkdir(parents=True)
    _make_mp3(pl / "a.mp3", "Uno", "Grupo", "Álbum 1")
    _make_mp3(pl / "b.mp3", "Dos", "Grupo", "Álbum 1", with_cover=False)

    info = c.get("/api/subsonic/info", headers=ADMIN).json()
    pwd = info["password"]
    assert info["username"] == "admin" and pwd

    salt = "abc123"
    tok = hashlib.md5((pwd + salt).encode()).hexdigest()
    base = {"u": "admin", "t": tok, "s": salt, "v": "1.16.1", "c": "test", "f": "json"}

    def call(method, **extra):
        return c.get(f"/rest/{method}", params={**base, **extra}).json()["subsonic-response"]

    assert call("ping")["status"] == "ok"
    bad = c.get("/rest/ping", params={**base, "t": "0" * 32}).json()["subsonic-response"]
    assert bad["status"] == "failed" and bad["error"]["code"] == 40
    plain = c.get("/rest/ping.view", params={"u": "admin", "p": "enc:" + pwd.encode().hex(), "f": "json"}).json()
    assert plain["subsonic-response"]["status"] == "ok"
    assert c.get("/rest/ping", params={"apiKey": "admin-token", "f": "json"}).json()["subsonic-response"]["status"] == "ok"

    artists = call("getArtists")["artists"]["index"]
    assert artists[0]["artist"][0]["name"] == "Grupo"
    albums = call("getAlbumList2", type="alphabeticalByName")["albumList2"]["album"]
    assert albums[0]["name"] == "Álbum 1" and albums[0]["songCount"] == 2
    album = call("getAlbum", id=albums[0]["id"])["album"]
    assert [s["title"] for s in album["song"]] == ["Uno", "Dos"]
    song_id = album["song"][0]["id"]
    playlists = call("getPlaylists")["playlists"]["playlist"]
    assert playlists[0]["name"] == "Favoritas"
    assert len(call("search3", query="dos")["searchResult3"]["song"]) == 1
    r = c.get("/rest/stream", params={**base, "id": song_id}, headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and len(r.content) == 10
    assert c.get("/rest/getCoverArt", params={**base, "id": song_id}).headers["content-type"] == "image/jpeg"
    assert call("scrobble", id=song_id)["status"] == "ok"
    hist = c.get("/api/me/history", headers=ADMIN).json()
    assert hist["items"][0]["title"] == "Uno"
    # XML por defecto
    xml = c.get("/rest/ping", params={k: v for k, v in base.items() if k != "f"}).text
    assert xml.startswith("<?xml") and 'status="ok"' in xml
    # regenerar contraseña invalida la anterior
    c.post("/api/subsonic/password", headers=ADMIN)
    assert call("ping")["status"] == "failed"


def test_logout_can_be_undone(client, monkeypatch):
    c, _ = client
    import json

    import config
    from services import auth

    config.AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.AUTH_FILE.write_text(json.dumps({"cookie": "SAPISID=x"}))
    monkeypatch.setattr(auth, "check_credentials", lambda user=None: True)
    assert c.post("/api/auth/logout", headers=ADMIN).json()["success"]
    status = c.get("/api/auth/status", headers=ADMIN).json()
    assert status["authenticated"] is False and status["can_restore"] is True
    assert c.post("/api/auth/restore", headers=ADMIN).json()["success"]
    assert config.AUTH_FILE.exists()
    assert c.get("/api/auth/status", headers=ADMIN).json()["can_restore"] is False
    assert c.post("/api/auth/restore", headers=ADMIN).status_code == 400


def test_subsonic_youtube_playlists(client, monkeypatch):
    c, _ = client
    import httpx

    from routers import subsonic
    from services import youtube_music as ytm

    subsonic._yt_lists.clear()
    song = {"videoId": "abcdefghijk", "title": "Canción YT", "artist": "Grupo YT", "album": {"name": "Disco", "id": "x"},
            "durationSeconds": 200, "thumbnail": "https://lh3.googleusercontent.com/foo=w60-h60-l90-rj"}
    monkeypatch.setattr(ytm, "get_library_playlists", lambda limit=500: [
        {"playlistId": "PL1", "title": "Mi lista", "thumbnail": "https://i.ytimg.com/vi/x/hq.jpg", "trackCount": 1},
        {"playlistId": "LM", "title": "Liked", "thumbnail": None, "trackCount": 9},
    ])
    monkeypatch.setattr(ytm, "get_playlist", lambda pid, limit=5000: {"playlistId": pid, "title": "Mi lista", "tracks": [song]})
    base = {"apiKey": "admin-token", "f": "json"}

    def call(method, **extra):
        return c.get(f"/rest/{method}", params={**base, **extra}).json()["subsonic-response"]

    lists = call("getPlaylists")["playlists"]["playlist"]
    assert [p["name"] for p in lists] == ["Me gusta", "Mi lista"]
    assert lists[1]["id"] == "ytpl-PL1" and lists[1]["songCount"] == 1
    pl = call("getPlaylist", id="ytpl-PL1")["playlist"]
    entry = pl["entry"][0]
    assert entry["id"] == "yt-abcdefghijk" and entry["album"] == "Disco" and entry["duration"] == 200
    assert call("getMusicDirectory", id="1")["directory"]["child"][-1]["id"] == "ytpl-PL1"
    assert call("getMusicDirectory", id="ytpl-PL1")["directory"]["child"][0]["title"] == "Canción YT"
    assert call("getSong", id="yt-abcdefghijk")["song"]["artist"] == "Grupo YT"

    asked = []

    from contextlib import contextmanager

    @contextmanager
    def fake_stream(method, url):
        asked.append(url)
        yield httpx.Response(200, content=b"img", headers={"content-type": "image/jpeg"}, request=httpx.Request("GET", url))

    monkeypatch.setattr(subsonic._cover_http, "stream", fake_stream)
    r = c.get("/rest/getCoverArt", params={**base, "id": "yt-abcdefghijk"})
    assert r.status_code == 200 and r.content == b"img" and asked[-1].endswith("=w544-h544-l90-rj")
    assert c.get("/rest/getCoverArt", params={**base, "id": "ytpl-PL1"}).content == b"img"

    from fastapi.responses import Response as FResponse

    import routers.stream as stream_mod

    async def fake_stream(video_id, request, compat=None):
        assert compat == "m4a"  # los clientes Subsonic esperan m4a
        return FResponse(content=video_id.encode(), media_type="audio/mp4")

    monkeypatch.setattr(stream_mod, "stream_audio", fake_stream)
    assert c.get("/rest/stream.view", params={**base, "id": "yt-abcdefghijk"}).content == b"abcdefghijk"

    assert call("scrobble", id="yt-abcdefghijk")["status"] == "ok"
    hist = c.get("/api/me/history", headers=ADMIN).json()["items"][0]
    assert (hist["title"], hist["videoId"] if "videoId" in hist else hist.get("video_id")) == ("Canción YT", "abcdefghijk")

    # Sin YouTube Music conectado: solo las carpetas descargadas
    subsonic._yt_lists.clear()

    def no_auth(limit=500):
        raise ytm.AuthRequiredError("x")

    monkeypatch.setattr(ytm, "get_library_playlists", no_auth)
    assert call("getPlaylists")["playlists"]["playlist"] == []


def test_subsonic_podcasts(client, monkeypatch):
    c, _ = client
    from routers import subsonic
    from services import youtube_music as ytm
    from services.users import current_user

    subsonic._pod_lists.clear()
    subsonic._pod_details.clear()
    monkeypatch.setattr(ytm, "get_library_podcasts_list", lambda limit=100: [
        {"podcastId": "MPSPPod1", "title": "Mi podcast", "author": "Autora", "thumbnail": "https://i.ytimg.com/a.jpg"}])
    monkeypatch.setattr(ytm, "get_library_channels_list", lambda limit=100: [
        {"channelId": "UCcanal00000000000000000", "title": "Mi canal", "thumbnail": None}])
    seen_users = []

    def details(pid, all_episodes=False):
        assert all_episodes  # Subsonic no pagina: pide la lista completa
        seen_users.append(current_user().id)
        n = 1 if pid.startswith("MPSP") else 2
        return {"podcastId": pid, "title": "Mi podcast" if n == 1 else "Mi canal", "description": "desc",
                "thumbnail": "https://i.ytimg.com/b.jpg",
                "episodes": [{"videoId": f"ep{n}aaaaaaaa", "title": f"Episodio {n}", "artist": "", "durationSeconds": 3600,
                              "date": "Jan 15, 2024" if n == 1 else "Mar 2, 2024", "thumbnail": None}]}

    monkeypatch.setattr(ytm, "get_podcast_details", details)
    from services import episode_meta

    episode_meta._mem.clear()

    class FakeYT:
        def get_song(self, vid):
            if vid == "ep1aaaaaaaa":
                return {"microformat": {"microformatDataRenderer": {"publishDate": "2026-11-25T09:00:16-08:00"}},
                        "videoDetails": {"lengthSeconds": "4617", "viewCount": "97653"}}
            raise RuntimeError("sin datos")

    monkeypatch.setattr(ytm, "_get_ytmusic", lambda require_auth=False: FakeYT())
    base = {"apiKey": "admin-token", "f": "json"}

    def call(method, **extra):
        return c.get(f"/rest/{method}", params={**base, **extra}).json()["subsonic-response"]

    chans = call("getPodcasts")["podcasts"]["channel"]
    assert [ch["title"] for ch in chans] == ["Mi canal", "Mi podcast"]
    ep = chans[1]["episode"][0]
    assert "null" not in c.get("/rest/getPodcasts", params=base).text  # opcionales omitidos, no null
    # fecha y duración exactas de get_song (guardadas en la base de datos)
    assert ep["streamId"] == "yt-ep1aaaaaaaa" and ep["status"] == "completed" and ep["publishDate"] == "2026-11-25T17:00:16Z"
    assert ep["artist"] == "Mi podcast" and ep["duration"] == 4617 and ep["year"] == 2026
    import db

    assert db.get_setting("ep1aaaaaaaa", scope="episode_meta")["seconds"] == 4617
    # sin datos de get_song: se usa la fecha de la lista si la hay
    assert chans[0]["episode"][0]["publishDate"] == "2024-03-02T00:00:00Z"
    assert set(seen_users) == {"admin"}  # el usuario llega a los hilos paralelos
    assert "episode" not in call("getPodcasts", includeEpisodes="false")["podcasts"]["channel"][0]
    one = call("getPodcasts", id="ytpod-MPSPPod1")["podcasts"]["channel"]
    assert len(one) == 1 and one[0]["episode"][0]["title"] == "Episodio 1"
    newest = call("getNewestPodcasts", count=5)["newestPodcasts"]["episode"]
    assert [e["title"] for e in newest] == ["Episodio 1", "Episodio 2"]  # 2026 antes que 2024
    assert call("getPodcastEpisode", id="yt-ep2aaaaaaaa")["podcastEpisode"]["title"] == "Episodio 2"
    root = call("getMusicDirectory", id="1")["directory"]["child"]
    assert root[-1]["id"] == "ytpods"
    shows = call("getMusicDirectory", id="ytpods")["directory"]["child"]
    assert [s["id"] for s in shows] == ["ytpod-UCcanal00000000000000000", "ytpod-MPSPPod1"]
    assert call("getMusicDirectory", id="ytpod-MPSPPod1")["directory"]["child"][0]["id"] == "yt-ep1aaaaaaaa"
    import routers.stream as stream_mod

    pre = []
    monkeypatch.setattr(stream_mod, "prefetch", lambda vid: pre.append(vid))
    assert call("downloadPodcastEpisode", id="yt-ep1aaaaaaaa")["status"] == "ok" and pre == ["ep1aaaaaaaa"]
    assert call("createPodcastChannel", url="x")["status"] == "failed"
    assert call("refreshPodcasts")["status"] == "ok"


def test_subsonic_duration_text():
    from routers.subsonic import _duration_seconds as d

    assert d({"durationSeconds": 12, "duration": "1 hr"}) == 12
    assert d({"duration": "1 hr 16 min"}) == 4560 and d({"duration": "1:02:03"}) == 3723 and d({"duration": None}) == 0


def test_subsonic_channel_uses_its_podcast(monkeypatch):
    from routers import subsonic
    from services import youtube_music as ytm

    subsonic._pod_details.clear()

    def details(pid, all_episodes=False):
        assert all_episodes  # Subsonic no pagina: pide la lista completa
        if pid.startswith("UC"):
            return {"title": "Canal", "description": "", "type": "channel", "podcasts": ["MPSPfull"],
                    "episodes": [{"videoId": "a0000000000", "title": "Último"}]}
        return {"title": "Podcast", "description": "Descripción del programa", "type": "podcast",
                "episodes": [{"videoId": f"a{i:010d}", "title": f"E{i}", "description": "d"} for i in range(3)]}

    monkeypatch.setattr(ytm, "get_podcast_details", details)
    show = subsonic._yt_show("UCcanal")
    assert show["title"] == "Canal" and show["description"] == "Descripción del programa"
    assert len(show["episodes"]) == 3


def test_channel_all_episodes_uses_episodes_tab(app_env, monkeypatch):
    """Con all_episodes, un canal trae la pestaña «Episodios» completa y un podcast, sin límite."""
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    app_env("admin-token")
    from services import youtube_music as ytm

    def ep(i):
        return {"videoId": f"vid{i:08d}", "title": f"Ep {i}", "duration": "10:00", "thumbnails": []}

    class FakeYT:
        limits = []

        def get_channel(self, cid):
            return {"title": "Canal", "episodes": {"results": [ep(i) for i in range(10)], "params": "P"}}

        def get_channel_episodes(self, cid, params):
            assert params == "P"
            return [ep(i) for i in range(180)]

        def get_podcast(self, pid, limit=100):
            FakeYT.limits.append(limit)
            return {"title": "Pod", "episodes": [ep(i) for i in range(limit or 500)]}

    monkeypatch.setattr(ytm, "_get_ytmusic", lambda *a, **k: FakeYT())
    assert len(ytm.get_podcast_details("UCcanal")["episodes"]) == 10
    assert len(ytm.get_podcast_details("UCcanal", all_episodes=True)["episodes"]) == 180
    assert len(ytm.get_podcast_details("MPSPpod", all_episodes=True)["episodes"]) == 500
    assert len(ytm.get_podcast_details("MPSPpod")["episodes"]) == 100
    assert FakeYT.limits == [None, 100]


def test_channel_merges_its_podcasts_and_pages(app_env, monkeypatch):
    """Un canal suma los episodios de sus podcasts (la pestaña se queda en ~180) y la web pagina."""
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    from services import youtube_music as ytm

    def ep(i):
        return {"videoId": f"v{i:010d}", "title": f"Ep {i}", "duration": "10:00", "thumbnails": []}

    class FakeYT:
        def get_channel(self, cid):
            return {"title": "Canal", "episodes": {"results": [ep(i) for i in range(10)], "params": "P"},
                    "podcasts": {"results": [{"browseId": "MPSPa"}, {"browseId": "MPSPb"}]}}

        def get_channel_episodes(self, cid, params):
            return [ep(i) for i in range(180)]

        def get_podcast(self, pid, limit=100):
            rng = range(0, 250) if pid == "MPSPa" else range(240, 300)
            eps = [ep(i) for i in rng]
            return {"title": pid, "episodes": eps[:limit] if limit else eps}

    monkeypatch.setattr(ytm, "_get_ytmusic", lambda *a, **k: FakeYT())
    ytm._full_cache.clear()
    full = ytm.get_podcast_details("UCcanal", all_episodes=True)["episodes"]
    assert [e["videoId"] for e in full] == [f"v{i:010d}" for i in range(300)]
    assert all(e["artist"] == "Canal" for e in full)

    h = {"X-API-Key": "admin-token"}
    first = client.get("/api/podcasts/channel/UCcanal/episodes", headers=h).json()
    assert len(first["episodes"]) == 10 and first["continuation"] == "p:10" and first["hasMore"]
    ids = [e["videoId"] for e in first["episodes"]]
    cont = first["continuation"]
    while cont:
        page = client.get("/api/podcasts/channel/UCcanal/episodes", params={"continuation": cont}, headers=h).json()
        ids += [e["videoId"] for e in page["episodes"]]
        cont = page["continuation"]
    assert ids == [f"v{i:010d}" for i in range(300)]

    pod = client.get("/api/podcast/MPSPa", headers=h).json()
    assert len(pod["episodes"]) == 100 and pod["continuation"] == "p:100"
    rest = client.get("/api/podcast/MPSPa/episodes", params={"continuation": "p:100"}, headers=h).json()
    assert len(rest["episodes"]) == 100 and rest["continuation"] == "p:200" and rest["total"] == 250
