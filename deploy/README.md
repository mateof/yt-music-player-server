# Deployment

Deploy YouTube Music API using Docker and the image published in GitHub Container Registry.

## Quick Start

1. Copy this folder to your server.
2. (Recommended) create a `.env` file next to `docker-compose.yml`:
   ```bash
   echo "API_TOKEN=$(openssl rand -hex 24)" > .env
   ```
   Enter the same token in the frontend: *Settings → Access token*.
3. Start the service:
   ```bash
   docker compose up -d
   ```
4. Log in to YouTube Music from the frontend (user icon) by pasting your `music.youtube.com` cookies.
   They are stored in `userdata/browser.json`.

## Exposing it to the Internet

Use `docker-compose.caddy.yml` instead of `docker-compose.yml`. Create a `.env` file with your domain and a
long token (`DOMAIN=music.example.com` and `API_TOKEN=` followed by the output of `openssl rand -hex 32`),
then run `docker compose -f docker-compose.caddy.yml up -d`.

- [Caddy](https://caddyserver.com) gets a Let's Encrypt certificate and serves HTTPS (with HSTS).
- The app publishes no port: only Caddy reaches it, through an internal network with fixed IPs, and
  `FORWARDED_ALLOW_IPS` points exactly to Caddy, so nobody can fake their IP.
- Keep account sign-up as *invite only* (*Administration → Users*).
- Docker publishes ports even if the host firewall (ufw/firewalld) blocks them: never publish `8000`
  on all interfaces. The plain `docker-compose.yml` publishes it only on `127.0.0.1`.
- With another proxy (nginx, Traefik…) on the same host, set `FORWARDED_ALLOW_IPS` to the proxy's IP **as
  the container sees it** (check *Server status → Security → Security log*: failed logins must show the real
  public IPs).

### With a Cloudflare Tunnel

No ports opened on the router. Put the app on the same Docker network as `cloudflared` (no published port
needed for Internet; keep one only for the LAN), add a *Public Hostname* in the tunnel pointing to
`http://yt-music-api:8000`, and:

- Set `FORWARDED_ALLOW_IPS` to the subnet of that Docker network (or `cloudflared`'s IP) so the real client
  IP is used; check it in *Server status → Security → Security log* from a phone on mobile data.
- Add a Cloudflare *Cache Rule* that bypasses the cache for the hostname (Cloudflare caches `.mp3` by
  default; the server also sends `Cache-Control: private` since 1.4.24) and turn on *Always Use HTTPS*.
- Uploads are capped at 100 MB on the free plan: restore backups from the LAN.
- Don't put Cloudflare Access in front of the whole hostname: it breaks the Android app, Subsonic
  clients and party guests.

## Configuration

| Variable | Description |
|----------|-------------|
| `API_TOKEN` | Protects the API. Without it anyone who reaches the port can use your YouTube Music session. |
| `PUID` / `PGID` | Owner of `data/` and `userdata/` (default `1000`). On Synology use the UID/GID of your user (`id` over SSH). |
| `LOG_LEVEL` | `INFO` by default. |
| `SUBSONIC_PASSWORD` | Optional fixed Subsonic password for `admin` (Symfonium, Feishin, DSub…). |
| `LASTFM_API_KEY` / `LASTFM_API_SECRET` | Optional, enables Last.fm scrobbling. |
| `ACOUSTID_API_KEY` | Optional, enables song recognition ([free key](https://acoustid.org/new-application)). It can also be set from the app: *Settings → Server*. |
| `PASSKEY_ORIGINS` | Frontend origins allowed to use passkeys, comma separated (default `https://mateof.github.io,http://localhost:5173,http://localhost:4173`). |
| `BACKUP_INTERVAL_HOURS` | Hours between automatic backups of `userdata/` (default `24`, `0` disables them). |
| `BACKUP_KEEP` | Backups kept in `userdata/backups/` (default `7`). |

### Users, schedules and notifications

Create users, sync schedules and ntfy/Telegram notifications from the frontend (admin).
Everything is stored in `userdata/app.db`: back up the `userdata/` folder.

### Volumes

- `./data` - Downloaded music files and streaming cache (`_cache/`)
- `./userdata` - Authentication credentials, database (`app.db`), backups (`backups/`) and yt-dlp updates
  installed from the app (`_pylib/`, delete it to go back to the version of the image)

Keep `restart: unless-stopped`: *Restart* in the app (needed after updating yt-dlp or restoring a backup)
just exits the process and Docker starts it again.

The container starts as root only to fix the ownership of these folders, then runs the app as `PUID:PGID`.

### HTTPS

If you use the frontend hosted on GitHub Pages (HTTPS), the backend must also be reachable over HTTPS,
otherwise the browser blocks the requests (mixed content). Use a reverse proxy with TLS.

## Commands

```bash
docker compose up -d                         # start
docker compose logs -f                       # logs
docker compose down                          # stop
docker compose pull && docker compose up -d  # update
```

To pin a version, change `:latest` to `:1.1.0` (or `:1.1` to follow patch releases).

## Ports

- `8000` - API server (`http://localhost:8000`, only on this machine by default); `/docs` only with `ENABLE_DOCS=1`
