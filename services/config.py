"""Runtime configuration, read once from environment variables."""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv



BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    download_dir: Path
    file_ttl_seconds: int             # how long a finished job's files stay on disk
    post_download_grace_seconds: int  # remaining lifetime once the file has been fetched
    cleanup_interval_seconds: int
    max_concurrent_jobs: int
    max_items_per_job: int
    max_playlist_items: int
    min_free_disk_mb: int
    cookies_file: str | None
    ffmpeg_location: str | None


def load_settings() -> Settings:
    # Default to the OS temp dir (outside the project) so `uvicorn --reload`
    # does not restart every time a download writes a file.
    default_dir = Path(tempfile.gettempdir()) / "ytdl_web"
    return Settings(
        download_dir=Path(os.getenv("DOWNLOAD_DIR", str(default_dir))).expanduser().resolve(),
        file_ttl_seconds=_env_int("FILE_TTL_MINUTES", 45, 1) * 60,
        post_download_grace_seconds=_env_int("POST_DOWNLOAD_GRACE_SECONDS", 300, 0),
        cleanup_interval_seconds=_env_int("CLEANUP_INTERVAL_SECONDS", 60, 5),
        max_concurrent_jobs=_env_int("MAX_CONCURRENT_JOBS", 2, 1),
        max_items_per_job=_env_int("MAX_ITEMS_PER_JOB", 200, 1),
        max_playlist_items=_env_int("MAX_PLAYLIST_ITEMS", 500, 1),
        min_free_disk_mb=_env_int("MIN_FREE_DISK_MB", 500, 0),
        cookies_file=os.getenv("YTDLP_COOKIES_FILE") or None,
        ffmpeg_location=os.getenv("FFMPEG_LOCATION") or None,
    )


settings = load_settings()
