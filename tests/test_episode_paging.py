"""Páginas de episodios sin esperar a la lista completa (miles de episodios o varios podcasts)."""

import random


def _ep(i):
    return {"videoId": f"v{i:010d}", "title": f"Ep {i}", "duration": "10:00", "thumbnails": []}


def _walk(client, url, cont):
    ids, pages = [], 0
    while cont:
        page = client.get(url, params={"continuation": cont}, headers={"X-API-Key": "admin-token"}).json()
        ids += [e["videoId"] for e in page["episodes"]]
        cont, pages = page["continuation"], pages + 1
    return ids, pages


def test_podcast_pages_without_full_list(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    from services import youtube_music as ytm

    limits = []

    class FakeYT:
        def get_podcast(self, pid, limit=100):
            limits.append(limit)
            eps = [_ep(i) for i in range(250)]
            return {"title": "Pod", "episodes": eps[:limit] if limit else eps}

    monkeypatch.setattr(ytm, "_get_ytmusic", lambda *a, **k: FakeYT())
    warmed = []
    monkeypatch.setattr(ytm, "_warm_full", warmed.append)  # sin hilo: la lista completa «aún no está»
    ytm._full_cache.clear()

    page = client.get("/api/podcast/MPSPx/episodes", params={"continuation": "p:100"}, headers={"X-API-Key": "admin-token"}).json()
    assert [e["videoId"] for e in page["episodes"]] == [f"v{i:010d}" for i in range(100, 200)]
    assert page["hasMore"] and page["continuation"] == "p:200" and page["total"] is None
    assert limits == [200] and warmed == ["MPSPx"]  # solo lo necesario; la completa, en segundo plano

    ids, _ = _walk(client, "/api/podcast/MPSPx/episodes", "p:200")
    assert ids == [f"v{i:010d}" for i in range(200, 250)]
    assert None not in limits  # nunca la lista completa en la petición


def test_channel_pages_tab_first_then_podcasts_same_order(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("admin-token")
    from services import youtube_music as ytm

    podcast_calls = []

    class FakeYT:
        def get_channel(self, cid):
            return {"title": "Canal", "episodes": {"results": [_ep(i) for i in range(10)], "params": "P"},
                    "podcasts": {"results": [{"browseId": "MPSPa"}, {"browseId": "MPSPb"}]}}

        def get_channel_episodes(self, cid, params):
            # YouTube la devuelve cada vez con los más antiguos en otro orden
            old = [_ep(i) for i in range(100, 180)]
            random.shuffle(old)
            return [_ep(i) for i in range(100)] + old

        def get_podcast(self, pid, limit=100):
            podcast_calls.append(pid)
            eps = [_ep(i) for i in (range(0, 250) if pid == "MPSPa" else range(240, 300))]
            return {"title": pid, "episodes": eps[:limit] if limit else eps}

    monkeypatch.setattr(ytm, "_get_ytmusic", lambda *a, **k: FakeYT())
    monkeypatch.setattr(ytm, "_warm_full", lambda _id: None)
    ytm._full_cache.clear()

    first = client.get("/api/podcasts/channel/UCcanal/episodes", headers={"X-API-Key": "admin-token"}).json()
    ids = [e["videoId"] for e in first["episodes"]]
    # Las páginas de la pestaña no esperan a los podcasts del canal
    page = client.get("/api/podcasts/channel/UCcanal/episodes", params={"continuation": "p:10"}, headers={"X-API-Key": "admin-token"}).json()
    assert len(page["episodes"]) == 100 and page["hasMore"] and podcast_calls == []
    rest, _ = _walk(client, "/api/podcasts/channel/UCcanal/episodes", page["continuation"])
    ids += [e["videoId"] for e in page["episodes"]] + rest
    # Pestaña desordenada y lista completa después: ni repetidos ni huecos
    assert len(ids) == len(set(ids)) == 300
    assert set(podcast_calls) == {"MPSPa", "MPSPb"}
