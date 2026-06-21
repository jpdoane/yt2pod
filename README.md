# yt2pod

A self-hosted web app that downloads audio from YouTube (or any yt-dlp-compatible URL), saves it as an MP3, and publishes it to a podcast RSS feed so any podcast client can subscribe and stream it.

This was made almost entirely with Claude as an experiment with using AI coding tools.

---

## How it works — system overview

```
Internet
    │
    ▼
[Home Router]  — TCP 80 + 443 forwarded to local IP
    │
    ▼
[Caddy]  — terminates TLS (auto Let's Encrypt), enforces security headers
    │
    ├──▶  /              →  FastAPI app  (127.0.0.1:8000, auth-gated)
    ├──▶  /media/*       →  MP3 files on disk  (public, streamed directly)
    ├──▶  /feed.xml      →  RSS feed on disk   (public)
    └──▶  /static/*      →  App assets, e.g. podcast artwork  (public)
                │
                ▼
          [Docker container]
          FastAPI + uvicorn
          yt-dlp + ffmpeg + deno
                │
                └──▶  /mnt/yt2pod/
                            ├── media/      MP3 files
                            ├── feed.xml    RSS feed
                            └── feed.json   Episode metadata database
```

## Project structure

```
yt2pod/
├── app/
│   ├── __init__.py
│   ├── config.py          Settings loaded from .env via Pydantic
│   ├── auth.py            Password verification, session cookies, rate limiter
│   ├── jobs.py            yt-dlp background job runner with progress tracking
│   ├── rss.py             RSS feed builder and episode store (feed.json)
│   ├── main.py            FastAPI routes
│   ├── static/
│   │   └── icon.png       Podcast artwork (replace with your own image)
│   └── templates/
│       ├── login.html     Password form
│       ├── index.html     URL submission form + episode management
│       ├── progress.html  Live download progress page
│       └── status.html    Success / error result page
├── Dockerfile             python:3.12-slim + ffmpeg + deno, non-root user
├── docker-compose.yml     Binds app to 127.0.0.1:8000, mounts /mnt/yt2pod
├── Caddyfile              TLS, reverse proxy, security headers, static files
├── requirements.txt       Pinned Python dependencies
├── .env                   Secrets and configuration (never committed)
├── .env.example           Template for .env
├── .gitignore
└── scripts/
    └── hash_password.py   One-time helper to generate a bcrypt password hash
```

---

## Component details

### Caddy (`Caddyfile`)

Caddy is the only process that faces the internet directly.

- Automatically obtains and renews a TLS certificate from Let's Encrypt
- Reverse-proxies all app routes to `127.0.0.1:8000` (the Docker container)
- Serves `/media/*` and `/feed.xml` as static files directly from `/mnt/yt2pod` — podcast clients stream MP3s from here without touching the Python app
- Sets security headers on every response: `X-Frame-Options`, `X-Content-Type-Options`, `Strict-Transport-Security`, `Content-Security-Policy`, etc.

### FastAPI app (`app/main.py`)

The web application. Routes:

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET/POST | `/login` | No | Password form |
| GET | `/logout` | No | Clear session cookie |
| GET | `/` | Yes | URL submission form + episode list |
| POST | `/submit` | Yes | Validate URL, start download job, redirect to progress page |
| GET | `/progress/{job_id}` | Yes | Live progress page (polls `/api/job/{id}`) |
| GET | `/api/job/{job_id}` | Yes | JSON job status, consumed once on completion to register episode |
| DELETE | `/api/episode/{id}` | Yes | Remove episode from feed and delete MP3 from disk |
| PATCH | `/api/episode/{id}/date` | Yes | Update episode pub_date and re-sort feed |
| POST | `/inbound-email` | HMAC | Mailgun webhook — extracts URLs from email, queues downloads |

### Authentication (`app/auth.py`)

Single shared password, no user database required.

- Password is stored as a **bcrypt hash** in `.env` (generated once with `scripts/hash_password.py`)
- On successful login, a **signed, expiring session cookie** is issued using `itsdangerous.URLSafeTimedSerializer`
- Cookie flags: `HttpOnly`, `Secure`, `SameSite=Strict`
- A simple **in-memory rate limiter** blocks more than 5 login attempts per IP per 60 seconds

### Download jobs (`app/jobs.py`)

Handles yt-dlp execution asynchronously so the HTTP response returns immediately.

1. `start_download(url)` creates a `Job` object in an in-memory dict and fires an `asyncio` background task
2. The task runs `yt-dlp` via `asyncio.create_subprocess_exec` — **no `shell=True`**, no command injection possible
3. URL is validated with `urllib.parse` before being passed to yt-dlp (must be `http` or `https`)
4. Output is pinned to `/mnt/yt2pod/media/` with `--restrict-filenames`
5. yt-dlp's `--newline` progress output is parsed line-by-line to extract percentage, speed, and ETA
6. On completion the job transitions to `DONE` and stores episode metadata; the next `/api/job/{id}` poll picks this up, registers the episode, and triggers an RSS rebuild

