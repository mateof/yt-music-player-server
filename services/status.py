"""Estado del servidor, últimos errores (sin secretos), actualización de yt-dlp y reinicio."""

import importlib.metadata
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

import config

logger = logging.getLogger(__name__)

STARTED_AT = time.time()


def _chromaprint() -> bool:
    from services import recognize

    return recognize.chromaprint_available()
MAX_ERRORS = 50

# ---------- filtrado de secretos ----------

_REDACTIONS = [
    # Cabeceras/cookies completas
    (re.compile(r"(?i)\b(cookie|set-cookie|authorization|x-api-key|x-goog-authuser)(\"?\s*[:=]\s*)[^\n]+"),
     r"\1\2[redactado]"),
    (re.compile(r"(?i)\b(SAPISIDHASH|SAPISID1PHASH|SAPISID3PHASH|Bearer|Basic)\s+[^\s\"',;]+"), r"\1 [redactado]"),
    # Query strings de URLs (las de googlevideo van firmadas)
    (re.compile(r"(https?://[^\s?#\"'<>]+)\?[^\s\"'<>]*"), r"\1?[redactado]"),
    # pares clave=valor sensibles
    (re.compile(
        r"(?i)\b(api_key|apikey|api-key|token|access_token|refresh_token|session|key|sig|signature|lsig|"
        r"password|passwd|pwd|secret|client|fingerprint|sapisid|apisid|ssid|hsid|sid|login_info|"
        r"__secure-[\w-]+|__host-[\w-]+)(\"?\s*[=:]\s*\"?)[^\s;,&\"'}]+"),
     r"\1\2[redactado]"),
]


def redact(text: str) -> str:
    text = str(text)
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    from services import recognize

    tokens = [t for t in (config.API_TOKEN, recognize.api_key()) if t and len(t) >= 6]
    for t in tokens:
        text = text.replace(t, "[redactado]")
    return text[:2000]


class ErrorBuffer(logging.Handler):
    """Guarda los últimos WARNING/ERROR en memoria (ya filtrados)."""

    marker = "ytm_error_buffer"

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records: deque[dict] = deque(maxlen=MAX_ERRORS)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                message += f" | {type(exc).__name__}: {exc}"
            self.records.append({
                "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="seconds"),
                "level": record.levelname,
                "logger": record.name,
                "message": redact(message),
            })
        except Exception:  # un handler de logging nunca debe romper la app
            pass


_buffer: ErrorBuffer | None = None


def install_error_buffer() -> ErrorBuffer:
    global _buffer
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "marker", None) == ErrorBuffer.marker:
            root.removeHandler(h)
    _buffer = ErrorBuffer()
    root.addHandler(_buffer)
    return _buffer


def recent_errors() -> list[dict]:
    return list(reversed(_buffer.records)) if _buffer else []


# ---------- versiones ----------


def _pkg_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _vtuple(v: str | None) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


_latest_cache: dict = {"at": 0.0, "version": None}


def latest_ytdlp() -> str | None:
    if time.time() - _latest_cache["at"] < 6 * 3600:
        return _latest_cache["version"]
    version = None
    try:
        r = httpx.get("https://pypi.org/pypi/yt-dlp/json", timeout=4)
        version = r.json()["info"]["version"]
    except Exception as e:
        logger.info("No se pudo consultar la última versión de yt-dlp: %s", type(e).__name__)
    _latest_cache.update(at=time.time(), version=version)
    return version


def ytdlp_info() -> dict:
    from services.downloader import ytdlp_version

    current = ytdlp_version()
    latest = latest_ytdlp()
    return {"version": current, "latest": latest,
            "update_available": bool(latest and _vtuple(latest) > _vtuple(current))}


# ---------- disco ----------

_disk_cache: dict = {"at": 0.0, "value": None}


def _dir_size(path: Path, skip: set[str] | None = None) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, dirs, files in os.walk(path):
        if skip and Path(root) == path:
            dirs[:] = [d for d in dirs if d not in skip]
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def disk() -> dict:
    if _disk_cache["value"] and time.time() - _disk_cache["at"] < 60:
        return _disk_cache["value"]
    try:
        usage = shutil.disk_usage(config.DATA_DIR if config.DATA_DIR.exists() else config.BASE_DIR)
        free, total = usage.free, usage.total
    except OSError:
        free = total = None
    value = {"data_bytes": _dir_size(config.DATA_DIR, {"_cache", "_tmp"}),
             "cache_bytes": _dir_size(config.CACHE_DIR), "free_bytes": free, "total_bytes": total}
    _disk_cache.update(at=time.time(), value=value)
    return value


def _jobs_summary() -> dict:
    from services import jobs

    items = jobs.list_jobs()
    since = datetime.now(timezone.utc) - timedelta(hours=24)

    def recent(j):
        try:
            return j.get("finished_at") and datetime.fromisoformat(j["finished_at"]) >= since
        except ValueError:
            return False

    return {
        "running": sum(1 for j in items if j["status"] == "running"),
        "queued": sum(1 for j in items if j["status"] == "queued"),
        "failed_24h": sum(1 for j in items if j["status"] == "failed" and recent(j)),
    }


