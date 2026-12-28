import pytest

ADELE = [{"name": "Adele", "id": "UCadele"}]


def _song(video_id, title, artist, duration="4:00", kind="song"):
    return {
        "resultType": kind, "videoId": video_id, "title": title, "duration": duration,
        "artists": [{"name": artist, "id": None}],
    }


@pytest.mark.parametrize(("title", "artist", "expected"), [
    ("Bohemian Rhapsody (Official Video Remastered)", "queen", "Bohemian Rhapsody"),
    ("Queen - Bohemian Rhapsody", "queen", "Bohemian Rhapsody"),
    ("Hotel California - 2013 Remaster", "eagles", "Hotel California"),
    ("Stay (feat. Mikky Ekko)", "rihanna", "Stay"),
    ("Lean On feat. MØ", "major lazer", "Lean On"),
    ("(I Can't Get No) Satisfaction", "the rolling stones", "Satisfaction"),
    ("夜に駆ける", "yoasobi", "夜に駆ける"),
])
def test_core_title(title, artist, expected):
    from services.song_versions import core_title

    assert core_title(title, {artist}) == expected


@pytest.mark.parametrize(("title", "core", "expected"), [
    ("Stay (Acoustic)", "stay", True),
    ("Rihanna - Stay (Branchez Remix)", "stay", True),
    ("Stay With Me", "stay", False),
    ("Would You Stay", "stay", False),
    ("The Weeknd - Blinding Lights Live @ Lille", "blinding lights", True),
])
def test_short_titles_must_match_whole(title, core, expected):
    from services.song_versions import title_matches

    assert title_matches(title, core, {"rihanna", "the weeknd"}) is expected


@pytest.mark.parametrize(("title", "artist", "expected"), [
    ("Live Forever", "The Wonderwalls", "covers"),
    ("Live Forever (Live)", "Jonny & the Jazzuits", "covers"),
    ("Live Forever (Live at Knebworth)", "Oasis", "live"),
    ("Oasis - Live Forever (Live at Gleneagles)", "Un fan", "live"),
    ("Live Forever (Acoustic)", "Oasis", "acoustic"),
    ("Live Forever (TS Ravey Remix)", "TS Ravey", "remixes"),
    ("Live Forever(RaveyRemix)", "TS Ravey", "remixes"),
    ("Live Forever (Karaoke Version)", "Ameritz", "instrumental"),
    ("Live Forever (Monnow Valley Version)", "Oasis", "other"),
    ("Oasis - Live Forever (Lyrics)", "Un fan", None),
    ("Oasis - Live Forever guitar tutorial", "Un fan", None),
])
def test_classify_ignores_words_of_the_title_itself(title, artist, expected):
    from services.song_versions import classify

    base = {"videoId": "x", "title": "Live Forever", "artists": [{"name": "Oasis"}], "durationSeconds": 276}
    item = {"videoId": "y", "title": title, "artists": [{"name": artist}], "durationSeconds": 200}
    assert classify(item, "live forever", base) == expected


def test_same_recording_is_not_a_version():
    from services.song_versions import classify

    base = {"videoId": "x", "title": "Hello", "artists": ADELE, "durationSeconds": 295}
    again = {"videoId": "y", "title": "Hello", "artists": ADELE, "durationSeconds": 296}
    assert classify(again, "hello", base) is None
    assert classify({**again, "durationSeconds": 367}, "hello", base) == "other"


