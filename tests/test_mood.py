"""Estados de ánimo y géneros: secciones mixtas sin que un elemento raro tumbe la página."""
import json
from pathlib import Path

FIXTURE = Path(__file__).parent / "fixtures" / "mood_genre.json"


def test_genre_page_sections(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    raw = json.loads(FIXTURE.read_text(encoding="utf8"))
    calls = []

    def send(endpoint, body, *a, **kw):
        calls.append(body)
        return raw

    monkeypatch.setattr(yt._get_ytmusic(), "_send_request", send)
    r = client.get("/api/explore/mood/abc")
    assert r.status_code == 200
    d = r.json()
    assert calls[0]["params"] == "abc"
    kinds = [s["kind"] for s in d["sections"]]
    assert kinds.count("songs") == 2 and "albums" in kinds and kinds.count("playlists") == 2
    songs = next(s for s in d["sections"] if s["kind"] == "songs")
    assert all(i["videoId"] for i in songs["items"]) and songs["title"]
    albums = next(s for s in d["sections"] if s["kind"] == "albums")
    assert all(i["albumId"].startswith("MPRE") for i in albums["items"])
    # Compatibilidad: las playlists siguen viniendo en la lista plana (sin el elemento roto)
    assert d["playlists"] and all(p["playlistId"] for p in d["playlists"])
    assert "Sin enlace" not in [p["title"] for p in d["playlists"]]


def test_empty_mood_page(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import youtube_music as yt

    monkeypatch.setattr(yt._get_ytmusic(), "_send_request", lambda *a, **k: {})
    assert client.get("/api/explore/mood/x").json() == {"playlists": [], "sections": []}
