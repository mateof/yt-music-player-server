"""Tests de la v1.3.0 (herméticos: YouTube, Spotify, Apple, AcoustID y PyPI parcheados)."""

import io
import json
import logging
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ADMIN = {"X-API-Key": "admin-token"}
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def client(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, data = app_env("admin-token")
    return c, data


def _song(vid, title, artist, seconds=200):
    return {"videoId": vid, "title": title, "artist": artist, "artists": [{"name": artist, "id": None}],
            "album": None, "thumbnail": f"https://img/{vid}.jpg", "duration": "3:20",
            "durationSeconds": seconds, "type": "song"}


# ---------- health ----------


def test_health_features(client, monkeypatch):
    c, _ = client
    body = c.get("/api/health").json()
    feats = body["features"]
    for f in ("connect", "party", "import", "feeds", "stats", "status", "backups", "passkeys"):
        assert f in feats
    assert "recognize" not in feats  # sin ACOUSTID_API_KEY


# ---------- 1. Connect ----------


def test_connect_websocket(client):
    c, _ = client
    # `with c`: un único event loop para todas las conexiones (como en uvicorn); sin él, TestClient
    # abre un loop por WebSocket y los envíos diferidos entre conexiones no despiertan al otro loop.
    with c, c.websocket_connect("/api/ws?api_key=admin-token") as ws1:
        ws1.send_json({"type": "state", "state": {}})
        assert ws1.receive_json()["type"] == "error"  # hello obligatorio primero
        ws1.send_json({"type": "hello", "device": {"id": "d1", "name": "Chrome", "kind": "web"}})
        devices = ws1.receive_json()
        assert devices["type"] == "devices" and [d["id"] for d in devices["devices"]] == ["d1"]
        with c.websocket_connect("/api/ws?api_key=admin-token") as ws2:
            ws2.send_json({"type": "hello", "device": {"id": "d2", "name": "Móvil", "kind": "android"}})
            assert len(ws1.receive_json()["devices"]) == 2
            assert len(ws2.receive_json()["devices"]) == 2
            rest = c.get("/api/connect/devices", headers=ADMIN).json()["devices"]
            assert {d["id"] for d in rest} == {"d1", "d2"}

            state = {"track": {"videoId": "aaaaaaaaaaa", "title": "T", "artist": "A"}, "position": 3,
                     "duration": 100, "paused": False, "volume": 0.5, "queue": [{"videoId": "x"}] * 300,
                     "index": 0, "updated_at": 1}
            ws1.send_json({"type": "state", "state": state})
            msg = ws2.receive_json()
            d1 = next(d for d in msg["devices"] if d["id"] == "d1")
            assert d1["state"]["position"] == 3 and len(d1["state"]["queue"]) == 200
            ws1.receive_json()
            # Segundo estado inmediato: llega con retraso (máx. 2/s)
            t0 = time.monotonic()
            ws1.send_json({"type": "state", "state": {**state, "position": 4}})
            msg = ws2.receive_json()
            assert next(d for d in msg["devices"] if d["id"] == "d1")["state"]["position"] == 4
            assert time.monotonic() - t0 >= 0.3
            ws1.receive_json()

            ws1.send_json({"type": "command", "target": "d2", "command": "seek", "args": {"position": 42}})
            assert ws2.receive_json() == {"type": "command", "from": "d1", "command": "seek",
                                          "args": {"position": 42}}
            ws1.send_json({"type": "command", "target": "d2", "command": "transfer", "args": {}})
            transfer = ws2.receive_json()
            assert transfer["command"] == "transfer" and transfer["args"]["state"]["position"] == 4
            ws1.send_json({"type": "command", "target": "nope", "command": "play"})
            assert ws1.receive_json() == {"type": "error", "detail": "Dispositivo no encontrado"}
            ws1.send_json({"type": "command", "target": "d2", "command": "rm -rf"})
            assert ws1.receive_json()["type"] == "error"
            ws1.send_json({"type": "ping"})
            assert ws1.receive_json() == {"type": "pong"}
        # ws2 se desconecta -> ws1 recibe la lista nueva
        assert [d["id"] for d in ws1.receive_json()["devices"]] == ["d1"]


def test_connect_rejects_bad_token(client):
    c, _ = client
    with c.websocket_connect("/api/ws?api_key=wrong") as ws:
        assert ws.receive_json()["type"] == "error"
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 4401


# ---------- 2. Fiesta ----------


def test_party_flow(client, monkeypatch):
    c, _ = client
    party = c.post("/api/party", json={"name": "Cumple", "max_per_guest": 2}, headers=ADMIN).json()
    code = party["code"]
    assert len(code) == 8 and party["queue"] == [] and party["now_playing"] is None
    assert c.get("/api/party", headers=ADMIN).json()["code"] == code
    # sin token: sólo con el código
    assert c.get(f"/api/party/{code}").json()["name"] == "Cumple"
    assert c.get("/api/party/ZZZZZZ").status_code == 404
    assert c.post(f"/api/party/{code}/next").status_code == 401  # anfitrión requiere token

    g1 = c.post(f"/api/party/{code}/join", json={"name": "Ana"}).json()["guest_id"]
    g2 = c.post(f"/api/party/{code}/join", json={"name": "Luis"}).json()["guest_id"]
    track = {"videoId": "aaaaaaaaaaa", "title": "Uno", "artist": "X", "thumbnail": None, "duration": 200}
    assert c.post(f"/api/party/{code}/tracks", json=track).status_code == 403  # sin X-Guest-Id
    h1, h2 = {"X-Guest-Id": g1}, {"X-Guest-Id": g2}
    a = c.post(f"/api/party/{code}/tracks", json=track, headers=h1).json()
    assert a["added_by"] == "Ana" and a["votes"] == 0
    assert c.post(f"/api/party/{code}/tracks", json=track, headers=h2).status_code == 409  # duplicada
    assert c.post(f"/api/party/{code}/tracks", json={**track, "videoId": "bad"}, headers=h1).status_code == 400
    b = c.post(f"/api/party/{code}/tracks", json={**track, "videoId": "bbbbbbbbbbb", "title": "Dos"},
               headers=h1).json()
    over = c.post(f"/api/party/{code}/tracks", json={**track, "videoId": "ccccccccccc"}, headers=h1)
    assert over.status_code == 429  # max_per_guest
    # votos: "Dos" pasa delante
    assert c.post(f"/api/party/{code}/tracks/{b['id']}/vote", json={"value": 1}, headers=h2).json()["my_vote"] == 1
    c.post(f"/api/party/{code}/tracks/{b['id']}/vote", json={"value": 1}, headers=h1)
    c.post(f"/api/party/{code}/tracks/{a['id']}/vote", json={"value": -1}, headers=h2)
    assert c.post(f"/api/party/{code}/tracks/{a['id']}/vote", json={"value": 5}, headers=h2).status_code == 422
    view = c.get(f"/api/party/{code}", headers=h2).json()
    assert [i["title"] for i in view["queue"]] == ["Dos", "Uno"]
    assert view["queue"][0]["votes"] == 2 and view["queue"][1]["my_vote"] == -1
    assert view["guests_count"] == 2

    nxt = c.post(f"/api/party/{code}/next", headers=ADMIN).json()["track"]
    assert nxt["title"] == "Dos"
    view = c.get(f"/api/party/{code}").json()
    assert view["now_playing"]["title"] == "Dos" and len(view["queue"]) == 1
    assert c.delete(f"/api/party/{code}/tracks/{a['id']}", headers=ADMIN).json()["success"]
    assert c.post(f"/api/party/{code}/next", headers=ADMIN).json()["track"] is None

    # búsqueda de invitados con la cuenta del anfitrión
    from services import users
    from services import youtube_music as yt

    seen_user = []
    monkeypatch.setattr(yt, "search_songs",
                        lambda q, limit=20: seen_user.append(users.current_user().id) or [_song("ddddddddddd", q, "Y")])
    assert c.get(f"/api/party/{code}/search?q=hola").json()[0]["title"] == "hola"
    assert seen_user == ["admin"]
    c.post("/api/party", json={"allow_guests_search": False}, headers=ADMIN)
    assert c.get(f"/api/party/{code}/search?q=hola").status_code == 403

    # otro usuario no puede cerrar la fiesta
    token = c.post("/api/users", json={"name": "eva"}, headers=ADMIN).json()["token"]
    assert c.delete(f"/api/party/{code}", headers={"X-API-Key": token}).status_code == 403
    assert c.delete(f"/api/party/{code}", headers=ADMIN).json()["success"]
    assert c.get(f"/api/party/{code}").status_code == 404


def test_party_expiry_and_rate_limit(client):
    c, _ = client
    import db
    from routers import party as party_router
    from services import party, schedules

    code = c.post("/api/party", json={}, headers=ADMIN).json()["code"]
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat(timespec="seconds")
    db.execute("UPDATE party SET last_activity=? WHERE code=?", (old, code))
    schedules.maintenance()
    assert db.query_one("SELECT 1 FROM party WHERE code=?", (code,)) is None
    assert party.cleanup_expired() == 0

    code = c.post("/api/party", json={}, headers=ADMIN).json()["code"]
    party_router._read_limiter.limit = 3
    party_router._read_limiter.reset()
    codes = [c.get(f"/api/party/{code}").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


# ---------- 3. Importar ----------


def test_import_parse_sources(client, monkeypatch):
    c, _ = client
    from services import importer

    pages = {
        "https://open.spotify.com/embed/playlist/37i9dQZF1DX": (FIXTURES / "spotify_embed.html").read_text("utf-8"),
        "https://music.apple.com/es/playlist/verano/pl.123": (FIXTURES / "apple_playlist.html").read_text("utf-8"),
        "https://music.apple.com/es/album/ram/1": (FIXTURES / "apple_album_ld.html").read_text("utf-8"),
    }
    monkeypatch.setattr(importer, "_fetch", lambda url: pages[url])

    sp = c.post("/api/import/parse", json={"url": "https://open.spotify.com/playlist/37i9dQZF1DX?si=abc"},
                headers=ADMIN).json()
    assert sp["source"] == "spotify" and sp["name"] == "Clásicos del rock"
    assert sp["tracks"][1] == {"title": "Under Pressure", "artist": "Queen, David Bowie", "duration": 248}

    ap = c.post("/api/import/parse", json={"url": "https://music.apple.com/es/playlist/verano/pl.123"},
                headers=ADMIN).json()
    assert ap["source"] == "apple" and ap["name"] == "Verano 2026"
    assert ap["tracks"][0] == {"title": "Despacito", "artist": "Luis Fonsi & Daddy Yankee", "album": "VIDA",
                               "duration": 229}
    ld = c.post("/api/import/parse", json={"url": "https://music.apple.com/es/album/ram/1"}, headers=ADMIN).json()
    assert ld["name"] == "Random Access Memories"
    assert ld["tracks"][1] == {"title": "Get Lucky", "artist": "Daft Punk", "album": "Random Access Memories",
                               "duration": 369}

    text = "Queen - Bohemian Rhapsody\n\n1. Eagles – Hotel California\n# comentario\nSolo título"
    tx = c.post("/api/import/parse", json={"text": text}, headers=ADMIN).json()
    assert tx["source"] == "text"
    assert [(t["artist"], t["title"]) for t in tx["tracks"]] == [
        ("Queen", "Bohemian Rhapsody"), ("Eagles", "Hotel California"), ("", "Solo título")]

    csv_text = (FIXTURES / "exportify.csv").read_text("utf-8")
    cv = c.post("/api/import/parse", json={"text": csv_text}, headers=ADMIN).json()
    assert cv["source"] == "csv"
    assert cv["tracks"][1] == {"title": "Under Pressure", "artist": "Queen, David Bowie", "album": "Hot Space",
                               "duration": 248}

    bad = c.post("/api/import/parse", json={"url": "https://example.com/x"}, headers=ADMIN)
    assert bad.status_code == 400 and "no soportado" in bad.json()["detail"]
    pages["https://open.spotify.com/embed/album/XYZ"] = "<html><script id='x'></script></html>"
    broken = c.post("/api/import/parse", json={"url": "https://open.spotify.com/album/XYZ"}, headers=ADMIN)
    assert broken.status_code == 400 and "formato ha cambiado" in broken.json()["detail"]


def test_import_match_job(client, monkeypatch):
    c, _ = client
    from services import youtube_music as yt

    catalog = {
        "Queen Bohemian Rhapsody": [_song("x0000000000", "Bohemian Rhapsody (Live)", "Queen Tribute", 400),
                                    _song("a0000000000", "Bohemian Rhapsody", "Queen", 354)],
        "Nadie Nada": [_song("z0000000000", "Algo distinto", "Otro", 100)],
    }
    monkeypatch.setattr(yt, "search_songs", lambda q, limit=5: catalog.get(q, []))
    r = c.post("/api/import/match", json={"tracks": [
        {"title": "Bohemian Rhapsody", "artist": "Queen", "duration": 354},
        {"title": "Nada", "artist": "Nadie"},
    ]}, headers=ADMIN)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    from services import importer

    importer._executor.submit(lambda: None).result(timeout=10)
    for _ in range(50):
        job = c.get(f"/api/import/match/{job_id}", headers=ADMIN).json()
        if job["status"] != "running":
            break
        time.sleep(0.05)
    assert job["status"] == "done" and job["done"] == job["total"] == 2
    assert job["results"][0]["match"]["videoId"] == "a0000000000" and job["results"][0]["score"] > 0.9
    assert job["results"][1]["match"] is None
    # otro usuario no ve el trabajo
    token = c.post("/api/users", json={"name": "otro"}, headers=ADMIN).json()["token"]
    assert c.get(f"/api/import/match/{job_id}", headers={"X-API-Key": token}).status_code == 404


# ---------- 4. M3U y RSS ----------


def test_m3u_and_feeds(client, monkeypatch):
    c, data = client
    folder = data / "Rock"
    folder.mkdir(parents=True)
    (folder / "a.mp3").write_bytes(b"0123456789" * 10)
    (folder / "b.mp3").write_bytes(b"x" * 50)

    r = c.get("/api/local/playlists/Rock/m3u", headers=ADMIN)
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    lines = r.text.splitlines()
    assert lines[0] == "#EXTM3U" and "Rock/a.mp3" in lines and "Rock/b.mp3" in lines
    assert c.get("/api/local/playlists/..%2F/m3u", headers=ADMIN).status_code in (400, 404)

    feeds = c.get("/api/feeds", headers=ADMIN).json()
    key = feeds["feed_key"]
    assert feeds["feeds"][0]["name"] == "Rock" and feeds["feeds"][0]["url"].endswith(f"/feeds/{key}/Rock.xml")
    rss = c.get(f"/feeds/{key}/Rock.xml")  # PÚBLICA
    assert rss.status_code == 200 and rss.headers["content-type"].startswith("application/rss+xml")
    assert "<enclosure" in rss.text and f"/feeds/{key}/Rock/a.mp3" in rss.text and "xmlns:itunes" in rss.text
    part = c.get(f"/feeds/{key}/Rock/a.mp3", headers={"Range": "bytes=0-9"})
    assert part.status_code == 206 and part.content == b"0123456789"
    assert c.get("/feeds/wrongwrongwrongwrongwrong/Rock.xml").status_code == 404
    new_key = c.post("/api/feeds/regenerate", headers=ADMIN).json()["feed_key"]
    assert new_key != key and c.get(f"/feeds/{key}/Rock.xml").status_code == 404
    assert c.get(f"/feeds/{new_key}/Rock.xml").status_code == 200

    # write_m3u al terminar una descarga
    from services import jobs

    def fake_mp3(video_id, sponsorblock=None, **kw):
        import tempfile

        from services.downloader import TMP_DIR

        TMP_DIR.mkdir(parents=True, exist_ok=True)
        d = tempfile.mkdtemp(dir=TMP_DIR)
        p = f"{d}/{video_id}.mp3"
        open(p, "wb").write(b"x")
        return p, f"{video_id}.mp3"

    monkeypatch.setattr(jobs, "download_track", fake_mp3)
    assert c.get("/api/settings/server", headers=ADMIN).json()["write_m3u"] is True
    jobs.submit("Nueva", [jobs.Track("eeeeeeeeeee", "E")])
    jobs._executor.submit(lambda: None).result(timeout=10)
    m3u = data / "Nueva.m3u8"
    assert m3u.exists() and "Nueva/eeeeeeeeeee.mp3" in m3u.read_text("utf-8")
    assert c.put("/api/settings/server", json={"write_m3u": False}, headers=ADMIN).json()["write_m3u"] is False
    c.delete("/api/local/playlist/Nueva", headers=ADMIN)
    assert not m3u.exists()


# ---------- 5. Reconocer ----------


def test_recognize(client, monkeypatch):
    c, _ = client
    files = {"audio": ("clip.webm", b"fake-audio", "audio/webm")}
    assert c.post("/api/recognize", files=files, headers=ADMIN).status_code == 501

    from services import recognize
    from services import youtube_music as yt

    monkeypatch.setattr(recognize, "available", lambda: True)
    monkeypatch.setattr(recognize, "fingerprint", lambda audio, suffix: (12, "AQAAfingerprint"))
    calls = []

    def fake_lookup(duration, fp):
        calls.append((duration, fp))
        return {"title": "Get Lucky", "artist": "Daft Punk", "album": "Random Access Memories", "score": 0.93}

    monkeypatch.setattr(recognize, "lookup", fake_lookup)
    monkeypatch.setattr(yt, "search_songs", lambda q, limit=5: [_song("f0000000000", "Get Lucky", "Daft Punk")])
    body = c.post("/api/recognize", files=files, headers=ADMIN).json()
    assert body["match"]["title"] == "Get Lucky" and body["song"]["videoId"] == "f0000000000"
    assert calls == [(12, "AQAAfingerprint")]
    monkeypatch.setattr(recognize, "lookup", lambda d, f: None)
    assert c.post("/api/recognize", files=files, headers=ADMIN).json() == {"match": None}


def test_acoustid_lookup_parsing(client, monkeypatch):
    from services import recognize

    class Resp:
        def json(self):
            return {"status": "ok", "results": [
                {"score": 0.5, "recordings": [{"title": "Otra", "artists": [{"name": "X"}]}]},
                {"score": 0.97, "recordings": [{"title": "Get Lucky", "artists": [{"name": "Daft Punk"},
                                                                                 {"name": "Pharrell Williams"}],
                                                "releasegroups": [{"title": "RAM"}]}]},
            ]}

    monkeypatch.setattr(recognize.httpx, "post", lambda *a, **k: Resp())
    assert recognize.lookup(10, "fp") == {"title": "Get Lucky", "artist": "Daft Punk, Pharrell Williams",
                                          "album": "RAM", "score": 0.97}


# ---------- 6. Estadísticas y mixes ----------


def _seed_history(uid="admin"):
    import db

    now = datetime.now(timezone.utc)
    rows = []
    # 3 días seguidos con "Uno" (A), una de "Dos" (B), y una canción antigua muy escuchada
    for d in range(3):
        rows.append(("v1111111111", "Uno", "A", "Disco A", 180, now - timedelta(days=d)))
    rows.append(("v2222222222", "Dos", "B", None, 240, now - timedelta(days=1)))
    for d in range(3):
        rows.append(("v3333333333", "Vieja", "C", "Antiguo", 200, now - timedelta(days=90 + d)))
    for vid, title, artist, album, dur, ts in rows:
        db.execute(
            "INSERT INTO history(user_id, video_id, title, artist, album, thumbnail, duration, source, played_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (uid, vid, title, artist, album, f"https://img/{vid}", dur, "remote", ts.isoformat(timespec="seconds")),
        )


def test_stats(client):
    c, _ = client
    _seed_history()
    s = c.get("/api/me/stats", headers=ADMIN).json()
    assert s["total_plays"] == 7 and s["unique_tracks"] == 3 and s["unique_artists"] == 3
    assert s["total_minutes"] == round((3 * 180 + 240 + 3 * 200) / 60, 1)
    assert s["top_tracks"][0]["track"]["title"] in ("Uno", "Vieja") and s["top_tracks"][0]["plays"] == 3
    assert s["top_artists"][0]["thumbnail"].startswith("https://img/")
    assert {a["album"] for a in s["top_albums"]} == {"Disco A", "Antiguo"}
    assert len(s["by_month"]) == 12 and len(s["by_weekday"]) == 7 and len(s["by_hour"]) == 24
    assert sum(s["by_hour"]) == 7 and s["longest_streak_days"] == 3
    assert s["first_play"]["track"]["title"] == "Vieja" and s["years"]
    week = c.get("/api/me/stats?period=week", headers=ADMIN).json()
    assert week["total_plays"] == 4
    other_year = c.get("/api/me/stats?year=2001", headers=ADMIN).json()
    assert other_year["total_plays"] == 0 and other_year["first_play"] is None and other_year["years"]


def test_mixes(client, monkeypatch):
    c, _ = client
    _seed_history()
    from services import youtube_music as yt

    monkeypatch.setattr(yt, "get_radio", lambda vid, limit=40: [
        _song("v1111111111", "Uno", "A"),  # ya escuchada -> se filtra
        _song("n1111111111", "Nueva 1", "A"), _song("n2222222222", "Nueva 2", "A"), _song("n3333333333", "N3", "B"),
    ])
    mixes = {m["id"]: m for m in c.get("/api/me/mixes", headers=ADMIN).json()}
    assert [t["videoId"] for t in mixes["discover"]["tracks"]][:3] == ["n1111111111", "n2222222222", "n3333333333"]
    assert "v1111111111" not in [t["videoId"] for t in mixes["discover"]["tracks"]]
    assert "rediscover" not in mixes  # sólo 1 canción candidata (< 3)
    # caché de 1 h
    monkeypatch.setattr(yt, "get_radio", lambda vid, limit=40: [])
    assert "discover" in {m["id"] for m in c.get("/api/me/mixes", headers=ADMIN).json()}


# ---------- 7. Estado del servidor ----------


def test_admin_status_filters_secrets(client, monkeypatch):
    c, _ = client
    from services import status

    monkeypatch.setattr(status, "latest_ytdlp", lambda: "2099.1.1")
    log = logging.getLogger("services.test")
    log.warning("Cookie: SAPISID=supersecret123; __Secure-3PSID=othersecret")
    log.error("Fallo descargando https://rr3.googlevideo.com/videoplayback?expire=1&sig=SIGNEDVALUE&ip=1.2.3.4")
    log.warning("token admin-token api_key=abcdef123456 Authorization: SAPISIDHASH 123_hashhash")
    try:
        raise RuntimeError("password=hunter2")
    except RuntimeError:
        log.exception("Excepción")
    body = c.get("/api/admin/status", headers=ADMIN).json()
    text = json.dumps(body)
    for secret in ("supersecret123", "othersecret", "SIGNEDVALUE", "1.2.3.4", "admin-token", "abcdef123456",
                   "hashhash", "hunter2"):
        assert secret not in text
    assert body["errors"][0]["message"].startswith("Excepción") and len(body["errors"]) >= 4
    assert "rr3.googlevideo.com/videoplayback" in text
    assert body["yt_dlp"]["latest"] == "2099.1.1" and body["yt_dlp"]["update_available"] is True
    for key in ("version", "uptime_s", "python", "ytmusicapi", "ffmpeg", "deno", "fpcalc", "disk", "jobs",
                "users", "backups"):
        assert key in body
    assert set(body["disk"]) == {"data_bytes", "cache_bytes", "free_bytes", "total_bytes"}
    # sólo admin
    token = c.post("/api/users", json={"name": "pepe"}, headers=ADMIN).json()["token"]
    assert c.get("/api/admin/status", headers={"X-API-Key": token}).status_code == 403


def test_ytdlp_update_and_restart(client, monkeypatch):
    c, _ = client
    import config
    from services import status

    def fake_pip(args):
        dist = config.PYLIB_DIR / "yt_dlp-2099.1.1.dist-info"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "METADATA").write_text('Requires-Dist: yt-dlp-ejs==0.9.9; extra == "default"\n')
        fake_pip.calls.append(args)
        return SimpleNamespace(returncode=0, stdout="Successfully installed", stderr="")

    fake_pip.calls = []
    monkeypatch.setattr(status, "_pip", fake_pip)
    assert c.post("/api/admin/ytdlp/update", headers=ADMIN).json() == {"job": "running"}
    for _ in range(100):
        st = c.get("/api/admin/ytdlp/update", headers=ADMIN).json()
        if st["status"] != "running":
            break
        time.sleep(0.05)
    assert st["status"] == "done" and st["version"] == "2099.1.1" and st["restart_required"]
    assert fake_pip.calls == [["yt-dlp"], ["yt-dlp-ejs==0.9.9"]]

    restarted = []
    monkeypatch.setattr(status, "schedule_restart", lambda delay=1.0: restarted.append(delay))
    assert c.post("/api/admin/restart", headers=ADMIN).status_code == 202 and restarted


def test_ytdlp_update_ignores_stale_dist_info(client, monkeypatch):
    c, _ = client
    import config
    from services import status

    old = config.PYLIB_DIR / "yt_dlp-2026.11.23.dist-info"
    old.mkdir(parents=True, exist_ok=True)
    (old / "METADATA").write_text('Requires-Dist: yt-dlp-ejs==0.3.0; extra == "default"\n')
    old_ejs = config.PYLIB_DIR / "yt_dlp_ejs-0.3.0.dist-info"
    old_ejs.mkdir(parents=True, exist_ok=True)

    def fake_pip(args):
        if args == ["yt-dlp"]:
            dist = config.PYLIB_DIR / "yt_dlp-2026.12.6.dist-info"
            dist.mkdir(parents=True, exist_ok=True)
            (dist / "METADATA").write_text('Requires-Dist: yt-dlp-ejs==0.8.0; extra == "default"\n')
            pkg = config.PYLIB_DIR / "yt_dlp"
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / "version.py").write_text("# Autogenerated\n\n__version__ = '2026.12.06'\n")
        else:
            (config.PYLIB_DIR / "yt_dlp_ejs-0.8.0.dist-info").mkdir(parents=True, exist_ok=True)
        fake_pip.calls.append(args)
        return SimpleNamespace(returncode=0, stdout="Successfully installed", stderr="")

    fake_pip.calls = []
    monkeypatch.setattr(status, "_pip", fake_pip)
    c.post("/api/admin/ytdlp/update", headers=ADMIN)
    for _ in range(100):
        st = c.get("/api/admin/ytdlp/update", headers=ADMIN).json()
        if st["status"] != "running":
            break
        time.sleep(0.05)
    assert st["status"] == "done" and st["version"] == "2026.12.06"
    assert fake_pip.calls == [["yt-dlp"], ["yt-dlp-ejs==0.8.0"]]
    assert not old.exists() and not old_ejs.exists()
    assert (config.PYLIB_DIR / "yt_dlp-2026.12.6.dist-info").exists()
    assert (config.PYLIB_DIR / "yt_dlp_ejs-0.8.0.dist-info").exists()


