import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from services.users import with_current_user

logger = logging.getLogger(__name__)

KINDS = ("covers", "remixes", "live", "acoustic", "instrumental", "other")
PER_KIND = 30
TTL = 24 * 3600
PARTIAL_TTL = 600
CACHE_MAX = 200
SAME_RECORDING_SECONDS = 15
MAX_CREDIT_CHECKS = 80

_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()

_BRACKETS = re.compile(r"[(\[{【（][^)\]}】）]*[)\]}】）]")
_SEPARATORS = re.compile(r"\s[-–—~]\s|[|/:()\[\]{}【】（）\"“”«»]|\bby\b|\bfeat\b|\bft\b", re.I)

_INSTRUMENTAL = re.compile(r"\b(karaoke|instrumental|backing track|minus one|playback|sing along)\b|カラオケ")
_REMIX = re.compile(
    r"\b(\w*remix\w*|remezcla|rework|bootleg|mash ?up|nightcore|sped up|slowed|reverb|flip|vip|dub|"
    r"(?<!original )(?<!radio )mix|(?<!radio )(?<!single )(?<!album )edit)\b"
)
_LIVE = re.compile(
    r"\b(live|en vivo|en directo|directo|ao vivo|en concierto|concert|concierto|sessions?|tour|festival|unplugged)\b"
)
_ACOUSTIC = re.compile(r"\b(acoustic\w*|acustic\w*|acousique|acoustique|piano|stripped|orchestral|a ?cappella|demo)\b")
_COVER = re.compile(r"\b(cover\w*|tribute|tributo|version de|in the style of|originally performed|made famous)\b")
_NOT_A_VERSION = re.compile(
    r"\b(reaction|reacts?|reaccion\w*|tutorial|lesson|how to play|explained|explicad\w*|lyrics?|letra|subtitulad\w*|tabs?|chords)\b"
)
_FILLER = re.compile(
    r"\b(official|oficial|video|videoclip|audio|music|hd|hq|4k|full|new|song|version|remaster\w*|radio|single|album|"
    r"original|extended|club|the|a|an|en|de|in|at|on|from|of|\d{4})\b"
)


def _norm(text: str | None) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    text = re.sub(r"['’`´]", "", text)
    return re.sub(r"[\W_]+", " ", text).strip()


def _has(phrase: str, text: str) -> bool:
    return bool(phrase) and f" {phrase} " in f" {text} "


def _without(phrases, text: str) -> str:
    padded = f" {text} "
    for p in sorted((p for p in phrases if p), key=len, reverse=True):
        padded = padded.replace(f" {p} ", "  ")
    return " ".join(padded.split())


def _artist_names(item: dict) -> set[str]:
    names = {_norm(a.get("name")) for a in item.get("artists") or [] if isinstance(a, dict)}
    return {n for n in names if n}


def _is_version_note(text: str) -> bool:
    marked = any(p.search(text) for p in (_INSTRUMENTAL, _REMIX, _LIVE, _ACOUSTIC, _COVER, _NOT_A_VERSION))
    return marked or not _FILLER.sub(" ", text).strip()


def core_title(title: str, artists: set[str]) -> str:
    bare = _BRACKETS.sub(" ", title or "").strip() or (title or "")
    parts = [p.strip() for p in re.split(r"\s[-–—|]\s", bare) if p.strip()]
    kept = [p for p in parts if _norm(p) not in artists]
    if len(kept) > 1:
        kept = [p for p in kept if not _is_version_note(_norm(p))] or kept
    chosen = kept[0] if kept else bare
    return re.split(r"\s(?:feat|ft)\b\.?\s", chosen, flags=re.I)[0].strip()


def _is_distinctive(core: str) -> bool:
    return len(core.split()) >= 2 and len(core) >= 8


def title_matches(title: str, core: str, artists: set[str]) -> bool:
    full = _norm(title)
    if not _has(core, full):
        return False
    if _is_distinctive(core):
        return True
    for segment in _SEPARATORS.split(title):
        text = _norm(segment)
        if not _has(core, text):
            continue
        rest = _without({core, *artists}, text)
        if not rest or _is_version_note(rest):
            return True
    return False


