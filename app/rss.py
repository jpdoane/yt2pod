"""
RSS feed builder for yt2pod.

Episodes are persisted in a feed.json sidecar file so the XML feed can be
fully regenerated at any time without re-downloading anything.
"""

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

from feedgen.feed import FeedGenerator

from app.config import settings


# ---------------------------------------------------------------------------
# Episode persistence (feed.json)
# ---------------------------------------------------------------------------

def load_episodes() -> list[dict]:
    path: Path = settings.feed_json_path
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_episodes(episodes: list[dict]) -> None:
    path: Path = settings.feed_json_path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(episodes, fh, indent=2, ensure_ascii=False)


def add_episode(metadata: dict) -> list[dict]:
    """
    Append *metadata* to the episode list (deduplicating by id) and
    rebuild feed.xml.  Returns the updated episode list.
    """
    episodes = load_episodes()
    # Deduplicate: replace existing entry with same id
    episodes = [e for e in episodes if e.get("id") != metadata["id"]]
    episodes.insert(0, metadata)  # newest first
    save_episodes(episodes)
    rebuild_feed(episodes)
    return episodes


def delete_episode(episode_id: str, delete_file: bool = True) -> list[dict]:
    """
    Remove an episode from the feed by id, optionally deleting its MP3.
    Returns the updated episode list.
    """
    episodes = load_episodes()
    target = next((e for e in episodes if e.get("id") == episode_id), None)

    if target and delete_file:
        mp3_path = settings.media_dir / target["filename"]
        try:
            mp3_path.unlink()
        except OSError:
            pass

    episodes = [e for e in episodes if e.get("id") != episode_id]
    save_episodes(episodes)
    rebuild_feed(episodes)
    return episodes


def set_episode_date(episode_id: str, upload_date: str) -> list[dict]:
    """
    Update the pub_date of an episode.
    *upload_date* should be either "now" or a YYYYMMDD string.
    Returns the updated episode list.
    """
    if upload_date == "now":
        upload_date = datetime.now(tz=timezone.utc).strftime("%Y%m%d")

    episodes = load_episodes()
    for ep in episodes:
        if ep.get("id") == episode_id:
            ep["upload_date"] = upload_date
            break

    # Re-sort: newest upload_date first
    def _sort_key(e: dict) -> str:
        return e.get("upload_date") or "00000000"

    episodes.sort(key=_sort_key, reverse=True)
    save_episodes(episodes)
    rebuild_feed(episodes)
    return episodes


# ---------------------------------------------------------------------------
# Feed XML generation
# ---------------------------------------------------------------------------

def _parse_upload_date(upload_date: str) -> datetime:
    """Parse yt-dlp YYYYMMDD string to UTC datetime, fall back to now."""
    try:
        return datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return datetime.now(tz=timezone.utc)


def rebuild_feed(episodes: list[dict] | None = None) -> None:
    """Write feed.xml from the episode list (loads from disk if not provided)."""
    if episodes is None:
        episodes = load_episodes()

    fg = FeedGenerator()
    fg.load_extension("podcast")

    feed_url = f"{settings.base_url}/feed.xml"

    fg.id(feed_url)
    fg.title(settings.podcast_title)
    fg.author({"name": settings.podcast_author})
    fg.description(settings.podcast_description)
    fg.link(href=settings.base_url, rel="alternate")
    fg.link(href=feed_url, rel="self")
    fg.language("en")
    fg.podcast.itunes_author(settings.podcast_author)
    fg.podcast.itunes_summary(settings.podcast_description)
    fg.podcast.itunes_explicit("no")
    fg.podcast.itunes_image(settings.podcast_image)
    fg.image(
        url=settings.podcast_image,
        title=settings.podcast_title,
        link=settings.base_url,
    )

    for ep in episodes:
        fe = fg.add_entry()
        fe.id(ep["id"])
        fe.title(ep["title"])
        fe.description(ep.get("description") or ep["title"])

        pub_dt = _parse_upload_date(ep.get("upload_date", ""))
        fe.pubDate(pub_dt)

        fe.enclosure(
            url=ep["url"],
            length=str(ep.get("file_size", 0)),
            type="audio/mpeg",
        )

        duration_secs: int = ep.get("duration", 0)
        if duration_secs:
            h, rem = divmod(duration_secs, 3600)
            m, s = divmod(rem, 60)
            fe.podcast.itunes_duration(f"{h:02d}:{m:02d}:{s:02d}")

        fe.podcast.itunes_summary(ep.get("description") or ep["title"])

    feed_path: Path = settings.feed_path
    feed_path.parent.mkdir(parents=True, exist_ok=True)
    fg.rss_str(pretty=True)
    fg.rss_file(str(feed_path))