@pytest.fixture
def versions_env(app_env, monkeypatch):
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    client, _ = app_env("")
    from services import song_credits
    from services import youtube_music as yt

    writers = {
        "helloadele1": ["Adele Adkins", "Greg Kurstin"],
        "reggaecover": ["Adele"],
        "lionelrichi": ["Lionel Richie"],
        "translated1": ["Greg Kurstin"],
    }
    related = [{"title": "Other performances", "contents": [
        {"videoId": "translated1", "title": "Hola", "artists": [{"name": "Alguien"}]},
        {"videoId": "unrelated11", "title": "Rolling in the Deep", "artists": [{"name": "Un fan"}]},
        {"videoId": "sinautores1", "title": "Hello", "artists": [{"name": "Un grupo"}]},
    ]}]
    results = [
        _song("helloadele1", "Hello", "Adele"),
        _song("reggaecover", "Hello (Reggae Cover)", "Conkarah"),
        _song("lionelrichi", "Hello", "Lionel Richie"),
        _song("desconocida", "Hello", "Otro grupo"),
        _song("remixvideo1", "Adele - Hello (Marshmello Remix)", "Un canal", kind="video"),
        _song("directonrj1", "Hello (Live at the NRJ Awards)", "Adele"),
    ]
    state = {"searches": [], "fail": lambda query, kind: False, "related": related}

    def search(query, filter=None, limit=20, **_):
        state["searches"].append((query, filter))
        if state["fail"](query, filter):
            raise RuntimeError("no disponible")
        return results

    def get_related(browse_id):
        if state["related"] is None:
            raise RuntimeError("no disponible")
        return state["related"]

    monkeypatch.setattr(yt._ytmusic_public, "get_watch_playlist", lambda videoId, limit=25, **_: {
        "tracks": [{"videoId": videoId, "title": "Hello", "artists": ADELE, "length": "4:55"}], "related": "MPTRt_x",
    })
    monkeypatch.setattr(yt._ytmusic_public, "get_song_related", get_related)
    monkeypatch.setattr(yt._ytmusic_public, "search", search)
    monkeypatch.setattr(song_credits, "get", lambda v: {
        "year": None, "sections": [{"role": "writers", "label": "Written by", "names": writers.get(v, [])}],
    })
    return client, state


def _ids(data):
    return {g["kind"]: [s["videoId"] for s in g["songs"]] for g in data["groups"]}


def test_groups_and_drops_other_songs_with_the_same_title(versions_env):
    client, _ = versions_env
    data = client.get("/api/song/helloadele1/versions").json()
    assert data["title"] == "Hello"
    groups = _ids(data)
    assert sorted(groups["covers"]) == ["reggaecover", "sinautores1", "translated1"]
    assert groups["remixes"] == ["remixvideo1"]
    assert groups["live"] == ["directonrj1"]
    assert set(groups) == {"covers", "remixes", "live"}


def test_video_uploaded_by_someone_else_uses_the_song_behind_it(versions_env, monkeypatch):
    from services import youtube_music as yt

    client, state = versions_env
    monkeypatch.setattr(yt._ytmusic_public, "get_watch_playlist", lambda videoId, limit=25, **_: {
        "tracks": [{
            "videoId": videoId, "title": "Adele - Hello (Marshmello Remix)", "length": "3:30",
            "artists": [{"name": "Un canal", "id": None}], "videoType": "MUSIC_VIDEO_TYPE_UGC",
        }], "related": "MPTRt_x",
    })
    data = client.get("/api/song/remixvideo1/versions").json()
    assert data["title"] == "Hello"
    groups = _ids(data)
    assert groups["other"] == ["helloadele1"]
    assert "lionelrichi" not in groups["covers"]
    assert "reggaecover" in groups["covers"]
    assert ("Hello Adele", "songs") in state["searches"]


def test_result_is_cached_and_id_validated(versions_env):
    client, state = versions_env
    client.get("/api/song/helloadele1/versions")
    n = len(state["searches"])
    assert n > 0
    client.get("/api/song/helloadele1/versions")
    assert len(state["searches"]) == n
    assert client.get("/api/song/no%20valido/versions").status_code in (400, 422)


def test_one_failed_search_does_not_hide_the_rest(versions_env):
    client, state = versions_env
    state["fail"] = lambda query, kind: kind == "videos"
    state["related"] = None
    groups = _ids(client.get("/api/song/helloadele1/versions").json())
    assert groups["covers"] == ["reggaecover"]


def test_total_failure_is_an_error_and_is_retried(versions_env):
    from services import song_versions

    _, state = versions_env
    related, state["related"] = state["related"], None
    state["fail"] = lambda query, kind: True
    with pytest.raises(RuntimeError):
        song_versions.get("helloadele1")
    state["fail"], state["related"] = (lambda query, kind: False), related
    assert song_versions.get("helloadele1")["groups"]


def test_feature_is_announced(versions_env):
    client, _ = versions_env
    assert "versions" in client.get("/api/health").json()["features"]
