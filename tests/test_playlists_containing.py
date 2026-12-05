"""Playlists que ya contienen una canción (diálogo «Añadir a playlist»)."""


def test_playlists_containing(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    from services import youtube_music as ytm

    sent = []

    def opt(pid, contains):
        return {"playlistAddToOptionRenderer": {"playlistId": pid, "title": {"runs": [{"text": pid}]}, "containsSelectedVideos": contains}}

    class FakeYT:
        def _send_request(self, endpoint, body):
            sent.append((endpoint, body))
            return {"contents": [{"addToPlaylistRenderer": {"playlists": [opt("PLa", "NONE"), opt("PLb", "ALL"), opt("PLc", "ALL")]}}]}

    monkeypatch.setattr(ytm, "_get_ytmusic", lambda *a, **k: FakeYT())
    r = client.get("/api/library/playlists/containing/dQw4w9WgXcQ", headers={"X-API-Key": "admin-token"})
    assert r.status_code == 200 and r.json()["playlistIds"] == ["PLb", "PLc"]
    # También todas las playlists en las que se puede guardar (para el diálogo, sin pedir la biblioteca)
    assert [(p["playlistId"], p["title"]) for p in r.json()["playlists"]] == [("PLa", "PLa"), ("PLb", "PLb"), ("PLc", "PLc")]
    assert sent == [("playlist/get_add_to_playlist", {"videoIds": ["dQw4w9WgXcQ"]})]

    bad = client.get("/api/library/playlists/containing/x'y", headers={"X-API-Key": "admin-token"})
    assert bad.status_code in (400, 422)


def test_library_playlists_cached_and_invalidated(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    from services import youtube_music as ytm

    calls = []

    class FakeYT:
        def get_library_playlists(self, limit=25):
            calls.append(limit)
            return [{"playlistId": "PLa", "title": "A", "count": 3}, {"playlistId": "PLb", "title": "B"}]

        def add_playlist_items(self, pid, ids):
            return {"status": "STATUS_SUCCEEDED"}

        def create_playlist(self, *a, **k):
            return "PLnew"

    fake = FakeYT()
    monkeypatch.setattr(ytm, "_get_ytmusic", lambda *a, **k: fake)
    monkeypatch.setattr(ytm, "get_authenticated_ytmusic", lambda *a, **k: fake)
    h = {"X-API-Key": "admin-token"}

    def get(**p):
        return client.get("/api/library/playlists", params=p, headers=h).json()["playlists"]

    first = get()
    assert get() == first and calls == [500]  # la segunda, de la caché
    assert get(limit=10) == first and calls == [500]  # menos de lo pedido: también vale
    # Añadir una canción ajusta el número sin volver a pedir la lista
    before = next(p for p in first if p["playlistId"] == "PLa").get("trackCount")
    client.post("/api/library/playlist/PLa/add", json={"videoId": "dQw4w9WgXcQ"}, headers=h)
    after = next(p for p in get() if p["playlistId"] == "PLa").get("trackCount")
    assert calls == [500] and (before, after) == (3, 4)
    # Crear una playlist invalida; `fresh` fuerza
    client.post("/api/library/playlist", json={"title": "Nueva"}, headers=h)
    get()
    assert calls == [500, 500]
    get(fresh="true")
    assert calls == [500, 500, 500]
