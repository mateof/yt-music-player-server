"""Connect: control remoto entre dispositivos del mismo usuario por WebSocket.

Todo vive en el event loop (sin hilos), así que no hacen falta locks.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastapi import WebSocket

logger = logging.getLogger(__name__)

COMMANDS = {"play", "pause", "toggle", "next", "prev", "seek", "volume", "play_tracks", "transfer"}
KINDS = {"web", "android", "pwa"}
MAX_QUEUE = 200
STATE_INTERVAL = 0.5  # máx. 2 difusiones de estado por segundo y dispositivo


@dataclass
class Device:
    id: str
    name: str
    kind: str
    ws: WebSocket
    connected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    state: dict | None = None
    last_sent: float = 0.0
    pending: asyncio.Task | None = None

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "kind": self.kind,
                "connected_at": self.connected_at, "state": self.state}


# user_id -> device_id -> Device
_hubs: dict[str, dict[str, Device]] = {}
_background: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    """Lanza una tarea guardando la referencia (evita que el GC la cancele)."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


def devices(user_id: str) -> list[dict]:
    return [d.public() for d in list(_hubs.get(user_id, {}).values())]


async def _send(device: Device, message: dict) -> None:
    try:
        await device.ws.send_json(message)
    except Exception:  # conexión cerrada: se limpia al salir de su bucle
        logger.debug("No se pudo enviar a %s", device.id)


async def broadcast_devices(user_id: str) -> None:
    hub = _hubs.get(user_id, {})
    message = {"type": "devices", "devices": devices(user_id)}
    await asyncio.gather(*(_send(d, message) for d in list(hub.values())))


def _clean_state(state) -> dict | None:
    if not isinstance(state, dict):
        return None
    out = dict(state)
    queue = out.get("queue")
    if isinstance(queue, list):
        out["queue"] = queue[:MAX_QUEUE]
    elif "queue" in out:
        out["queue"] = []
    return out


def register(user_id: str, info: dict, ws: WebSocket) -> tuple[Device, Device | None]:
    device_id = str(info.get("id") or "").strip()[:100]
    if not device_id:
        raise ValueError("device.id requerido")
    kind = info.get("kind") if info.get("kind") in KINDS else "web"
    name = str(info.get("name") or "Dispositivo").strip()[:100] or "Dispositivo"
    hub = _hubs.setdefault(user_id, {})
    old = hub.get(device_id)
    device = Device(device_id, name, kind, ws)
    if old is not None:
        device.state = old.state
        if old.pending:
            old.pending.cancel()
    hub[device_id] = device
    return device, old


def unregister(user_id: str, device: Device) -> bool:
    hub = _hubs.get(user_id, {})
    if hub.get(device.id) is device:
        hub.pop(device.id, None)
        if device.pending:
            device.pending.cancel()
        if not hub:
            _hubs.pop(user_id, None)
        return True
    return False


async def update_state(user_id: str, device: Device, state) -> None:
    device.state = _clean_state(state)
    wait = STATE_INTERVAL - (time.monotonic() - device.last_sent)
    if wait <= 0:
        device.last_sent = time.monotonic()
        await broadcast_devices(user_id)
        return
    if device.pending is None or device.pending.done():

        async def later():
            await asyncio.sleep(wait)
            device.last_sent = time.monotonic()
            await broadcast_devices(user_id)

        device.pending = spawn(later())


async def command(user_id: str, sender: Device, message: dict) -> str | None:
    """Reenvía un comando al dispositivo destino. Devuelve un error o None."""
    cmd = message.get("command")
    if cmd not in COMMANDS:
        return "Comando desconocido"
    target = _hubs.get(user_id, {}).get(str(message.get("target") or ""))
    if target is None:
        return "Dispositivo no encontrado"
    args = message.get("args") if isinstance(message.get("args"), dict) else {}
    if cmd == "transfer" and "state" not in args:
        args = {**args, "state": sender.state}
    await _send(target, {"type": "command", "from": sender.id, "command": cmd, "args": args})
    return None


def reset() -> None:
    """Sólo para tests."""
    _hubs.clear()
