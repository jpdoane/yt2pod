import asyncio
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.auth import (
    create_session_token,
    is_rate_limited,
    record_attempt,
    validate_session_token,
    verify_password,
)
from app.config import settings
from app.jobs import JobState, InvalidURLError, get_job, start_download
from app.rss import delete_episode, load_episodes, set_episode_date
from app.email_handler import process_inbound_email, send_reply

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

# ---------------------------------------------------------------------------
# Static file mount for /media (works standalone; Caddy handles this in prod)
# ---------------------------------------------------------------------------
media_dir: Path = settings.media_dir
media_dir.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(media_dir)), name="media")

# Static assets (podcast artwork, etc.)
_static_dir = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------
_templates_dir = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(_templates_dir))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _check_auth(request: Request) -> bool:
    session = request.cookies.get("session")
    valid = bool(session and validate_session_token(session))
    if not valid:
        import logging
        logging.warning(
            "AUTH FAIL path=%s cookies=%s",
            request.url.path,
            list(request.cookies.keys()),
        )
    return valid


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, error: str = ""):
    return templates.TemplateResponse(
        "login.html", {"request": request, "error": error}
    )


@app.post("/login")
async def login(request: Request, password: str = Form(...)):
    client_ip = request.client.host if request.client else "unknown"

    if is_rate_limited(client_ip):
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Too many login attempts. Try again in a minute."},
            status_code=429,
        )

    record_attempt(client_ip)

    if not verify_password(password):
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Incorrect password."},
            status_code=401,
        )

    token = create_session_token()
    response = RedirectResponse(url="/", status_code=302)
    response.set_cookie(
        key="session",
        value=token,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=settings.session_ttl_hours * 3600,
    )
    return response


@app.get("/logout")
async def logout():
    response = RedirectResponse(url="/login", status_code=302)
    response.delete_cookie("session")
    return response


# ---------------------------------------------------------------------------
# Protected: main page
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    if not _check_auth(request):
        return RedirectResponse(url="/login", status_code=302)

    episodes = load_episodes()
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "episodes": episodes,
            "feed_url": f"{settings.base_url}/feed.xml",
            "podcast_title": settings.podcast_title,
        },
    )


# ---------------------------------------------------------------------------
# Protected: submit URL — starts job immediately, redirects to progress page
# ---------------------------------------------------------------------------

@app.post("/submit")
async def submit(request: Request, url: str = Form(...)):
    if not _check_auth(request):
        return RedirectResponse(url="/login", status_code=302)

    try:
        job = start_download(url)
    except InvalidURLError as exc:
        return templates.TemplateResponse(
            "status.html",
            {"request": request, "success": False, "message": str(exc), "episode": None},
            status_code=400,
        )

    return RedirectResponse(url=f"/progress/{job.id}", status_code=302)


# ---------------------------------------------------------------------------
# Protected: progress page (HTML — polls /api/job/<id>)
# ---------------------------------------------------------------------------

@app.get("/progress/{job_id}", response_class=HTMLResponse)
async def progress_page(request: Request, job_id: str):
    if not _check_auth(request):
        return RedirectResponse(url="/login", status_code=302)

    job = get_job(job_id)
    if not job:
        return RedirectResponse(url="/", status_code=302)

    return templates.TemplateResponse(
        "progress.html",
        {"request": request, "job_id": job_id, "url": job.url},
    )


# ---------------------------------------------------------------------------
# API: job status — polled by the progress page
# ---------------------------------------------------------------------------

@app.get("/api/job/{job_id}")
async def job_status(request: Request, job_id: str):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    job = get_job(job_id)
    if not job:
        return JSONResponse({"error": "not found"}, status_code=404)

    # Job finished — episode was already added to RSS in jobs.py
    # Just return the metadata for the UI and clear it so we don't return it twice
    if job.state == JobState.DONE and job.metadata:
        meta = job.metadata
        job.metadata = None
        return JSONResponse({
            "state": job.state,
            "progress": job.progress,
            "status_line": job.status_line,
            "speed": job.speed,
            "eta": job.eta,
            "episode": meta,
            "feed_url": f"{settings.base_url}/feed.xml",
        })

    return JSONResponse({
        "state": job.state,
        "progress": job.progress,
        "status_line": job.status_line,
        "speed": job.speed,
        "eta": job.eta,
        "error": job.error,
    })