# ---------- 8. Copias de seguridad ----------


def test_backups(client):
    c, _ = client
    import config
    import db
    from services import backups

    config.AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.AUTH_FILE.write_text('{"cookie": "x"}')
    created = c.post("/api/admin/backups", headers=ADMIN)
    assert created.status_code == 201
    name = created.json()["name"]
    listed = c.get("/api/admin/backups", headers=ADMIN).json()
    assert listed[0]["name"] == name and listed[0]["size"] > 0
    dl = c.get(f"/api/admin/backups/{name}", headers=ADMIN)
    with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
        assert set(zf.namelist()) == {"app.db", "browser.json"}
    assert c.get("/api/admin/backups/..%2Fapp.db", headers=ADMIN).status_code in (400, 404)
    assert c.get("/api/admin/status", headers=ADMIN).json()["backups"]["count"] == 1

    # cambios posteriores a la copia
    c.post("/api/users", json={"name": "despues"}, headers=ADMIN)
    config.AUTH_FILE.write_text('{"cookie": "cambiada"}')
    r = c.post(f"/api/admin/backups/{name}/restore", headers=ADMIN).json()
    assert r["restart_required"] and backups.pending_file().exists()
    # se aplica al arrancar
    assert backups.apply_pending_restore() is True
    assert not backups.pending_file().exists()
    assert db.query_one("SELECT 1 FROM users WHERE name='despues'") is None
    assert json.loads(config.AUTH_FILE.read_text()) == {"cookie": "x"}
    assert c.get("/api/me", headers=ADMIN).status_code == 200  # la app sigue funcionando
    # la restauración hizo una copia previa
    assert len(backups.list_backups()) == 2

    # subida multipart: se rechaza un zip con rutas peligrosas
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("app.db", b"SQLite format 3\x00" + b"\x00" * 100)
        zf.writestr("../evil.txt", b"x")
    bad = c.post("/api/admin/backups/restore", files={"file": ("b.zip", buf.getvalue(), "application/zip")},
                 headers=ADMIN)
    assert bad.status_code == 400
    good = c.post("/api/admin/backups/restore", files={"backup": ("b.zip", dl.content, "application/zip")},
                  headers=ADMIN)
    assert good.status_code == 200 and backups.pending_file().exists()
    assert c.delete("/api/admin/backups/restore", headers=ADMIN).json()["success"]
    assert c.delete(f"/api/admin/backups/{name}", headers=ADMIN).json()["success"]


