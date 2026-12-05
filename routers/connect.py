"""Connect: WebSocket de control remoto y lista de dispositivos."""

import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool

from services import connect, users

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/connect", tags=["connect"])
ws_router = APIRouter(tags=["connect"])

MAX_MESSAGE_BYTES = 512 * 1024


@router.get("/devices")
async def list_devices():
    return {"devices": connect.devices(users.current_user().id)}


@ws_router.websocket("/api/ws")
async def connect_ws(ws: WebSocket):
    # El navegador no manda cabeceras en WS. Desde la 1.4.23 el token llega en el primer mensaje
    # ({"type": "auth", "token": …}) para que no quede en la URL (logs de proxies); ?api_key= sigue
    # valiendo para apps antiguas. El contextvar de require_api_key no aplica aquí: se resuelve a mano.
    import asyncio

    from services import hardening

    token = ws.query_params.get("api_key") or ws.headers.get("x-api-key") or ""
    await ws.accept()
    # Sin token en la URL: el primer mensaje puede traerlo. Si es otra cosa (p. ej. «hello» de una app
    # sin token, en modo abierto), se procesa después como un mensaje normal.
    pending: str | None = None
    if not token:
        try:
            raw0 = await asyncio.wait_for(ws.receive_text(), timeout=10)
            first = json.loads(raw0)
            if isinstance(first, dict) and first.get("type") == "auth" and isinstance(first.get("token"), str):
                token = first["token"][:200]
            else:
                pending = raw0
        except (asyncio.TimeoutError, ValueError, WebSocketDisconnect):
            pass
    # Sin token, resolve_token da el usuario por defecto en modo abierto (sin clave de admin)
    user = None if token.startswith("m1.") else await run_in_threadpool(users.resolve_token, token)
    if user is not None and user.id == users.ADMIN_ID and hardening.weak_secret_outside_lan(ws.client.host if ws.client else None, token):
        user = None
    if user is None:
        if token and ws.client:
            hardening.record_auth_failure(ws.client.host, "ws")
        try:
            await ws.send_json({"type": "error", "detail": "API key inválida o ausente"})
            await ws.close(code=4401)
        except Exception:
            pass
        return

    device: connect.Device | None = None
    try:
        while True:
            raw, pending = (pending, None) if pending is not None else (await ws.receive_text(), None)
            if len(raw) > MAX_MESSAGE_BYTES:
                await ws.send_json({"type": "error", "detail": "Mensaje demasiado grande"})
                continue
            try:
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError
            except ValueError:
                await ws.send_json({"type": "error", "detail": "Mensaje JSON inválido"})
                continue
            kind = message.get("type")
            if kind == "ping":
                await ws.send_json({"type": "pong"})
                continue
            if kind == "hello":
                info = message.get("device") if isinstance(message.get("device"), dict) else {}
                try:
                    new_device, old = connect.register(user.id, info, ws)
                except ValueError as e:
                    await ws.send_json({"type": "error", "detail": str(e)})
                    continue
                if device is not None and device is not new_device:
                    connect.unregister(user.id, device)
                device = new_device
                if old is not None and old.ws is not ws:
                    try:
                        await old.ws.close(code=4000)  # mismo dispositivo conectado de nuevo
                    except Exception:
                        pass
                await connect.broadcast_devices(user.id)
                continue
            if device is None:
                await ws.send_json({"type": "error", "detail": "Envía primero un mensaje hello"})
                continue
            if kind == "state":
                await connect.update_state(user.id, device, message.get("state"))
            elif kind == "command":
                error = await connect.command(user.id, device, message)
                if error:
                    await ws.send_json({"type": "error", "detail": error})
            else:
                await ws.send_json({"type": "error", "detail": "Tipo de mensaje desconocido"})
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Error en el WebSocket de Connect")
    finally:
        if device is not None and connect.unregister(user.id, device):
            # En tarea aparte: si la conexión se cancela, el aviso al resto sigue saliendo
            connect.spawn(connect.broadcast_devices(user.id))
