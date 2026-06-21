from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # Auth
    hashed_password: str
    session_secret: str
    session_ttl_hours: int = 24

    # Podcast metadata
    podcast_title: str = "My Podcast"
    podcast_description: str = "Downloaded from YouTube"
    podcast_author: str = "yt2pod"
    base_url: str = "https://your-domain.example.com"
    podcast_image: str = "https://your-domain.example.com/static/icon.png"

    # Mailgun inbound email
    mailgun_signing_key: str = ""
    mailgun_api_key: str = ""
    allowed_senders: str = ""  # comma-separated list of allowed email addresses

    @property
    def allowed_senders_list(self) -> list[str]:
        return [s.strip().lower() for s in self.allowed_senders.split(",") if s.strip()]

    # Storage
    media_dir: Path = Path("/mnt/yt2pod/media")
    feed_path: Path = Path("/mnt/yt2pod/feed.xml")
    feed_json_path: Path = Path("/mnt/yt2pod/feed.json")


settings = Settings()
