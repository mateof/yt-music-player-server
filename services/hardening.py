"""Endurecimiento del servidor.

- Bloqueo por IP tras varios intentos de autenticación fallidos (API key, Subsonic, WS).
- Lista opcional de redes permitidas (ALLOWED_NETWORKS) y, en modo abierto (sin API_TOKEN),
  acceso solo desde la red local salvo que se pida lo contrario (ALLOW_OPEN_PUBLIC=1).
- Cabeceras de seguridad en todas las respuestas.
- Los logs de acceso no guardan credenciales que vayan en la URL (?api_key=, Subsonic p/t/s…).
- Avisos de configuración insegura (token corto, modo abierto…) para el panel de estado.
"""

import ipaddress
import logging
import os
import re
import threading
import time
from collections import deque

import config

logger = logging.getLogger(__name__)

# ---------- configuración ----------


def _networks(raw: str) -> list[ipaddress._BaseNetwork]:
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("ALLOWED_NETWORKS: red no válida %r (se ignora)", part)
    return nets


ALLOWED_NETWORKS = _networks(os.getenv("ALLOWED_NETWORKS", ""))
ALLOW_OPEN_PUBLIC = os.getenv("ALLOW_OPEN_PUBLIC", "") == "1"
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "") == "1"

# Intentos fallidos permitidos por IP antes de bloquearla durante LOCKOUT_SECONDS
MAX_AUTH_FAILURES = int(os.getenv("MAX_AUTH_FAILURES", "10") or 10)
FAILURE_WINDOW = 10 * 60
LOCKOUT_SECONDS = int(os.getenv("AUTH_LOCKOUT_SECONDS", "900") or 900)
MIN_TOKEN_LENGTH = 24


# ---------- IPs ----------


def parse_ip(host: str | None):
    try:
        return ipaddress.ip_address((host or "").split("%")[0])
    except ValueError:
        return None


def is_private(host: str | None) -> bool:
    ip = parse_ip(host)
    if ip is None:
        # Sin IP: socket Unix (local). Cualquier otro texto (p. ej. un X-Forwarded-For inventado) no.
        return host in (None, "")
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


def network_allowed(host: str | None) -> bool:
    if not ALLOWED_NETWORKS:
        return True
    ip = parse_ip(host)
    if ip is None:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in net for net in ALLOWED_NETWORKS)


def access_denied_reason(host: str | None) -> str | None:
    """Motivo para rechazar la conexión antes de autenticar (None = adelante)."""
    if not network_allowed(host):
        return "Acceso no permitido desde esta red"
    if not ALLOW_OPEN_PUBLIC and not is_private(host):
        from services.users import auth_mode

        if auth_mode() == "open":
            return "Servidor sin API_TOKEN: solo se permite el acceso desde la red local"
    return None


# ---------- bloqueo por intentos fallidos ----------


def guard_key(host: str | None) -> str:
    """IP para el bloqueo: las IPv6 se agrupan por /64 (un cliente puede ir cambiando dentro de su red)."""
    ip = parse_ip(host)
    if ip is None:
        return host or ""
    if ip.version == 6 and ip.ipv4_mapped:
        return str(ip.ipv4_mapped)
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


class AuthGuard:
    def __init__(self, max_failures: int, window: float, lockout: float):
        self.max_failures = max_failures
        self.window = window
        self.lockout = lockout
        self._fails: dict[str, deque[float]] = {}
        self._blocked: dict[str, float] = {}
        self._lock = threading.Lock()

    def blocked_for(self, key: str) -> int:
        """Segundos que le quedan bloqueada a `key` (0 = no lo está)."""
        now = time.monotonic()
        with self._lock:
            until = self._blocked.get(key)
            if until is None:
                return 0
            if until <= now:
                self._blocked.pop(key, None)
                return 0
            return int(until - now) + 1

    def failure(self, key: str) -> bool:
        """Registra un fallo; True si con él queda bloqueada."""
        now = time.monotonic()
        with self._lock:
            fails = self._fails.setdefault(key, deque())
            while fails and now - fails[0] > self.window:
                fails.popleft()
            fails.append(now)
            if len(self._fails) > 20_000:
                for k in [k for k, v in self._fails.items() if not v or now - v[-1] > self.window]:
                    self._fails.pop(k, None)
            if len(fails) >= self.max_failures:
                self._blocked[key] = now + self.lockout
                fails.clear()
                return True
            return False

    def success(self, key: str) -> None:
        """Ya no borra los fallos: caducan solos (ventana). Se conserva por compatibilidad."""
        return None

    def snapshot(self) -> list[dict]:
        now = time.monotonic()
        with self._lock:
            return [{"ip": k, "seconds": int(v - now) + 1} for k, v in self._blocked.items() if v > now]

    def reset(self) -> None:
        with self._lock:
            self._fails.clear()
            self._blocked.clear()


