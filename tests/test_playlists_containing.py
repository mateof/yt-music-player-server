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
    assert r.status_code == 200 and r.json() == {"playlistIds": ["PLb", "PLc"]}
    assert sent == [("playlist/get_add_to_playlist", {"videoIds": ["dQw4w9WgXcQ"]})]

    bad = client.get("/api/library/playlists/containing/x'y", headers={"X-API-Key": "admin-token"})
    assert bad.status_code in (400, 422)
