"""Podcasts: guardarlos en la biblioteca y relacionados (pestaña «Relacionado» de un episodio)."""

PID = "MPSPPLAQtkVJ-VkG1OZqjW3YtArZiaP5FnpmhI"
CID = "UCaw0csDOShCAEaC8S5ItIIQ"
VID = "DcVLsYus60A"


class FakeYT:
    def __init__(self):
        self.calls = []

    def get_podcast(self, pid, limit=None):
        return {"title": "La Ruina", "author": {"name": "La Ruina", "id": CID}, "saved": True,
                "episodes": [{"videoId": VID, "title": "Ep 1"}]}

    def rate_playlist(self, playlist_id, rating):
        self.calls.append((playlist_id, rating))
        return {}

    def _send_request(self, endpoint, body, *a, **kw):
        self.calls.append((endpoint, body))
        return {"contents": {"tabs": [
            {"tabRenderer": {"title": "Up next"}},
            {"tabRenderer": {"title": "Related", "endpoint": {"browseEndpoint": {"browseId": "MPPRxyz"}}}},
        ]}}

    def get_song_related(self, browse_id):
        return [
            {"title": "También te puede gustar", "contents": [
                {"title": "Otro episodio", "videoId": "3BYfAibqeTg", "duration": "1 hr", "date": "6d ago", "thumbnails": []},
                {"title": "El mismo", "videoId": VID, "thumbnails": []},
            ]},
            {"title": "Podcasts sugeridos", "contents": [
                {"title": "La Ruina", "browseId": PID, "podcastId": PID[4:], "channel": {"id": CID, "name": "La Ruina"}},
                {"title": "Otro", "browseId": "MPSPPL6PJg4k4pL5zlVX2xP", "podcastId": "PL6PJg4k4pL5zlVX2xP",
                 "channel": {"id": "UCRciVcT7snfYNFmDjOGmnkQ", "name": "Autor"}, "thumbnails": []},
            ]},
            {"title": "Sobre el podcast", "contents": "texto"},
        ]


def test_save_podcast(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    fake = FakeYT()
    monkeypatch.setattr(yt, "get_authenticated_ytmusic", lambda: fake)
    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: fake)
    assert client.get(f"/api/podcasts/podcast/{PID}/library").json() == {"podcastId": PID, "saved": True}
    assert client.put(f"/api/podcasts/podcast/{PID}/library").json()["saved"] is True
    assert client.delete(f"/api/podcasts/podcast/{PID}/library").json()["saved"] is False
    assert (PID[4:], "LIKE") in fake.calls and (PID[4:], "INDIFFERENT") in fake.calls
    assert client.put(f"/api/podcasts/podcast/{CID}/library").status_code == 400


def test_save_podcast_without_login(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    fake = FakeYT()
    monkeypatch.setattr(yt, "get_authenticated_ytmusic", lambda: None)
    monkeypatch.setattr(yt, "_ytmusic_public", fake)
    assert client.get(f"/api/podcasts/podcast/{PID}/library").json()["saved"] is None
    assert client.put(f"/api/podcasts/podcast/{PID}/library").status_code == 401
    assert not fake.calls


def test_related(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    fake = FakeYT()
    yt._related_cache.clear()
    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: fake)
    d = client.get(f"/api/podcasts/related/{PID}").json()
    # Sin el propio podcast ni el episodio de partida
    assert [p["podcastId"] for p in d["podcasts"]] == ["MPSPPL6PJg4k4pL5zlVX2xP"]
    assert d["podcasts"][0]["authorId"] == "UCRciVcT7snfYNFmDjOGmnkQ"
    assert [e["videoId"] for e in d["episodes"]] == ["3BYfAibqeTg"]
    nxt = [c[1] for c in fake.calls if c[0] == "next"][0]
    assert nxt["videoId"] == VID and nxt["playlistId"] == PID[4:]
    assert client.get("/api/podcasts/related/nope").status_code == 400
    assert client.get(f"/api/podcasts/related/{CID}", params={"videoId": "x"}).status_code == 400


def test_library_opens_podcast_page(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    class Fake:
        def get_library_podcasts(self, limit=100):
            return [
                {"title": "Auto", "channel": {"id": None, "name": "Auto playlist"}, "browseId": "VLSE"},
                {"title": "Temporada 7", "channel": {"id": CID, "name": "Autor"}, "browseId": PID, "thumbnails": []},
            ]

    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: Fake())
    d = client.get("/api/podcasts/library").json()["podcasts"]
    assert d == [{"podcastId": PID, "title": "Temporada 7", "author": "Autor", "authorId": CID,
                  "thumbnail": None, "type": "podcast"}]