def classify(item: dict, core: str, base: dict) -> str | None:
    artists = _artist_names(base)
    full = _norm(item.get("title"))
    rest = _without({core}, full)
    own = bool(artists & _artist_names(item))
    is_cover = bool(_COVER.search(rest))

    if _NOT_A_VERSION.search(rest) and not is_cover:
        return None
    if _INSTRUMENTAL.search(rest):
        return "instrumental"
    if _REMIX.search(rest):
        return "remixes"
    if not own:
        uploaded_by_others = any(_has(a, rest) for a in artists)
        if uploaded_by_others and not is_cover and _LIVE.search(rest):
            return "live"
        return "covers"
    if _LIVE.search(rest):
        return "live"
    if _ACOUSTIC.search(rest):
        return "acoustic"
    return None if _same_recording(item, base) else "other"


def _same_recording(item: dict, base: dict) -> bool:
    if item.get("videoId") == base.get("videoId"):
        return True
    a, b = item.get("durationSeconds"), base.get("durationSeconds")
    if a and b:
        return abs(a - b) <= SAME_RECORDING_SECONDS
    return _norm(item.get("title")) == _norm(base.get("title"))


def _writers(video_id: str) -> set[str]:
    from services import song_credits

    sections = song_credits.get(video_id)["sections"]
    return {_norm(n) for s in sections if s["role"] == "writers" for n in s["names"]}


def _same_writers(a: set[str], b: set[str]) -> bool:
    return any(set(x.split()) <= set(y.split()) or set(y.split()) <= set(x.split()) for x in a for y in b)


def _is_unique(core: str) -> bool:
    return len(core.split()) >= 2 and len(core) >= 14


def _drop_homonyms(items: list[dict], base: dict, core: str, trusted: set[str]) -> list[dict]:
    artists = _artist_names(base)

    def named(item: dict) -> bool:
        return title_matches(item["title"], core, artists)

    def certain(item: dict) -> bool:
        by_artist = bool(artists & _artist_names(item))
        return named(item) and (by_artist or any(_has(a, _norm(item["title"])) for a in artists))

    suspects = [i for i in items if not certain(i)]
    checked = [i["videoId"] for i in suspects if i.get("type") != "video"][:MAX_CREDIT_CHECKS]
    own = _writers(base["creditsId"]) if suspects else set()
    found: dict[str, set[str]] = {}
    if own and checked:
        with ThreadPoolExecutor(max_workers=8) as pool:
            found = dict(zip(checked, pool.map(with_current_user(_writers), checked), strict=True))

    def keep(item: dict) -> bool:
        theirs = found.get(item["videoId"])
        if own and theirs:
            return _same_writers(own, theirs)
        return named(item) and (item["videoId"] in trusted or _is_unique(core))

    dropped = {i["videoId"] for i in suspects if not keep(i)}
    confirmed = {i["videoId"] for i in items if i["videoId"] in trusted or certain(i) or found.get(i["videoId"])}
    kept = [i for i in items if i["videoId"] not in dropped]
    return sorted(kept, key=lambda i: i["videoId"] not in confirmed)


def _performances(yt, browse_id: str | None) -> list[dict]:
    from services import youtube_music as ytm

    if not browse_id:
        return []
    for section in yt.get_song_related(browse_id):
        contents = section.get("contents")
        if section.get("title") == "Other performances" and isinstance(contents, list):
            out = []
            for raw in contents:
                if not raw.get("videoId"):
                    continue
                item = ytm._format_song(raw)
                if "ytimg.com" in (item["thumbnail"] or ""):
                    item["type"] = "video"
                out.append(item)
            return out
    return []


def _search(yt, query: str, kind: str) -> list[dict]:
    from services import youtube_music as ytm

    found = (ytm._format_any(r) for r in yt.search(query, filter=kind, limit=20) or [])
    return [i for i in found if i and i.get("videoId")]


def _song_behind_video(yt, video: dict) -> dict | None:
    text = _norm(video["title"])
    uploader = _artist_names(video)
    for song in _search(yt, _BRACKETS.sub(" ", video["title"]).strip() or video["title"], "songs"):
        artists = _artist_names(song)
        title = _norm(core_title(song["title"], artists))
        if _has(title, text) and any(a in uploader or _has(a, text) for a in artists):
            return song
    return None


