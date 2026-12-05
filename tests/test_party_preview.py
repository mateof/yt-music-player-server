"""Muestras cortas (Deezer o recorte propio) y sugerencias para los invitados de una fiesta."""

ADMIN = {"X-API-Key": "admin-token"}


def _deezer(title, artist, duration, preview="https://cdnt-preview.dzcdn.net/api/1/x.mp3"):
    return {"title": title, "title_short": title, "artist": {"name": artist}, "duration": duration, "preview": preview}


def test_deezer_match_rules(app_env, monkeypatch):
    app_env("admin-token")
    from services import party_preview as pp

    m = pp._matches
    assert m(_deezer("Tusa", "KAROL G", 200), "Tusa", "KAROL G, Nicki Minaj", 201)
    assert m(_deezer("Fuiste Tú", "Ricardo Arjona", 265), "Fuiste tú (feat. Gaby Moreno)", "Ricardo Arjona", 266)
    assert not m(_deezer("Tusa", "KAROL G", 200), "Tusa", "KAROL G", 260)  # otra versión (dura distinto)
    assert not m(_deezer("Tusa (Remix)", "KAROL G", 200), "Tusa", "KAROL G", 200)
    assert not m(_deezer("Tusa", "Otro", 200), "Tusa", "KAROL G", 200)
    assert not m(_deezer("Tusa", "KAROL G", 200, preview=""), "Tusa", "KAROL G", 200)
    # Solo se descarga del CDN de muestras de Deezer
    ok = pp._DEEZER_HOSTS.match
    assert ok("https://cdnt-preview.dzcdn.net/api/1/1/2/x.mp3") and ok("https://cdns-preview-d.dzcdn.net/stream/x.mp3")
    assert not ok("https://evil.example/cdnt-preview.dzcdn.net/") and not ok("http://cdnt-preview.dzcdn.net/x")
    assert not ok("https://cdnt-preview.dzcdn.net.evil.com/x")


def test_itunes_match_rules(app_env):
    app_env("admin-token")
    from services import party_preview as pp

    def it(name, artist, ms, url="https://audio-ssl.itunes.apple.com/x.m4a"):
        return {"trackName": name, "artistName": artist, "trackTimeMillis": ms, "previewUrl": url}

    m = pp._itunes_matches
    assert m(it("DESPECHÁ", "ROSALÍA", 157000), "Despechá", "ROSALÍA", 158)
    assert not m(it("Despechá (Tabata)", "Tabata Songs", 242000), "Despechá", "ROSALÍA", 158)
    assert not m(it("DESPECHÁ", "ROSALÍA", 157000, url=""), "Despechá", "ROSALÍA", 158)
    ok = pp._ITUNES_HOSTS.match
    assert ok("https://audio-ssl.itunes.apple.com/itunes-assets/x.m4a") and not ok("https://audio-ssl.itunes.apple.com.evil/x")
    assert pp.parse_sources("youtube,deezer") == ("deezer", "youtube")
    assert pp.parse_sources("") == pp.parse_sources("nada") == pp.SOURCES