# ---------------------------------------------------------------------------
# API: episode management
# ---------------------------------------------------------------------------

@app.delete("/api/episode/{episode_id}")
async def api_delete_episode(request: Request, episode_id: str):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    episodes = delete_episode(episode_id, delete_file=True)
    return JSONResponse({"ok": True, "count": len(episodes)})


@app.patch("/api/episode/{episode_id}/date")
async def api_set_episode_date(request: Request, episode_id: str):
    if not _check_auth(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    body = await request.json()
    upload_date = body.get("upload_date", "now")
    episodes = set_episode_date(episode_id, upload_date)
    return JSONResponse({"ok": True, "count": len(episodes)})


# ---------------------------------------------------------------------------
# Protected: final status page
# ---------------------------------------------------------------------------

@app.get("/status", response_class=HTMLResponse)
async def status_page(
    request: Request,
    success: bool = True,
    message: str = "",
    title: str = "",
    ep_url: str = "",
    filename: str = "",
    duration: int = 0,
    feed_url: str = "",
):
    if not _check_auth(request):
        return RedirectResponse(url="/login", status_code=302)

    episode = {"title": title, "url": ep_url, "filename": filename, "duration": duration} if title else None
    return templates.TemplateResponse(
        "status.html",
        {
            "request": request,
            "success": success,
            "message": message,
            "episode": episode,
            "feed_url": feed_url or f"{settings.base_url}/feed.xml",
        },
    )


# ---------------------------------------------------------------------------
# Mailgun inbound email webhook — no browser auth, protected by HMAC signature
# ---------------------------------------------------------------------------

@app.post("/inbound-email")
async def inbound_email(request: Request):
    import logging
    logger = logging.getLogger(__name__)

    # Mailgun sends email fields as multipart/form-data
    form = await request.form()
    form_dict = dict(form)

    # Extract reply-to address before processing
    from email.utils import parseaddr
    raw_from = form_dict.get("From") or form_dict.get("from") or ""
    _, reply_to = parseaddr(raw_from)

    urls = await process_inbound_email(form_dict)

    if not urls:
        # Return 200 so Mailgun doesn't retry
        return JSONResponse({"ok": True, "queued": 0})

    queued = 0
    errors = []

    for url in urls:
        try:
            job = start_download(url)
            queued += 1
            logger.info("Queued download from email: %s", url)

            # Fire a background task to send the result reply when the job finishes
            asyncio.create_task(_reply_when_done(job, reply_to, url))

        except InvalidURLError as exc:
            logger.warning("Skipping invalid URL from email %s: %s", url, exc)
            errors.append((url, str(exc)))

    # Send error replies for any immediately-rejected URLs
    for url, err in errors:
        await send_reply(
            to=reply_to,
            subject="yt2pod: Download failed",
            text=f"Could not queue download for:\n{url}\n\nReason: {err}\n",
        )

    return JSONResponse({"ok": True, "queued": queued})


async def _reply_when_done(job, reply_to: str, original_url: str) -> None:
    """Wait for a download job to finish then email the result."""
    import asyncio as _asyncio
    from app.jobs import JobState

    # Poll until the job reaches a terminal state
    while job.state not in (JobState.DONE, JobState.ERROR):
        await _asyncio.sleep(5)

    if job.state == JobState.DONE and job.metadata:
        meta = job.metadata
        await send_reply(
            to=reply_to,
            subject=f"yt2pod: Downloaded \"{meta['title']}\"",
            text=(
                f"Your download is ready.\n\n"
                f"Title:    {meta['title']}\n"
                f"File:     {meta['filename']}\n"
                f"URL:      {meta['url']}\n"
                f"Duration: {meta['duration'] // 60}m {meta['duration'] % 60}s\n\n"
                f"Feed:     {settings.base_url}/feed.xml\n"
            ),
        )
    elif job.state == JobState.DONE:
        # Job done but metadata already consumed by the API poller — still a success
        await send_reply(
            to=reply_to,
            subject="yt2pod: Download complete",
            text=(
                f"Your download completed successfully.\n\n"
                f"Source: {original_url}\n\n"
                f"Feed: {settings.base_url}/feed.xml\n"
            ),
        )
    else:
        await send_reply(
            to=reply_to,
            subject="yt2pod: Download failed",
            text=(
                f"Your download failed.\n\n"
                f"Source: {original_url}\n\n"
                f"Error:\n{job.error}\n"
            ),
        )
