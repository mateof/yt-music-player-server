"""Modo fiesta: cola colaborativa con votos (invitados sin token, sólo con el código)."""

import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import db

# 8 caracteres desde la 1.4.23 (≈2,8·10^12 combinaciones); las fiestas ya abiertas con 6 siguen valiendo
CODE_RE = re.compile(r"^[A-Z0-9]{6,10}$")
CODE_LENGTH = 8
CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
EXPIRE_HOURS = 24
MAX_GUESTS = 300
MAX_QUEUE = 500


class PartyError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=EXPIRE_HOURS)).isoformat(timespec="seconds")


def cleanup_expired() -> int:
    """Borra las fiestas sin actividad en las últimas 24 h. Devuelve cuántas."""
    codes = [r["code"] for r in db.query("SELECT code FROM party WHERE last_activity < ?", (_cutoff(),))]
    for code in codes:
        _delete(code)
    return len(codes)


def _delete(code: str) -> None:
    with db.transaction() as conn:
        conn.execute("DELETE FROM party_votes WHERE item_id IN (SELECT id FROM party_items WHERE code=?)", (code,))
        conn.execute("DELETE FROM party_items WHERE code=?", (code,))
        conn.execute("DELETE FROM party_guests WHERE code=?", (code,))
        conn.execute("DELETE FROM party WHERE code=?", (code,))


def _touch(code: str) -> None:
    db.execute("UPDATE party SET last_activity=? WHERE code=?", (db.now_iso(), code))


def normalize_code(code: str) -> str:
    code = (code or "").strip().upper()
    if not CODE_RE.match(code):
        raise PartyError(404, "Fiesta no encontrada")
    return code


def _row(code: str):
    code = normalize_code(code)
    row = db.query_one("SELECT * FROM party WHERE code=?", (code,))
    if row is None:
        raise PartyError(404, "Fiesta no encontrada")
    if row["last_activity"] < _cutoff():
        _delete(code)
        raise PartyError(404, "La fiesta ha caducado")
    return row


def _item_dict(row, votes: int, my_vote: int) -> dict:
    return {
        "id": row["id"], "videoId": row["video_id"], "title": row["title"], "artist": row["artist"],
        "thumbnail": row["thumbnail"], "duration": row["duration"], "added_by": row["added_by"],
        "votes": votes, "my_vote": my_vote, "created_at": row["created_at"],
    }


def _queue(code: str, guest_id: str | None) -> list[dict]:
    rows = db.query(
        "SELECT i.*, COALESCE((SELECT SUM(value) FROM party_votes v WHERE v.item_id=i.id), 0) AS votes, "
        "COALESCE((SELECT value FROM party_votes v WHERE v.item_id=i.id AND v.guest_id=?), 0) AS my_vote "
        "FROM party_items i WHERE i.code=? ORDER BY votes DESC, i.created_at ASC, i.rowid ASC",
        (guest_id or "", code),
    )
    return [_item_dict(r, int(r["votes"]), int(r["my_vote"])) for r in rows]


def _party_dict(row, guest_id: str | None = None) -> dict:
    guests = db.query_one("SELECT COUNT(*) AS n FROM party_guests WHERE code=?", (row["code"],))["n"]
    return {
        "code": row["code"],
        "name": row["name"],
        "now_playing": json.loads(row["now_playing"]) if row["now_playing"] else None,
        "queue": _queue(row["code"], guest_id),
        "guests_count": guests,
        "created_at": row["created_at"],
        "allow_guests_search": bool(row["allow_guests_search"]),
        "max_per_guest": row["max_per_guest"],
    }


# ---------- anfitrión ----------


def active_for(owner: str):
    row = db.query_one(
        "SELECT * FROM party WHERE owner=? AND last_activity >= ? ORDER BY created_at DESC LIMIT 1",
        (owner, _cutoff()),
    )
    return row


def create(owner: str, name: str | None, allow_guests_search: bool, max_per_guest: int) -> dict:
    """Crea la fiesta del usuario; si ya tiene una activa, actualiza sus ajustes y la devuelve."""
    name = (name or "").strip()[:100] or "Fiesta"
    max_per_guest = max(1, min(100, int(max_per_guest)))
    existing = active_for(owner)
    if existing:
        db.execute(
            "UPDATE party SET name=?, allow_guests_search=?, max_per_guest=?, last_activity=? WHERE code=?",
            (name, int(allow_guests_search), max_per_guest, db.now_iso(), existing["code"]),
        )
        return get_for_owner(owner)
    for _ in range(20):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if not db.query_one("SELECT 1 FROM party WHERE code=?", (code,)):
            break
    now = db.now_iso()
    db.execute(
        "INSERT INTO party(code, owner, name, allow_guests_search, max_per_guest, created_at, last_activity) "
        "VALUES(?,?,?,?,?,?,?)",
        (code, owner, name, int(allow_guests_search), max_per_guest, now, now),
    )
    return _party_dict(_row(code))


def get_for_owner(owner: str) -> dict:
    row = active_for(owner)
    if row is None:
        raise PartyError(404, "No tienes ninguna fiesta activa")
    _touch(row["code"])
    return _party_dict(row)


