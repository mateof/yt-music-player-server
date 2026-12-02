"""Álbumes con videoclips: cada tema lleva su pista de audio (no el vídeo, ni el mismo id en dos temas)."""

ATV, OMV = "MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"


def _t(vid, title, secs, kind=ATV, **extra):
    return {"videoId": vid, "title": title, "duration_seconds": secs, "videoType": kind, **extra}


class FakeYT:
    def __init__(self, album, audio):
        self.album, self.audio, self.playlists = album, audio, []

    def get_album(self, browse_id):
        return {"title": "Crises", "artists": [{"name": "Mike Oldfield", "id": "UC1"}], "audioPlaylistId": "OLAK5uy_x", **self.album}

    def get_playlist(self, playlist_id, limit=100):
        self.playlists.append(playlist_id)
        return {"tracks": self.audio}


def test_album_uses_audio_tracks(monkeypatch):
    from services import youtube_music as y

    album = {"tracks": [
        _t("atv1", "Crises", 1258),
        _t("omvSOTW", "Shadow On The Wall", 195, OMV, views="22M"),
        _t("omvSOTW", 'Shadow On The Wall (12" Single / Remastered 2013)', 310, OMV, views="22M"),
        _t("omvX", "Tema sin pista", 200, OMV),
    ]}
    audio = [
        _t("atv1", "Crises", 1258),
        _t("atvSOTW", "Shadow On The Wall", 195),
        _t("atv12", 'Shadow On The Wall (12" Single / Remastered 2013)', 310),
        _t("atvOtro", "Otro tema", 200),  # no cuadra el título: se queda el vídeo
    ]
    fake = FakeYT(album, audio)
    monkeypatch.setattr(y, "_get_ytmusic", lambda require_auth=False: fake)

    tracks = y.get_album("MPREb_x")["tracks"]
    assert [t["videoId"] for t in tracks] == ["atv1", "atvSOTW", "atv12", "omvX"]
    assert "views" not in tracks[2]  # eran las del videoclip
    assert fake.playlists == ["OLAK5uy_x"]


def test_album_without_videos_skips_playlist(monkeypatch):
    from services import youtube_music as y

    fake = FakeYT({"tracks": [_t("atv1", "Crises", 1258), _t("atv2", "Mistake", 178)]}, [])
    monkeypatch.setattr(y, "_get_ytmusic", lambda require_auth=False: fake)
    assert [t["videoId"] for t in y.get_album("MPREb_x")["tracks"]] == ["atv1", "atv2"]
    assert fake.playlists == []
