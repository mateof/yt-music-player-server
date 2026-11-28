"""Autenticación con YouTube Music (cookies del navegador)."""

from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services.auth import check_credentials, get_auth_status, logout, restore, save_credentials

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    headers_raw: str = Field(..., max_length=100_000)


class AuthResponse(BaseModel):
    success: bool
    message: str


class AuthStatusResponse(BaseModel):
    authenticated: bool
    message: str
    expired: bool = False
    last_check: Optional[str] = None
    can_restore: bool = False


@router.get("/status", response_model=AuthStatusResponse)
def auth_status():
    return get_auth_status()


@router.post("/login", response_model=AuthResponse)
def login(request: LoginRequest):
    """Acepta headers raw, cookies JSON (EditThisCookie) o cookies en texto."""
    if len(request.headers_raw.strip()) < 10:
        raise HTTPException(status_code=400, detail="Datos vacíos. Pega las cookies o headers copiados.")
    result = save_credentials(request.headers_raw)
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/check", response_model=AuthStatusResponse)
def auth_check():
    """Comprueba ahora contra YouTube si las cookies siguen siendo válidas."""
    check_credentials()
    return get_auth_status()


@router.post("/restore", response_model=AuthResponse)
def auth_restore():
    """Deshace el último «cerrar sesión» recuperando las credenciales anteriores."""
    result = restore()
    if not result["success"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/logout", response_model=AuthResponse)
def do_logout():
    return logout()
