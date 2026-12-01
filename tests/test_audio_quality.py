"""Calidad y formato del audio que se reproduce (caché, YouTube y descargas)."""

import shutil
import subprocess

import pytest

from services import audio_quality as q

YT_INFO = {"ext": "m4a", "acodec": "mp4a.40.2", "abr": 129.5, "asr": 44100, "channels": 2, "filesize": 5_000_000, "formatId": "140"}


def test_codec_names():
    assert q.codec_name("mp4a.40.2") == "AAC-LC"
    assert q.codec_name("mp4a.40.5") == "HE-AAC"
    assert q.codec_name("mp4a.40.99") == "AAC"
    assert q.codec_name("opus") == "Opus"
    assert q.codec_name("none") is None and q.codec_name(None) is None
    assert q.codec_name("raro") == "raro"


def test_stream_format_and_merge():
    data = q.stream_format(YT_INFO)
    assert data == {
        "container": "m4a", "codec": "AAC-LC", "bitrateKbps": 130, "sampleRate": 44100,
        "channels": 2, "bitsPerSample": None, "sizeBytes": 5_000_000, "formatId": "140",
    }
    merged = q.merge({"container": "webm", "codec": None, "bitrateKbps": None}, {"codec": "Opus", "bitrateKbps": 160, "container": "x"})
    assert merged == {"container": "webm", "codec": "Opus", "bitrateKbps": 160}


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="sin ffmpeg")
@pytest.mark.parametrize("ext,args,codec,lossless", [
    ("m4a", ["-c:a", "aac", "-b:a", "128k"], "AAC-LC", False),
    ("mp3", ["-c:a", "libmp3lame", "-b:a", "192k"], "MP3", False),
    ("flac", ["-c:a", "flac", "-sample_fmt", "s16"], "FLAC", True),
])
def test_file_info(tmp_path, ext, args, codec, lossless):
    path = tmp_path / f"tono.{ext}"
    cmd = ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000", "-ac", "2", *args, str(path)]
    if subprocess.run(cmd, capture_output=True).returncode != 0:
        pytest.skip(f"ffmpeg sin codificador para {ext}")
    data = q.file_info(path)
    assert data["container"] == ext
    assert data["codec"] == codec
    assert data["sampleRate"] == 48000 and data["channels"] == 2
    assert data["bitrateKbps"] and data["sizeBytes"] == path.stat().st_size
    assert (data["bitsPerSample"] == 16) if lossless else data["bitsPerSample"] is None


def test_unreadable_file(tmp_path):
    path = tmp_path / "x.webm"
    path.write_bytes(b"\x1aE\xdf\xa3" + b"\0" * 64)
    data = q.file_info(path)
    assert data["container"] == "webm" and data["codec"] is None and data["sizeBytes"] == 68


def test_quality_endpoint(app_env, monkeypatch, tmp_path):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from routers import stream
    from services import downloader

    # Reenviado desde YouTube: el formato de la extracción
    monkeypatch.setattr(stream, "get_cached_path", lambda vid: None)
    monkeypatch.setattr(downloader, "peek_stream_info", lambda vid, compat=None: YT_INFO)
    r = client.get("/api/stream/aaaaaaaaaaa/quality")
    assert r.status_code == 200
    assert r.json()["source"] == "youtube" and r.json()["codec"] == "AAC-LC" and r.json()["formatId"] == "140"

    # Desde la caché: el fichero (aquí ilegible) completado con la extracción
    cached = tmp_path / "aaaaaaaaaaa.webm"
    cached.write_bytes(b"\0" * 10)
    monkeypatch.setattr(stream, "get_cached_path", lambda vid: cached)
    data = client.get("/api/stream/aaaaaaaaaaa/quality").json()
    assert data["source"] == "cache" and data["container"] == "webm" and data["codec"] == "AAC-LC" and data["sizeBytes"] == 10

    # Sin extracción posible
    monkeypatch.setattr(stream, "get_cached_path", lambda vid: None)
    monkeypatch.setattr(downloader, "peek_stream_info", lambda vid, compat=None: None)

    def boom(vid, compat=None):
        raise RuntimeError("no")

    monkeypatch.setattr(stream, "get_audio_stream_url", boom)
    assert client.get("/api/stream/aaaaaaaaaaa/quality").status_code == 404
    assert client.get("/api/stream/no%20valido/quality").status_code in (400, 422)


def test_local_quality_endpoint(app_env):
    client, data = app_env("")
    pl = data / "Mi lista"
    pl.mkdir(parents=True)
    (pl / "uno.mp3").write_bytes(b"ID3" + b"\0" * 100)
    r = client.get("/api/local/quality/Mi lista/uno.mp3")
    assert r.status_code == 200
    assert r.json()["source"] == "local" and r.json()["container"] == "mp3" and r.json()["sizeBytes"] == 103
    assert client.get("/api/local/quality/Mi lista/%2e%2e").status_code in (400, 404)
    assert client.get("/api/local/quality/Mi lista/no.mp3").status_code == 404


def test_remembered_format_for_cache(app_env, monkeypatch, tmp_path):
    client, _ = app_env("")
    from routers import stream
    from services import downloader

    q.remember("eeeeeeeeeee", {"ext": "webm", "acodec": "opus", "abr": 134.4, "asr": 48000, "audio_channels": 2, "format_id": "251"})
    cached = tmp_path / "eeeeeeeeeee.webm"
    cached.write_bytes(b"\0" * 10)
    monkeypatch.setattr(stream, "get_cached_path", lambda vid: cached)
    monkeypatch.setattr(downloader, "peek_stream_info", lambda vid, compat=None: None)
    data = client.get("/api/stream/eeeeeeeeeee/quality").json()
    assert data["source"] == "cache" and data["codec"] == "Opus" and data["bitrateKbps"] == 134
    assert data["sampleRate"] == 48000 and data["formatId"] == "251" and data["sizeBytes"] == 10
