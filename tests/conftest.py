import importlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    """App con DATA_DIR/USERDATA_DIR temporales y token opcional."""

    def _make(token: str = ""):
        monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("USERDATA_DIR", str(tmp_path / "userdata"))
        monkeypatch.setenv("STATIC_DIR", str(tmp_path / "static"))
        monkeypatch.setenv("API_TOKEN", token)
        for name in list(sys.modules):
            if name in ("config", "db", "security", "main") or name.startswith(("services", "routers")):
                del sys.modules[name]
        main = importlib.import_module("main")
        from fastapi.testclient import TestClient

        # Tests herméticos: sin notificaciones reales ni consultas a YouTube al terminar descargas
        from services import jobs, notify

        monkeypatch.setattr(notify, "send_event", lambda *a, **k: None)
        monkeypatch.setattr(jobs, "_store_loudness", lambda video_id: None)

        # Como un cliente de la red local (ya no vale el texto «testclient» como IP local)
        return TestClient(main.app, client=("127.0.0.1", 50000)), tmp_path / "data"

    return _make
