"""Passkeys (WebAuthn) y sesiones."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from services import passkeys, ratelimit, users

router = APIRouter(prefix="/api/auth", tags=["passkeys"])
public_router = APIRouter(prefix="/api/auth/passkeys", tags=["passkeys"])

_login_limiter = ratelimit.RateLimiter(30, 60)
login_limit = [Depends(ratelimit.limit(_login_limiter))]


def _call(fn, *args):
    try:
        return fn(*args)
    except passkeys.PasskeyError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


def _origin(request: Request) -> tuple[str, str]:
    return _call(passkeys.resolve_origin, request.headers.get("origin"), str(request.base_url))


class RegisterOptionsBody(BaseModel):
    name: Optional[str] = Field(None, max_length=100)


class RegisterVerifyBody(BaseModel):
    credential: dict
    name: Optional[str] = Field(None, max_length=100)


class LoginVerifyBody(BaseModel):
    challenge_id: str = Field(..., min_length=1, max_length=64)
    credential: dict


def _require_named_user() -> users.User:
    if users.auth_mode() == "open":
        raise HTTPException(status_code=400, detail="Las passkeys requieren API_TOKEN (modo multiusuario)")
    return users.current_user()


@router.post("/passkeys/register/options")
def register_options(request: Request, body: Optional[RegisterOptionsBody] = None):
    user = _require_named_user()
    origin, rp_id = _origin(request)
    return _call(passkeys.register_options, user, origin, rp_id, body.name if body else None)


@router.post("/passkeys/register/verify")
def register_verify(body: RegisterVerifyBody):
    user = _require_named_user()
    return _call(passkeys.register_verify, user, body.credential, body.name)


@router.get("/passkeys")
def list_passkeys():
    return passkeys.list_for(users.current_user())


@router.delete("/passkeys/{passkey_id}")
def delete_passkey(passkey_id: str):
    _call(passkeys.delete, users.current_user(), passkey_id)
    return {"success": True}


@router.post("/session/logout")
def session_logout(request: Request):
    token = request.headers.get("x-api-key") or request.query_params.get("api_key") or ""
    return {"success": True, "revoked": users.revoke_session(token)}


# ---------- PÚBLICAS ----------


@public_router.post("/login/options", dependencies=login_limit)
def login_options(request: Request):
    origin, rp_id = _origin(request)
    return _call(passkeys.login_options, origin, rp_id)


@public_router.post("/login/verify", dependencies=login_limit)
def login_verify(body: LoginVerifyBody, request: Request):
    from services import audit, hardening

    ip = audit.request_ip(request)
    try:
        out = _call(passkeys.login_verify, body.challenge_id, body.credential)
    except HTTPException as e:
        if e.status_code in (400, 401, 403, 404):
            hardening.record_auth_failure(ip or "", "passkey")
        raise
    user = out.get("user") if isinstance(out, dict) else None
    audit.log("login.passkey", ip=ip, user_id=(user or {}).get("id"), user_name=(user or {}).get("name"))
    return out
