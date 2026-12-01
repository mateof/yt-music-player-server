"""La letra se pide con la sesión y, si con ella no sale o falla, sin sesión."""

import pytest

from services import youtube_music as yt


class FakeClient:
    def __init__(self, lyrics_id=None, error=None, text="la la la"):
        self.lyrics_id, self.error, self.text = lyrics_id, error, text

    def get_watch_playlist(self, videoId, limit):
        if self.error:
            raise self.error
        return {"lyrics": self.lyrics_id}

    def get_lyrics(self, browse_id, timestamps=False):
        return {"lyrics": self.text, "source": "Fuente", "hasTimestamps": False}


@pytest.fixture
def clients(monkeypatch):
    def setup(auth, public):
        monkeypatch.setattr(yt, "get_authenticated_ytmusic", lambda: auth)
        monkeypatch.setattr(yt, "_ytmusic_public", public)

    return setup


def test_uses_session_when_it_has_lyrics(clients):
    clients(FakeClient("MPLY1", text="con sesión"), FakeClient("MPLY1", text="pública"))
    assert yt.get_lyrics("abcdefghijk")["lyrics"] == "con sesión"


def test_falls_back_to_public_without_lyrics_tab(clients):
    clients(FakeClient(None), FakeClient("MPLY1", text="pública"))
    assert yt.get_lyrics("abcdefghijk")["lyrics"] == "pública"


def test_falls_back_to_public_on_session_error(clients):
    clients(FakeClient(error=RuntimeError("400")), FakeClient("MPLY1", text="pública"))
    assert yt.get_lyrics("abcdefghijk")["lyrics"] == "pública"


def test_none_when_nobody_has_lyrics(clients):
    clients(FakeClient(None), FakeClient(None))
    assert yt.get_lyrics("abcdefghijk") is None


def test_raises_when_every_client_fails(clients):
    clients(FakeClient(error=RuntimeError("a")), FakeClient(error=RuntimeError("b")))
    with pytest.raises(RuntimeError):
        yt.get_lyrics("abcdefghijk")
