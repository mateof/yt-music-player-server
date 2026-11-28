"""Passkeys (WebAuthn) para iniciar sesión sin pegar el token.

El login con passkey emite un token de sesión (90 días) que `users.resolve_token` acepta
igual que un token de usuario.
"""

import json
import logging
import time
import uuid
from urllib.parse import urlparse

import config
import db
from services import users

logger = logging.getLogger(__name__)

CHALLENGE_TTL = 300
RP_NAME = "YT Music Player"

try:
    import webauthn
    from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria,
        AuthenticatorTransport,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    AVAILABLE = True
except ImportError:  # pragma: no cover - dependencia opcional en tiempo de ejecución
    webauthn = None
    AVAILABLE = False


class PasskeyError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def available() -> bool:
    return AVAILABLE


# ---------- orígenes ----------


def _origin_of(url: str) -> str | None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    default = {"http": 80, "https": 443}[p.scheme]
    port = f":{p.port}" if p.port and p.port != default else ""
    return f"{p.scheme}://{p.hostname}{port}"


def resolve_origin(origin_header: str | None, base_url: str) -> tuple[str, str]:
    """(origin, rp_id) de la petición. El Origin debe estar permitido."""
    own = _origin_of(base_url)
    allowed = {o for o in (_origin_of(x) for x in config.PASSKEY_ORIGINS) if o}
    if own:
        allowed.add(own)
    origin = _origin_of(origin_header) if origin_header else own
    if not origin or origin not in allowed:
        raise PasskeyError(400, "Origen no permitido para passkeys (configura PASSKEY_ORIGINS)")
    return origin, urlparse(origin).hostname


# ---------- retos ----------


def _store_challenge(kind: str, challenge: bytes, rp_id: str, origin: str, user_id: str | None = None,
                     name: str | None = None) -> str:
    db.execute("DELETE FROM webauthn_challenges WHERE expires_at < ?", (time.time(),))
    cid = uuid.uuid4().hex
    db.execute(
        "INSERT INTO webauthn_challenges(id, kind, user_id, challenge, rp_id, origin, name, expires_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (cid, kind, user_id, bytes_to_base64url(challenge), rp_id, origin, name, time.time() + CHALLENGE_TTL),
    )
    return cid


def _pop_challenge(where: str, params: tuple):
    row = db.query_one(
        f"SELECT * FROM webauthn_challenges WHERE {where} AND expires_at >= ? ORDER BY expires_at DESC LIMIT 1",
        (*params, time.time()),
    )
    if row is None:
        raise PasskeyError(400, "El reto ha caducado; vuelve a intentarlo")
    db.execute("DELETE FROM webauthn_challenges WHERE id=?", (row["id"],))
    return row


def _require_available() -> None:
    if not AVAILABLE:
        raise PasskeyError(501, "Passkeys no disponibles en este servidor")


# ---------- registro ----------


def register_options(user: users.User, origin: str, rp_id: str, name: str | None) -> dict:
    _require_available()
    existing = db.query("SELECT credential_id, transports FROM passkeys WHERE user_id=?", (user.id,))
    options = webauthn.generate_registration_options(
        rp_id=rp_id,
        rp_name=RP_NAME,
        user_id=user.id.encode(),
        user_name=user.name,
        user_display_name=user.name,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(r["credential_id"]))
                             for r in existing],
    )
    _store_challenge("register", options.challenge, rp_id, origin, user.id, (name or "").strip()[:100] or None)
    return json.loads(options_to_json(options))


def _transports(credential: dict) -> list[str]:
    raw = (credential.get("response") or {}).get("transports") or []
    valid = {t.value for t in AuthenticatorTransport}
    return [t for t in raw if t in valid]


def register_verify(user: users.User, credential: dict, name: str | None) -> dict:
    _require_available()
    challenge = _pop_challenge("kind='register' AND user_id=?", (user.id,))
    try:
        verified = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge["challenge"]),
            expected_rp_id=challenge["rp_id"],
            expected_origin=challenge["origin"],
        )
    except Exception as e:
        logger.info("Registro de passkey rechazado: %s", type(e).__name__)
        raise PasskeyError(400, "No se pudo verificar la passkey")
    credential_id = bytes_to_base64url(verified.credential_id)
    if db.query_one("SELECT 1 FROM passkeys WHERE credential_id=?", (credential_id,)):
        raise PasskeyError(409, "Esta passkey ya está registrada")
    pid = uuid.uuid4().hex[:12]
    label = (name or challenge["name"] or "Passkey").strip()[:100] or "Passkey"
    now = db.now_iso()
    db.execute(
        "INSERT INTO passkeys(id, user_id, credential_id, public_key, sign_count, name, transports, created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (pid, user.id, credential_id, verified.credential_public_key, verified.sign_count, label,
         json.dumps(_transports(credential)), now),
    )
    return {"id": pid, "name": label, "created_at": now}


def list_for(user: users.User) -> list[dict]:
    rows = db.query("SELECT id, name, created_at, last_used FROM passkeys WHERE user_id=? ORDER BY created_at",
                    (user.id,))
    return [dict(r) for r in rows]


def delete(user: users.User, passkey_id: str) -> None:
    if db.execute("DELETE FROM passkeys WHERE id=? AND user_id=?", (passkey_id, user.id)).rowcount == 0:
        raise PasskeyError(404, "Passkey no encontrada")
    db.execute("DELETE FROM sessions WHERE passkey_id=?", (passkey_id,))


# ---------- login ----------


def login_options(origin: str, rp_id: str) -> dict:
    _require_available()
    options = webauthn.generate_authentication_options(
        rp_id=rp_id, user_verification=UserVerificationRequirement.PREFERRED,
    )
    cid = _store_challenge("login", options.challenge, rp_id, origin)
    data = json.loads(options_to_json(options))
    data.pop("allowCredentials", None)  # passkeys descubribles: el autenticador elige la cuenta
    return {**data, "challenge_id": cid}


def login_verify(challenge_id: str, credential: dict) -> dict:
    _require_available()
    challenge = _pop_challenge("kind='login' AND id=?", (challenge_id,))
    credential_id = str(credential.get("rawId") or credential.get("id") or "")
    row = db.query_one("SELECT * FROM passkeys WHERE credential_id=?", (credential_id,))
    if row is None:
        raise PasskeyError(401, "Passkey desconocida")
    user = users.user_by_id(row["user_id"])
    if user is None:
        raise PasskeyError(401, "El usuario de esta passkey ya no existe")
    try:
        verified = webauthn.verify_authentication_response(
            credential=credential,
            expected_challenge=base64url_to_bytes(challenge["challenge"]),
            expected_rp_id=challenge["rp_id"],
            expected_origin=challenge["origin"],
            credential_public_key=bytes(row["public_key"]),
            credential_current_sign_count=row["sign_count"],
        )
    except Exception as e:
        logger.info("Login con passkey rechazado: %s", type(e).__name__)
        raise PasskeyError(401, "No se pudo verificar la passkey")
    db.execute("UPDATE passkeys SET sign_count=?, last_used=? WHERE id=?",
               (verified.new_sign_count, db.now_iso(), row["id"]))
    token, expires = users.create_session(user, row["id"])
    return {"token": token, "user": user.to_dict(), "expires_at": expires}
