"""Registro público de usuarios: con invitación o abierto (ver services/invites)."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from services import audit, invites, ratelimit

public_router = APIRouter(prefix="/api/register", tags=["register"])

_info_limiter = ratelimit.RateLimiter(60, 60)
_register_limiter = ratelimit.RateLimiter(10, 10 * 60)


@public_router.get("", dependencies=[Depends(ratelimit.limit(_info_limiter))])
def registration_info(invite: Optional[str] = Query(None, max_length=100)):
    """Si se puede crear una cuenta (y si la invitación vale), para la pantalla de registro."""
    return invites.info(invite)


class RegisterBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    invite: Optional[str] = Field(None, max_length=100)


@public_router.post("", status_code=201, dependencies=[Depends(ratelimit.limit(_register_limiter))])
def register(body: RegisterBody, request: Request):
    """Crea la cuenta y devuelve su token (la app lo guarda como el token de acceso)."""
    ip = audit.request_ip(request)
    try:
        user, token = invites.register(body.name, body.invite)
    except ValueError as e:
        audit.log("register", ip=ip, detail={"name": body.name, "reason": str(e)}, ok=False, user_id=None, user_name=None)
        raise HTTPException(status_code=400, detail=str(e))
    audit.log("register", ip=ip, detail={"withInvite": bool(body.invite)}, user_id=user["id"], user_name=user["name"])
    return {"user": user, "token": token}
