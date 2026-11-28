"""Reconocer canciones: ffmpeg -> wav -> huella Chromaprint -> AcoustID -> búsqueda en YouTube Music.

La huella se calcula con `fpcalc` si está instalado o, si no, con el muxer `chromaprint`
de ffmpeg (la imagen Docker lleva un ffmpeg mínimo compilado con Chromaprint y sin fpcalc).
Ambos usan el mismo algoritmo por defecto y la misma codificación (comprimida + base64).
"""

import json
import logging
import shutil
import subprocess
import tempfile
import wave
from functools import lru_cache
from pathlib import Path

import httpx

import config

logger = logging.getLogger(__name__)

ACOUSTID_URL = "https://api.acoustid.org/v2/lookup"
MAX_SECONDS = 20
MIN_SECONDS = 3


class RecognizeError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@lru_cache(maxsize=1)
def _ffmpeg_has_chromaprint() -> bool:
    if not shutil.which("ffmpeg"):
        return False
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-muxers"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split()[1:2] == ["chromaprint"] for line in r.stdout.splitlines() if line.strip())


def chromaprint_available() -> bool:
    """Hay forma de calcular huellas: fpcalc o ffmpeg con el muxer chromaprint."""
    return bool(shutil.which("ffmpeg")) and (bool(shutil.which("fpcalc")) or _ffmpeg_has_chromaprint())


def available() -> bool:
    return bool(config.ACOUSTID_API_KEY) and chromaprint_available()


def _wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / float(w.getframerate() or 1)


def _fingerprint_wav(wav: Path) -> str:
    if shutil.which("fpcalc"):
        fp = subprocess.run(["fpcalc", "-json", str(wav)], capture_output=True, timeout=60)
        if fp.returncode == 0:
            return json.loads(fp.stdout)["fingerprint"]
    fp = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(wav), "-f", "chromaprint", "-fp_format", "base64", "-"],
        capture_output=True, timeout=60,
    )
    out = fp.stdout.decode("ascii", "ignore").strip()
    if fp.returncode != 0 or not out:
        raise RecognizeError(400, "No se pudo calcular la huella del audio")
    return out


def fingerprint(audio: bytes, suffix: str = ".webm") -> tuple[int, str]:
    """(duración en s, huella) del audio recibido."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"in{suffix}"
        wav = Path(tmp) / "out.wav"
        src.write_bytes(audio)
        conv = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-t", str(MAX_SECONDS), "-ac", "1",
             "-ar", "44100", str(wav)],
            capture_output=True, timeout=60,
        )
        if conv.returncode != 0 or not wav.exists():
            raise RecognizeError(400, "No se pudo leer el audio (formatos: webm, ogg, mp4, wav)")
        duration = int(round(_wav_seconds(wav)))
        if duration < MIN_SECONDS:
            raise RecognizeError(400, "La grabación es demasiado corta (graba entre 5 y 20 s)")
        return duration, _fingerprint_wav(wav)


def lookup(duration: int, fp: str) -> dict | None:
    try:
        r = httpx.post(
            ACOUSTID_URL,
            data={"client": config.ACOUSTID_API_KEY, "duration": duration, "fingerprint": fp,
                  "meta": "recordings releasegroups compress", "format": "json"},
            timeout=15,
        )
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise RecognizeError(502, f"AcoustID no disponible ({type(e).__name__})")
    if data.get("status") != "ok":
        message = (data.get("error") or {}).get("message", "error")
        logger.warning("AcoustID respondió con error: %s", message)
        raise RecognizeError(502, "AcoustID rechazó la consulta (¿ACOUSTID_API_KEY válida?)")
    for result in sorted(data.get("results") or [], key=lambda x: -(x.get("score") or 0)):
        for rec in result.get("recordings") or []:
            if not rec.get("title"):
                continue
            artist = ", ".join(a.get("name", "") for a in rec.get("artists") or [] if a.get("name"))
            groups = rec.get("releasegroups") or []
            album = groups[0].get("title") if groups else None
            return {"title": rec["title"], "artist": artist, "album": album,
                    "score": round(float(result.get("score") or 0), 3)}
    return None


def recognize(audio: bytes, filename: str | None) -> dict:
    if not available():
        raise RecognizeError(501, "Reconocimiento no disponible (falta ACOUSTID_API_KEY o Chromaprint)")
    suffix = Path(filename or "").suffix.lower()
    if suffix not in (".webm", ".ogg", ".oga", ".opus", ".mp4", ".m4a", ".wav", ".mp3", ".aac"):
        suffix = ".webm"
    duration, fp = fingerprint(audio, suffix)
    match = lookup(duration, fp)
    if not match:
        return {"match": None}
    from services import importer

    song, _ = importer.best_match({"title": match["title"], "artist": match["artist"]})
    if song is None:
        # Si el umbral no se alcanza, el primer resultado sigue siendo útil para el usuario
        try:
            from services.youtube_music import search_songs

            results = search_songs(f"{match['artist']} {match['title']}".strip(), limit=1)
            song = results[0] if results else None
        except Exception:
            song = None
    return {"match": match, "song": song}
