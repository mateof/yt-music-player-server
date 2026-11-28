"""Notificaciones salientes: ntfy y Telegram."""

import logging
import threading

import httpx

import db

logger = logging.getLogger(__name__)

KEY = "notifications"
DEFAULTS = {
    "ntfy_url": "https://ntfy.sh",
    "ntfy_topic": "",
    "telegram_chat_id": "",
    "telegram_bot_token": "",
    "on_job_finished": True,
    "on_cookies_expired": True,
}
EVENT_TOGGLES = {"job_finished": "on_job_finished", "cookies_expired": "on_cookies_expired"}


def get_settings(include_secret: bool = False) -> dict:
    stored = db.get_setting(KEY, {}) or {}
    data = {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}}
    public = {k: v for k, v in data.items() if k != "telegram_bot_token"}
    public["telegram_configured"] = bool(data["telegram_bot_token"] and data["telegram_chat_id"])
    if include_secret:
        public["telegram_bot_token"] = data["telegram_bot_token"]
    return public


def save_settings(changes: dict) -> dict:
    current = get_settings(include_secret=True)
    current.pop("telegram_configured", None)
    for key, value in changes.items():
        if key not in DEFAULTS or value is None:
            continue
        if key == "telegram_bot_token" and value == "":
            current[key] = ""  # borrar explícitamente
            continue
        current[key] = value.strip() if isinstance(value, str) else bool(value)
    if current["ntfy_url"] and not current["ntfy_url"].startswith(("http://", "https://")):
        raise ValueError("ntfy_url debe empezar por http:// o https://")
    db.set_setting(KEY, current)
    return get_settings()


def _send_ntfy(cfg: dict, title: str, message: str) -> None:
    url = f"{cfg['ntfy_url'].rstrip('/')}/{cfg['ntfy_topic']}"
    # Las cabeceras HTTP deben ser latin-1: el título va en la cabecera codificado (RFC 2047)
    from email.header import Header

    r = httpx.post(url, content=message.encode(), headers={"Title": Header(title, "utf-8").encode()}, timeout=10)
    r.raise_for_status()


def _send_telegram(cfg: dict, title: str, message: str) -> None:
    r = httpx.post(
        f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/sendMessage",
        json={"chat_id": cfg["telegram_chat_id"], "text": f"{title}\n\n{message}"},
        timeout=10,
    )
    r.raise_for_status()


def send(title: str, message: str) -> dict:
    """Envía a todos los canales configurados. Devuelve {canal: ok}."""
    cfg = get_settings(include_secret=True)
    results: dict[str, bool] = {}
    if cfg["ntfy_topic"]:
        try:
            _send_ntfy(cfg, title, message)
            results["ntfy"] = True
        except Exception as e:
            logger.warning("ntfy falló: %s", type(e).__name__)
            results["ntfy"] = False
    if cfg["telegram_bot_token"] and cfg["telegram_chat_id"]:
        try:
            _send_telegram(cfg, title, message)
            results["telegram"] = True
        except Exception as e:
            # No registrar la URL: contiene el token del bot
            logger.warning("Telegram falló: %s", type(e).__name__)
            results["telegram"] = False
    return results


def send_event(event: str, title: str, message: str) -> None:
    """Envía en segundo plano si el evento está activado."""
    toggle = EVENT_TOGGLES.get(event)
    if toggle and not get_settings().get(toggle, True):
        return
    threading.Thread(target=send, args=(title, message), daemon=True, name=f"notify-{event}").start()
