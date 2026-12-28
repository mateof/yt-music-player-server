# YouTube Music API

Backend API to interact with YouTube Music. Search songs, stream audio, manage playlists, and download content.

## Features

- Search songs, podcasts and episodes; artist and album pages; radio (similar songs); lyrics (synced when available)
- Fast audio streaming with HTTP `Range` support (seek works on every browser, including Safari/iOS)
- Disk cache with retention days and size limit, plus `prefetch` to prepare the next song of a queue
- Download songs with tags (title, artist, album, year) and cover art as MP3 (128–320 kbps), AAC (96–256 kbps) or the original AAC/Opus stream without re-encoding (*Settings → Server*), several at once
- User library: playlists, liked songs, like/unlike, create/delete playlists, add/remove songs
- Subscribed podcasts and channels
- Background playlist downloads to the server with progress, cancellation and incremental sync
- Local file management (stream, download, ZIP, delete)
- Optional API token to protect the server
- **Multi-user**: each user has their own token, YouTube Music credentials, history, playback positions and scrobbling
- **Subsonic / OpenSubsonic API** (`/rest`) for the downloaded library and your YouTube Music playlists (streamed): use Symfonium, Feishin, DSub, Substreamer, Amperfy…
- **Scheduled sync** of playlists and podcasts (only new tracks/episodes) with **ntfy / Telegram notifications**
- Periodic check of YouTube Music cookies with a warning when they expire
- Persistent background downloads (resumed after a restart)
- Explore (new releases, trending, moods & genres), charts by country, unified search with suggestions
- YouTube Music history, edit/reorder playlists, create a playlist from a list of songs
- Loudness data for volume normalization, SponsorBlock segments (non-music parts removed from downloads)
- ID3 tags and cover art for the downloaded library
- Server-side playback positions, listening history and player state (continue on another device)
- Scrobbling to ListenBrainz and Last.fm
- **Connect**: control playback on your other devices (WebSocket hub per user)
- **Party mode**: guests join with a 6-character code (no token), propose songs and vote; the host plays
- **Import playlists** from Spotify, Apple Music, YouTube, plain text or CSV (Exportify, TuneMyMusic) with background matching
- **M3U and RSS export** of downloaded folders (Jellyfin / Navidrome / Plex, podcast apps)
- **Song recognition** with Chromaprint + AcoustID
- **Listening stats** ("Wrapped") and personal mixes computed from the server history
- **Server status** for admins (versions, disk, jobs, recent errors without secrets), **in-app yt-dlp update** and restart
- **Automatic backups** of the database and credentials, with restore
- **Passkeys** (WebAuthn) to log in without pasting the token

## Requirements

