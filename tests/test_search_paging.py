"""Búsqueda por categoría paginada (scroll infinito en la web)."""


def _fake_search(total, calls):
    def search(query, filter=None, limit=20):
        calls.append(limit)
        n = min(limit, total)
        return [{"resultType": "playlist", "playlistId": f"PL{i:04d}", "title": f"Lista {i}",
                 "author": "a", "thumbnails": []} for i in range(n)]
    return search


def test_category_pages_until_exhausted(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    calls: list[int] = []
    monkeypatch.setattr(yt._ytmusic_public, "search", _fake_search(75, calls))
    seen, offset, pages = [], 0, 0
    while offset is not None:
        r = client.get("/api/search/category/playlists", params={"q": "rock", "offset": offset}).json()
        seen += [p["playlistId"] for p in r["results"]]
        offset = r["nextOffset"]
        pages += 1
        assert r["hasMore"] == (offset is not None)
    assert len(seen) == 75 and len(set(seen)) == 75 and pages == 4
    assert calls == [20, 60, 140]  # crece y luego sale de memoria


def test_category_rejects_unknown(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    assert client.get("/api/search/category/uploads", params={"q": "x"}).status_code == 422