def _owned(code: str, owner: str):
    row = _row(code)
    if row["owner"] != owner:
        raise PartyError(403, "Sólo el anfitrión puede hacer esto")
    return row


def close(code: str, owner: str) -> None:
    row = _owned(code, owner)
    _delete(row["code"])


def next_track(code: str, owner: str) -> dict | None:
    row = _owned(code, owner)
    queue = _queue(row["code"], None)
    track = queue[0] if queue else None
    with db.transaction() as conn:
        if track:
            conn.execute("DELETE FROM party_votes WHERE item_id=?", (track["id"],))
            conn.execute("DELETE FROM party_items WHERE id=?", (track["id"],))
        now_playing = None
        if track:
            now_playing = {k: track[k] for k in ("id", "videoId", "title", "artist", "thumbnail", "duration",
                                                 "added_by")}
        conn.execute("UPDATE party SET now_playing=?, last_activity=? WHERE code=?",
                     (json.dumps(now_playing, ensure_ascii=False) if now_playing else None, db.now_iso(),
                      row["code"]))
    return track


def remove_item(code: str, owner: str, item_id: str) -> None:
    row = _owned(code, owner)
    if db.execute("DELETE FROM party_items WHERE id=? AND code=?", (item_id, row["code"])).rowcount == 0:
        raise PartyError(404, "Canción no encontrada en la cola")
    db.execute("DELETE FROM party_votes WHERE item_id=?", (item_id,))
    _touch(row["code"])


# ---------- invitados ----------


def get_public(code: str, guest_id: str | None) -> dict:
    return _party_dict(_row(code), guest_id)


def owner_of(code: str) -> tuple[str, bool]:
    row = _row(code)
    return row["owner"], bool(row["allow_guests_search"])


def join(code: str, name: str) -> str:
    row = _row(code)
    name = (name or "").strip()[:40]
    if not name:
        raise PartyError(400, "Indica tu nombre")
    count = db.query_one("SELECT COUNT(*) AS n FROM party_guests WHERE code=?", (row["code"],))["n"]
    if count >= MAX_GUESTS:
        raise PartyError(409, "La fiesta está llena")
    guest_id = uuid.uuid4().hex
    db.execute("INSERT INTO party_guests(id, code, name, created_at) VALUES(?,?,?,?)",
               (guest_id, row["code"], name, db.now_iso()))
    _touch(row["code"])
    return guest_id


def _guest(code: str, guest_id: str | None):
    if not guest_id:
        raise PartyError(403, "Únete a la fiesta primero")
    guest = db.query_one("SELECT * FROM party_guests WHERE id=? AND code=?", (guest_id, code))
    if guest is None:
        raise PartyError(403, "Únete a la fiesta primero")
    return guest


def add_track(code: str, guest_id: str | None, track: dict) -> dict:
    row = _row(code)
    guest = _guest(row["code"], guest_id)
    if db.query_one("SELECT 1 FROM party_items WHERE code=? AND video_id=?", (row["code"], track["videoId"])):
        raise PartyError(409, "Esa canción ya está en la cola")
    mine = db.query_one("SELECT COUNT(*) AS n FROM party_items WHERE code=? AND guest_id=?",
                        (row["code"], guest["id"]))["n"]
    if mine >= row["max_per_guest"]:
        raise PartyError(429, f"Ya tienes {row['max_per_guest']} canciones en la cola")
    total = db.query_one("SELECT COUNT(*) AS n FROM party_items WHERE code=?", (row["code"],))["n"]
    if total >= MAX_QUEUE:
        raise PartyError(409, "La cola está llena")
    item_id = uuid.uuid4().hex[:12]
    db.execute(
        "INSERT INTO party_items(id, code, video_id, title, artist, thumbnail, duration, added_by, guest_id, "
        "created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (item_id, row["code"], track["videoId"], (track.get("title") or track["videoId"])[:300],
         (track.get("artist") or "")[:300], (track.get("thumbnail") or None), track.get("duration"),
         guest["name"], guest["id"], datetime.now(timezone.utc).isoformat()),
    )
    _touch(row["code"])
    return _find_item(row["code"], item_id, guest["id"])


def _find_item(code: str, item_id: str, guest_id: str | None) -> dict:
    item = next((i for i in _queue(code, guest_id) if i["id"] == item_id), None)
    if item is None:
        raise PartyError(404, "Canción no encontrada en la cola")
    return item


def vote(code: str, guest_id: str | None, item_id: str, value: int) -> dict:
    row = _row(code)
    guest = _guest(row["code"], guest_id)
    if value not in (-1, 0, 1):
        raise PartyError(400, "value debe ser 1, 0 o -1")
    if not db.query_one("SELECT 1 FROM party_items WHERE id=? AND code=?", (item_id, row["code"])):
        raise PartyError(404, "Canción no encontrada en la cola")
    if value == 0:
        db.execute("DELETE FROM party_votes WHERE item_id=? AND guest_id=?", (item_id, guest["id"]))
    else:
        db.execute(
            "INSERT INTO party_votes(item_id, guest_id, value) VALUES(?,?,?) "
            "ON CONFLICT(item_id, guest_id) DO UPDATE SET value=excluded.value",
            (item_id, guest["id"], value),
        )
    _touch(row["code"])
    return _find_item(row["code"], item_id, guest["id"])