auth_guard = AuthGuard(MAX_AUTH_FAILURES, FAILURE_WINDOW, LOCKOUT_SECONDS)


# Fallos por cuenta (Subsonic: usuario), además de por IP: cambiar de IP no da intentos nuevos.
# Más permisivo, y solo bloquea a quien no está en la red local (para que no te dejen fuera en casa).
user_guard = AuthGuard(MAX_AUTH_FAILURES * 3, FAILURE_WINDOW, LOCKOUT_SECONDS)


def record_auth_failure(host: str, where: str, account: str | None = None) -> None:
    from services import audit

    key = guard_key(host)
    audit.log("auth.failed", ip=host, detail={"where": where, **({"account": account} if account else {})}, ok=False)
    if auth_guard.failure(key):
        logger.warning("Seguridad: IP %s bloqueada %d min tras %d intentos fallidos (%s)",
                       key, LOCKOUT_SECONDS // 60, MAX_AUTH_FAILURES, where)
        audit.log("auth.locked", ip=host, detail={"where": where, "minutes": LOCKOUT_SECONDS // 60}, ok=False)
    if account and user_guard.failure(f"{where}:{account.lower()}"):
        logger.warning("Seguridad: cuenta %s (%s) bloqueada %d min fuera de la red local", account, where, LOCKOUT_SECONDS // 60)
        audit.log("auth.account_locked", ip=host, detail={"where": where, "account": account}, ok=False)


def account_blocked(host: str | None, where: str, account: str | None) -> bool:
    """La cuenta está bloqueada por intentos fallidos (solo para accesos de fuera de la red local)."""
    return bool(account) and not is_private(host) and user_guard.blocked_for(f"{where}:{account.lower()}") > 0


MIN_SUBSONIC_PASSWORD = 16


def weak_secret_outside_lan(host: str | None, secret: str, min_len: int = MIN_TOKEN_LENGTH) -> bool:
    """Un secreto corto (API_TOKEN, SUBSONIC_PASSWORD) solo vale desde la red local."""
    return len(secret) < min_len and not is_private(host)


# ---------- cabeceras ----------

API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'"


def security_headers(path: str, https: bool, content_type: str) -> dict[str, str]:
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Permissions-Policy": "camera=(), geolocation=(), payment=(), usb=()",
        # El audio y las carátulas los usa la PWA desde otro origen (p. ej. github.io)
        "Cross-Origin-Resource-Policy": "cross-origin",
    }
    if https:
        headers["Strict-Transport-Security"] = "max-age=31536000"
    # La API no devuelve HTML: nada que ejecutar ni enmarcar. El frontend estático usa su propia CSP.
    if path.startswith(("/api/", "/rest/")) or "json" in content_type or "xml" in content_type:
        headers["Content-Security-Policy"] = API_CSP
    # Lo de la API es de cada usuario: que ningún proxy o CDN (p. ej. Cloudflare, que guarda los .mp3
    # por defecto) lo guarde para otros. Solo si la respuesta no dice ya su propia política.
    if path.startswith(("/api/", "/rest/", "/feeds/")):
        headers["Cache-Control"] = "private"
    return headers


# ---------- logs sin credenciales ----------

_SECRET_QUERY = re.compile(r"([?&](?:api_key|apiKey|token|ticket|invite|p|t|s|key)=)[^&\s\"]+", re.I)
# La clave del feed va en la ruta: /feeds/<clave>/…
_FEED_KEY = re.compile(r"(/feeds/)[^/\s?\"]+")


def redact_url(text: str) -> str:
    return _FEED_KEY.sub(r"\1[redactado]", _SECRET_QUERY.sub(r"\1[redactado]", text))


class RedactAccessLog(logging.Filter):
    """Quita credenciales de la URL en el log de acceso de uvicorn."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if record.args and isinstance(record.args, tuple):
                record.args = tuple(redact_url(a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.msg, str):
                record.msg = redact_url(record.msg)
        except Exception:
            pass
        return True


def install_log_redaction() -> None:
    for name in ("uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, RedactAccessLog) for f in lg.filters):
            lg.addFilter(RedactAccessLog())


# ---------- avisos para el panel de estado ----------


def warnings() -> list[dict]:
    from services.users import auth_mode

    out = []
    if auth_mode() == "open":
        out.append({"code": "open_mode", "level": "danger" if ALLOW_OPEN_PUBLIC else "warning"})
    if config.API_TOKEN and len(config.API_TOKEN) < MIN_TOKEN_LENGTH:
        out.append({"code": "short_token", "level": "danger", "min": MIN_TOKEN_LENGTH})
    if ENABLE_DOCS:
        out.append({"code": "docs_enabled", "level": "info"})
    if os.getenv("FORWARDED_ALLOW_IPS", "").strip() == "*":
        out.append({"code": "forwarded_any", "level": "warning"})
    return out


def summary() -> dict:
    return {
        "warnings": warnings(),
        "blocked_ips": auth_guard.snapshot(),
        "allowed_networks": [str(n) for n in ALLOWED_NETWORKS],
        "max_failures": MAX_AUTH_FAILURES,
        "lockout_seconds": LOCKOUT_SECONDS,
        "admin_key": _admin_key_info(),
    }


def _admin_key_info() -> dict:
    from services import admin_key

    return {"source": admin_key.source(), "env_available": bool(admin_key.env_token())}


# ---------- tamaño máximo de las peticiones ----------


class BodyTooLarge(Exception):
    pass


DEFAULT_MAX_BODY = int(os.getenv("MAX_BODY_MB", "16") or 16) * 1024 * 1024
# Subir una copia de seguridad puede pesar más (el propio endpoint limita a 1 GB)
_BODY_LIMITS = (("/api/admin/backups/restore", 1100 * 1024 * 1024), ("/rest/", 1024 * 1024))


def body_limit(path: str) -> int:
    for prefix, size in _BODY_LIMITS:
        if path.startswith(prefix):
            return size
    return DEFAULT_MAX_BODY


def _guarded(path: str) -> bool:
    """Rutas de la API y los feeds (lo estático del frontend y /api/health quedan fuera)."""
    return (path.startswith(("/api/", "/rest/", "/feeds/")) or path == "/api") and path != "/api/health"


class SecurityMiddleware:
    """ASGI: red permitida e IP bloqueada antes de nada, límite del cuerpo y cabeceras."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        host = (scope.get("client") or ("", 0))[0]
        if _guarded(path):
            reason = access_denied_reason(host)
            wait = 0 if reason else auth_guard.blocked_for(guard_key(host))
            if reason or wait:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 4403 if reason else 4429})
                    return
                status = 403 if reason else 429
                detail = reason or "Demasiados intentos fallidos: espera unos minutos"
                await self._plain(send, status, detail, {"retry-after": str(wait)} if wait else {})
                return
        if scope["type"] == "websocket":
            return await self.app(scope, receive, send)

        limit = body_limit(path)
        headers = dict(scope.get("headers") or [])
        try:
            declared = int(headers.get(b"content-length", b"0") or 0)
        except ValueError:
            declared = 0
        if declared > limit:
            await self._plain(send, 413, "Petición demasiado grande", {})
            return
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge()
            return message

        https = scope.get("scheme") == "https"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                raw = list(message.get("headers") or [])
                ctype = next((v.decode("latin-1") for k, v in raw if k.lower() == b"content-type"), "")
                present = {k.lower() for k, _ in raw}
                for k, v in security_headers(path, https, ctype).items():
                    if k.lower().encode() not in present:
                        raw.append((k.lower().encode(), v.encode()))
                message = {**message, "headers": raw}
            await send(message)

        await self.app(scope, limited_receive, send_with_headers)

    @staticmethod
    async def _plain(send, status: int, detail: str, extra: dict) -> None:
        import json

        body = json.dumps({"detail": detail}).encode()
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                   (b"access-control-allow-origin", b"*")]
        headers += [(k.encode(), v.encode()) for k, v in extra.items()]
        headers += [(k.lower().encode(), v.encode()) for k, v in security_headers("/api/", False, "json").items()]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})


