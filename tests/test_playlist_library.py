"""Guardar en la biblioteca playlists de otros (como «Guardar en la biblioteca» de YouTube Music)."""

MINE = "PLmine0000000000000000000000000001"
SAVED = "PLsaved000000000000000000000000002"
PUBLIC = "PLpublic00000000000000000000000003"


class FakeYT:
    def __init__(self):
        self.calls = []
        self.library = [
            {"playlistId": MINE, "title": "Mía", "count": "3", "owned": True, "description": "Mateo • 3 canciones"},
            {"playlistId": SAVED, "title": "Éxitos", "count": "50", "owned": False, "description": "Spotify • 50 canciones"},
        ]

    def get_library_playlists(self, limit=None):
        self.calls.append("library")
        return [dict(p) for p in self.library]

    def rate_playlist(self, playlist_id, rating):
        self.calls.append((playlist_id, rating))
        if rating == "LIKE":
            self.library.append({"playlistId": playlist_id, "title": "Pública", "owned": False})
        else:
            self.library = [p for p in self.library if p["playlistId"] != playlist_id]
        return {}


def _setup(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    fake = FakeYT()
    monkeypatch.setattr(yt, "get_authenticated_ytmusic", lambda: fake)
    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: fake)
    yt._playlists_cache.clear()
    return client, fake


def test_library_marks_owned_and_author(app_env, monkeypatch):
    client, _ = _setup(app_env, monkeypatch)
    playlists = {p["playlistId"]: p for p in client.get("/api/library/playlists").json()["playlists"]}
    assert playlists[MINE]["owned"] is True and "author" not in playlists[MINE]
    assert playlists[SAVED]["owned"] is False and playlists[SAVED]["author"] == "Spotify"


def test_save_and_unsave_public_playlist(app_env, monkeypatch):
    client, fake = _setup(app_env, monkeypatch)
    url = f"/api/library/playlist/{PUBLIC}/library"
    assert client.get(url).json() == {"playlistId": PUBLIC, "saved": False, "owned": False, "canSave": True}

    assert client.put(url).json() == {"playlistId": PUBLIC, "saved": True}
    assert (PUBLIC, "LIKE") in fake.calls
    # La caché de la biblioteca se invalida: ya aparece como guardada
    assert client.get(url).json()["saved"] is True
    assert PUBLIC in [p["playlistId"] for p in client.get("/api/library/playlists").json()["playlists"]]

    assert client.delete(url).json() == {"playlistId": PUBLIC, "saved": False}
    assert (PUBLIC, "INDIFFERENT") in fake.calls
    assert client.get(url).json()["saved"] is False


def test_own_and_special_playlists_cannot_be_saved(app_env, monkeypatch):
    client, fake = _setup(app_env, monkeypatch)
    assert client.get(f"/api/library/playlist/{MINE}/library").json() == {
        "playlistId": MINE, "saved": True, "owned": True, "canSave": False}
    assert client.delete(f"/api/library/playlist/{MINE}/library").status_code == 400
    assert client.put("/api/library/playlist/RDAMVMdQw4w9WgXcQ/library").status_code == 400
    assert client.put("/api/library/playlist/LM/library").status_code == 400
    assert client.put("/api/library/playlist/bad%20id!/library").status_code == 400
    assert not any(isinstance(c, tuple) for c in fake.calls)
    # Las playlists oficiales de YouTube Music (RDCLAK…) sí se guardan
    assert client.put("/api/library/playlist/RDCLAK5uy_kmPRjHDECIcuVwnKsx2Ng7fyNgFKWNJFs/library").json()["saved"] is True


def test_saved_state_without_login(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    monkeypatch.setattr(yt, "get_authenticated_ytmusic", lambda: None)
    assert client.get(f"/api/library/playlist/{PUBLIC}/library").json()["saved"] is None
