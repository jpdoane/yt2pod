"""
Mailgun inbound email handler for yt2pod.

Receives webhook POSTs from Mailgun, verifies the HMAC signature,
extracts URLs from the email body, follows redirects to find the final
destination, and returns a list of URLs ready to pass to start_download().
"""

import hashlib
import hmac
import logging
import re
import time
from email.utils import parseaddr

import httpx

from app.config import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Reply email sender
# ---------------------------------------------------------------------------

async def send_reply(to: str, subject: str, text: str) -> None:
    """
    Send a plain-text reply via the Mailgun API.
    Fires and forgets — logs a warning on failure but never raises.
    """
    if not settings.mailgun_api_key:
        logger.warning("MAILGUN_API_KEY not set — cannot send reply")
        return

    # Derive the sending domain from BASE_URL (e.g. your-domain.example.com)
    from urllib.parse import urlparse
    domain = urlparse(settings.base_url).netloc

    api_url = f"https://api.mailgun.net/v3/{domain}/messages"
    from_addr = f"yt2pod <yt2pod@{domain}>"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                api_url,
                auth=("api", settings.mailgun_api_key),
                data={
                    "from": from_addr,
                    "to": to,
                    "subject": subject,
                    "text": text,
                },
            )
            if resp.status_code == 200:
                logger.info("Reply sent to %s: %s", to, subject)
            else:
                logger.warning("Mailgun reply failed: %s %s", resp.status_code, resp.text)
    except Exception as exc:
        logger.warning("Failed to send reply to %s: %s", to, exc)

# ---------------------------------------------------------------------------
# Mailgun signature verification
# ---------------------------------------------------------------------------

def verify_mailgun_signature(timestamp: str, token: str, signature: str) -> bool:
    """
    Verify the HMAC-SHA256 signature Mailgun attaches to every webhook POST.
    Also reject requests older than 5 minutes to prevent replay attacks.
    """
    if not settings.mailgun_signing_key:
        logger.warning("MAILGUN_SIGNING_KEY not set — rejecting all inbound emails")
        return False

    # Reject stale requests (replay attack protection)
    try:
        age = abs(time.time() - int(timestamp))
        if age > 300:
            logger.warning("Mailgun webhook timestamp too old (%ds) — rejecting", age)
            return False
    except (ValueError, TypeError):
        return False

    expected = hmac.new(
        key=settings.mailgun_signing_key.encode("utf-8"),
        msg=f"{timestamp}{token}".encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected, signature)


# ---------------------------------------------------------------------------
# Sender validation
# ---------------------------------------------------------------------------

def is_allowed_sender(from_header: str) -> bool:
    """
    Check whether the From address is in the ALLOWED_SENDERS list.
    Handles both 'Name <email>' and bare 'email' formats.
    """
    _, addr = parseaddr(from_header)
    addr = addr.strip().lower()
    allowed = settings.allowed_senders_list
    if not allowed:
        logger.warning("ALLOWED_SENDERS is empty — rejecting all inbound emails")
        return False
    return addr in allowed


# ---------------------------------------------------------------------------
# URL extraction
# ---------------------------------------------------------------------------

# Matches http/https URLs — broad enough to catch tracker/redirect URLs
_URL_RE = re.compile(
    r"https?://"
    r"(?:[a-zA-Z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+"
    r")",
    re.IGNORECASE,
)

# Known yt-dlp supported domains (used to filter after redirect resolution)
_SUPPORTED_DOMAINS = {
    "youtube.com", "www.youtube.com", "youtu.be",
    "m.youtube.com", "music.youtube.com",
    "vimeo.com", "www.vimeo.com",
    "soundcloud.com", "www.soundcloud.com",
    "twitch.tv", "www.twitch.tv",
    "dailymotion.com", "www.dailymotion.com",
    "rumble.com",
}


def extract_urls(text: str) -> list[str]:
    """Extract all http/https URLs from a block of text."""
    return _URL_RE.findall(text or "")


def is_supported_domain(url: str) -> bool:
    """Return True if url's host is a known yt-dlp supported domain."""
    try:
        from urllib.parse import urlparse
        host = urlparse(url).netloc.lower()
        # Strip port if present
        host = host.split(":")[0]
        return host in _SUPPORTED_DOMAINS
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Redirect resolution
# ---------------------------------------------------------------------------

async def resolve_url(url: str, max_redirects: int = 10) -> str:
    """
    Follow redirects and return the final URL.
    Uses a HEAD request with a short timeout; falls back to the original
    URL on any network error so a bad tracker link doesn't block processing.
    """
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            max_redirects=max_redirects,
            timeout=8.0,
            headers={"User-Agent": "yt2pod/1.0"},
        ) as client:
            resp = await client.head(url)
            return str(resp.url)
    except Exception as exc:
        logger.debug("redirect resolution failed for %s: %s", url, exc)
        return url


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

async def process_inbound_email(form: dict) -> list[str]:
    """
    Full pipeline:
      1. Verify Mailgun HMAC signature
      2. Check sender is in ALLOWED_SENDERS
      3. Extract URLs from subject + body-plain + body-html (stripped)
      4. Follow redirects on each URL
      5. Filter to yt-dlp supported domains
      6. Deduplicate, preserving order
      7. Return list of download-ready URLs

    Returns an empty list if the request should be rejected (bad sig,
    disallowed sender, no supported URLs found).
    """
    # 1. Verify signature
    timestamp = form.get("timestamp", "")
    token = form.get("token", "")
    signature = form.get("signature", "")

    if not verify_mailgun_signature(timestamp, token, signature):
        logger.warning("Mailgun signature verification failed — rejecting")
        return []

    # 2. Check sender
    from_header = form.get("From") or form.get("from") or ""
    if not is_allowed_sender(from_header):
        logger.warning("Inbound email from disallowed sender: %s", from_header)
        return []

    logger.info("Inbound email accepted from %s", from_header)

    # 3. Extract URLs from all text fields
    subject = form.get("subject") or form.get("Subject") or ""
    body_plain = form.get("body-plain") or ""
    body_html = form.get("body-html") or ""

    # Strip HTML tags for URL extraction from HTML body
    body_html_stripped = re.sub(r"<[^>]+>", " ", body_html)

    raw_urls: list[str] = []
    for text in (subject, body_plain, body_html_stripped):
        raw_urls.extend(extract_urls(text))

    if not raw_urls:
        logger.info("No URLs found in email")
        return []

    logger.info("Found %d raw URLs — resolving redirects", len(raw_urls))

    # 4 & 5. Resolve redirects and filter to supported domains
    seen: set[str] = set()
    results: list[str] = []

    for raw_url in raw_urls:
        # Deduplicate raw URLs before resolving (avoids redundant network calls)
        if raw_url in seen:
            continue
        seen.add(raw_url)

        final_url = await resolve_url(raw_url)

        if is_supported_domain(final_url):
            # Deduplicate by final URL too
            if final_url not in results:
                logger.info("Queuing download: %s -> %s", raw_url, final_url)
                results.append(raw_url)  # pass original URL — yt-dlp follows redirects itself
        else:
            logger.debug("Skipping unsupported URL: %s -> %s", raw_url, final_url)

    logger.info("%d download-ready URLs found in email", len(results))
    return results
