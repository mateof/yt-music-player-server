"""Álbum de una canción que llega sin él: pista de `next`, búsqueda para los vídeos y caché."""

ALBUM = {"name": "A Night At The Opera", "id": "MPREb_eEpQf8QskKl"}
QUEEN = [{"name": "Queen", "id": "UCx"}]


def test_match_song():
    from services.song_album import clean_title, match_song

    assert clean_title("Bohemian Rhapsody (Official Video Remastered)") == "bohemian rhapsody"
    assert clean_title("Don't Stop Me Now [Remastered 2011]") == "don t stop me now"
    results = [
        {"title": "Bohemian Rhapsody", "artists": [{"name": "Panic! At The Disco"}], "album": {"name": "Suicide Squad", "id": "MPREb_x"}},
        {"title": "Bohemian Rhapsody (Live)", "artists": QUEEN, "album": {"name": "Live", "id": "MPREb_y"}},
        {"title": "Bohemian Rhapsody", "artists": QUEEN, "album": ALBUM},
    ]
    assert match_song(results, "Bohemian Rhapsody (Official Video)", {"queen"}) == ALBUM
    # Otro título u otro artista: mejor sin álbum que uno equivocado
    assert match_song(results, "Killer Queen", {"queen"}) is None
    assert match_song(results[:1], "Bohemian Rhapsody", {"queen"}) is None


def test_endpoint_and_cache(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import song_album
    from services import youtube_music as yt

    watch_calls, searches = [], []
    tracks = {
        "aaaaaaaaaaa": {"videoId": "aaaaaaaaaaa", "title": "Bohemian Rhapsody", "artists": QUEEN, "album": ALBUM},
        "bbbbbbbbbbb": {"videoId": "bbbbbbbbbbb", "title": "Bohemian Rhapsody (Official Video)", "artists": QUEEN, "album": None},
        "ccccccccccc": {"videoId": "ccccccccccc", "title": "Vlog 12", "artists": [{"name": "Alguien"}], "album": None},
    }

    def watch(videoId, limit=25, **_):
        watch_calls.append(videoId)
        if videoId == "ddddddddddd":
            raise RuntimeError("no disponible")
        return {"tracks": [tracks[videoId]]}

    def search(query, filter=None, limit=20, **_):
        searches.append((query, filter))
        return [{"title": "Bohemian Rhapsody", "artists": QUEEN, "album": ALBUM}]

    monkeypatch.setattr(yt._ytmusic_public, "get_watch_playlist", watch)
    monkeypatch.setattr(yt._ytmusic_public, "search", search)
    song_album._mem.clear()

    assert client.get("/api/song/aaaaaaaaaaa/album").json() == {"album": ALBUM}
    assert searches == []  # la canción ya lo trae: sin búsqueda
    # Videoclip: se busca la canción y se toma su álbum
    assert client.get("/api/song/bbbbbbbbbbb/album").json() == {"album": ALBUM}
    assert searches == [("bohemian rhapsody queen", "songs")]
    # Sin canción equivalente / error: null
    assert client.get("/api/song/ccccccccccc/album").json() == {"album": None}
    assert client.get("/api/song/ddddddddddd/album").json() == {"album": None}
    assert client.get("/api/song/no%20valido/album").status_code in (400, 422)

    # Guardados (también los que no tienen): no se vuelven a pedir
    n = len(watch_calls)
    for v in ("aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"):
        client.get(f"/api/song/{v}/album")
    assert len(watch_calls) == n
    song_album._mem.clear()
    assert client.get("/api/song/bbbbbbbbbbb/album").json() == {"album": ALBUM}
    assert len(watch_calls) == n