# ---------- arranque ----------


def admin_token_fingerprint() -> str:
    import hashlib

    return hashlib.sha256(("admin:" + config.API_TOKEN).encode()).hexdigest()[:16] if config.API_TOKEN else ""


def on_startup() -> None:
    """Revoca las sesiones del admin si ha cambiado API_TOKEN y avisa de la configuración insegura."""
    import db

    fp = admin_token_fingerprint()
    try:
        stored = db.get_setting("admin_token_fp", None, scope="server")
        if stored and stored != fp:
            n = db.execute("DELETE FROM sessions WHERE user_id='admin'").rowcount
            logger.warning("Seguridad: API_TOKEN ha cambiado; cerradas %d sesiones del admin", n)
        if stored != fp:
            db.set_setting("admin_token_fp", fp, scope="server")
    except Exception:
        logger.exception("Seguridad: no se pudo comprobar el cambio de API_TOKEN")
    for w in warnings():
        text = {
            "open_mode": "sin API_TOKEN la API está abierta"
                         + (" a cualquiera (ALLOW_OPEN_PUBLIC=1)" if ALLOW_OPEN_PUBLIC else "; solo se acepta la red local"),
            "short_token": f"API_TOKEN tiene menos de {MIN_TOKEN_LENGTH} caracteres; usa uno largo y aleatorio",
            "docs_enabled": "/docs y /openapi.json están publicados (ENABLE_DOCS=1)",
            "forwarded_any": "FORWARDED_ALLOW_IPS=* deja falsear la IP con X-Forwarded-For",
        }.get(w["code"], w["code"])
        logger.warning("Seguridad: %s", text)
