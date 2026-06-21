"""
Job runner for yt2pod.

Each download is a background asyncio task tracked by a UUID job_id.
Callers can poll job_status(job_id) to get progress updates.
"""

import asyncio
import json
import re
import secrets
import urllib.parse
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from app.config import settings


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class InvalidURLError(ValueError):
    pass


class DownloadError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Job state
# ---------------------------------------------------------------------------

class JobState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    ERROR = "error"


@dataclass
class Job:
    id: str
    url: str
    state: JobState = JobState.PENDING
    progress: float = 0.0          # 0–100
    speed: str = ""                # e.g. "1.23MiB/s"
    eta: str = ""                  # e.g. "00:12"
    status_line: str = "Starting…"
    error: str = ""
    metadata: Optional[dict] = None


# In-memory job store  {job_id: Job}
_jobs: dict[str, Job] = {}

# Strong references to running tasks so they are not GC'd
_running_tasks: set = set()


def create_job(url: str) -> Job:
    job = Job(id=secrets.token_urlsafe(12), url=url)
    _jobs[job.id] = job
    return job


def get_job(job_id: str) -> Optional[Job]:
    return _jobs.get(job_id)


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------

def _validate_url(url: str) -> str:
    url = url.strip()
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise InvalidURLError(
            f"URL scheme must be http or https, got: {parsed.scheme!r}"
        )
    if not parsed.netloc:
        raise InvalidURLError("URL has no host.")
    return url


# ---------------------------------------------------------------------------
# Progress line parser
# yt-dlp --newline progress lines look like:
#   [download]  42.3% of   23.45MiB at    1.23MiB/s ETA 00:12
# ---------------------------------------------------------------------------

_PROGRESS_RE = re.compile(
    r"\[download\]\s+([\d.]+)%.*?(?:at\s+([\d.]+\S+))?\s+ETA\s+(\S+)"
)


def _parse_progress(line: str) -> Optional[tuple[float, str, str]]:
    m = _PROGRESS_RE.search(line)
    if m:
        pct = float(m.group(1))
        speed = m.group(2) or ""
        eta = m.group(3) or ""
        return pct, speed, eta
    return None


# ---------------------------------------------------------------------------
# Core download coroutine (runs as a background task)
# ---------------------------------------------------------------------------

async def _run_job(job: Job) -> None:
    job.state = JobState.RUNNING
    job.status_line = "Starting download…"

    try:
        url = _validate_url(job.url)
    except InvalidURLError as exc:
        job.state = JobState.ERROR
        job.error = str(exc)
        return

    media_dir: Path = settings.media_dir
    media_dir.mkdir(parents=True, exist_ok=True)

    output_template = str(media_dir / "%(id)s.%(title)s.%(ext)s")

    cmd = [
        "yt-dlp",
        "--extract-audio",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "--output", output_template,
        "--write-info-json",
        "--no-playlist",
        "--restrict-filenames",
        "--newline",          # one progress line per line — easy to parse
        url,
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    output_lines: list[str] = []

    assert proc.stdout is not None
    async for raw_line in proc.stdout:
        line = raw_line.decode("utf-8", errors="replace").rstrip()
        output_lines.append(line)

        parsed = _parse_progress(line)
        if parsed:
            pct, speed, eta = parsed
            job.progress = pct
            job.speed = speed
            job.eta = eta
            job.status_line = f"Downloading… {pct:.1f}%"
        elif line.startswith("[ExtractAudio]"):
            job.status_line = "Converting to MP3…"
            job.progress = 99.0
        elif line.startswith("[Metadata]") or "Writing video metadata" in line:
            job.status_line = "Writing metadata…"

    await proc.wait()
    stdout_text = "\n".join(output_lines)

    if proc.returncode != 0:
        job.state = JobState.ERROR
        job.error = f"yt-dlp exited with code {proc.returncode}.\n{stdout_text}"
        return

    # Locate the .info.json written by yt-dlp
    info_files = sorted(
        media_dir.glob("*.info.json"), key=lambda p: p.stat().st_mtime
    )
    if not info_files:
        job.state = JobState.ERROR
        job.error = "yt-dlp succeeded but no .info.json was found."
        return

    info_path = info_files[-1]
    with info_path.open("r", encoding="utf-8") as fh:
        info = json.load(fh)

    video_id: str = info.get("id", info_path.stem.split(".")[0])
    title: str = info.get("title", video_id)
    description: str = info.get("description", "")
    duration: int = int(info.get("duration") or 0)
    upload_date: str = info.get("upload_date", "")

    mp3_files = sorted(
        (p for p in media_dir.glob(f"{video_id}*.mp3")),
        key=lambda p: p.stat().st_mtime,
    )
    if not mp3_files:
        job.state = JobState.ERROR
        job.error = f"yt-dlp succeeded but no MP3 found for id={video_id!r}."
        return

    mp3_path = mp3_files[-1]

    try:
        info_path.unlink()
    except OSError:
        pass

    meta = {
        "id": video_id,
        "title": title,
        "description": description,
        "filename": mp3_path.name,
        "url": f"{settings.base_url}/media/{mp3_path.name}",
        "duration": duration,
        "file_size": mp3_path.stat().st_size,
        "upload_date": upload_date,
    }

    # Always register the episode immediately — regardless of whether a browser
    # is polling. This ensures email-triggered downloads update the feed too.
    from app.rss import add_episode
    add_episode(meta)

    job.metadata = meta          # consumed once by the browser poll API
    job.progress = 100.0
    job.status_line = "Complete"
    job.state = JobState.DONE


def start_download(url: str) -> Job:
    """Create a job, fire it off as a background task, and return the job immediately."""
    job = create_job(url)
    task = asyncio.create_task(_run_job(job))
    _running_tasks.add(task)
    # Remove from the set when done so memory is not leaked
    task.add_done_callback(_running_tasks.discard)
    return job
