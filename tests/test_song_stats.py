"""Reproducciones de la comunidad: de los datos de YouTube Music y, si no, de get_song (guardado)."""
import time


def test_count_parsing():
    from services.youtube_music import _count, _format_song

    assert _count("1.2M") == 1_200_000
    assert _count("38K plays") == 38_000
    assert _count("1,234") == 1234
    assert _count("2.1B views") == 2_100_000_000
    assert _count(None) is None and _count("abc") is None
    assert _format_song({"videoId": "a" * 11, "title": "x", "views": "3.4M"})["views"] == 3_400_000
    assert "views" not in _format_song({"videoId": "a" * 11, "title": "x"})


def test_stats_endpoint(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import episode_meta
    from services import youtube_music as yt

    calls = []

    def get_song(video_id):
        calls.append(video_id)
        if video_id == "bbbbbbbbbbb":
            raise RuntimeError("no disponible")
        return {
            "videoDetails": {"viewCount": "12345", "lengthSeconds": "200", "author": "A"},
            "microformat": {"microformatDataRenderer": {"publishDate": "2024-01-02T00:00:00-08:00"}},
        }

    monkeypatch.setattr(yt._get_ytmusic(), "get_song", get_song)
    episode_meta._mem.clear()
    r = client.post("/api/songs/stats", json={"ids": ["aaaaaaaaaaa", "bbbbbbbbbbb", "no válido"]})
    assert r.status_code == 200
    stats = r.json()["stats"]
    assert stats == {"aaaaaaaaaaa": {"views": 12345, "publishedAt": "2024-01-02T08:00:00Z", "durationSeconds": 200}}
    assert sorted(calls) == ["aaaaaaaaaaa", "bbbbbbbbbbb"]
    # Segunda vez: de la caché, sin pedir nada
    calls.clear()
    assert client.post("/api/songs/stats", json={"ids": ["aaaaaaaaaaa"]}).json()["stats"]["aaaaaaaaaaa"]["views"] == 12345
    assert calls == []
    # Antiguas: se devuelven igual y se refrescan en segundo plano
    episode_meta._mem["aaaaaaaaaaa"]["at"] = time.time() - episode_meta.STALE - 1
    assert client.post("/api/songs/stats", json={"ids": ["aaaaaaaaaaa"]}).json()["stats"]["aaaaaaaaaaa"]["views"] == 12345
    for _ in range(50):
        if calls:
            break
        time.sleep(0.05)
    assert calls == ["aaaaaaaaaaa"]


def test_stats_limit(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    assert client.post("/api/songs/stats", json={"ids": ["a" * 11] * 101}).status_code == 422
