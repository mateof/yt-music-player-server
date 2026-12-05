"""Importar playlists de Spotify, Apple Music, YouTube, texto o CSV y emparejarlas con YouTube Music."""

import csv
import html
import io
import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from urllib.parse import parse_qs, urlparse

import httpx

logger = logging.getLogger(__name__)

MAX_TRACKS = 5000
MATCH_THRESHOLD = 0.6
JOB_TTL = 3600
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36"
)

SPOTIFY_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[\w-]+/)?(?:embed/)?|spotify:)(playlist|album|track)[/:]([A-Za-z0-9]+)"
)


class ImportFailed(ValueError):
    """Error de importación con mensaje para el usuario."""


# ---------- utilidades ----------


def _parse_duration(value) -> int | None:
    """Segundos a partir de ms, segundos, 'm:ss' o ISO 8601 (PT3M2S)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(round(value / 1000)) if value > 10000 else int(round(value))
    text = str(value).strip()
    m = re.fullmatch(r"P?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", text, re.I)
    if text.upper().startswith("PT") and m:
        h, mi, s = (float(x) if x else 0 for x in m.groups())
        return int(h * 3600 + mi * 60 + s)
    if re.fullmatch(r"\d+(?::\d{1,2}){1,2}", text):
        total = 0
        for part in text.split(":"):
            total = total * 60 + int(part)
        return total
    try:
        return _parse_duration(float(text))
    except ValueError:
        return None


def _track(title, artist="", album=None, duration=None) -> dict | None:
    title = html.unescape(str(title or "")).strip()
    if not title:
        return None
    artist = html.unescape(str(artist or "")).replace("\xa0", " ").strip()
    out = {"title": title[:300], "artist": artist[:300]}
    if album:
        out["album"] = html.unescape(str(album)).strip()[:300]
    seconds = _parse_duration(duration)
    if seconds:
        out["duration"] = seconds
    return out


_MAX_PAGE = 8 * 1024 * 1024


_FETCH_HOSTS = {"music.apple.com", "open.spotify.com"}


def _fetch(url: str) -> str:
    """Página de Apple Music o Spotify: cada salto de redirección se comprueba (nada de otros hosts)."""
    from urllib.parse import urljoin

    if "://" not in url:
        url = "https://" + url
    try:
        with httpx.Client(headers={"User-Agent": USER_AGENT, "Accept-Language": "en"}, timeout=15) as client:
            for _ in range(4):
                if urlparse(url).scheme != "https" or urlparse(url).hostname not in _FETCH_HOSTS:
                    raise ImportFailed("Enlace no soportado: usa Spotify, Apple Music o YouTube")
                with client.stream("GET", url) as r:
                    if r.is_redirect and r.headers.get("location"):
                        url = urljoin(url, r.headers["location"])
                        continue
                    body = b""
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > _MAX_PAGE:
                            raise ImportFailed("La página es demasiado grande")
                    r._content = body
                    break
            else:
                raise ImportFailed("Demasiadas redirecciones")
    except httpx.HTTPError as e:
        raise ImportFailed(f"No se pudo descargar la página ({type(e).__name__})")
    if r.status_code == 404:
        raise ImportFailed("La playlist no existe o no es pública")
    if r.status_code >= 400:
        raise ImportFailed(f"La página respondió {r.status_code}")
    return r.text


def _script_json(page: str, script_id: str):
    m = re.search(rf'<script[^>]*id="{re.escape(script_id)}"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        return None
    try:
        return json.loads(html.unescape(m.group(1)) if m.group(1).lstrip().startswith("&") else m.group(1))
    except ValueError:
        return None


# ---------- Spotify ----------


def parse_spotify_page(page: str, kind: str = "playlist") -> dict:
    data = _script_json(page, "__NEXT_DATA__")
    try:
        entity = data["props"]["pageProps"]["state"]["data"]["entity"]
    except (TypeError, KeyError):
        raise ImportFailed("No se pudo leer la página de Spotify: el formato ha cambiado")
    name = entity.get("name") or entity.get("title") or "Spotify"
    tracks = []
    track_list = entity.get("trackList")
    if isinstance(track_list, list):
        for t in track_list:
            if isinstance(t, dict):
                item = _track(t.get("title"), t.get("subtitle"), None, t.get("duration"))
                if item:
                    tracks.append(item)
    elif kind == "track" or entity.get("type") == "track":
        artists = entity.get("artists") or []
        artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict)) or entity.get("subtitle")
        item = _track(entity.get("name") or entity.get("title"), artist, None, entity.get("duration"))
        if item:
            tracks.append(item)
    if not tracks:
        raise ImportFailed("No se pudo leer la página de Spotify: el formato ha cambiado o la lista está vacía")
    if kind == "album" or entity.get("type") == "album":
        for t in tracks:
            t.setdefault("album", name)
    return {"name": name, "source": "spotify", "tracks": tracks}


def _spotify(url: str) -> dict:
    m = SPOTIFY_RE.search(url)
    if not m:
        raise ImportFailed("Enlace de Spotify no reconocido (playlist, álbum o canción)")
    kind, sid = m.groups()
    page = _fetch(f"https://open.spotify.com/embed/{kind}/{sid}")
    return parse_spotify_page(page, kind)


# ---------- Apple Music ----------


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _apple_ld(page: str) -> dict | None:
    for m in re.finditer(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page, re.S):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        for node in _walk(data):
            if node.get("@type") in ("MusicPlaylist", "MusicAlbum") and node.get("track"):
                album_artist = node.get("byArtist")
                if isinstance(album_artist, list):
                    album_artist = ", ".join(a.get("name", "") for a in album_artist if isinstance(a, dict))
                elif isinstance(album_artist, dict):
                    album_artist = album_artist.get("name")
                tracks = []
                raw = node["track"]
                if isinstance(raw, dict):
                    raw = raw.get("itemListElement") or [raw]
                for t in raw:
                    t = t.get("item", t) if isinstance(t, dict) else {}
                    artist = t.get("byArtist") or album_artist
                    if isinstance(artist, list):
                        artist = ", ".join(a.get("name", "") for a in artist if isinstance(a, dict))
                    elif isinstance(artist, dict):
                        artist = artist.get("name")
                    album = node.get("name") if node.get("@type") == "MusicAlbum" else None
                    item = _track(t.get("name"), artist, album, t.get("duration"))
                    if item:
                        tracks.append(item)
                if tracks:
                    return {"name": node.get("name") or "Apple Music", "source": "apple", "tracks": tracks}
    return None


def parse_apple_page(page: str) -> dict:
    data = _script_json(page, "serialized-server-data")
    if data is not None:
        name = None
        tracks, seen = [], set()
        for node in _walk(data):
            if name is None and isinstance(node.get("seoData"), dict):
                name = node["seoData"].get("ogTitle") or node["seoData"].get("pageTitle")
            if "title" in node and "artistName" in node and ("duration" in node or "trackNumber" in node):
                album = node.get("albumName")
                if not album:
                    links = node.get("tertiaryLinks") or []
                    album = links[0].get("title") if links and isinstance(links[0], dict) else None
                item = _track(node.get("title"), node.get("artistName"), album, node.get("duration"))
                key = node.get("id") or (item and (item["title"], item["artist"]))
                if item and key not in seen:
                    seen.add(key)
                    tracks.append(item)
        if tracks:
            if name:
                name = re.sub(r"\s+(?:on|en) Apple\xa0?\s?Music$", "", name).strip()
            return {"name": name or "Apple Music", "source": "apple", "tracks": tracks}
    ld = _apple_ld(page)
    if ld:
        return ld
    raise ImportFailed("No se pudo leer la página de Apple Music: el formato ha cambiado o la lista no es pública")


# ---------- YouTube ----------


def _youtube(url: str) -> dict:
    qs = parse_qs(urlparse(url).query)
    playlist_id = (qs.get("list") or [None])[0]
    if not playlist_id:
        raise ImportFailed("Enlace de YouTube sin parámetro list=")
    from services.youtube_music import get_playlist

    data = get_playlist(playlist_id, limit=MAX_TRACKS)
    tracks = []
    for t in data.get("tracks", []):
        album = t.get("album")
        item = _track(t.get("title"), t.get("artist"), album.get("name") if isinstance(album, dict) else album,
                      t.get("durationSeconds"))
        if item:
            tracks.append(item)
    return {"name": data.get("title") or "YouTube", "source": "youtube", "tracks": tracks}


# ---------- texto y CSV ----------

_TITLE_COLS = ("track name", "title", "track", "song", "name", "song name", "track title")
_ARTIST_COLS = ("artist name(s)", "artist name", "artist", "artists", "artist(s)")
_ALBUM_COLS = ("album name", "album", "album title")
_DURATION_COLS = ("duration (ms)", "duration_ms", "duration", "length", "time")
_PLAYLIST_COLS = ("playlist name", "playlist")


def _looks_like_csv(text: str) -> bool:
    first = text.lstrip("﻿").splitlines()[0].lower() if text.strip() else ""
    if not any(d in first for d in (",", ";", "\t")):
        return False
    cells = {c.strip().strip('"').strip() for c in re.split(r"[,;\t]", first)}
    return bool(cells & set(_TITLE_COLS)) and bool(cells & set(_ARTIST_COLS))


def parse_csv(text: str) -> dict:
    text = text.lstrip("﻿")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    header = [h.strip().lower() for h in next(reader, [])]

    def col(names):
        return next((header.index(n) for n in names if n in header), None)

    ti, ai, al, du, pl = (col(_TITLE_COLS), col(_ARTIST_COLS), col(_ALBUM_COLS), col(_DURATION_COLS),
                          col(_PLAYLIST_COLS))
    if ti is None:
        raise ImportFailed("El CSV necesita una columna de título (title / Track Name)")
    duration_ms = du is not None and "ms" in header[du]
    tracks, name = [], None
    for row in reader:
        if not row or ti >= len(row):
            continue

        def cell(i, row=row):
            return row[i].strip() if i is not None and i < len(row) else ""

        artist = cell(ai).replace(";", ", ")
        dur = cell(du)
        if duration_ms and dur.isdigit():
            dur = int(dur) / 1000
        item = _track(cell(ti), artist, cell(al) or None, dur)
        if item:
            tracks.append(item)
        if name is None and cell(pl):
            name = cell(pl)
        if len(tracks) >= MAX_TRACKS:
            break
    if not tracks:
        raise ImportFailed("El CSV no contiene canciones")
    return {"name": name or "", "source": "csv", "tracks": tracks}


_SEPARATORS = re.compile(r"\s+[-–—]\s+|\s*\t\s*")


def parse_text(text: str) -> dict:
    if _looks_like_csv(text):
        return parse_csv(text)
    tracks = []
    for line in text.splitlines():
        line = line.strip().lstrip("﻿")
        if not line or line.startswith(("#", "//")):
            continue
        line = re.sub(r"^\d+[.)]\s+", "", line)  # numeración "1. "
        parts = _SEPARATORS.split(line, maxsplit=1)
        item = _track(parts[1], parts[0]) if len(parts) == 2 else _track(line, "")
        if item:
            tracks.append(item)
        if len(tracks) >= MAX_TRACKS:
            break
    if not tracks:
        raise ImportFailed("No se encontró ninguna canción. Usa una por línea: «Artista - Título»")
    return {"name": "", "source": "text", "tracks": tracks}


def parse(url: str | None = None, text: str | None = None) -> dict:
    url = (url or "").strip()
    if url:
        host = urlparse(url if "://" in url else "https://" + url).hostname or ""
        if "spotify" in host or url.startswith("spotify:"):
            result = _spotify(url)
        elif host == "music.apple.com":
            result = parse_apple_page(_fetch(url))
        elif host.endswith(("youtube.com", "youtu.be")):
            result = _youtube(url)
        else:
            raise ImportFailed("Enlace no soportado: usa Spotify, Apple Music o YouTube")
    elif text and text.strip():
        result = parse_text(text)
    else:
        raise ImportFailed("Indica un enlace o pega la lista")
    result["tracks"] = result["tracks"][:MAX_TRACKS]
    return result


# ---------- emparejar con YouTube Music ----------


def _norm(text: str) -> str:
    text = (text or "").lower()
    text = re.sub(r"\s*[\(\[][^)\]]*(?:feat|ft\.|with|remaster|version|edit|mix|live|mono|stereo)[^)\]]*[\)\]]",
                  "", text)
    text = re.sub(r"\s+-\s+.*(?:remaster|version|edit|live|mono|stereo).*$", "", text)
    text = re.sub(r"\b(feat|ft)\.?\s.*$", "", text)
    text = re.sub(r"[^\w\s]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _ratio(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def score(source: dict, song: dict) -> float:
    title = _ratio(source.get("title", ""), song.get("title", ""))
    src_artist = source.get("artist") or ""
    song_artist = song.get("artist") or ""
    if src_artist:
        parts = [p for p in re.split(r",|&| and | y | x ", src_artist) if p.strip()] or [src_artist]
        artist = max([_ratio(src_artist, song_artist)] + [
            1.0 if _norm(p) and _norm(p) in _norm(song_artist) else _ratio(p, song_artist) for p in parts
        ])
    else:
        artist = None
    dur_a, dur_b = source.get("duration"), song.get("durationSeconds")
    duration = max(0.0, 1 - abs(dur_a - dur_b) / 30) if dur_a and dur_b else None
    weights = [(title, 0.55), (artist, 0.3), (duration, 0.15)]
    used = [(v, w) for v, w in weights if v is not None]
    total = sum(w for _, w in used)
    return round(sum(v * w for v, w in used) / total, 3)


def best_match(source: dict, search=None) -> tuple[dict | None, float]:
    if search is None:
        from services.youtube_music import search_songs as search
    query = f"{source.get('artist') or ''} {source.get('title') or ''}".strip()
    try:
        candidates = search(query, limit=5)
    except Exception as e:
        logger.info("Búsqueda para importar falló: %s", type(e).__name__)
        return None, 0.0
    scored = sorted(((score(source, c), c) for c in candidates if c.get("videoId")), key=lambda x: -x[0])
    if not scored:
        return None, 0.0
    best_score, best = scored[0]
    return (best if best_score >= MATCH_THRESHOLD else None), best_score


_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="import-match")
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


def _cleanup() -> None:
    now = time.time()
    with _lock:
        for jid in [j for j, v in _jobs.items() if now - v["created"] > JOB_TTL and v["status"] != "running"]:
            _jobs.pop(jid, None)


def _run(job: dict, tracks: list[dict], user) -> None:
    from services.users import reset_current_user, set_current_user

    token = set_current_user(user)
    try:
        for t in tracks:
            match, s = best_match(t)
            job["results"].append({"source": t, "match": match, "score": s})
            job["done"] += 1
        job["status"] = "done"
    except Exception as e:
        logger.exception("Emparejado de importación falló")
        job["status"] = "error"
        job["error"] = str(e)[:200]
    finally:
        reset_current_user(token)


def start_match(tracks: list[dict], user) -> str:
    _cleanup()
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "owner": user.id, "status": "running", "done": 0, "total": len(tracks),
           "results": [], "created": time.time()}
    with _lock:
        _jobs[job_id] = job
    _executor.submit(_run, job, tracks, user)
    return job_id


def get_match(job_id: str, user) -> dict | None:
    job = _jobs.get(job_id)
    if not job or job["owner"] != user.id:
        return None
    out = {"status": job["status"], "done": job["done"], "total": job["total"], "results": list(job["results"])}
    if job.get("error"):
        out["detail"] = job["error"]
    return out
