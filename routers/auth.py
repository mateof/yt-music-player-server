"""Autenticación con YouTube Music (cookies del navegador)."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services.auth import get_auth_status, logout, save_credentials

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    headers_raw: str = Field(..., max_length=100_000)


class AuthResponse(BaseModel):
    success: bool
    message: str


class AuthStatusResponse(BaseModel):
    authenticated: bool
    message: str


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


@router.post("/logout", response_model=AuthResponse)
def do_logout():
    return logout()