def test_preview_sources_chosen_by_user(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env("admin-token")
    from services import party_preview as pp

    asked, cuts = [], []
    monkeypatch.setattr(pp, "deezer_preview_url", lambda t, *a: asked.append(("deezer", t)) or None)
    monkeypatch.setattr(pp, "itunes_preview_url", lambda t, *a: asked.append(("itunes", t)) or (
        "https://audio-ssl.itunes.apple.com/x.m4a" if t == "Solo Apple" else None))
    monkeypatch.setattr(pp, "_download", lambda url, dest: dest.write_bytes(b"apple"))
    monkeypatch.setattr(pp, "_cut_clip", lambda vid, dest: cuts.append(vid) or dest.write_bytes(b"ownclip"))

    # Solo Deezer y no la tiene: 404, sin recortar de YouTube ni preguntar a iTunes
    r = c.get("/api/preview/ccccccccccc", params={"title": "Rara", "artist": "Nadie", "sources": "deezer"}, headers=ADMIN)
    assert r.status_code == 404 and cuts == [] and asked == [("deezer", "Rara")]
    # Lo que ya se sabe que no está no se vuelve a preguntar
    c.get("/api/preview/ccccccccccc", params={"title": "Rara", "artist": "Nadie", "sources": "deezer"}, headers=ADMIN)
    assert asked == [("deezer", "Rara")]

    # Deezer falla → iTunes
    r = c.get("/api/preview/ddddddddddd", params={"title": "Solo Apple", "artist": "X", "sources": "deezer,itunes"}, headers=ADMIN)
    assert r.status_code == 200 and r.content == b"apple" and r.headers["content-type"] == "audio/mp4"

    # Solo YouTube: ni Deezer ni iTunes
    asked.clear()
    r = c.get("/api/preview/ccccccccccc", params={"title": "Rara", "artist": "Nadie", "sources": "youtube"}, headers=ADMIN)
    assert r.content == b"ownclip" and asked == [] and cuts == ["ccccccccccc"]
    # Y el recorte guardado no se usa si YouTube no está elegida
    assert c.get("/api/preview/ccccccccccc", params={"title": "Rara", "artist": "Nadie", "sources": "deezer"},
                 headers=ADMIN).status_code == 404

    code = _party(c)
    r = c.get(f"/api/party/{code}/preview/eeeeeeeeeee", params={"title": "Rara", "artist": "Nadie", "sources": "deezer,itunes"})
    assert r.status_code == 404


def _party(c, allow=True):
    code = c.post("/api/party", json={"name": "Fiesta", "allow_guests_search": allow}, headers=ADMIN).json()["code"]
    return code


def test_preview_deezer_then_own_clip_and_cache(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env("admin-token")
    from services import party_preview as pp

    deezer_calls, cuts = [], []

    def fake_deezer(title, artist, duration):
        deezer_calls.append(title)
        return "https://cdnt-preview.dzcdn.net/api/1/x.mp3" if title == "Tusa" else None

    monkeypatch.setattr(pp, "deezer_preview_url", fake_deezer)
    monkeypatch.setattr(pp, "itunes_preview_url", lambda *a: None)
    monkeypatch.setattr(pp, "_download", lambda url, dest: dest.write_bytes(b"ID3deezer"))

    def fake_cut(video_id, dest):
        cuts.append(video_id)
        dest.write_bytes(b"ownclip")

    monkeypatch.setattr(pp, "_cut_clip", fake_cut)
    code = _party(c)

    r = c.get(f"/api/party/{code}/preview/aaaaaaaaaaa", params={"title": "Tusa", "artist": "KAROL G", "duration": 200})
    assert r.status_code == 200 and r.content == b"ID3deezer" and r.headers["content-type"] == "audio/mpeg"
    # Repetir no vuelve a preguntar a Deezer
    c.get(f"/api/party/{code}/preview/aaaaaaaaaaa", params={"title": "Tusa", "artist": "KAROL G", "duration": 200})
    assert deezer_calls == ["Tusa"]

    # Sin muestra en Deezer: recorte propio (una vez, aunque se pida dos)
    for _ in range(2):
        r = c.get(f"/api/party/{code}/preview/bbbbbbbbbbb", params={"title": "Rara", "artist": "Nadie"})
        assert r.status_code == 200 and r.content == b"ownclip" and r.headers["content-type"] == "audio/mp4"
    assert cuts == ["bbbbbbbbbbb"] and deezer_calls == ["Tusa", "Rara"]

    # Otro título para el mismo vídeo no cambia la muestra que oyen los demás: es otra entrada
    r = c.get(f"/api/party/{code}/preview/aaaaaaaaaaa", params={"title": "Tusa", "artist": "KAROL G", "duration": 200})
    assert r.content == b"ID3deezer"

    # Modo normal (con sesión): mismo servicio; sin token, 401
    assert c.get("/api/preview/bbbbbbbbbbb", headers=ADMIN).content == b"ownclip"
    assert c.get("/api/preview/bbbbbbbbbbb").status_code == 401
    assert c.get(f"/api/party/{code}/preview/bad").status_code == 400


def test_preview_and_suggestions_need_search_allowed(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env("admin-token")
    code = _party(c, allow=False)
    assert c.get(f"/api/party/{code}/preview/aaaaaaaaaaa").status_code == 403
    assert c.get(f"/api/party/{code}/suggestions").status_code == 403
    assert c.get("/api/party/ZZZZZZ/suggestions").status_code == 404


def test_suggestions(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env("admin-token")
    from services import youtube_music as yt

    def song(i):
        return {"videoId": f"s{i:010d}", "title": f"T{i}", "artist": "A", "thumbnail": None, "duration": "3:00",
                "durationSeconds": 180, "album": "x", "likeStatus": None}

    radio_seeds = []

    def fake_radio(vid, limit=50):
        radio_seeds.append(vid)
        return [song(0)] + [song(i) for i in range(1, 6)]

    monkeypatch.setattr(yt, "get_radio", fake_radio)
    monkeypatch.setattr(yt, "get_charts", lambda country="ZZ": {"songs": [song(i) for i in range(10, 40)] if country == "ES" else []})
    monkeypatch.setattr(yt, "get_explore", lambda: {"trending": [song(50), song(50), song(51)]})

    code = _party(c)
    empty = c.get(f"/api/party/{code}/suggestions", params={"country": "es"}).json()
    assert empty["forParty"] == [] and len(empty["top"]) == 20 and empty["country"] == "ES"
    assert [s["videoId"] for s in empty["trending"]] == ["s0000000050", "s0000000051"]
    assert set(empty["top"][0]) == {"videoId", "title", "artist", "thumbnail", "duration", "durationSeconds"}

    g = c.post(f"/api/party/{code}/join", json={"name": "Ana"}).json()["guest_id"]
    c.post(f"/api/party/{code}/tracks", json={"videoId": "s0000000000", "title": "T0", "artist": "A"}, headers={"X-Guest-Id": g})
    c.post(f"/api/party/{code}/tracks", json={"videoId": "s0000000002", "title": "T2", "artist": "A"}, headers={"X-Guest-Id": g})
    data = c.get(f"/api/party/{code}/suggestions").json()
    # Parecidas a la primera de la cola, sin las que ya están en ella
    assert radio_seeds == ["s0000000000"]
    assert [s["videoId"] for s in data["forParty"]] == ["s0000000001", "s0000000003", "s0000000004", "s0000000005"]
    # País no válido → global (sin canciones en el mock, queda vacío)
    assert c.get(f"/api/party/{code}/suggestions", params={"country": "1"}).status_code in (200, 422)
