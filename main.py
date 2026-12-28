import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import config
from routers import (
    admin,
    auth,
    cache,
    connect,
    feeds,
    importer,
    jobs,
    library,
    local,
    me,
    party,
    passkeys,
    podcasts,
    recognize,
    register,
    search,
    stream,
    subsonic,
    system,
)
from security import require_api_key
from services import audit as audit_service
from services.cache import cleanup_cache
from services.downloader import TMP_DIR, ytdlp_version
from services.youtube_music import AuthRequiredError
from version import __app_name__, __version__

config.setup_logging()
logger = logging.getLogger("main")

from services import status as _status  # noqa: E402

_status.install_error_buffer()


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.USERDATA_DIR.mkdir(parents=True, exist_ok=True)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # Credenciales (cookies de YouTube, base de datos, copias): solo para el usuario que corre la app
    try:
        config.USERDATA_DIR.chmod(0o700)
    except OSError:
        pass
    # Clave del admin generada desde la app (sustituye a API_TOKEN)
    from services import admin_key

    admin_key.load()
    # Copia de seguridad preparada para restaurar: se aplica antes de usar la base de datos
    from services import backups

    if backups.apply_pending_restore():
        logger.warning("Se ha restaurado una copia de seguridad")
    # Restos de descargas interrumpidas
    import shutil

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    result = cleanup_cache()
    from services import jobs as jobs_service
    from services import schedules

    resumed = jobs_service.resume_pending()
    if resumed:
        logger.info("Reanudadas %d descargas pendientes", resumed)
    if os.getenv("DISABLE_SCHEDULER", "") != "1":
        schedules.start()
    logger.info("%s %s | yt-dlp %s | API_TOKEN %s", __app_name__, __version__, ytdlp_version(),
                "activado" if config.API_TOKEN else "desactivado")
    logger.info("Caché: %s archivos eliminados, %s liberados", result["deleted"], result["freed_formatted"])
    hardening.on_startup()
    yield
    from services import schedules as _schedules

    _schedules.stop()


from services import hardening  # noqa: E402

hardening.install_log_redaction()

# /docs y /openapi.json describen toda la API: solo si se piden (ENABLE_DOCS=1)
_docs = {} if hardening.ENABLE_DOCS else {"docs_url": None, "redoc_url": None, "openapi_url": None}
app = FastAPI(
    title=__app_name__,
    description="API para buscar y reproducir música de YouTube Music",
    version=__version__,
    lifespan=lifespan,
    **_docs,
)


@app.exception_handler(AuthRequiredError)
async def auth_required_handler(request: Request, exc: AuthRequiredError):
    return JSONResponse(status_code=401, content={"detail": str(exc)})


@app.middleware("http")
async def catch_unhandled(request: Request, call_next):
    """Convierte errores no controlados en 500 genérico (sin filtrar detalles al cliente).

    Se registra antes que CORS para que la respuesta de error lleve cabeceras CORS.
    """
    try:
        return await call_next(request)
    except hardening.BodyTooLarge:
        return JSONResponse(status_code=413, content={"detail": "Petición demasiado grande"})
    except Exception:
        logger.exception("Error no controlado en %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": "Error interno del servidor"})


# La más externa: red permitida, IP bloqueada, tamaño máximo del cuerpo y cabeceras de seguridad
app.add_middleware(hardening.SecurityMiddleware)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Range", "Content-Length", "Accept-Ranges"],
)


def features() -> list[str]:
    """Funcionalidades activas (el frontend oculta las que falten)."""
    from services import passkeys as passkeys_service
    from services import recognize as recognize_service
    from services.users import auth_mode

    out = ["connect", "party", "import", "feeds"]
    if recognize_service.available():
        out.append("recognize")
    out += ["stats", "status", "backups", "activity", "versions"]
    if passkeys_service.available() and auth_mode() == "token":
        out.append("passkeys")
    return out


def _info() -> dict:
    return {
        "app": __app_name__,
        "version": __version__,
        "ytdlp_version": ytdlp_version(),
        "auth_required": bool(config.API_TOKEN),
        "multi_user": bool(config.API_TOKEN),
        # 1.4.22: «invite» (solo con invitación) u «open» (cualquiera puede crear cuenta)
        "registration": _registration_mode(),
    }


def _registration_mode() -> str | None:
    from services import invites

    try:
        return invites.mode() if invites.available() else None
    except Exception:
        return None


@app.get("/api/health", tags=["meta"])
def health():
    """Público: estado, versión y si se exige token."""
    return {"status": "ok", **_info(), "features": features()}


protected = [Depends(require_api_key)]
# Administración: cada cambio queda en el registro de seguridad (services/audit.py)
audited = [*protected, Depends(audit_service.admin_actions)]
for r in (search, stream, auth, library, local, podcasts, cache, jobs, me, admin,
          connect, party, importer, feeds, recognize, system, passkeys):
    app.include_router(r.router, dependencies=audited if r in (admin, system, cache) else protected)
# Rutas públicas (tienen su propio control: código de fiesta, clave de feed, WebAuthn) con límite por IP
app.include_router(connect.ws_router)  # el WS resuelve el token del query param a mano
app.include_router(party.public_router)
app.include_router(feeds.public_router)
app.include_router(passkeys.public_router)
app.include_router(register.public_router)
app.include_router(subsonic.info_router, dependencies=protected)
# /rest/* usa la autenticación propia de Subsonic (u/p, u/t/s o apiKey)
app.include_router(subsonic.router)


if (config.STATIC_DIR / "index.html").exists():
    # Frontend compilado (opcional): se sirve en la raíz
    app.mount("/", StaticFiles(directory=config.STATIC_DIR, html=True), name="frontend")
else:

    @app.get("/", tags=["meta"])
    def root():
        return {"message": __app_name__, "docs": "/docs", "health": "/api/health", **_info()}
