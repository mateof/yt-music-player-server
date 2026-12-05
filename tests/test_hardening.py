"""Endurecimiento (v1.4.0): bloqueo por intentos, red/modo abierto, cabeceras, tamaños,
tokens de medios, permisos de los usuarios normales y logs sin credenciales."""

import logging

import pytest
from fastapi.testclient import TestClient

ADMIN = {"X-API-Key": "admin-token-0123456789abcdef"}


@pytest.fixture
def env(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, data = app_env(ADMIN["X-API-Key"])
    from services import hardening

    hardening.auth_guard.reset()
    return client, data


def _user(client, name="ana"):
    r = client.post("/api/users", json={"name": name}, headers=ADMIN)
    assert r.status_code in (200, 201), r.text
    return {"X-API-Key": r.json()["token"]}


def test_docs_hidden_and_security_headers(env):
    c, _ = env
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert c.get(path).status_code == 404
    h = c.get("/api/health").headers
    assert h["x-content-type-options"] == "nosniff"
    assert h["referrer-policy"] == "no-referrer"
    assert h["x-frame-options"] == "DENY"
    assert "default-src 'none'" in h["content-security-policy"]
    assert "strict-transport-security" not in h  # solo con https


def test_lockout_after_failed_keys(env):
    c, _ = env
    for i in range(10):
        assert c.get("/api/me", headers={"X-API-Key": f"bad-{i}"}).status_code == 401
    r = c.get("/api/me", headers=ADMIN)
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    # /api/health sigue respondiendo y el admin puede desbloquear desde otra IP
    assert c.get("/api/health").status_code == 200
    from services import hardening

    assert hardening.summary()["blocked_ips"]
    hardening.auth_guard.reset()
    assert c.get("/api/me", headers=ADMIN).status_code == 200


def test_success_does_not_reset_failures(env):
    """Antes un acceso correcto borraba los fallos: alternando 9 malos y 1 bueno se probaba sin fin."""
    c, _ = env
    for i in range(5):
        c.get("/api/me", headers={"X-API-Key": f"typo-{i}"})
    assert c.get("/api/me", headers=ADMIN).status_code == 200
    for i in range(5):
        c.get("/api/me", headers={"X-API-Key": f"typo2-{i}"})
    assert c.get("/api/me", headers=ADMIN).status_code == 429


def test_subsonic_failures_count(env):
    c, _ = env
    for i in range(10):
        body = c.get("/rest/ping.view", params={"u": "admin", "p": f"x{i}", "f": "json"}).json()
        assert body["subsonic-response"]["error"]["code"] == 40
    assert c.get("/rest/ping.view", params={"u": "admin", "p": "x", "f": "json"}).status_code == 429


def test_subsonic_rejects_multipart_before_auth(env):
    c, _ = env
    r = c.post("/rest/ping.view", files={"f": ("a.bin", b"x" * 2_000_000)})
    assert r.status_code == 413


def test_body_limit(env):
    c, _ = env
    r = c.post("/api/me/history", content=b"{" + b" " * (17 * 1024 * 1024) + b"}",
               headers={**ADMIN, "content-type": "application/json"})
    assert r.status_code == 413


def test_open_mode_only_local(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    import main

    assert client.get("/api/local/playlists").status_code == 200  # cliente local
    public = TestClient(main.app, client=("8.8.8.8", 5000))
    r = public.get("/api/local/playlists")
    assert r.status_code == 403 and "red local" in r.json()["detail"]
    assert public.get("/api/health").status_code == 200
    assert TestClient(main.app, client=("192.168.1.20", 5000)).get("/api/local/playlists").status_code == 200


def test_allowed_networks(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("ALLOWED_NETWORKS", "10.0.0.0/8, 2001:db8::/32")
    app_env(ADMIN["X-API-Key"])
    import main

    assert TestClient(main.app, client=("8.8.8.8", 1)).get("/api/me", headers=ADMIN).status_code == 403
    assert TestClient(main.app, client=("10.1.2.3", 1)).get("/api/me", headers=ADMIN).status_code == 200


def test_media_token_scope_and_revocation(env):
    c, _ = env
    headers = _user(c)
    tok = c.post("/api/me/media-token", headers=headers).json()["token"]
    assert tok.startswith("m1.")
    # Vale para audio (aquí 400 por id no válido = ya pasó la autenticación), no para el resto
    assert c.get("/api/stream/bad", params={"api_key": tok}).status_code == 400
    assert c.get("/api/me", params={"api_key": tok}).status_code == 401
    assert c.post("/api/stream/x", params={"api_key": tok}).status_code in (401, 405)
    # Manipulado o tras regenerar la clave del usuario: no vale
    assert c.get("/api/stream/bad", params={"api_key": tok[:-1] + ("0" if tok[-1] != "0" else "1")}).status_code == 401
    uid = next(u["id"] for u in c.get("/api/users", headers=ADMIN).json()["users"] if u["name"] == "ana")
    assert c.post(f"/api/users/{uid}/token", headers=ADMIN).status_code == 200
    assert c.get("/api/stream/bad", params={"api_key": tok}).status_code == 401


def test_normal_users_cannot_delete_or_see_others_jobs(env):
    c, data = env
    (data / "Lista").mkdir(parents=True)
    (data / "Lista" / "a.mp3").write_bytes(b"x")
    ana = _user(c)
    assert c.delete("/api/local/playlist/Lista", headers=ana).status_code == 403
    assert c.delete("/api/local/playlist/Lista/a.mp3", headers=ana).status_code == 403
    assert c.delete("/api/cache/clear", headers=ana).status_code == 403
    assert c.post("/api/cache/settings", json={"enabled": False}, headers=ana).status_code == 403
    assert (data / "Lista" / "a.mp3").exists()

    from services import jobs

    job = jobs.submit("Del admin", [jobs.Track("abcdefghijk", "t", None)], user="admin")
    assert all(j["id"] != job.id for j in c.get("/api/jobs", headers=ana).json()["jobs"])
    assert c.get(f"/api/jobs/{job.id}", headers=ana).status_code == 404
    assert c.delete(f"/api/jobs/{job.id}", headers=ana).status_code == 404
    assert c.get(f"/api/jobs/{job.id}", headers=ADMIN).status_code == 200


def test_access_log_redaction():
    from services.hardening import RedactAccessLog

    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', (
        "1.2.3.4", "GET", "/api/stream/x?api_key=SECRETO&q=hola", "1.1", 200), None)
    RedactAccessLog().filter(rec)
    line = rec.getMessage()
    assert "SECRETO" not in line and "q=hola" in line
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s", ("/rest/ping?u=a&t=abc&s=salt&p=enc:41",), None)
    RedactAccessLog().filter(rec)
    assert "abc" not in rec.getMessage() and "salt" not in rec.getMessage() and "enc:41" not in rec.getMessage()


def test_safe_image_url():
    from security import safe_image_url

    assert safe_image_url("https://i.ytimg.com/vi/x/hq.jpg")
    assert safe_image_url("https://lh3.googleusercontent.com/a=w120")
    assert safe_image_url("http://i.ytimg.com/x") is None
    assert safe_image_url("https://evil.com/i.ytimg.com.png") is None
    assert safe_image_url("https://i.ytimg.com.evil.com/x") is None
    assert safe_image_url("javascript:alert(1)") is None


def test_admin_sessions_revoked_when_token_changes(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    app_env("token-uno-0123456789abcdefgh")
    import db
    from services import hardening, users

    hardening.on_startup()
    token, _ = users.create_session(users.ADMIN_USER)
    assert users.resolve_token(token) == users.ADMIN_USER
    import config

    monkeypatch.setattr(config, "API_TOKEN", "token-dos-0123456789abcdefgh")
    hardening.on_startup()
    assert db.query_one("SELECT 1 FROM sessions WHERE user_id='admin'") is None


def test_security_warnings(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("corto")
    body = client.get("/api/admin/status", headers={"X-API-Key": "corto"}).json()
    assert any(w["code"] == "short_token" for w in body["security"]["warnings"])


def test_rotate_admin_key_from_app(env):
    c, _ = env
    r = c.post("/api/admin/security/admin-key", headers=ADMIN)
    assert r.status_code == 200
    new = {"X-API-Key": r.json()["token"]}
    assert len(new["X-API-Key"]) >= 40
    assert c.get("/api/me", headers=ADMIN).status_code == 401  # la anterior deja de valer
    assert c.get("/api/me", headers=new).json()["id"] == "admin"
    sec = c.get("/api/admin/status", headers=new).json()["security"]
    assert sec["admin_key"] == {"source": "app", "env_available": True}
    assert not any(w["code"] == "short_token" for w in sec["warnings"])

    # Tras reiniciar se sigue usando la generada...
    import config
    from services import admin_key

    config.API_TOKEN = ADMIN["X-API-Key"]
    admin_key.load()
    assert config.API_TOKEN == new["X-API-Key"]
    # ...salvo que se cambie API_TOKEN en el entorno (recuperación)
    config.API_TOKEN = "otro-token-del-entorno-0123456789"
    admin_key.load()
    assert config.API_TOKEN == "otro-token-del-entorno-0123456789" and admin_key.source() == "env"
    assert not (config.USERDATA_DIR / "admin-key.json").exists()


def test_restore_env_admin_key(env):
    c, _ = env
    new = {"X-API-Key": c.post("/api/admin/security/admin-key", headers=ADMIN).json()["token"]}
    assert c.delete("/api/admin/security/admin-key", headers=new).status_code == 200
    assert c.get("/api/me", headers=ADMIN).status_code == 200
    assert c.get("/api/me", headers=new).status_code == 401


def test_rotate_admin_key_from_open_mode_keeps_data(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    import db

    db.execute("INSERT INTO history(user_id, video_id, title, played_at) VALUES('default','abcdefghijk','t','2026-01-01')")
    token = client.post("/api/admin/security/admin-key").json()["token"]
    assert client.get("/api/local/playlists").status_code == 401  # ya pide clave
    h = {"X-API-Key": token}
    assert client.get("/api/me", headers=h).json()["id"] == "admin"
    assert db.query_one("SELECT 1 FROM history WHERE user_id='admin'") is not None
    assert client.delete("/api/admin/security/admin-key", headers=h).status_code == 409
