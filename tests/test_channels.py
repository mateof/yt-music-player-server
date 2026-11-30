"""Canales: búsqueda («profiles») y suscripción (artistas y canales de YouTube)."""

CID = "UCaY_-ksFSQtTGk0y1HA_3YQ"
HEADER = {"header": {"musicVisualHeaderRenderer": {"subscriptionButton": {"subscribeButtonRenderer": {
    "subscribed": True, "enabled": True, "channelId": CID,
    "longSubscriberCountText": {"runs": [{"text": "17.5M subscribers"}]},
}}}}}


class FakeYT:
    def __init__(self):
        self.calls = []

    def _send_request(self, endpoint, body, *a, **kw):
        self.calls.append(("browse", body["browseId"]))
        return HEADER

    def subscribe_artists(self, ids):
        self.calls.append(("sub", ids))
        return {}

    def unsubscribe_artists(self, ids):
        self.calls.append(("unsub", ids))
        return {}

    def search(self, query, filter=None, limit=20):
        if filter == "profiles":
            return [{"resultType": "profile", "title": "Ibai", "name": "@IbaiLlanos", "browseId": CID, "thumbnails": []}]
        return []


def test_subscription_flow(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    fake = FakeYT()
    monkeypatch.setattr(yt, "get_authenticated_ytmusic", lambda: fake)
    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: fake)

    r = client.get(f"/api/podcasts/channel/{CID}/subscription")
    assert r.status_code == 200
    assert r.json() == {"channelId": CID, "subscribed": True, "subscribers": 17_500_000, "canSubscribe": True}
    assert client.put(f"/api/podcasts/channel/{CID}/subscription").json()["subscribed"] is True
    assert client.delete(f"/api/podcasts/channel/{CID}/subscription").json()["subscribed"] is False
    assert ("sub", [CID]) in fake.calls and ("unsub", [CID]) in fake.calls
    assert client.put("/api/podcasts/channel/nope/subscription").status_code == 400


def test_subscription_without_login(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    fake = FakeYT()
    monkeypatch.setattr(yt, "get_authenticated_ytmusic", lambda: None)
    monkeypatch.setattr(yt, "_ytmusic_public", fake)
    assert client.get(f"/api/podcasts/channel/{CID}/subscription").json()["subscribed"] is None
    assert client.put(f"/api/podcasts/channel/{CID}/subscription").status_code == 401
    assert not any(c[0] == "sub" for c in fake.calls)


def test_channel_search(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    fake = FakeYT()
    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: fake)
    d = client.get("/api/search/category/channels", params={"q": "ibai"}).json()
    assert d["results"][0] == {"channelId": CID, "title": "Ibai", "handle": "@IbaiLlanos", "thumbnail": None, "type": "channel"}
    assert client.get("/api/search/all", params={"q": "ibai"}).json()["channels"][0]["channelId"] == CID


def test_podcast_author_and_artist_channel(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    class Fake:
        def get_podcast(self, pid, limit=None):
            return {"title": "La Ruina", "author": {"name": "La Ruina", "id": CID}, "episodes": []}

        def get_channel(self, cid):
            raise KeyError("musicVisualHeaderRenderer")

        def get_artist(self, cid):
            return {"name": "Artista", "thumbnails": []}

    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: Fake())
    d = client.get("/api/podcasts/podcast/MPSPPLAQtkVJ-VkG1OZqjW3YtArZiaP5FnpmhI").json()
    assert d["author"] == "La Ruina" and d["authorId"] == CID
    info = client.get(f"/api/podcasts/channel/{CID}").json()
    assert info["isArtist"] is True and info["title"] == "Artista"