def test_backup_retention_and_auto(client, monkeypatch):
    c, _ = client
    import config
    from services import backups

    for _ in range(4):
        backups.create_backup(keep=2)
    assert len(backups.list_backups()) == 2
    monkeypatch.setattr(config, "BACKUP_INTERVAL_HOURS", 24)
    assert backups.maybe_auto_backup() is None  # la última es reciente
    monkeypatch.setattr(config, "BACKUP_INTERVAL_HOURS", 0)
    assert backups.maybe_auto_backup() is None


# ---------- 9. Passkeys ----------


def test_passkeys(client, monkeypatch):
    c, _ = client
    import webauthn

    origin = {"Origin": "http://localhost:5173"}
    opts = c.post("/api/auth/passkeys/register/options", json={"name": "Portátil"}, headers={**ADMIN, **origin})
    assert opts.status_code == 200
    body = opts.json()
    assert body["rp"]["id"] == "localhost" and body["challenge"]
    assert body["authenticatorSelection"]["residentKey"] == "required"
    bad_origin = c.post("/api/auth/passkeys/register/options", json={},
                        headers={**ADMIN, "Origin": "https://evil.example"})
    assert bad_origin.status_code == 400

    seen = {}

    def fake_verify_registration(**kw):
        seen["reg"] = kw
        return SimpleNamespace(credential_id=b"cred-1", credential_public_key=b"pk", sign_count=0)

    monkeypatch.setattr(webauthn, "verify_registration_response", fake_verify_registration)
    cred = {"id": "Y3JlZC0x", "rawId": "Y3JlZC0x", "type": "public-key",
            "response": {"clientDataJSON": "x", "attestationObject": "y", "transports": ["internal", "bogus"]}}
    reg = c.post("/api/auth/passkeys/register/verify", json={"credential": cred, "name": "Portátil"}, headers=ADMIN)
    assert reg.status_code == 200 and reg.json()["name"] == "Portátil"
    assert seen["reg"]["expected_origin"] == "http://localhost:5173" and seen["reg"]["expected_rp_id"] == "localhost"
    # el reto es de un solo uso
    again = c.post("/api/auth/passkeys/register/verify", json={"credential": cred}, headers=ADMIN)
    assert again.status_code == 400
    listed = c.get("/api/auth/passkeys", headers=ADMIN).json()
    assert [p["name"] for p in listed] == ["Portátil"] and listed[0]["last_used"] is None

    # login (PÚBLICO)
    lo = c.post("/api/auth/passkeys/login/options", headers=origin).json()
    assert lo["challenge_id"] and lo["rpId"] == "localhost" and "allowCredentials" not in lo

    def fake_verify_auth(**kw):
        seen["auth"] = kw
        assert kw["credential_public_key"] == b"pk"
        return SimpleNamespace(new_sign_count=5)

    monkeypatch.setattr(webauthn, "verify_authentication_response", fake_verify_auth)
    unknown = c.post("/api/auth/passkeys/login/verify",
                     json={"challenge_id": lo["challenge_id"], "credential": {"id": "nope", "rawId": "nope"}})
    assert unknown.status_code in (400, 401)
    lo = c.post("/api/auth/passkeys/login/options", headers=origin).json()
    login = c.post("/api/auth/passkeys/login/verify", json={"challenge_id": lo["challenge_id"], "credential": cred})
    assert login.status_code == 200
    data = login.json()
    assert data["user"] == {"id": "admin", "name": "admin", "is_admin": True} and data["expires_at"]
    session = {"X-API-Key": data["token"]}
    assert c.get("/api/me", headers=session).json()["name"] == "admin"
    assert c.get("/api/me", headers={"X-API-Key": data["token"]}).status_code == 200
    assert c.get("/api/auth/passkeys", headers=ADMIN).json()[0]["last_used"]
    # el token de sesión también vale para el WebSocket
    with c.websocket_connect(f"/api/ws?api_key={data['token']}") as ws:
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    assert c.post("/api/auth/session/logout", headers=session).json()["revoked"] is True
    assert c.get("/api/me", headers=session).status_code == 401
    pid = listed[0]["id"]
    assert c.delete(f"/api/auth/passkeys/{pid}", headers=ADMIN).json()["success"]
    assert c.get("/api/auth/passkeys", headers=ADMIN).json() == []