def _reference(yt, track: dict, base: dict) -> dict:
    if track.get("videoType") in (None, "MUSIC_VIDEO_TYPE_ATV"):
        return {**base, "creditsId": base["videoId"]}
    try:
        song = _song_behind_video(yt, base)
    except Exception as e:
        logger.info("No se encontró la canción del vídeo %s: %s", base["videoId"], e)
        song = None
    if song is None:
        return {**base, "creditsId": base["videoId"]}
    same_artist = bool(_artist_names(song) & _artist_names(base))
    return {
        **base,
        "artists": song["artists"],
        "songTitle": song["title"],
        "creditsId": song["videoId"],
        "durationSeconds": base["durationSeconds"] if same_artist else None,
    }


def _queries(core: str, artist: str) -> list[tuple[str, str]]:
    full = f"{core} {artist}".strip()
    return [
        (full, "songs"),
        (f"{core} cover", "songs"),
        (f"{full} remix", "songs"),
        (f"{full} live", "songs"),
        (f"{full} acoustic", "songs"),
        (f"{full} karaoke instrumental", "songs"),
        (f"{full} cover", "videos"),
        (f"{full} remix", "videos"),
        (f"{full} live", "videos"),
    ]


def fetch(video_id: str) -> tuple[dict, bool]:
    from services import youtube_music as ytm

    yt = ytm._ytmusic_public
    watch = yt.get_watch_playlist(videoId=video_id, limit=1) or {}
    tracks = watch.get("tracks") or []
    track = next((t for t in tracks if t.get("videoId") == video_id), tracks[0] if tracks else None)
    if not track or not track.get("title"):
        return _result("", []), True
    base = _reference(yt, track, {**ytm._format_song(track), "videoId": video_id})
    artists = _artist_names(base)
    shown = core_title(base.get("songTitle") or base["title"], artists)
    core = _norm(shown)
    if not core:
        return _result(shown, []), True

    main_artist = base["artists"][0]["name"] if base["artists"] else ""
    with ThreadPoolExecutor(max_workers=6) as pool:
        related = pool.submit(_performances, yt, watch.get("related"))
        searches = [pool.submit(_search, yt, q, kind) for q, kind in _queries(shown, main_artist)]
    failures: list[Exception] = []

    def outcome(job) -> list[dict]:
        try:
            return job.result()
        except Exception as e:
            failures.append(e)
            logger.info("Búsqueda de versiones de %s incompleta: %s", video_id, e)
            return []

    performances = outcome(related)
    results = [outcome(job) for job in searches]
    if len(failures) == len(searches) + 1:
        raise failures[0]

    trusted = {i["videoId"] for i in performances}
    seen, seen_titles, items = {video_id}, set(), []
    for item in performances + [i for found in results for i in found]:
        key = (_norm(item.get("title")), _norm(item.get("artist")))
        if item["videoId"] in seen or key in seen_titles:
            continue
        if item["videoId"] not in trusted and not title_matches(item["title"], core, artists):
            continue
        kind = classify(item, core, base)
        if kind is None:
            continue
        seen.add(item["videoId"])
        seen_titles.add(key)
        items.append({**item, "version": kind})
    return _result(shown, _drop_homonyms(items, base, core, trusted)), not failures


def _result(title: str, items: list[dict]) -> dict:
    groups = []
    for kind in KINDS:
        songs = [{k: v for k, v in i.items() if k != "version"} for i in items if i["version"] == kind][:PER_KIND]
        if songs:
            groups.append({"kind": kind, "songs": songs})
    return {"title": title, "groups": groups}


def get(video_id: str) -> dict:
    now = time.monotonic()
    with _lock:
        hit = _cache.get(video_id)
    if hit and now < hit[0]:
        return hit[1]
    data, complete = fetch(video_id)
    with _lock:
        _cache[video_id] = (now + (TTL if complete else PARTIAL_TTL), data)
        while len(_cache) > CACHE_MAX:
            _cache.pop(next(iter(_cache)))
    return data
