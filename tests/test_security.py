import pytest
from fastapi import HTTPException


def test_safe_path_rejects_traversal(tmp_path):
    from security import safe_path

    base = tmp_path / "data"
    base.mkdir()
    for bad in ("..", ".", "", "a/b", "a\\b", "x\x00"):
        with pytest.raises(HTTPException):
            safe_path(base, bad)
    assert safe_path(base, "ok") == (base / "ok").resolve()


def test_content_disposition_unicode():
    from security import content_disposition

    value = content_disposition('曲 – "1".mp3')
    value.encode("latin-1")  # no debe lanzar
    assert "filename*=UTF-8''" in value
    assert '"' not in value.split('filename="')[1].split('";')[0]


def test_validate_video_id():
    from security import validate_video_id

    assert validate_video_id("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    with pytest.raises(HTTPException):
        validate_video_id("../../etc")