def test_session_expiry_and_user_deletion(client):
    c, _ = client
    import db
    from services import users

    r = c.post("/api/users", json={"name": "sara"}, headers=ADMIN).json()
    sara = users.user_by_id(r["user"]["id"])
    token, _ = users.create_session(sara)
    assert c.get("/api/me", headers={"X-API-Key": token}).json()["name"] == "sara"
    db.execute("UPDATE sessions SET expires_at='2000-01-01T00:00:00+00:00'")
    assert c.get("/api/me", headers={"X-API-Key": token}).status_code == 401
    token, _ = users.create_session(sara)
    c.delete(f"/api/users/{sara.id}", headers=ADMIN)
    assert c.get("/api/me", headers={"X-API-Key": token}).status_code == 401


def test_passkey_login_rate_limit(client):
    c, _ = client
    from routers import passkeys as router

    router._login_limiter.limit = 2
    router._login_limiter.reset()
    origin = {"Origin": "http://localhost:5173"}
    codes = [c.post("/api/auth/passkeys/login/options", headers=origin).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_watch_playlist_tracks_have_thumbnail_and_duration():
    from services.youtube_music import _format_song

    song = _format_song({
        "videoId": "abcdefghijk", "title": "T", "artists": [{"name": "A", "id": "x"}],
        "thumbnail": [{"url": "small"}, {"url": "big"}], "length": "3:45",
    })
    assert song["thumbnail"] == "big"
    assert song["duration"] == "3:45"
    assert song["durationSeconds"] == 225


def test_recognize_key_from_settings(client, monkeypatch):
    c, _ = client
    from services import recognize

    monkeypatch.setattr(recognize, "chromaprint_available", lambda: True)
    st = c.get("/api/settings/recognize", headers=ADMIN).json()
    assert st["configured"] is False and st["available"] is False and st["from_env"] is False
    assert "recognize" not in c.get("/api/health").json()["features"]
    assert c.put("/api/settings/recognize", json={"api_key": "bad key"}, headers=ADMIN).status_code == 400
    st = c.put("/api/settings/recognize", json={"api_key": "AbCdEf123"}, headers=ADMIN).json()
    assert st["configured"] and st["available"] and st["key_hint"] == "AbC…"
    assert "AbCdEf123" not in str(c.get("/api/settings/recognize", headers=ADMIN).json())
    assert recognize.api_key() == "AbCdEf123"
    assert "recognize" in c.get("/api/health").json()["features"]
    # la variable de entorno manda
    import config

    monkeypatch.setattr(config, "ACOUSTID_API_KEY", "envkey123")
    assert recognize.api_key() == "envkey123" and recognize.key_settings()["from_env"]
    monkeypatch.setattr(config, "ACOUSTID_API_KEY", "")
    assert c.put("/api/settings/recognize", json={"api_key": ""}, headers=ADMIN).json()["configured"] is False


def test_podcast_episode_meta(client, monkeypatch):
    c, _ = client
    from services import episode_meta
    from services import youtube_music as ytm

    episode_meta._mem.clear()

    class FakeYT:
        def get_song(self, vid):
            return {"microformat": {"microformatDataRenderer": {"publishDate": "2026-11-25T09:00:16-08:00"}},
                    "videoDetails": {"lengthSeconds": "4617", "viewCount": "97653"}}

    monkeypatch.setattr(ytm, "_get_ytmusic", lambda require_auth=False: FakeYT())
    import routers.podcasts as rp
    import routers.search as rs

    def fake_detail(pid):
        return {"podcastId": pid, "title": "P", "episodes": [
            {"videoId": "v0000000001", "title": "E1", "date": "96K views", "duration": "1 hr 16 min", "durationSeconds": 0}]}

    monkeypatch.setattr(rp, "get_podcast_details", fake_detail)
    monkeypatch.setattr(rs, "get_podcast_details", fake_detail)
    ep = c.get("/api/podcasts/podcast/MPSPx", headers=ADMIN).json()["episodes"][0]
    assert ep["publishedAt"] == "2026-11-25T17:00:16Z" and ep["views"] == 97653 and ep["durationSeconds"] == 4617
    assert ep["date"] is None and ep["viewsText"] == "96K views" and ep["duration"] is None
    assert c.get("/api/podcast/MPSPx", headers=ADMIN).json()["episodes"][0]["views"] == 97653
    monkeypatch.setattr(rp, "get_channel_episodes_paginated", lambda cid, cont=None: {
        "episodes": [{"videoId": "v0000000001", "title": "E1", "date": None}], "continuation": None, "hasMore": False})
    assert c.get("/api/podcasts/channel/UCx/episodes", headers=ADMIN).json()["episodes"][0]["publishedAt"]


def test_new_episodes_playlist(client, monkeypatch):
    c, _ = client
    from services import episode_meta
    from services import youtube_music as ytm

    episode_meta._mem.clear()

    class FakeYT:
        def get_episodes_playlist(self, pid):
            return {"title": "New Episodes", "episodes": [
                {"videoId": "n0000000001", "title": "Nuevo", "date": "2 days ago", "duration": "45 min"}]}

        def get_song(self, vid):
            return {"microformat": {"microformatDataRenderer": {"publishDate": "2026-11-26T10:00:00+00:00"}},
                    "videoDetails": {"lengthSeconds": "2700", "viewCount": "10", "author": "Mi podcast"}}

    monkeypatch.setattr(ytm, "get_authenticated_ytmusic", lambda user=None: FakeYT())
    body = c.get("/api/library/playlist/RDPN", headers=ADMIN).json()
    t = body["tracks"][0]
    assert body["title"] == "New Episodes" and t["artist"] == "Mi podcast" and t["type"] == "episode"
    assert t["publishedAt"] == "2026-11-26T10:00:00Z" and t["durationSeconds"] == 2700
