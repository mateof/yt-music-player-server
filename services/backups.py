"""Copias de seguridad de app.db y las credenciales de YouTube Music (browser.json).

La restauración no se aplica en caliente: se deja preparada en `restore-pending.zip`
y se aplica al arrancar, antes de abrir la base de datos.
"""

import logging
import re
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import config

logger = logging.getLogger(__name__)

NAME_RE = re.compile(r"^backup-\d{8}-\d{6}(?:-\d{1,3})?\.zip$")
MEMBER_RE = re.compile(r"^(?:app\.db|browser\.json|users/[A-Za-z0-9_-]{1,64}/browser\.json)$")
SQLITE_MAGIC = b"SQLite format 3\x00"
MAX_UPLOAD = 1024 * 1024 * 1024

_lock = threading.Lock()


class BackupError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def backup_dir() -> Path:
    return config.USERDATA_DIR / "backups"


def pending_file() -> Path:
    return config.USERDATA_DIR / "restore-pending.zip"


def _info(path: Path) -> dict:
    stat = path.stat()
    return {"name": path.name, "size": stat.st_size,
            "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds")}


def list_backups() -> list[dict]:
    folder = backup_dir()
    if not folder.is_dir():
        return []
    files = [f for f in folder.iterdir() if f.is_file() and NAME_RE.match(f.name)]
    return [_info(f) for f in sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)]


def summary() -> dict:
    items = list_backups()
    return {"last": items[0]["created_at"] if items else None, "count": len(items),
            "pending_restore": pending_file().exists()}


def path_of(name: str) -> Path:
    if not NAME_RE.match(name or ""):
        raise BackupError(400, "Nombre de copia inválido")
    path = backup_dir() / name
    if not path.is_file():
        raise BackupError(404, "Copia no encontrada")
    return path


def _credential_files() -> list[tuple[Path, str]]:
    out = []
    if config.AUTH_FILE.is_file():
        out.append((config.AUTH_FILE, "browser.json"))
    users_dir = config.USERDATA_DIR / "users"
    if users_dir.is_dir():
        for d in users_dir.iterdir():
            f = d / "browser.json"
            if f.is_file() and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", d.name):
                out.append((f, f"users/{d.name}/browser.json"))
    return out


def create_backup(keep: int | None = None) -> dict:
    """Crea una copia ahora (API de backup de SQLite) y aplica la retención."""
    import db

    with _lock:
        folder = backup_dir()
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = folder / f"backup-{stamp}.zip"
        n = 1
        while target.exists():
            target = folder / f"backup-{stamp}-{n}.zip"
            n += 1
        with tempfile.TemporaryDirectory(dir=config.USERDATA_DIR) as tmp:
            snapshot = Path(tmp) / "app.db"
            dest = sqlite3.connect(snapshot)
            try:
                db.get_conn().backup(dest)
            finally:
                dest.close()
            partial = target.with_suffix(".zip.part")
            with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(snapshot, "app.db")
                for path, arcname in _credential_files():
                    zf.write(path, arcname)
            partial.replace(target)
        _prune(keep if keep is not None else config.BACKUP_KEEP)
        logger.info("Copia de seguridad creada: %s", target.name)
        return _info(target)


def _prune(keep: int) -> None:
    for item in list_backups()[max(1, keep):]:
        (backup_dir() / item["name"]).unlink(missing_ok=True)


def delete_backup(name: str) -> None:
    path_of(name).unlink()


MAX_UNCOMPRESSED = 5 * 1024 * 1024 * 1024


def _validate_zip(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if "app.db" not in names:
                raise BackupError(400, "La copia no contiene app.db")
            if sum(i.file_size for i in zf.infolist()) > MAX_UNCOMPRESSED:
                raise BackupError(400, "La copia descomprimida ocupa demasiado")
            bad = [n for n in names if not MEMBER_RE.match(n)]
            if bad:
                raise BackupError(400, "La copia contiene ficheros no permitidos")
            with zf.open("app.db") as f:
                if f.read(16) != SQLITE_MAGIC:
                    raise BackupError(400, "app.db no es una base de datos SQLite válida")
            if zf.testzip() is not None:
                raise BackupError(400, "El zip está dañado")
    except zipfile.BadZipFile:
        raise BackupError(400, "El fichero no es un zip válido")


def prepare_restore(source: Path) -> dict:
    """Valida `source` y lo deja preparado para aplicarse en el próximo arranque."""
    _validate_zip(source)
    tmp = pending_file().with_suffix(".zip.part")
    shutil.copyfile(source, tmp)
    tmp.replace(pending_file())
    return {"success": True, "restart_required": True,
            "message": "Copia preparada: se aplicará al reiniciar el servidor"}


def prepare_restore_upload(fileobj) -> dict:
    config.USERDATA_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=config.USERDATA_DIR, suffix=".zip", delete=False) as tmp:
        size = 0
        while chunk := fileobj.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD:
                tmp.close()
                Path(tmp.name).unlink(missing_ok=True)
                raise BackupError(413, "Copia demasiado grande")
            tmp.write(chunk)
    try:
        return prepare_restore(Path(tmp.name))
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def cancel_restore() -> bool:
    if pending_file().exists():
        pending_file().unlink()
        return True
    return False


def apply_pending_restore() -> bool:
    """Aplica `restore-pending.zip` si existe. Llamar al arrancar, antes de usar la base de datos."""
    pending = pending_file()
    if not pending.exists():
        return False
    try:
        _validate_zip(pending)
    except BackupError as e:
        logger.error("Restauración descartada: %s", e.detail)
        pending.rename(pending.with_suffix(".zip.invalid"))
        return False
    import db

    # Red de seguridad: copia del estado actual antes de sobrescribirlo
    try:
        if (config.USERDATA_DIR / "app.db").exists():
            create_backup(keep=config.BACKUP_KEEP + 1)
    except Exception:
        logger.exception("No se pudo crear la copia previa a la restauración")
    db.close_conn()
    root = config.USERDATA_DIR.resolve()
    with zipfile.ZipFile(pending) as zf:
        for name in zf.namelist():
            if name == "app.db":
                target = root / "app.db"
                for suffix in ("-wal", "-shm"):
                    (root / f"app.db{suffix}").unlink(missing_ok=True)
            elif name == "browser.json":
                target = config.AUTH_FILE
            else:
                target = root / name
            if root not in target.resolve().parents:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".restoring")
            with zf.open(name) as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst)
            tmp.replace(target)
    pending.unlink()
    logger.warning("Copia de seguridad restaurada")
    return True


def maybe_auto_backup() -> dict | None:
    """Copia automática si ha pasado BACKUP_INTERVAL_HOURS desde la última."""
    interval = config.BACKUP_INTERVAL_HOURS
    if interval <= 0:
        return None
    items = list_backups()
    if items:
        last = datetime.fromisoformat(items[0]["created_at"])
        if (datetime.now(timezone.utc) - last).total_seconds() < interval * 3600:
            return None
    return create_backup()
