"""Créditos de las canciones (browse MPTC…): análisis, caché y endpoints."""


def _response(year="1975", sections=(("Performed by", "Queen"), ("Written by", "Freddie Mercury"), ("Produced by", "Queen\nRoy Thomas Baker"), ("Music metadata provided by", "Columbia"))):
    return {
        "onResponseReceivedActions": [{
            "openPopupAction": {"popup": {"dismissableDialogRenderer": {
                "sections": [
                    {"dismissableDialogContentSectionRenderer": {
                        "title": {"runs": [{"text": label}]},
                        "subtitle": {"runs": [{"text": part} for part in _split(names)]},
                    }}
                    for label, names in sections
                ],
                "metadata": {"musicMultiRowListItemRenderer": {
                    "secondTitle": {"runs": [{"text": "Song"}, {"text": " • "}, {"text": year}]} if year else {"runs": [{"text": "Video"}]},
                }},
            }}},
        }],
    }


def _split(names):
    out = []
    for i, n in enumerate(names.split("\n")):
        if i:
            out.append("\n")
        out.append(n)
    return out


def test_parse():
    from services.song_credits import parse

    data = parse(_response())
    assert data["year"] == "1975"
    assert data["sections"] == [
        {"role": "performers", "label": "Performed by", "names": ["Queen"]},
        {"role": "writers", "label": "Written by", "names": ["Freddie Mercury"]},
        {"role": "producers", "label": "Produced by", "names": ["Queen", "Roy Thomas Baker"]},
        {"role": "source", "label": "Music metadata provided by", "names": ["Columbia"]},
    ]
    # Vídeo sin créditos
    assert parse({"contents": {}}) == {"year": None, "sections": []}
    assert parse(_response(year=None, sections=()))["year"] is None
    # Sección desconocida: se conserva con su título
    assert parse(_response(sections=(("Mixed by", "X"),)))["sections"][0] == {"role": None, "label": "Mixed by", "names": ["X"]}


def test_endpoints_and_cache(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import song_credits
    from services import youtube_music as yt

    calls = []

    def send(endpoint, body):
        vid = body["browseId"][4:]
        calls.append(vid)
        if vid == "bbbbbbbbbbb":
            raise RuntimeError("no disponible")
        if vid == "ccccccccccc":
            return {}
        return _response()

    monkeypatch.setattr(yt._ytmusic_public, "_send_request", send)
    song_credits._mem.clear()

    r = client.get("/api/song/aaaaaaaaaaa/credits")
    assert r.status_code == 200
    assert r.json()["year"] == "1975" and len(r.json()["sections"]) == 4
    assert client.get("/api/song/no%20valido/credits").status_code in (400, 422)

    r = client.post("/api/songs/years", json={"ids": ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc", "no válido"]})
    assert r.status_code == 200
    assert r.json() == {"years": {"aaaaaaaaaaa": "1975"}}
    # Guardados: ni la que tenía créditos ni las que no se vuelven a pedir
    assert sorted(calls) == ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]
    client.post("/api/songs/years", json={"ids": ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]})
    assert len(calls) == 3
    assert client.get("/api/song/bbbbbbbbbbb/credits").json() == {"year": None, "sections": []}
