"""Límite de peticiones simple en memoria por IP (para rutas públicas)."""

import threading
import time
from collections import deque

from fastapi import HTTPException, Request


class RateLimiter:
    def __init__(self, limit: int, window: float):
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Registra una petición; False si se supera el límite."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            if len(self._hits) > 10_000:  # limpieza de IPs inactivas
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] > self.window]:
                    self._hits.pop(k, None)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def client_ip(request: Request) -> str:
    # uvicorn --proxy-headers ya sustituye request.client por la IP de X-Forwarded-For
    return request.client.host if request.client else "unknown"


def limit(limiter: RateLimiter):
    """Dependencia FastAPI que aplica `limiter` por IP."""

    def _dep(request: Request) -> None:
        if not limiter.hit(client_ip(request)):
            raise HTTPException(status_code=429, detail="Demasiadas peticiones, espera un momento")

    return _dep
