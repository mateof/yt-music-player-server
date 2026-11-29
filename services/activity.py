"""Actividad de yt-dlp: qué está extrayendo/descargando ahora, cómo va y por qué falló algo.

Cada operación (extraer la URL de audio, descargar a la caché, convertir a MP3 o servir un
stream) se registra con su progreso y, si falla, el motivo clasificado ("no disponible",
"YouTube pide iniciar sesión", "403"…) y el mensaje de yt-dlp ya sin secretos. Se guarda en
memoria: las operaciones en curso y las últimas terminadas, y el último fallo de cada vídeo
(para explicar en la app por qué no suena una canción).
"""

import itertools
import re
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field

MAX_RECENT = 150
MAX_FAILURES = 500
# Operaciones rápidas que terminan bien (p. ej. extraer la URL de la siguiente canción)
# no llenan la lista: se agrupan en contadores.

_lock = threading.Lock()
_ids = itertools.count(1)
_active: dict[int, "Op"] = {}
_recent: deque["Op"] = deque(maxlen=MAX_RECENT)
_failures: "OrderedDict[str, dict]" = OrderedDict()
_counters = {"ok": 0, "failed": 0}

# (código, patrón): el primero que coincida
_REASONS = [
    ("bot", re.compile(r"not a bot|confirm you.re not|sign in to confirm(?! your age)", re.I)),
    ("age", re.compile(r"confirm your age|age.restricted|inappropriate for some users", re.I)),
    ("private", re.compile(r"private video", re.I)),
    ("members", re.compile(r"members.only|join this channel", re.I)),
    ("region", re.compile(r"available in your country|blocked it in your country|geo.?restrict", re.I)),
    ("removed", re.compile(r"removed|terminated|copyright|no longer available", re.I)),
    ("unavailable", re.compile(r"video unavailable|this video is (not available|unavailable)", re.I)),
    ("live", re.compile(r"live event|premieres in|is live", re.I)),
    ("format", re.compile(r"requested format is not available|no se encontró ningún formato|no video formats", re.I)),
    ("forbidden", re.compile(r"\b403\b|forbidden", re.I)),
    ("ratelimit", re.compile(r"\b429\b|too many requests|rate.limit", re.I)),
    ("challenge", re.compile(r"n challenge|signature|js runtime|jsinterp|nsig", re.I)),
    ("ffmpeg", re.compile(r"ffmpeg|ffprobe|postprocess", re.I)),
    ("network", re.compile(r"timed? ?out|connection|network|resolve|unreachable|ssl|reset by peer", re.I)),
    ("disk", re.compile(r"no space left|disk full|permission denied", re.I)),
]


def classify(message: str) -> str:
    for code, pattern in _REASONS:
        if pattern.search(message or ""):
            return code
    return "other"


def _clean(message: str) -> str:
    from services.status import redact

    message = re.sub(r"\x1b\[[0-9;]*m", "", str(message))  # colores de yt-dlp
    message = re.sub(r"^ERROR:\s*", "", message.strip())
    return redact(message)[:600]


@dataclass
class Op:
    id: int
    kind: str  # extract | download | mp3 | stream
    video_id: str
    title: str | None = None
    status: str = "running"  # running | done | failed
    phase: str | None = None  # extracting | downloading | processing
    started: float = field(default_factory=time.time)
    finished: float | None = None
    downloaded: int | None = None
    total: int | None = None
    speed: float | None = None
    eta: int | None = None
    detail: str | None = None
    reason: str | None = None
    error: str | None = None

    def public(self) -> dict:
        d = asdict(self)
        d["videoId"] = d.pop("video_id")
        end = self.finished or time.time()
        d["elapsed"] = round(end - self.started, 1)
        return d


def start(kind: str, video_id: str, title: str | None = None, phase: str | None = "extracting") -> Op:
    op = Op(id=next(_ids), kind=kind, video_id=video_id, title=title, phase=phase)
    with _lock:
        _active[op.id] = op
    return op


def finish(op: Op, detail: str | None = None) -> None:
    op.status, op.finished, op.phase = "done", time.time(), None
    if detail:
        op.detail = detail
    if op.total and op.downloaded is not None:
        op.downloaded = op.total
    with _lock:
        _active.pop(op.id, None)
        _counters["ok"] += 1
        _failures.pop(op.video_id, None)  # ya funciona
        _recent.append(op)


def fail(op: Op, error: BaseException | str) -> None:
    message = _clean(error)
    op.status, op.finished, op.phase = "failed", time.time(), None
    op.error, op.reason = message, classify(message)
    with _lock:
        _active.pop(op.id, None)
        _counters["failed"] += 1
        _recent.append(op)
        _failures[op.video_id] = {"videoId": op.video_id, "title": op.title, "kind": op.kind,
                                  "reason": op.reason, "error": message, "time": op.finished}
        _failures.move_to_end(op.video_id)
        while len(_failures) > MAX_FAILURES:
            _failures.popitem(last=False)


def record_failure(kind: str, video_id: str, error: BaseException | str, title: str | None = None) -> None:
    fail(start(kind, video_id, title), error)


@contextmanager
def track(kind: str, video_id: str, title: str | None = None):
    op = start(kind, video_id, title)
    try:
        yield op
    except BaseException as e:
        fail(op, e)
        raise
    else:
        if op.status == "running":
            finish(op)


def progress_hook(op: Op):
    """Hook de progreso de yt-dlp que actualiza `op`."""

    def hook(d: dict) -> None:
        info = d.get("info_dict") or {}
        if not op.title and info.get("title"):
            op.title = info["title"]
        status = d.get("status")
        if status == "downloading":
            op.phase = "downloading"
            op.downloaded = d.get("downloaded_bytes")
            op.total = d.get("total_bytes") or d.get("total_bytes_estimate") or op.total
            op.speed = d.get("speed")
            eta = d.get("eta")
            op.eta = int(eta) if eta is not None else None
        elif status == "finished":
            op.phase = "processing"
            op.downloaded = d.get("downloaded_bytes") or d.get("total_bytes") or op.downloaded
            op.total = d.get("total_bytes") or op.downloaded or op.total
            op.speed = op.eta = None

    return hook


def postprocessor_hook(op: Op):
    def hook(d: dict) -> None:
        if d.get("status") == "started":
            op.phase = "processing"
            op.detail = d.get("postprocessor")

    return hook


def snapshot() -> dict:
    with _lock:
        active = [o.public() for o in _active.values()]
        recent = [o.public() for o in reversed(_recent)]
        counters = dict(_counters)
        failures = len(_failures)
    active.sort(key=lambda o: o["started"])
    return {"active": active, "recent": recent, "counters": counters, "failures": failures,
            "now": time.time()}


def for_video(video_id: str) -> dict:
    """Estado de un vídeo: si se está descargando y su último fallo (si no ha funcionado después)."""
    with _lock:
        active = [o.public() for o in _active.values() if o.video_id == video_id]
        failure = _failures.get(video_id)
    return {"videoId": video_id, "active": active, "lastFailure": dict(failure) if failure else None}


def reset_state() -> None:
    with _lock:
        _active.clear()
        _recent.clear()
        _failures.clear()
        _counters.update(ok=0, failed=0)
