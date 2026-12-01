"""Calidad y formato del audio que se reproduce (para mostrarlo en el reproductor).

- Fichero (caché del servidor o descargas): se leen las cabeceras con mutagen (rápido, sin decodificar).
- Reenviado desde YouTube: los datos del formato que yt-dlp ya obtuvo al extraer la URL.
El audio de la caché es byte a byte el mismo formato que se reenvía (misma selección, sin recodificar).
"""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Códecs: nombre de yt-dlp / mutagen → nombre legible
_CODECS = {
    "mp4a.40.2": "AAC-LC",
    "mp4a.40.5": "HE-AAC",
    "mp4a.40.29": "HE-AACv2",
    "mp4a.40.34": "MP3",
    "mp4a.69": "MP3",
    "mp4a.6b": "MP3",
    "opus": "Opus",
    "vorbis": "Vorbis",
    "flac": "FLAC",
    "alac": "ALAC",
    "mp3": "MP3",
    "ac-3": "AC-3",
    "ec-3": "E-AC-3",
}


_LOSSLESS = {"FLAC", "ALAC", "PCM"}


def codec_name(raw: str | None) -> str | None:
    if not raw or raw == "none":
        return None
    key = raw.lower()
    if key in _CODECS:
        return _CODECS[key]
    if key.startswith("mp4a.40"):
        return "AAC"
    return raw


def _mutagen_codec(f) -> str | None:
    info = f.info
    raw = getattr(info, "codec", None)  # MP4: "mp4a.40.2", "alac"…
    if raw:
        return codec_name(raw)
    name = type(f).__name__.lower()  # MP3, FLAC, OggOpus, OggVorbis, WAVE, AIFF…
    for key, label in (("mp3", "MP3"), ("flac", "FLAC"), ("opus", "Opus"), ("vorbis", "Vorbis"), ("wave", "PCM"), ("aiff", "PCM")):
        if key in name:
            return label
    return None


def file_info(path: Path) -> dict:
    """Formato de un fichero de audio. Lo que no se pueda leer queda en None (p. ej. WebM con mutagen)."""
    out: dict = {
        "container": path.suffix.lstrip(".").lower() or None,
        "codec": None,
        "bitrateKbps": None,
        "sampleRate": None,
        "channels": None,
        "bitsPerSample": None,
        "sizeBytes": None,
    }
    try:
        out["sizeBytes"] = path.stat().st_size
    except OSError:
        pass
    try:
        from mutagen import File

        f = File(path)
        if f is None or f.info is None:
            return out
        info = f.info
        out["codec"] = _mutagen_codec(f)
        bitrate = getattr(info, "bitrate", 0) or 0
        length = getattr(info, "length", 0) or 0
        if not bitrate and length and out["sizeBytes"]:
            bitrate = out["sizeBytes"] * 8 / length  # media aproximada
        out["bitrateKbps"] = round(bitrate / 1000) if bitrate else None
        out["sampleRate"] = getattr(info, "sample_rate", None) or None
        out["channels"] = getattr(info, "channels", None) or None
        # Solo tiene sentido sin pérdida (en AAC/MP3/Opus mutagen da un valor nominal)
        if out["codec"] in _LOSSLESS:
            out["bitsPerSample"] = getattr(info, "bits_per_sample", None) or None
    except Exception as e:
        logger.debug("No se pudo leer el formato de %s: %s", path.name, e)
    return out


def stream_format(info: dict) -> dict:
    """Formato del audio que yt-dlp eligió (resultado de get_audio_stream_url)."""
    abr = info.get("abr")
    return {
        "container": info.get("ext"),
        "codec": codec_name(info.get("acodec")),
        "bitrateKbps": round(abr) if abr else None,
        "sampleRate": info.get("asr"),
        "channels": info.get("channels"),
        "bitsPerSample": None,
        "sizeBytes": info.get("filesize"),
        "formatId": info.get("formatId"),
    }


SCOPE = "audio_format"


def remember(video_id: str, info: dict) -> None:
    """Guarda el formato del audio descargado a la caché (mutagen no lee WebM/Opus)."""
    import db

    fmt = (info.get("requested_formats") or [info])[0]
    db.set_setting(video_id, {
        "ext": fmt.get("ext"), "acodec": fmt.get("acodec"), "abr": fmt.get("abr") or fmt.get("tbr"),
        "asr": fmt.get("asr"), "channels": fmt.get("audio_channels"), "formatId": fmt.get("format_id"),
    }, scope=SCOPE)


def remembered(video_id: str) -> dict | None:
    import db

    data = db.get_setting(video_id, None, scope=SCOPE)
    return stream_format(data) if data else None


def merge(primary: dict, fallback: dict | None) -> dict:
    """Completa los huecos de `primary` con `fallback` (p. ej. WebM de la caché + datos de yt-dlp)."""
    if not fallback:
        return primary
    out = dict(primary)
    for k, v in fallback.items():
        if out.get(k) is None and v is not None:
            out[k] = v
    return out