- Python 3.11+
- FFmpeg
- A JavaScript runtime for yt-dlp: [Deno](https://deno.com) (recommended) or Node.js — YouTube requires it to resolve its JS challenges
- Optional for song recognition: `fpcalc` (Chromaprint, package `libchromaprint-tools`) or an FFmpeg built with `--enable-chromaprint`
- The Docker image already includes Deno and a minimal FFmpeg (audio, cover art and Chromaprint only) compiled in the image build, so it is much smaller than with Debian's FFmpeg

## Quick Start

### Docker (recommended)

```bash
docker run -d -p 8000:8000 \
  -e API_TOKEN=change-me \
  -v ./userdata:/app/userdata -v ./data:/app/data \
  ghcr.io/mateof/yt-music-player-server:latest
```

Or with docker compose (see [`deploy/`](deploy/README.md)):

```bash
docker compose up -d
```

Images are published for `linux/amd64` and `linux/arm64` (Raspberry Pi, ARM NAS).
Tags: `latest`, `X.Y.Z`, `X.Y`, and `dev-latest` for the `develop` branch.
`latest` is rebuilt every week to pick up the newest yt-dlp.

### Manual installation

```bash
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
```

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `API_TOKEN` | *(empty)* | If set, every `/api/*` route except `/api/health` requires `X-API-Key: <token>`. Use a long random value (24+ characters; `openssl rand -hex 32`): since 1.4.23 a shorter one is **only accepted from the local network**. It is the token of the `admin` user and is required to create more users. **Required whenever the port is reachable from a network.** |
| `SUBSONIC_PASSWORD` | *(generated)* | Fixed Subsonic password for `admin`. Otherwise each user gets a generated one (see *Settings → Subsonic* in the frontend). Since 1.4.23, if it is shorter than 16 characters it only works from the local network. |
| `LASTFM_API_KEY` / `LASTFM_API_SECRET` | *(empty)* | Enables Last.fm scrobbling ([create an API account](https://www.last.fm/api/account/create)). ListenBrainz only needs the user token. |
| `DISABLE_SCHEDULER` | *(empty)* | `1` disables scheduled syncs, the periodic cookie check, automatic backups and the cleanup of expired parties. |
| `ACOUSTID_API_KEY` | *(empty)* | Enables song recognition ([get a free key](https://acoustid.org/new-application)). Since 1.3.2 an admin can also set it in the frontend (*Settings → Server*); the variable wins if both are set. Also needs Chromaprint (`fpcalc` or FFmpeg with Chromaprint; included in the Docker image). |
| `PASSKEY_ORIGINS` | `https://mateof.github.io,http://localhost:5173,http://localhost:4173` | Comma-separated frontend origins allowed to register/use passkeys (the backend's own origin is always allowed). The RP ID is the hostname of the origin. |
| `BACKUP_INTERVAL_HOURS` | `24` | Automatic backup of `app.db` and every `browser.json` to `userdata/backups/`. `0` disables it. |
| `BACKUP_KEEP` | `7` | Number of backups kept. |
| `DATA_DIR` | `./data` | Downloaded music and cache |
| `USERDATA_DIR` | `./userdata` | YouTube Music credentials (`browser.json`) |
| `STATIC_DIR` | `./static` | If it contains an `index.html` (a frontend build made with `--base=./`), it is served at `/` |
| `LOG_LEVEL` | `INFO` | Python log level |
| `PUID` / `PGID` | `1000` | (Docker) owner of the volumes; the app runs as this unprivileged user |
| `ALLOWED_NETWORKS` | *(empty = any)* | Comma-separated CIDRs allowed to use the API (e.g. `192.168.1.0/24,100.64.0.0/10` for LAN + Tailscale). Others get 403. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1,::1` | Exact IP of the reverse proxy (as the container sees it) whose `X-Forwarded-For` is trusted. Never `*` or whole private ranges: with Docker, Internet traffic can arrive from the Docker network's IP, and then anyone could fake their IP, dodge the lockout or look like the local network. See [`deploy/docker-compose.caddy.yml`](deploy/docker-compose.caddy.yml). |
| `MAX_AUTH_FAILURES` / `AUTH_LOCKOUT_SECONDS` | `10` / `900` | Failed logins (API key, Subsonic, WebSocket, passkey, party code) per IP (IPv6: per /64) within 10 min before that IP is blocked. A successful login no longer resets the count. Subsonic also counts per account: after 3× that many failures the account is locked for clients outside the local network. |
| `ALLOW_OPEN_PUBLIC` | *(empty)* | Without `API_TOKEN` the API only answers the local network; `1` opens it to anyone (not recommended). |
| `ENABLE_DOCS` | *(empty)* | `1` publishes `/docs`, `/redoc` and `/openapi.json` (off by default). |
| `MAX_BODY_MB` | `16` | Maximum request body (backup uploads allow 1.1 GB, Subsonic 1 MB). |
| `MAX_PARALLEL_MP3` | `4` | Audio conversions (any format) running at once. Server playlist downloads also follow *Settings → Server → Songs at once* (1–4, default 2). |

### Security

**Exposing the server to the Internet:** use [`deploy/docker-compose.caddy.yml`](deploy/docker-compose.caddy.yml)
(Caddy with automatic HTTPS in front, the app without a published port and `FORWARDED_ALLOW_IPS` pointing
exactly to Caddy), a long `API_TOKEN`, and keep sign-up as *invite only*.

Since 1.4.23:

- **Tokens in URLs:** the real token is only accepted in the `X-API-Key` header. In URLs (`?api_key=`) only
  media tokens work, plus (for older apps) the real token on read-only media routes. The Connect WebSocket
  receives the token in its first message (`{"type": "auth", "token": …}`) instead of the URL.
- **Short secrets:** an `API_TOKEN` under 24 characters or a `SUBSONIC_PASSWORD` under 16 only work from the
  local network.
- **Security log:** failed logins, lockouts, sign-ups, passkey logins and every change made by an admin
  (users, invites, limits, settings, backups, restart, yt-dlp…) are stored (last 5000) and logged to the
  `audit` logger. *Server status → Security → Security log*; `GET /api/admin/audit`.
- **Logs:** feed keys (in the path), `invite` and `ticket` are redacted too.
- **Data between users:** the schedules list is admin-only, and non-admins don't see who shares Premium.
- **Party codes:** 8 characters, and wrong codes count as failed logins on every guest route.
- **Files:** `userdata/` (cookies, database, backups) is set to `700`.
- **Container:** the compose files publish the port only on `127.0.0.1` and add `no-new-privileges`,
  `cap_drop: ALL` (with just what the entrypoint needs) and a process limit.

Since 1.4.0:

- **Lockout:** after `MAX_AUTH_FAILURES` failed logins an IP is blocked for 15 min (429). Admins see blocked IPs and can unblock them in *Server status → Security*.
- **Credentials in URLs:** the access log redacts `api_key`, `apiKey`, `p`, `t`, `s` and `token`. Audio, cover and download URLs from the web app carry a signed **media token** (`POST /api/me/media-token`): it lasts 24 h, only works for `GET` media routes and stops working when the user's key is regenerated.
- **Open mode:** without `API_TOKEN` only private networks are served.
- **Headers:** `nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, a strict CSP on the API, and HSTS over HTTPS. There is no `Server` header.
- **Authorization:** only admins can delete local music or change and clear the cache. Users only see and cancel their own download jobs.
- **Limits:**
  - request bodies are capped;
  - Subsonic accepts no multipart uploads;
  - parallel cache downloads, MP3 conversions and per-user calls to yt-dlp-heavy endpoints are limited;
  - each user can have at most 10 download jobs queued.
- **Admin key from the app (1.4.1):** *Server status → Security → Generate new key* creates a long random admin key that replaces `API_TOKEN` right away, with no restart and no compose edit (in open mode it turns protection on and moves the `default` user's data to `admin`). It is stored in `userdata/admin-key.json`, which is not included in backups. The old key stops working and the admin's passkey sessions are closed. **Recovery:** change `API_TOKEN` in the environment and restart; the generated key is then discarded. Endpoints: `POST`/`DELETE /api/admin/security/admin-key`.
- **Sessions:** changing `API_TOKEN` signs out the admin's passkey sessions. *Server status → Security* can sign out every session.
- **Recommendations:**
  - use a long random `API_TOKEN` (`openssl rand -hex 32`);
  - serve over HTTPS behind a reverse proxy;
  - publish the port only on `127.0.0.1`;
  - set `ALLOWED_NETWORKS` if you only use it from home or a VPN.

### YouTube Music authentication

The easiest way is the login dialog of the frontend: paste the cookies of `music.youtube.com`
(cookie string, raw request headers or an EditThisCookie JSON export).
Credentials are stored in `userdata/browser.json` and never written to the logs.

### HTTPS / mixed content

If the frontend is served over HTTPS (e.g. GitHub Pages) the browser blocks calls to an `http://` backend.
Put the backend behind a reverse proxy with TLS (Caddy, Traefik, Nginx Proxy Manager, Synology reverse proxy, Cloudflare Tunnel…).

### Users

With `API_TOKEN` set, the admin can create users from the frontend (*Users*) or with `POST /api/users`.
The new user's token is shown once. Each user logs in to their own YouTube Music account.
Downloads, cache and schedules are shared; schedules, notifications and users are managed by admins.

### Subsonic apps

Point the app to `http(s)://<server>:8000` with the username and the Subsonic password shown in the frontend
(*Settings → Music apps*). Token auth (`t`+`s`), plain/`enc:` passwords and OpenSubsonic `apiKey` are supported.
Each folder of `data/` is exposed as a playlist; artists and albums come from the ID3 tags.
If the user has YouTube Music connected, their library playlists and *Liked* songs are listed too (ids `ytpl-…`)
and play by streaming from YouTube (song ids `yt-<videoId>`, same cache as the web player); a playlist named like a
downloaded folder gets a ` · YouTube Music` suffix.
Subscribed podcasts and channels are available through the Subsonic podcast API (`getPodcasts`, `getNewestPodcasts`,
`getPodcastEpisode`, `downloadPodcastEpisode` pre-caches on the server) and as the *Podcasts y canales* folder; episodes
are `yt-<videoId>` songs, so apps can stream them or download them for offline listening.

### Data

SQLite database at `USERDATA_DIR/app.db` (users, history, positions, jobs, schedules, settings, parties,
passkeys and sessions).

### Backups and restore

Backups are zip files in `userdata/backups/backup-YYYYmmdd-HHMMSS.zip` (SQLite online backup + credentials).
Restoring (from the list or by uploading a zip) only *prepares* the restore: it is applied on the next start,
after taking a safety backup of the current state. Use *Restart* in the frontend or restart the container.

### yt-dlp updates and restart

Admins can update yt-dlp from the app: it is installed with `pip install --target userdata/_pylib`
(works as the unprivileged container user), and `userdata/_pylib` is put first in `sys.path` at startup.
Delete that folder to go back to the version of the image. *Restart* (`POST /api/admin/restart`) simply exits
the process: Docker brings it back thanks to `restart: unless-stopped` (already set in the compose files).

## API documentation

With `ENABLE_DOCS=1`:

- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

### Main endpoints

| Endpoint | Description |
|----------|-------------|
| `GET /api/health` | Status, versions, whether a token is required (public) |
| `GET /api/search?q=&type=songs\|podcasts\|episodes` | Search |
| `GET /api/artist/{channelId}` · `GET /api/album/{browseId}` | Artist / album |
| `GET /api/radio/{videoId}` · `GET /api/lyrics/{videoId}` | Similar songs / lyrics |
| `GET /api/stream/{videoId}` | Audio stream (Range) |
| `POST /api/prefetch/{videoId}` | Warm up a song in the cache |
| `GET /api/download/{videoId}` | Audio in the server download format (MP3 320 kbps by default) with tags and cover |
| `GET /api/library/playlists` · `GET /api/library/liked-songs` | User library |
| `POST /api/library/rate/{videoId}` | Like / dislike / clear |
| `DELETE /api/library/playlist/{id}/songs/{videoId}` | Remove a song from a playlist |
| `POST /api/library/download-playlist` · `POST /api/library/playlist/{id}/sync` | Background download / incremental sync (202 + `job_id`) |
| `GET /api/jobs` · `GET /api/jobs/{id}` · `DELETE /api/jobs/{id}` | Download progress / cancel |
| `GET /api/local/playlists` | Downloaded playlists |
| `GET /api/explore` · `GET /api/charts?country=` | Explore and charts |
| `GET /api/search/all?q=` · `GET /api/search/suggestions?q=` | Unified search / suggestions |
| `GET /api/search/category/{category}?q=&offset=` | One category (`songs`, `videos`, `albums`, `artists`, `playlists`, `podcasts`, `episodes`), 20 per page (`nextOffset`, `hasMore`), up to 500 results |
| `GET /api/song/{videoId}/loudness` · `GET /api/segments/{videoId}` | Loudness / SponsorBlock |
| `GET /api/song/{videoId}/versions` | Other versions of the song, grouped: `covers`, `remixes`, `live`, `acoustic`, `instrumental`, `other` |
| `GET /api/me` · `/api/me/history` · `/api/me/positions` · `/api/me/state` | Current user data |
| `/api/me/scrobbling` · `POST /api/me/scrobble` | Scrobbling |
| `/api/users` · `/api/schedules` · `/api/settings/notifications` | Administration |
| `/rest/*` | Subsonic / OpenSubsonic API |
| `WS /api/ws?api_key=` · `GET /api/connect/devices` | Connect (remote control between devices) |
| `/api/party` · `/api/party/{code}/…` | Party mode (guest routes are public, rate limited) |
| `POST /api/import/parse` · `POST /api/import/match` · `GET /api/import/match/{id}` | Import playlists |
| `GET /api/local/playlists/{name}/m3u` · `GET /api/feeds` · `GET /feeds/{key}/{name}.xml` | M3U / RSS feeds |
| `POST /api/recognize` | Recognize a song (multipart `audio`) |
| `GET /api/me/stats` · `GET /api/me/mixes` | Stats and mixes |
| `GET /api/admin/status` · `/api/admin/ytdlp/update` · `POST /api/admin/restart` | Server status (admin) |
| `/api/admin/backups` | Backups (admin) |
| `/api/auth/passkeys/…` · `POST /api/auth/session/logout` | Passkeys and sessions |

## Development

```bash
pip install -r requirements-dev.txt
ruff check .
pytest
```

## Releases

Bump `__version__` in `version.py` in the pull request. When it is merged into `main`, CI runs the tests,
creates the `vX.Y.Z` tag and GitHub Release, and publishes the multi-arch image.

## License

This project is licensed under the GNU General Public License v3.0 - see the [LICENSE](LICENSE) file for details.

## Related Projects

- [yt-music-player](https://github.com/mateof/yt-music-player) - Frontend web application (PWA)
