"""Estadísticas de escucha («Wrapped») y mixes calculados desde la tabla history."""

import logging
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import db

logger = logging.getLogger(__name__)

TOP_N = 10
MIX_SIZE = 25
MIX_TTL = 3600

_mix_cache: dict[str, tuple[float, list[dict]]] = {}
_mix_lock = threading.Lock()


def _local(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone()  # zona horaria del servidor (TZ)


def _rows(user_id: str) -> list[dict]:
    out = []
    for r in db.query("SELECT * FROM history WHERE user_id=? ORDER BY played_at ASC", (user_id,)):
        dt = _local(r["played_at"])
        if dt is None:
            continue
        out.append({
            "video_id": r["video_id"], "title": r["title"] or "", "artist": r["artist"] or "",
            "album": r["album"] or "", "thumbnail": r["thumbnail"], "duration": float(r["duration"] or 0),
            "source": r["source"], "dt": dt, "played_at": r["played_at"],
        })
    return out


def _fmt_duration(seconds: float) -> str | None:
    if not seconds:
        return None
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _song(r: dict) -> dict:
    """Formato `song` del resto de la API a partir de una fila de historial."""
    return {
        "videoId": r["video_id"],
        "title": r["title"],
        "artist": r["artist"] or "Unknown Artist",
        "artists": [{"name": r["artist"], "id": None}] if r["artist"] else [],
        "artistId": None,
        "album": {"name": r["album"], "id": None} if r["album"] else None,
        "albumId": None,
        "thumbnail": r["thumbnail"],
        "duration": _fmt_duration(r["duration"]),
        "durationSeconds": int(r["duration"] or 0),
        "type": "song",
    }


def _key(r: dict) -> str:
    return r["video_id"] or f"{r['title'].lower()}|{r['artist'].lower()}"


def _range(period: str | None, year: int | None) -> tuple[datetime | None, datetime | None]:
    now = datetime.now().astimezone()
    if period == "year" and not year:
        year = now.year  # año natural en curso (estilo «Wrapped»)
    if year:
        start = datetime(year, 1, 1, tzinfo=now.tzinfo)
        return start, datetime(year + 1, 1, 1, tzinfo=now.tzinfo)
    days = {"week": 7, "month": 30}.get(period or "all")  # ventanas móviles
    return (now - timedelta(days=days), None) if days else (None, None)


def compute(user_id: str, period: str | None = None, year: int | None = None) -> dict:
    all_rows = _rows(user_id)
    years = sorted({r["dt"].year for r in all_rows})
    start, end = _range(period, year)
    rows = [r for r in all_rows if (start is None or r["dt"] >= start) and (end is None or r["dt"] < end)]

    tracks: dict[str, dict] = {}
    artists: dict[str, dict] = {}
    albums: dict[tuple, dict] = {}
    by_month, by_weekday, by_hour = [0] * 12, [0] * 7, [0] * 24
    days: set[date] = set()
    for r in rows:
        minutes = r["duration"] / 60
        t = tracks.setdefault(_key(r), {"track": _song(r), "plays": 0, "minutes": 0.0})
        t["plays"] += 1
        t["minutes"] += minutes
        if r["artist"]:
            a = artists.setdefault(r["artist"].lower(), {"artist": r["artist"], "plays": 0, "minutes": 0.0,
                                                         "thumbnail": None, "_thumbs": Counter()})
            a["plays"] += 1
            a["minutes"] += minutes
            if r["thumbnail"]:
                a["_thumbs"][r["thumbnail"]] += 1
        if r["album"]:
            al = albums.setdefault((r["album"].lower(), r["artist"].lower()), {
                "album": r["album"], "artist": r["artist"], "plays": 0, "minutes": 0.0, "thumbnail": r["thumbnail"]})
            al["plays"] += 1
            al["minutes"] += minutes
            al["thumbnail"] = al["thumbnail"] or r["thumbnail"]
        by_month[r["dt"].month - 1] += 1
        by_weekday[r["dt"].weekday()] += 1
        by_hour[r["dt"].hour] += 1
        days.add(r["dt"].date())

    def top(items):
        ranked = sorted(items, key=lambda x: (-x["plays"], -x["minutes"]))[:TOP_N]
        for x in ranked:
            x["minutes"] = round(x["minutes"], 1)
            thumbs = x.pop("_thumbs", None)
            if thumbs:
                x["thumbnail"] = thumbs.most_common(1)[0][0]
        return ranked

    streak = best = 0
    previous = None
    for d in sorted(days):
        streak = streak + 1 if previous and d - previous == timedelta(days=1) else 1
        best = max(best, streak)
        previous = d

    first = rows[0] if rows else None
    return {
        "total_plays": len(rows),
        "total_minutes": round(sum(r["duration"] for r in rows) / 60, 1),
        "unique_tracks": len(tracks),
        "unique_artists": len(artists),
        "top_tracks": top(tracks.values()),
        "top_artists": top(artists.values()),
        "top_albums": top(albums.values()),
        "by_month": by_month,
        "by_weekday": by_weekday,
        "by_hour": by_hour,
        "longest_streak_days": best,
        "first_play": {"played_at": first["played_at"], "track": _song(first)} if first else None,
        "years": years,
    }


# ---------- mixes ----------


def _remote(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["video_id"] and r["source"] != "local"]


def _ranked_songs(rows: list[dict], exclude: set[str] | None = None) -> list[dict]:
    counts = Counter(r["video_id"] for r in rows)
    latest = {r["video_id"]: r for r in rows}
    return [_song(latest[v]) for v, _ in counts.most_common() if not exclude or v not in exclude][:MIX_SIZE]


def _discover(rows: list[dict]) -> list[dict]:
    from services.youtube_music import get_radio

    heard = {r["video_id"] for r in rows}
    by_artist: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        if r["artist"]:
            by_artist[r["artist"]][r["video_id"]] += 1
    top_artists = sorted(by_artist, key=lambda a: -sum(by_artist[a].values()))[:3]
    seeds = [by_artist[a].most_common(1)[0][0] for a in top_artists]
    out, seen = [], set()
    for seed in seeds:
        try:
            radio = get_radio(seed, limit=40)
        except Exception as e:
            logger.info("Radio para el mix descubrir falló: %s", type(e).__name__)
            continue
        for song in radio:
            vid = song.get("videoId")
            if vid and vid not in heard and vid not in seen:
                seen.add(vid)
                out.append(song)
    # intercalar un poco las semillas: ya vienen en bloques; recortar
    return out[:MIX_SIZE]


def mixes(user_id: str) -> list[dict]:
    now_ts = time.time()
    with _mix_lock:
        hit = _mix_cache.get(user_id)
        if hit and now_ts - hit[0] < MIX_TTL:
            return hit[1]
    rows = _remote(_rows(user_id))
    now = datetime.now().astimezone()
    recent30 = [r for r in rows if r["dt"] >= now - timedelta(days=30)]
    old = [r for r in rows if r["dt"] < now - timedelta(days=60)]
    recent_ids = {r["video_id"] for r in recent30}
    old_counts = Counter(r["video_id"] for r in old)
    rediscover_rows = [r for r in old if old_counts[r["video_id"]] >= 2 and r["video_id"] not in recent_ids]
    hour = now.hour
    hour_rows = [r for r in rows if min(abs(r["dt"].hour - hour), 24 - abs(r["dt"].hour - hour)) <= 1]

    result = [
        {"id": "on-repeat", "title": "En bucle", "description": "Lo que más has escuchado en los últimos 30 días",
         "tracks": _ranked_songs(recent30)},
        {"id": "rediscover", "title": "Redescubre",
         "description": "Canciones que escuchabas mucho y hace tiempo que no suenan",
         "tracks": _ranked_songs(rediscover_rows)},
        {"id": "discover", "title": "Descubre", "description": "Novedades a partir de tus artistas favoritos",
         "tracks": _discover(rows) if rows else []},
        {"id": "time-of-day", "title": f"Para las {hour}:00", "hour": hour,
         "description": "Lo que sueles escuchar a esta hora", "tracks": _ranked_songs(hour_rows)},
    ]
    result = [m for m in result if len(m["tracks"]) >= 3]
    with _mix_lock:
        _mix_cache[user_id] = (now_ts, result)
    return result


def invalidate(user_id: str | None = None) -> None:
    with _mix_lock:
        if user_id is None:
            _mix_cache.clear()
        else:
            _mix_cache.pop(user_id, None)
