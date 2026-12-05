"""Multiusuario 1.4.22: invitaciones y modo de registro, límites por usuario, Premium propio o
compartido y el usuario correcto en los hilos de fondo."""

import threading
import time

ADMIN = {"X-API-Key": "admin-token-0123456789abcdef"}
TOKEN = ADMIN["X-API-Key"]


def _h(token):
    return {"X-API-Key": token}


def test_registration_invite_only_by_default_then_open(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env(TOKEN)

    info = c.get("/api/register").json()
    assert info == {"available": True, "mode": "invite", "invite": None, "inviteValid": False}
    assert c.get("/api/health").json()["registration"] == "invite"
    # Sin invitación no se puede
    assert c.post("/api/register", json={"name": "pepe"}).status_code == 400
    # Solo el admin crea invitaciones
    assert c.post("/api/invites", json={"note": "Familia"}).status_code == 401

    r = c.post("/api/invites", json={"note": "Familia", "days": 7, "max_uses": 2}, headers=ADMIN).json()
    code = r["code"]
    assert r["invite"]["valid"] and r["invite"]["maxUses"] == 2
    assert c.get("/api/register", params={"invite": code}).json()["invite"]["note"] == "Familia"
    assert c.get("/api/register", params={"invite": "inventado"}).json()["inviteValid"] is False

    ana = c.post("/api/register", json={"name": "ana", "invite": code})
    assert ana.status_code == 201 and ana.json()["user"]["is_admin"] is False
    # El token funciona y no es admin
    assert c.get("/api/me", headers=_h(ana.json()["token"])).json()["name"] == "ana"
    assert c.get("/api/invites", headers=_h(ana.json()["token"])).status_code == 403
    # Nombre repetido: no gasta el uso
    assert c.post("/api/register", json={"name": "ana", "invite": code}).status_code == 400
    assert c.post("/api/register", json={"name": "luis", "invite": code}).status_code == 201
    # Ya no quedan usos
    assert c.post("/api/register", json={"name": "eva", "invite": code}).status_code == 400
    listed = c.get("/api/invites", headers=ADMIN).json()["invites"][0]
    assert listed["uses"] == 2 and not listed["valid"] and listed["users"] == ["ana", "luis"]

    # Revocada: deja de valer
    second = c.post("/api/invites", json={}, headers=ADMIN).json()
    code2 = second["code"]
    c.post(f"/api/invites/{second['invite']['id']}/revoke", headers=ADMIN)
    assert c.post("/api/register", json={"name": "eva", "invite": code2}).status_code == 400

    # Abierto: sin invitación
    assert c.put("/api/settings/registration", json={"mode": "open"}, headers=ADMIN).json() == {"mode": "open"}
    assert c.post("/api/register", json={"name": "eva"}).status_code == 201
    assert c.put("/api/settings/registration", json={"mode": "x"}, headers=ADMIN).status_code == 422


def test_registration_needs_multiuser(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env("")
    assert c.get("/api/register").json()["available"] is False
    assert c.post("/api/register", json={"name": "pepe"}).status_code == 400


def test_per_user_limits(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, data_dir = app_env(TOKEN)
    from services import jobs, limits

    c.put("/api/settings/registration", json={"mode": "open"}, headers=ADMIN)
    ana = c.post("/api/register", json={"name": "ana"}).json()
    ana_id, ana_h = ana["user"]["id"], _h(ana["token"])

    c.put("/api/limits", json={"tracks_day": 2}, headers=ADMIN)
    assert c.get("/api/me/limits", headers=ana_h).json()["limits"]["tracks_day"] == 2
    assert c.get("/api/me/limits", headers=ADMIN).json()["limits"] is None  # el admin, sin límites

    def fake_download(video_id, media="audio"):
        p = data_dir / f"tmp-{video_id}.mp3"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 1000)
        return str(p), f"{video_id}.mp3"

    monkeypatch.setattr(jobs, "download_track", fake_download)
    tracks = [{"videoId": f"{c_ * 11}", "title": c_} for c_ in "abc"]
    r = c.post("/api/library/download-playlist", json={"playlist_name": "Mia", "tracks": tracks}, headers=ana_h)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    for _ in range(100):
        job = next(j for j in c.get("/api/jobs", headers=ADMIN).json()["jobs"] if j["id"] == job_id)
        if job["finished_at"]:
            break
        time.sleep(0.05)
    # Dos guardadas, la tercera parada por el límite diario
    assert job["success"] == 2 and job["failed"] == 1 and "límite" in job["errors"][0]["error"]
    assert limits.usage(ana_id) == {"tracks_day": 2, "bytes_month": 2000}
    # Una descarga nueva ya no se admite
    r = c.post("/api/library/download-playlist", json={"playlist_name": "Mia", "tracks": [{"videoId": "d" * 11, "title": "d"}]}, headers=ana_h)
    assert r.status_code == 429 and "límite" in r.json()["detail"]

    # Subirle el límite solo a ella
    c.put(f"/api/users/{ana_id}/limits", json={"tracks_day": 10}, headers=ADMIN)
    users = {u["name"]: u for u in c.get("/api/users", headers=ADMIN).json()["users"]}
    assert users["ana"]["limits"]["tracks_day"] == 10 and users["ana"]["usage"]["tracks_day"] == 2
    assert users["admin"]["limits"] is None
    # Volver al valor por defecto
    c.put(f"/api/users/{ana_id}/limits", json={"tracks_day": None}, headers=ADMIN)
    assert c.get("/api/me/limits", headers=ana_h).json()["limits"]["tracks_day"] == 2


def test_premium_own_or_shared(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    c, _ = app_env(TOKEN)
    from services import premium
    from services.users import set_current_user, user_by_id

    c.put("/api/settings/registration", json={"mode": "open"}, headers=ADMIN)
    ana = c.post("/api/register", json={"name": "ana"}).json()
    luis = c.post("/api/register", json={"name": "luis"}).json()
    ana_h = _h(ana["token"])

    has_premium = {"admin", ana["user"]["id"]}
    monkeypatch.setattr(premium, "cookie_string", lambda uid: "SID=x" if uid else None)
    monkeypatch.setattr(premium, "check", lambda user, force=False: (
        premium.db.set_setting(user.id, {"available": user.id in has_premium, "checkedAt": time.time(), "error": None}, scope=premium.SCOPE)
        or premium.cached_status(user)))

    def active_for(user_id):
        token = set_current_user(user_by_id(user_id))
        try:
            return premium.active_user()
        finally:
            from services.users import reset_current_user
            reset_current_user(token)

    # El admin no lo permite: no se puede elegir
    assert c.get("/api/me/premium", headers=ana_h).json()["allowed"] is False
    assert c.put("/api/me/premium", json={"use": True}, headers=ana_h).status_code == 403

    c.put("/api/settings/server", json={"premium_own": True}, headers=ADMIN)
    r = c.put("/api/me/premium", json={"use": True}, headers=ana_h).json()
    assert r["use"] and r["available"] and r["active"]
    # Luis no tiene Premium
    assert c.put("/api/me/premium", json={"use": True}, headers=_h(luis["token"])).status_code == 400

    assert active_for(ana["user"]["id"]) == ana["user"]["id"]
    assert active_for(luis["user"]["id"]) is None
    # El admin comparte el suyo: Luis lo usa; Ana sigue con el propio
    c.put("/api/settings/server", json={"stream_premium": True}, headers=ADMIN)
    assert active_for(luis["user"]["id"]) == "admin"
    assert active_for(ana["user"]["id"]) == ana["user"]["id"]
    # Ana deja de usar el suyo: el compartido
    c.put("/api/me/premium", json={"use": False}, headers=ana_h)
    assert active_for(ana["user"]["id"]) == "admin"


def test_background_threads_keep_user(app_env):
    app_env(TOKEN)
    from services.users import User, current_user, reset_current_user, set_current_user, with_current_user

    seen = []
    token = set_current_user(User("u1", "ana", False))
    try:
        fn = with_current_user(lambda: seen.append(current_user().name))
    finally:
        reset_current_user(token)
    t = threading.Thread(target=fn)
    t.start()
    t.join()
    plain = threading.Thread(target=lambda: seen.append(current_user().name))
    plain.start()
    plain.join()
    assert seen == ["ana", "admin"]
