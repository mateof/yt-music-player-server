"""Segmentos de SponsorBlock (partes no musicales, patrocinios…)."""

import logging
import threading
import time

import httpx

import db

logger = logging.getLogger(__name__)

API = "https://sponsor.ajay.app/api/skipSegments"
ALLOWED = {"music_offtopic", "sponsor", "selfpromo", "intro", "outro", "interaction", "preview", "filler"}
TTL = 24 * 3600

_cache: dict[tuple[str, tuple[str, ...]], tuple[float, list[dict]]] = {}
_lock = threading.Lock()

SERVER_KEY = "server"
SERVER_DEFAULTS = {
    "sponsorblock_downloads": True, "default_country": "ZZ", "write_m3u": True,
    # Descargas al servidor (1.4.3): formato, bitrate (si el formato lo admite) y canciones a la vez
    "download_format": "mp3", "download_bitrate": 320, "parallel_downloads": 2,
    # Descargas en vídeo (1.4.9): altura máxima
    "download_video_height": 720,
    # Reproducción (1.4.14): formato del audio (m4a/opus) y, con YouTube Music Premium, la cuenta
    # con la que se pide el audio en alta calidad (ver services/premium.py)
    "stream_format": "m4a", "stream_premium": False, "stream_premium_user": None,
    # 1.4.22: cada usuario puede usar su propia cuenta Premium (si la tiene y lo elige)
    "premium_own": False,
}
MAX_PARALLEL_DOWNLOADS = 4


def server_settings() -> dict:
    stored = db.get_setting(SERVER_KEY, {}) or {}
    return {**SERVER_DEFAULTS, **{k: v for k, v in stored.items() if k in SERVER_DEFAULTS}}


def save_server_settings(changes: dict) -> dict:
    current = server_settings()
    if changes.get("sponsorblock_downloads") is not None:
        current["sponsorblock_downloads"] = bool(changes["sponsorblock_downloads"])
    if changes.get("write_m3u") is not None:
        current["write_m3u"] = bool(changes["write_m3u"])
    if changes.get("download_format") is not None or changes.get("download_bitrate") is not None:
        from services.downloader import DOWNLOAD_FORMATS, resolve_format

        fmt = changes.get("download_format", current["download_format"])
        if fmt not in DOWNLOAD_FORMATS:
            raise ValueError("download_format debe ser " + ", ".join(DOWNLOAD_FORMATS))
        bitrate = changes.get("download_bitrate", current["download_bitrate"])
        if changes.get("download_bitrate") is not None and DOWNLOAD_FORMATS[fmt]["bitrates"]                 and bitrate not in DOWNLOAD_FORMATS[fmt]["bitrates"]:
            raise ValueError("Bitrate no válido para " + fmt)
        fmt, bitrate = resolve_format(fmt, bitrate)
        current["download_format"] = fmt
        current["download_bitrate"] = bitrate
    if changes.get("download_video_height") is not None:
        from services.downloader import VIDEO_HEIGHTS

        if changes["download_video_height"] not in VIDEO_HEIGHTS:
            raise ValueError("download_video_height debe ser " + ", ".join(map(str, VIDEO_HEIGHTS)))
        current["download_video_height"] = changes["download_video_height"]
    if changes.get("stream_format") is not None:
        from services.downloader import STREAM_FORMATS

        if changes["stream_format"] not in STREAM_FORMATS:
            raise ValueError("stream_format debe ser " + ", ".join(STREAM_FORMATS))
        current["stream_format"] = changes["stream_format"]
    if changes.get("stream_premium") is not None:
        if changes["stream_premium"]:
            from services import premium
            from services.users import current_user

            user = current_user()
            if not premium.check(user).get("available"):
                raise ValueError("La cuenta de YouTube Music conectada no tiene Premium")
            current["stream_premium"], current["stream_premium_user"] = True, user.id
        else:
            current["stream_premium"], current["stream_premium_user"] = False, None
    if changes.get("premium_own") is not None:
        current["premium_own"] = bool(changes["premium_own"])
    if changes.get("parallel_downloads") is not None:
        current["parallel_downloads"] = max(1, min(MAX_PARALLEL_DOWNLOADS, int(changes["parallel_downloads"])))
    if changes.get("default_country"):
        code = str(changes["default_country"]).upper()[:2]
        if not code.isalpha():
            raise ValueError("default_country debe ser un código de país de 2 letras")
        current["default_country"] = code
    db.set_setting(SERVER_KEY, current)
    return current


def get_segments(video_id: str, categories: list[str] | None = None) -> list[dict]:
    cats = tuple(sorted(c for c in (categories or ["music_offtopic"]) if c in ALLOWED)) or ("music_offtopic",)
    key = (video_id, cats)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]
    segments: list[dict] = []
    try:
        params = [("videoID", video_id)] + [("category", c) for c in cats]
        r = httpx.get(API, params=params, timeout=5)
        if r.status_code == 200:
            for s in r.json():
                start, end = s.get("segment", [None, None])
                if start is not None and end is not None and end > start:
                    segments.append({"start": float(start), "end": float(end), "category": s.get("category")})
        elif r.status_code != 404:  # 404 = sin segmentos
            logger.info("SponsorBlock respondió %s", r.status_code)
    except Exception as e:
        logger.info("SponsorBlock no disponible: %s", type(e).__name__)
        return []  # no cachear errores
    with _lock:
        _cache[key] = (now, segments)
        if len(_cache) > 2000:
            for k, (ts, _) in list(_cache.items()):
                if now - ts > TTL:
                    _cache.pop(k, None)
    return segments
