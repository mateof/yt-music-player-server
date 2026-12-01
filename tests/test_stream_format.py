"""Formato de reproducción (m4a/Opus), variante m4a para clientes sin Opus y audio Premium."""

import pytest


class FakeYDL:
    """yt_dlp.YoutubeDL de mentira: guarda las opciones y devuelve un formato."""
    calls: list = []
    fail_with_cookies = False

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False, process=True):
        FakeYDL.calls.append(self.opts)
        if self.opts.get("cookiefile"):
            with open(self.opts["cookiefile"], encoding="utf-8") as f:
                FakeYDL.cookies = f.read()
            if FakeYDL.fail_with_cookies:
                raise RuntimeError("cookies caducadas")
        return {"title": "t", "url": "https://x/a", "ext": "webm", "acodec": "opus", "abr": 160,
                "formats": [{"format_id": "251"}, {"format_id": "774"}]}


@pytest.fixture
def env(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, data = app_env("")
    import yt_dlp

    from services import downloader

    FakeYDL.calls = []
    FakeYDL.fail_with_cookies = False
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)
    downloader._stream_info_cache.clear()
    return client


def test_stream_format_setting(env):
    from services.downloader import STREAM_FORMATS, get_audio_stream_url, stream_format

    assert stream_format() == "m4a"
    assert env.put("/api/settings/server", json={"stream_format": "flac"}).status_code == 400
    r = env.put("/api/settings/server", json={"stream_format": "opus"})
    assert r.status_code == 200 and r.json()["stream_format"] == "opus"
    assert stream_format() == "opus" and stream_format("m4a") == "m4a"

    get_audio_stream_url("aaaaaaaaaaa")
    get_audio_stream_url("aaaaaaaaaaa", "m4a")
    get_audio_stream_url("aaaaaaaaaaa")  # en memoria: no se extrae otra vez
    assert [c["format"] for c in FakeYDL.calls] == [STREAM_FORMATS["opus"], STREAM_FORMATS["m4a"]]
    assert not any("cookiefile" in c for c in FakeYDL.calls)


def test_compat_skips_other_format_cache(env, monkeypatch, tmp_path):
    from routers import stream

    webm = tmp_path / "aaaaaaaaaaa.webm"
    webm.write_bytes(b"x")
    monkeypatch.setattr(stream, "get_cached_path", lambda vid: webm)
    assert stream._compatible_cache("aaaaaaaaaaa", None) == webm
    assert stream._compatible_cache("aaaaaaaaaaa", "m4a") is None
    m4a = tmp_path / "bbbbbbbbbbb.m4a"
    m4a.write_bytes(b"x")
    monkeypatch.setattr(stream, "get_cached_path", lambda vid: m4a)
    assert stream._compatible_cache("bbbbbbbbbbb", "m4a") == m4a
    assert env.get("/api/stream/aaaaaaaaaaa?compat=flac").status_code == 422


def test_netscape_cookies():
    from services.premium import _netscape

    text = _netscape("SAPISID=abc; __Secure-3PAPISID=d=e; raro; HSID=x")
    rows = [line.split("\t") for line in text.splitlines()[1:]]
    assert [(r[0], r[3], r[5], r[6]) for r in rows] == [
        (".youtube.com", "TRUE", "SAPISID", "abc"),
        (".youtube.com", "TRUE", "__Secure-3PAPISID", "d=e"),
        (".youtube.com", "FALSE", "HSID", "x"),
    ]


def _connect(monkeypatch, cookie="SAPISID=abc; HSID=x"):
    from services import auth

    monkeypatch.setattr(auth, "_read_auth", lambda user=None: {"cookie": cookie})


def test_premium_check_and_enable(env, monkeypatch):
    # Sin cuenta conectada: no hay Premium y no se puede activar
    r = env.get("/api/settings/premium")
    assert r.status_code == 200 and r.json()["available"] is False and r.json()["error"] == "not_connected"
    assert env.put("/api/settings/server", json={"stream_premium": True}).status_code == 400

    # Cuenta con Premium (la extracción con sus cookies da el formato 774)
    _connect(monkeypatch)
    r = env.get("/api/settings/premium?refresh=true")
    assert r.json()["available"] is True and r.json()["enabled"] is False
    assert "SAPISID\tabc" in FakeYDL.cookies
    r = env.put("/api/settings/server", json={"stream_premium": True})
    assert r.status_code == 200 and r.json()["stream_premium"] is True and r.json()["stream_premium_user"]
    status = env.get("/api/settings/premium").json()
    assert status["enabled"] is True and status["mine"] is True

    # Con Premium activado, el audio se pide con las cookies y el formato Premium primero
    from services.downloader import STREAM_FORMATS, get_audio_stream_url

    FakeYDL.calls = []
    get_audio_stream_url("ccccccccccc")
    assert FakeYDL.calls[0]["format"] == "141/" + STREAM_FORMATS["m4a"] and FakeYDL.calls[0]["cookiefile"]

    # Si con la cuenta falla, se pide sin sesión
    FakeYDL.calls = []
    FakeYDL.fail_with_cookies = True
    info = get_audio_stream_url("ddddddddddd")
    assert info["url"] == "https://x/a"
    assert [bool(c.get("cookiefile")) for c in FakeYDL.calls] == [True, False]
    assert FakeYDL.calls[1]["format"] == STREAM_FORMATS["m4a"]

    # Desactivar
    r = env.put("/api/settings/server", json={"stream_premium": False})
    assert r.json()["stream_premium"] is False and r.json()["stream_premium_user"] is None


def test_premium_not_available(env, monkeypatch):
    _connect(monkeypatch)

    def no_premium(self, url, download=False, process=True):
        return {"formats": [{"format_id": "140"}, {"format_id": "251"}]}

    monkeypatch.setattr(FakeYDL, "extract_info", no_premium)
    assert env.get("/api/settings/premium?refresh=true").json()["available"] is False
    assert env.put("/api/settings/server", json={"stream_premium": True}).status_code == 400
