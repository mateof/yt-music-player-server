import logging
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

import config
from routers import admin, auth, cache, jobs, library, local, me, podcasts, search, stream, subsonic
from security import require_api_key
from services.cache import cleanup_cache
from services.downloader import TMP_DIR, ytdlp_version
from services.youtube_music import AuthRequiredError
from version import __app_name__, __version__

config.setup_logging()
logger = logging.getLogger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.USERDATA_DIR.mkdir(parents=True, exist_ok=True)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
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
    yield
    from services import schedules as _schedules

    _schedules.stop()


app = FastAPI(
    title=__app_name__,
    description="API para buscar y reproducir música de YouTube Music",
    version=__version__,
    lifespan=lifespan,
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
    except Exception as exc:
        logger.exception("Error no controlado en %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"detail": "Error interno del servidor", "error": type(exc).__name__},
        )


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition", "Content-Range", "Content-Length", "Accept-Ranges"],
)


def _info() -> dict:
    return {
        "app": __app_name__,
        "version": __version__,
        "ytdlp_version": ytdlp_version(),
        "auth_required": bool(config.API_TOKEN),
        "multi_user": bool(config.API_TOKEN),
    }


@app.get("/api/health", tags=["meta"])
def health():
    """Público: estado, versión y si se exige token."""
    return {"status": "ok", **_info()}


protected = [Depends(require_api_key)]
for r in (search, stream, auth, library, local, podcasts, cache, jobs, me, admin):
    app.include_router(r.router, dependencies=protected)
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
