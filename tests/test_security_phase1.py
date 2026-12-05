"""Seguridad 1.4.23 (para exponer el servidor a Internet): IPs, tokens en URLs, secretos cortos,
bloqueo por cuenta, datos entre usuarios, WebSocket, códigos de fiesta, auditoría y logs."""

from fastapi.testclient import TestClient

ADMIN_TOKEN = "admin-token-0123456789abcdef"
ADMIN = {"X-API-Key": ADMIN_TOKEN}


def _user(c, name="ana"):
    c.put("/api/settings/registration", json={"mode": "open"}, headers=ADMIN)
    r = c.post("/api/register", json={"name": name}).json()
    return {"X-API-Key": r["token"]}


def test_ips(app_env):
    app_env(ADMIN_TOKEN)
    from services import hardening

    # Un X-Forwarded-For inventado («testclient», un nombre) nunca es «red local»
    assert not hardening.is_private("testclient") and not hardening.is_private("evil")
    assert hardening.is_private("192.168.1.5") and not hardening.is_private("8.8.8.8")
    # IPv6: el bloqueo va por /64
    assert hardening.guard_key("2001:db8:1:2::1") == hardening.guard_key("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
    assert hardening.guard_key("1.2.3.4") == "1.2.3.4"


def test_real_token_not_in_urls(app_env):
    c, _ = app_env(ADMIN_TOKEN)
    # En la URL, el token de verdad no sirve para la API…
    r = c.get("/api/me", params={"api_key": ADMIN_TOKEN})
    assert r.status_code == 401 and "cabecera" in r.json()["detail"]
    # …solo (por compatibilidad) en rutas de medios de lectura
    assert c.get("/api/local/cover/x/y.jpg", params={"api_key": ADMIN_TOKEN}).status_code != 401
    # El token de medios sirve para la M3U y las copias, no para el resto de /api/local/playlists
    from services import media_tokens

    assert media_tokens.is_media_path("/api/local/playlists/Mia/m3u")
    assert not media_tokens.is_media_path("/api/local/playlists/Mia")
    assert media_tokens.is_media_path("/api/admin/backups/backup-1.zip")


def test_short_admin_token_only_from_lan(app_env):
    c, _ = app_env("corto123")
    import main

    assert c.get("/api/me", headers={"X-API-Key": "corto123"}).status_code == 200  # red local
    public = TestClient(main.app, client=("8.8.8.8", 1))
    r = public.get("/api/me", headers={"X-API-Key": "corto123"})
    assert r.status_code == 401 and "corto" in r.json()["detail"]


def test_subsonic_account_lockout_outside_lan(app_env, monkeypatch):
    monkeypatch.setenv("SUBSONIC_PASSWORD", "una-contraseña-larga-de-verdad")
    c, _ = app_env(ADMIN_TOKEN)
    import main
    from services import hardening

    ping = {"u": "admin", "f": "json"}
    # Desde IPs distintas (cada una con pocos fallos): la cuenta acaba bloqueada para los de fuera
    for i in range(hardening.user_guard.max_failures):
        TestClient(main.app, client=(f"8.8.{i}.1", 1)).get("/rest/ping.view", params={**ping, "p": "mal"})
    other = TestClient(main.app, client=("9.9.9.9", 1))
    body = other.get("/rest/ping.view", params={**ping, "p": "una-contraseña-larga-de-verdad"}).json()
    assert body["subsonic-response"]["status"] == "failed"
    # Desde casa sigue funcionando
    body = c.get("/rest/ping.view", params={**ping, "p": "una-contraseña-larga-de-verdad"}).json()
    assert body["subsonic-response"]["status"] == "ok"


def test_data_between_users(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env(ADMIN_TOKEN)
    ana = _user(c)
    assert c.get("/api/schedules", headers=ana).status_code == 403
    assert c.get("/api/schedules", headers=ADMIN).status_code == 200
    from services import sponsorblock

    stored = sponsorblock.server_settings()
    monkeypatch.setattr(sponsorblock, "server_settings", lambda: {**stored, "stream_premium": True, "stream_premium_user": "admin"})
    assert c.get("/api/settings/server", headers=ana).json()["stream_premium_user"] is None
    assert c.get("/api/settings/server", headers=ADMIN).json()["stream_premium_user"] == "admin"


def test_websocket_auth_message(app_env):
    c, _ = app_env(ADMIN_TOKEN)
    with c.websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "auth", "token": ADMIN_TOKEN})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}
    with c.websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "auth", "token": "malo"})
        assert ws.receive_json()["type"] == "error"


def test_party_codes(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env(ADMIN_TOKEN)
    code = c.post("/api/party", json={"name": "Fiesta", "allow_guests_search": True}, headers=ADMIN).json()["code"]
    assert len(code) == 8
    from services import hardening

    # Probar códigos en la búsqueda también cuenta como intento fallido
    for i in range(hardening.MAX_AUTH_FAILURES):
        assert c.get(f"/api/party/ZZZZZZ{i:02d}/search", params={"q": "x"}).status_code == 404
    assert c.get(f"/api/party/{code}").status_code == 429


def test_audit_log_and_redaction(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env(ADMIN_TOKEN)
    c.get("/api/me", headers={"X-API-Key": "malo"})
    c.post("/api/invites", json={"note": "x"}, headers=ADMIN)
    _user(c, "luis")
    entries = c.get("/api/admin/audit", headers=ADMIN).json()["entries"]
    actions = [(e["action"], e["ok"]) for e in entries]
    assert ("auth.failed", False) in actions
    assert ("POST /api/invites", True) in actions
    assert ("register", True) in actions
    # Nada de secretos en el detalle
    assert all("token" not in (e["detail"] or {}) for e in entries)
    failures = c.get("/api/admin/audit", params={"failures": True}, headers=ADMIN).json()["entries"]
    assert failures and all(not e["ok"] for e in failures)
    ana = _user(c, "ana")
    assert c.get("/api/admin/audit", headers=ana).status_code == 403

    from services import hardening

    line = '1.2.3.4 - "GET /feeds/abcdef123/podcast.xml?invite=XYZ&api_key=m1.abc HTTP/1.1" 200'
    red = hardening.redact_url(line)
    assert "abcdef123" not in red and "XYZ" not in red and "m1.abc" not in red


def test_spotify_import_host_allowed(app_env):
    app_env(ADMIN_TOKEN)
    import pytest

    from services import importer

    assert "open.spotify.com" in importer._FETCH_HOSTS
    with pytest.raises(importer.ImportFailed):
        importer._fetch("https://evil.example.com/x")


def test_api_responses_private_for_proxies(app_env, tmp_path):
    c, data_dir = app_env(ADMIN_TOKEN)
    folder = data_dir / "Mia"
    folder.mkdir(parents=True)
    (folder / "cancion.mp3").write_bytes(b"ID3" + b"x" * 100)
    r = c.get("/api/local/stream/Mia/cancion.mp3", headers=ADMIN)
    assert r.status_code == 200 and r.headers["cache-control"] == "private"
    # Las que ya dicen la suya la conservan
    assert c.get("/api/health").headers.get("cache-control") in (None, "private")


def test_websocket_open_mode_without_token(app_env):
    """Modo abierto (sin clave de admin): la app no tiene token y su primer mensaje es «hello»."""
    c, _ = app_env("")
    with c.websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "hello", "device": {"id": "d1", "name": "Móvil", "kind": "phone"}})
        ws.send_json({"type": "ping"})
        msgs = [ws.receive_json() for _ in range(2)]
        assert {"type": "pong"} in msgs and not any(m.get("type") == "error" for m in msgs)
