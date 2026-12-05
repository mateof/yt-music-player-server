"""Créditos de las canciones: año, intérpretes, autores, productores y sello.

Salen de la ventana «Créditos de la canción» de YouTube Music (browse `MPTC<videoId>`): una sola
petición de ~0,1 s, sin sesión. No cambian, así que se guardan en la base de datos y solo se piden
una vez por canción; las que fallan se reintentan al cabo de un día. Los vídeos (no canciones)
no tienen créditos: se guarda que no hay para no volver a pedirlos.

Lo usan el reproductor (créditos completos) y las listas (solo el año, pedido al verse la fila).
"""

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import db
from services.users import with_current_user

logger = logging.getLogger(__name__)

SCOPE = "song_credits"
RETRY = 24 * 3600
_SYNC_WORKERS = 8
_lock = threading.Lock()
_mem: dict[str, dict] = {}
_pending: set[str] = set()
_bg = ThreadPoolExecutor(max_workers=2, thread_name_prefix="song-credits")
_YEAR = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")

# Títulos de las secciones (YouTube Music en inglés, el idioma del cliente del servidor)
_ROLES = {
    "performed by": "performers",
    "written by": "writers",
    "produced by": "producers",
    "music metadata provided by": "source",
}


def _text(node: dict | None) -> str:
    if not isinstance(node, dict):
        return ""
    if "simpleText" in node:
        return str(node["simpleText"])
    return "".join(r.get("text", "") for r in node.get("runs") or [])


def parse(response: dict) -> dict:
    """Respuesta del browse `MPTC…` → {year, sections: [{role, label, names}]} (vacío si no hay créditos)."""
    dialog = None
    for action in response.get("onResponseReceivedActions") or []:
        popup = ((action.get("openPopupAction") or {}).get("popup") or {}).get("dismissableDialogRenderer")
        if popup:
            dialog = popup
            break
    if not dialog:
        return {"year": None, "sections": []}

    sections = []
    for s in dialog.get("sections") or []:
        r = s.get("dismissableDialogContentSectionRenderer") or {}
        label = _text(r.get("title")).strip()
        names = [n.strip() for n in _text(r.get("subtitle")).split("\n") if n.strip()]
        if label and names:
            sections.append({"role": _ROLES.get(label.lower()), "label": label, "names": names})

    meta = (dialog.get("metadata") or {}).get("musicMultiRowListItemRenderer") or {}
    match = _YEAR.search(_text(meta.get("secondTitle")))
    return {"year": match.group(1) if match else None, "sections": sections}


def cached(video_id: str) -> dict | None:
    """Créditos guardados; None si faltan (o si falló hace más de un día)."""
    data = _mem.get(video_id)
    if data is None:
        data = db.get_setting(video_id, None, scope=SCOPE)
        if data is not None:
            _mem[video_id] = data
    if data and data.get("failed") and time.time() - data["failed"] > RETRY:
        return None
    return data


def fetch(video_id: str) -> dict:
    from services import youtube_music as ytm

    try:
        # Sin sesión: los créditos son públicos y así no depende de la cuenta
        response = ytm._ytmusic_public._send_request("browse", {"browseId": "MPTC" + video_id})
        data = {**parse(response), "at": time.time()}
    except Exception as e:
        logger.info("Sin créditos de %s: %s", video_id, e)
        data = {"failed": time.time()}
    _mem[video_id] = data
    try:
        db.set_setting(video_id, data, scope=SCOPE)
    except Exception:
        pass
    return data


def _fetch_bg(video_id: str) -> None:
    try:
        fetch(video_id)
    finally:
        with _lock:
            _pending.discard(video_id)


def get(video_id: str) -> dict:
    """Créditos de una canción (los pide si no están guardados)."""
    data = cached(video_id)
    if data is None:
        data = fetch(video_id)
    if data.get("failed"):
        return {"year": None, "sections": []}
    return {"year": data.get("year"), "sections": data.get("sections") or []}


def years(video_ids: list[str], wait: int = 50) -> dict[str, str]:
    """Año de cada canción (para las listas): las que falten se piden ya, en paralelo (hasta `wait`),
    y el resto en segundo plano. Solo devuelve las que tienen año."""
    ids = list(dict.fromkeys(v for v in video_ids if v))
    missing = [v for v in ids if cached(v) is None]
    now_ids, later = missing[:wait], missing[wait:]
    if now_ids:
        with ThreadPoolExecutor(max_workers=_SYNC_WORKERS) as pool:
            list(pool.map(with_current_user(fetch), now_ids))
    with _lock:
        queue = [v for v in later if v not in _pending]
        _pending.update(queue)
    for v in queue:
        _bg.submit(with_current_user(_fetch_bg), v)
    out = {}
    for v in ids:
        data = cached(v)
        if data and not data.get("failed") and data.get("year"):
            out[v] = data["year"]
    return out