def status() -> dict:
    from services import backups, users
    from version import __version__

    return {
        "version": __version__,
        "uptime_s": int(time.time() - STARTED_AT),
        "python": platform.python_version(),
        "yt_dlp": ytdlp_info(),
        "ytmusicapi": _pkg_version("ytmusicapi"),
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "deno": bool(shutil.which("deno")),
        # Huellas Chromaprint (fpcalc o ffmpeg con el muxer chromaprint)
        "fpcalc": _chromaprint(),
        "disk": disk(),
        "jobs": _jobs_summary(),
        "users": len(users.list_users()) or 1,
        "errors": recent_errors(),
        "backups": backups.summary(),
        "restart_required": _update["restart_required"] or backups.pending_file().exists(),
        "security": _security(),
    }


def _security() -> dict:
    from services import hardening

    return hardening.summary()


# ---------- actualizar yt-dlp (pip --target userdata/_pylib) ----------

_update = {"status": "idle", "log": "", "version": None, "restart_required": False}
_update_lock = threading.Lock()


def _dist_infos(name: str) -> list[tuple[str, Path]]:
    """dist-info de `name` en _pylib, la más reciente primero.

    `pip install --target --upgrade` sustituye el paquete pero deja los dist-info de versiones
    anteriores (tienen otro nombre), así que puede haber varios."""
    found = []
    for dist in config.PYLIB_DIR.glob(f"{name}-*.dist-info"):
        m = re.fullmatch(rf"{re.escape(name)}-(.+)\.dist-info", dist.name)
        if m:
            found.append((m.group(1), dist))
    return sorted(found, key=lambda f: _vtuple(f[0]), reverse=True)


def _prune_old_dists(name: str) -> None:
    for _version, dist in _dist_infos(name)[1:]:
        shutil.rmtree(dist, ignore_errors=True)


def _pylib_version() -> str | None:
    # La del propio paquete instalado manda (es la que se cargará al reiniciar)
    try:
        text = (config.PYLIB_DIR / "yt_dlp" / "version.py").read_text(encoding="utf-8")
        m = re.search(r"^__version__\s*=\s*['\"]([^'\"]+)['\"]", text, re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    dists = _dist_infos("yt_dlp")
    return dists[0][0] if dists else None


def _ejs_requirement() -> str:
    """Versión de yt-dlp-ejs que exige el yt-dlp instalado (extra [default])."""
    for _version, dist in _dist_infos("yt_dlp")[:1]:
        try:
            meta = (dist / "METADATA").read_text(encoding="utf-8")
        except OSError:
            continue
        m = re.search(r"^Requires-Dist: (yt-dlp-ejs[^;\n]*)", meta, re.M)
        if m:
            return m.group(1).replace(" ", "")
    return "yt-dlp-ejs"


def _pip(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir",
         "--target", str(config.PYLIB_DIR), "--upgrade", "--no-deps", *args],
        capture_output=True, text=True, timeout=600,
    )


def _run_update() -> None:
    log: list[str] = []
    try:
        config.PYLIB_DIR.mkdir(parents=True, exist_ok=True)
        # --no-deps: el resto de dependencias de [default] (websockets, certifi, requests…) ya están en
        # la imagen y sobrescribirlas delante en sys.path podría romper uvicorn/httpx. yt-dlp-ejs sí va
        # acoplado a la versión de yt-dlp, así que se instala con la versión exacta que pide.
        for args, dist_name in ((["yt-dlp"], "yt_dlp"), (None, "yt_dlp_ejs")):
            if args is None:
                args = [_ejs_requirement()]
            proc = _pip(args)
            log.append(proc.stdout[-4000:])
            if proc.stderr:
                log.append(proc.stderr[-4000:])
            if proc.returncode != 0:
                raise RuntimeError(f"pip terminó con código {proc.returncode}")
            _prune_old_dists(dist_name)
        _update.update(status="done", version=_pylib_version(), restart_required=True)
        logger.info("yt-dlp actualizado a %s (requiere reinicio)", _update["version"])
    except Exception as e:
        log.append(f"ERROR: {e}")
        _update["status"] = "error"
        logger.warning("Actualización de yt-dlp fallida: %s", e)
    finally:
        _update["log"] = redact("\n".join(log))[-8000:] if log else ""


def start_ytdlp_update() -> dict:
    with _update_lock:
        if _update["status"] != "running":
            _update.update(status="running", log="")
            threading.Thread(target=_run_update, daemon=True, name="ytdlp-update").start()
    return {"job": "running"}


def ytdlp_update_status() -> dict:
    from services.downloader import ytdlp_version

    return {"status": _update["status"], "log": _update["log"],
            "version": _update["version"] or _pylib_version() or ytdlp_version(),
            "restart_required": _update["restart_required"]}


# ---------- reinicio ----------


def _exit_process() -> None:
    logger.warning("Reinicio solicitado desde la API: saliendo del proceso")
    if os.name == "posix":
        os.kill(os.getpid(), signal.SIGTERM)  # uvicorn cierra ordenadamente; Docker lo relanza
    else:
        os._exit(0)


def schedule_restart(delay: float = 1.0) -> None:
    threading.Timer(delay, _exit_process).start()