### RSS feed (`app/rss.py`)

Generates a standards-compliant podcast RSS 2.0 feed with iTunes extensions.

- Episode metadata is persisted in **`/mnt/yt2pod/feed.json`** — the XML feed can be fully regenerated from this file at any time without re-downloading anything
- Each episode entry includes: title, MP3 enclosure URL + file size + MIME type, duration, pub_date, and a stable GUID (the yt-dlp video ID)
- Feed-level metadata (title, author, description, artwork) is set in `.env`
- The feed is rebuilt automatically after every download, delete, or date change
- Episodes are sorted newest pub_date first, so adjusting a date also reorders the feed

### Configuration (`app/config.py` + `.env`)

All tuneable values live in `.env` and are loaded via Pydantic `BaseSettings`:

```ini
HASHED_PASSWORD=...        # bcrypt hash — generate with scripts/hash_password.py
SESSION_SECRET=...         # random 32-byte hex string for signing cookies
SESSION_TTL_HOURS=24

PODCAST_TITLE=YT2Pod
PODCAST_DESCRIPTION=...
PODCAST_AUTHOR=...
BASE_URL=...

MEDIA_DIR=/mnt/yt2pod/media
FEED_PATH=/mnt/yt2pod/feed.xml
FEED_JSON_PATH=/mnt/yt2pod/feed.json
```

### Inbound email (`app/email_handler.py`)

Allows downloads to be triggered by forwarding an email to an address on your domain (e.g. `yt2pod@your-domain.com`) via Mailgun inbound routing.

1. Mailgun receives the email and POSTs it to `https://your-domain.com/inbound-email`
2. The HMAC-SHA256 signature is verified against `MAILGUN_SIGNING_KEY` (replay attacks blocked by 5-minute timestamp window)
3. The sender's address is checked against `ALLOWED_SENDERS`
4. All URLs are extracted from the subject + body
5. Redirect chains are followed (e.g. email tracker → youtube.com) using `httpx`
6. URLs resolving to supported domains (YouTube, Vimeo, SoundCloud, etc.) are queued for download
7. A reply email is sent via the Mailgun API with the result (title, file URL, duration on success; error message on failure)

### Docker (`Dockerfile` + `docker-compose.yml`)

- Base image: `python:3.12-slim`
- Additional packages: `ffmpeg` (audio extraction), `deno` (yt-dlp JS runtime requirement)
- Runs as non-root user `appuser` (UID 1000)
- Binds to `127.0.0.1:8000` only — not reachable except through Caddy
- Mounts `/mnt/yt2pod` from the host so downloads persist across container restarts

---

## Deployment operations

### Start / stop / rebuild

```bash
cd ~/yt2pod

# Start (or rebuild after code changes)
docker compose up -d --build

# Stop
docker compose down

# View logs
docker logs yt2pod-app-1 -f

# Restart without rebuild (e.g. after editing .env)
docker compose restart
```

### Caddy

```bash
# After editing Caddyfile
sudo cp ~/yt2pod/Caddyfile /etc/caddy/Caddyfile
sudo systemctl reload caddy

# Check status
sudo systemctl status caddy
```

### Regenerate the RSS feed from feed.json

Useful if feed.xml is lost or corrupted:

```bash
docker exec yt2pod-app-1 python -c "from app.rss import rebuild_feed; rebuild_feed()"
```

### Change the password

```bash
.venv/bin/python scripts/hash_password.py
# Paste the new HASHED_PASSWORD into .env, then:
docker compose restart
```

### Update yt-dlp

yt-dlp releases updates frequently. Rebuild the container to get the latest version:

```bash
cd ~/yt2pod
docker compose up -d --build --no-cache
```

---

## Security notes

| Concern | Mitigation |
|---------|-----------|
| Brute force login | Rate limiter (5 attempts / 60 s per IP) |
| Command injection | `subprocess_exec` (no shell); URL validated before use |
| Path traversal | yt-dlp output pinned to `/mnt/yt2pod/media/` with `--restrict-filenames` |
| MITM | Caddy TLS (Let's Encrypt), HSTS header |
| Container breakout | Non-root user; port bound to localhost only |
| Stale DNS | Cloudflare DDNS updater (cf-ddns.timer) runs every 5 min |
| XSS / clickjacking | CSP, `X-Frame-Options: DENY` via Caddy |
| Direct port access | App binds to `127.0.0.1` — unreachable from outside |
