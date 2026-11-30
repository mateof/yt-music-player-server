"""Artista: «Ver todo» de álbumes y sencillos."""

CID = "UCEPMVbUzImPl4p8k4LkGevA"


def _two_row(title, browse_id, subtitle, link_in_title=True):
    run = {"text": title}
    nav = {"browseEndpoint": {"browseId": browse_id}}
    item = {"title": {"runs": [run]}, "subtitle": {"runs": [{"text": t} for t in subtitle]},
            "thumbnailRenderer": {"musicThumbnailRenderer": {"thumbnail": {"thumbnails": [{"url": "u"}]}}}}
    if link_in_title:
        run["navigationEndpoint"] = nav
    else:
        item["navigationEndpoint"] = nav
    return {"musicTwoRowItemRenderer": item}


class FakeYT:
    def __init__(self, broken=False):
        self.broken = broken

    def get_artist(self, cid):
        return {
            "name": "Queen",
            "songs": {"browseId": "VLOLAK5uy_x", "results": []},
            "albums": {"browseId": "MPAD" + cid, "params": "pA",
                       "results": [{"browseId": "MPREb_1", "title": "A1", "year": "1975"}]},
            "singles": {"results": [{"browseId": "MPREb_s1", "title": "S1"}]},
        }

    def get_artist_albums(self, browse_id, params, limit=100):
        assert limit is None
        if self.broken:
            raise KeyError("navigationEndpoint")
        return [{"browseId": "MPREb_1", "title": "A1", "year": "1975", "type": "Album", "thumbnails": []},
                {"browseId": "MPREb_2", "title": "A2", "type": "Album"},
                {"browseId": "MPREb_1", "title": "A1 (repetido)"}]

    def _send_request(self, endpoint, body, *a, **kw):
        return {"contents": [{"gridRenderer": {"items": [
            _two_row("A1", "MPREb_1", ["Album", " • ", "1975"]),
            _two_row("Cover", "MPREb_9", ["Single", " • ", "2020"], link_in_title=False),
            _two_row("Sin enlace", "", ["Single"]),
        ]}}]}


def _setup(app_env, monkeypatch, fake):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    yt._full_cache.clear()
    monkeypatch.setattr(yt, "_get_ytmusic", lambda require_auth=False: fake)
    return client


def test_artist_more_flags_and_releases(app_env, monkeypatch):
    client = _setup(app_env, monkeypatch, FakeYT())
    a = client.get(f"/api/artist/{CID}").json()
    assert a["albumsMore"] is True and a["singlesMore"] is False
    albums = client.get(f"/api/artist/{CID}/albums").json()["results"]
    assert [x["albumId"] for x in albums] == ["MPREb_1", "MPREb_2"]
    assert albums[0]["year"] == "1975"
    # Sin «más»: los de la ficha
    singles = client.get(f"/api/artist/{CID}/singles").json()["results"]
    assert [x["albumId"] for x in singles] == ["MPREb_s1"]
    assert client.get(f"/api/artist/{CID}/videos").status_code == 422


def test_releases_tolerant_fallback(app_env, monkeypatch):
    client = _setup(app_env, monkeypatch, FakeYT(broken=True))
    albums = client.get(f"/api/artist/{CID}/albums").json()["results"]
    assert [(x["albumId"], x["type"], x["year"]) for x in albums] == [
        ("MPREb_1", "Album", "1975"), ("MPREb_9", "Single", "2020")]
