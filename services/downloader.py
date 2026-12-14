"""yt-dlp / FFmpeg service layer.

Everything that touches yt-dlp lives here: URL validation, metadata
inspection, format selection, the actual download, and error translation.
It knows nothing about HTTP or job bookkeeping, which keeps it easy to test
and to swap out.
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.version import __version__ as YTDLP_VERSION

from .config import settings

log = logging.getLogger("ytdl.downloader")

SUPPORTED_QUALITIES = (1080, 720, 480, 360)
MODES = ("video", "mp3", "m4a")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

_ALLOWED_DOMAINS = ("youtube.com", "youtu.be")
_PLACEHOLDER_TITLES = {"[private video]", "[deleted video]"}

# Share of an item's progress bar used by the network download itself; the
# remainder is reserved for merging / converting with FFmpeg.
DOWNLOAD_SHARE = 90.0

ProgressCallback = Callable[..., None]


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------
class DownloaderError(Exception):
    """An error whose message is safe to show to the end user."""


class InvalidURLError(DownloaderError):
    pass


class ExtractionError(DownloaderError):
    pass


class JobCancelled(Exception):
    """Raised from inside yt-dlp hooks to abort a download."""


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_ERROR_RULES: list[tuple[tuple[str, ...], str]] = [
    (("private video",), "This video is private."),
    (("sign in to confirm your age", "confirm your age", "age-restricted", "age restricted"),
     "This video is age-restricted and needs a signed-in account (see the README on cookies)."),
    (("not a bot", "sign in to confirm you"),
     "YouTube asked for sign-in verification. Provide a cookies file (see the README) or try again later."),
    (("not available in your country", "blocked it in your country", "geo restrict", "geo-restrict",
      "not made this video available"),
     "This video is blocked in the server's region."),
    (("members-only", "members only", "join this channel"),
     "This video is for channel members only."),
    (("copyright",), "This video was blocked on copyright grounds."),
    (("premieres in", "this live event", "live event will begin", "is live"),
     "Live streams and upcoming premieres can't be downloaded yet."),
    (("video unavailable", "has been removed", "no longer available", "account associated with this video",
      "does not exist", "this video is not available"),
     "This video is unavailable (removed, deleted or hidden)."),
    (("requested format is not available", "no video formats"),
     "No suitable format was found for this video. Try a lower resolution."),
    (("ffmpeg", "ffprobe"), "FFmpeg is missing or failed while processing this video."),
    (("timed out", "timeout", "urlopen error", "getaddrinfo", "connection reset", "connection aborted",
      "temporary failure", "unable to download", "network is unreachable"),
     "Network problem while talking to YouTube. Please try again."),
]


def friendly_error(exc: BaseException) -> str:
    """Translate a yt-dlp exception into a short, human-readable message."""
    text = _ANSI_RE.sub("", str(exc)).strip()
    low = text.lower()
    for needles, message in _ERROR_RULES:
        if any(n in low for n in needles):
            return message
    text = re.sub(r"^ERROR:\s*", "", text)
    text = re.sub(r"^\[[^\]]+\]\s*[\w-]*:?\s*", "", text)  # drop "[youtube] abc123:" prefix
    text = text.splitlines()[0] if text else "Unknown error."
    return (text[:200] + "…") if len(text) > 200 else text


# --------------------------------------------------------------------------
# Small utilities
# --------------------------------------------------------------------------
def ytdlp_version() -> str:
    return YTDLP_VERSION


def ffmpeg_available() -> bool:
    loc = settings.ffmpeg_location
    if loc:
        p = Path(loc).expanduser()
        if p.is_dir():
            return any((p / name).exists() for name in ("ffmpeg", "ffmpeg.exe"))
        return p.exists()
    return shutil.which("ffmpeg") is not None


def validate_youtube_url(raw: str) -> str:
    """Return a normalised URL or raise InvalidURLError.

    Restricting to YouTube hosts also stops the endpoint being used as a
    generic fetch proxy (yt-dlp supports thousands of sites).
    """
    url = (raw or "").strip()
    if not url:
        raise InvalidURLError("Paste a YouTube video or playlist link.")
    if len(url) > 2048:
        raise InvalidURLError("That link is too long.")
    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise InvalidURLError("That doesn't look like a valid link.")
    if not any(host == d or host.endswith("." + d) for d in _ALLOWED_DOMAINS):
        raise InvalidURLError("Only YouTube links are supported (youtube.com or youtu.be).")
    return url


_RESERVED_NAMES = {"con", "prn", "aux", "nul",
                   *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def sanitize_filename(name: str, max_bytes: int = 150) -> str:
    """Make a title safe to use as a filename on Windows, macOS and Linux."""
    s = unicodedata.normalize("NFC", name or "")
    s = s.replace("%", "％")                        # '%' would be read as a yt-dlp template
    s = re.sub(r"[\\/:]+", " - ", s)               # path separators and drive colons
    s = re.sub(r'[<>"|?*\x00-\x1f\x7f]', "", s)
    s = re.sub(r"\s+", " ", s).strip(" .-")
    encoded = s.encode("utf-8")[:max_bytes]
    s = encoded.decode("utf-8", errors="ignore").strip(" .-")
    if not s:
        s = "video"
    if s.lower() in _RESERVED_NAMES:
        s = "_" + s
    return s


def format_selector(quality: int, mode: str) -> str:
    """Build the yt-dlp format expression.

    For video, ``[height<=N]`` caps the resolution and yt-dlp picks the best
    stream at or below it, so a missing 1080p simply falls back to the next
    best (e.g. 720p) instead of failing the job.
    """
    if mode == "m4a":
        return "bestaudio[ext=m4a]/bestaudio/best"
    if mode == "mp3":
        return "bestaudio/best"
    h = int(quality)
    return f"bv*[height<={h}]+ba/b[height<={h}]/w"


def format_sort(quality: int, mode: str) -> list[str]:
    if mode in ("mp3", "m4a"):
        return ["abr", "acodec:aac"]
    # Highest resolution first, then prefer H.264 + AAC so the MP4 plays everywhere.
    return [f"res:{int(quality)}", "vcodec:h264", "acodec:aac"]


def _base_opts() -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
        "extractor_retries": 2,
    }
    if settings.cookies_file:
        opts["cookiefile"] = settings.cookies_file
    if settings.ffmpeg_location:
        opts["ffmpeg_location"] = settings.ffmpeg_location
    return opts


# --------------------------------------------------------------------------
# Metadata inspection
# --------------------------------------------------------------------------
def fetch_info(raw_url: str, *, single_only: bool = False) -> dict[str, Any]:
    """Inspect a link without downloading anything.

    Uses ``extract_flat='in_playlist'`` so a 200-video playlist is listed in
    one quick request instead of resolving every video individually.
    """
    url = validate_youtube_url(raw_url)
    opts = {
        **_base_opts(),
        "skip_download": True,
        "extract_flat": "in_playlist",
        "noplaylist": bool(single_only),
        "playlistend": settings.max_playlist_items,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise ExtractionError(friendly_error(exc)) from exc
    except Exception as exc:  # pragma: no cover - defensive
        log.exception("Unexpected error while inspecting %s", url)
        raise ExtractionError("Couldn't read that link. Please check it and try again.") from exc

    if not info:
        raise ExtractionError("No information was returned for that link.")
    if info.get("_type") == "playlist":
        return _playlist_payload(info, url)
    return _video_payload(info, url)


def _thumb(info: dict[str, Any], video_id: str) -> str:
    thumb = info.get("thumbnail")
    if not thumb:
        thumbs = info.get("thumbnails") or []
        if thumbs:
            thumb = thumbs[-1].get("url")
    return thumb or f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"


def _video_payload(info: dict[str, Any], url: str) -> dict[str, Any]:
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise ExtractionError("Live streams and upcoming premieres can't be downloaded yet.")
    vid = info.get("id") or ""
    if not VIDEO_ID_RE.match(vid):
        raise ExtractionError("That link doesn't point to a YouTube video or playlist.")

    heights = sorted(
        {int(f["height"]) for f in (info.get("formats") or [])
         if f.get("height") and f.get("vcodec") not in (None, "none")},
        reverse=True,
    )
    duration = int(info["duration"]) if info.get("duration") else None
    uploader = info.get("uploader") or info.get("channel")
    thumb = _thumb(info, vid)
    title = info.get("title") or "Untitled video"
    return {
        "kind": "video",
        "url": url,
        "title": title,
        "uploader": uploader,
        "thumbnail": thumb,
        "duration": duration,
        "heights": heights,
        "count": 1,
        "playlist_size": 1,
        "truncated": False,
        "entries": [{
            "index": 1, "id": vid, "title": title, "uploader": uploader,
            "duration": duration, "thumbnail": thumb, "available": True,
        }],
    }


def _playlist_payload(info: dict[str, Any], url: str) -> dict[str, Any]:
    raw_entries = info.get("entries") or []
    entries: list[dict[str, Any]] = []
    total = 0
    for pos, e in enumerate(raw_entries, start=1):
        if not e:
            continue
        vid = e.get("id") or ""
        if not VIDEO_ID_RE.match(vid):
            continue  # nested playlists / channel tabs
        title = e.get("title") or f"Video {pos}"
        available = title.strip().lower() not in _PLACEHOLDER_TITLES
        duration = int(e["duration"]) if e.get("duration") else None
        if duration and available:
            total += duration
        entries.append({
            "index": pos,  # original playlist position, used for numbered filenames
            "id": vid,
            "title": title,
            "uploader": e.get("uploader") or e.get("channel") or info.get("uploader"),
            "duration": duration,
            "thumbnail": _thumb(e, vid),
            "available": available,
        })

    if not entries:
        raise ExtractionError("No downloadable videos were found at that link. Try a video or playlist URL.")

    return {
        "kind": "playlist",
        "url": url,
        "title": info.get("title") or "Playlist",
        "uploader": info.get("uploader") or info.get("channel"),
        "thumbnail": entries[0]["thumbnail"],
        "duration": total or None,
        "heights": [],
        "count": len(entries),
        "playlist_size": len(raw_entries),
        "truncated": len(raw_entries) >= settings.max_playlist_items,
        "entries": entries,
    }


# --------------------------------------------------------------------------
# Downloading
# --------------------------------------------------------------------------
class _ProgressTracker:
    """Turns yt-dlp's per-stream hooks into one 0-100 value per video.

    A 1080p YouTube video arrives as two separate streams (video + audio) that
    FFmpeg merges afterwards, so we weight each stream by its expected size.
    """

    _PP_LABELS = {
        "Merger": "Merging video and audio",
        "ExtractAudio": "Converting audio",
        "VideoRemuxer": "Packaging as MP4",
        "Metadata": "Writing tags",
    }

    def __init__(self, callback: ProgressCallback, cancel_event: threading.Event):
        self.cb = callback
        self.cancel_event = cancel_event
        self._bytes: dict[str, int] = {}
        self._finished: set[str] = set()
        self._last_emit = 0.0
        self._pp_steps = 0

    @staticmethod
    def _expected_total(formats: list[dict[str, Any]]) -> int:
        sizes = [(f.get("filesize") or f.get("filesize_approx") or 0) for f in formats]
        return int(sum(sizes)) if sizes and all(sizes) else 0

    def hook(self, d: dict[str, Any]) -> None:
        if self.cancel_event.is_set():
            raise JobCancelled()
        status = d.get("status")
        stream = d.get("filename") or d.get("tmpfilename") or "stream"

        if status == "downloading":
            downloaded = int(d.get("downloaded_bytes") or 0)
            self._bytes[stream] = downloaded
            now = time.monotonic()
            if now - self._last_emit < 0.25:
                return
            self._last_emit = now

            info = d.get("info_dict") or {}
            formats = info.get("requested_formats") or [info]
            total = self._expected_total(formats)
            if total > 0:
                frac = sum(self._bytes.values()) / total
            else:  # sizes unknown: weight streams equally
                stream_total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                part = min(downloaded / stream_total, 1.0) if stream_total else 0.0
                frac = (len(self._finished) + part) / max(len(formats), 1)
            self.cb(status="downloading", progress=min(frac, 1.0) * DOWNLOAD_SHARE,
                    speed=d.get("speed"), eta=d.get("eta"), message="")

        elif status == "finished":
            self._finished.add(stream)
            self._bytes[stream] = int(d.get("downloaded_bytes") or d.get("total_bytes") or self._bytes.get(stream, 0))

    def pp_hook(self, d: dict[str, Any]) -> None:
        if d.get("status") == "started":
            self._pp_steps += 1
            label = self._PP_LABELS.get(d.get("postprocessor", ""), "Finishing up")
            self.cb(status="processing", progress=min(DOWNLOAD_SHARE + 3 * self._pp_steps, 98.0),
                    speed=None, eta=None, message=label)


def build_download_opts(*, template: str, quality: int, mode: str,
                        tracker: _ProgressTracker | None = None) -> dict[str, Any]:
    """Assemble the yt-dlp options for one video. Kept separate so it is easy to inspect/test."""
    opts: dict[str, Any] = {
        **_base_opts(),
        "outtmpl": {"default": template},
        "noplaylist": True,
        "format": format_selector(quality, mode),
        "format_sort": format_sort(quality, mode),
        "overwrites": True,
        "continuedl": True,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "windowsfilenames": False,
    }
    if tracker is not None:
        opts["progress_hooks"] = [tracker.hook]
        opts["postprocessor_hooks"] = [tracker.pp_hook]

    pps: list[dict[str, Any]] = []
    if mode == "video":
        opts["merge_output_format"] = "mp4"
        pps.append({"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"})  # (sic) yt-dlp's spelling
    elif mode == "mp3":
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"})
    elif mode == "m4a":
        pps.append({"key": "FFmpegExtractAudio", "preferredcodec": "m4a"})
    pps.append({"key": "FFmpegMetadata", "add_metadata": True})
    opts["postprocessors"] = pps
    return opts


def download_item(
    *,
    video_id: str,
    dest_dir: Path,
    base_name: str,
    quality: int,
    mode: str,
    progress_cb: ProgressCallback,
    cancel_event: threading.Event,
) -> Path:
    """Download one video into ``dest_dir`` and return the final file path."""
    if not VIDEO_ID_RE.match(video_id):
        raise DownloaderError("That video ID isn't valid.")
    if mode not in MODES:
        raise DownloaderError("Unknown download type.")
    if mode == "video" and quality not in SUPPORTED_QUALITIES:
        raise DownloaderError("Unsupported resolution.")

    dest_dir.mkdir(parents=True, exist_ok=True)
    tracker = _ProgressTracker(progress_cb, cancel_event)
    template = str(dest_dir / base_name).replace("%", "%%") + ".%(ext)s"
    opts = build_download_opts(template=template, quality=quality, mode=mode, tracker=tracker)

    url = f"https://www.youtube.com/watch?v={video_id}"
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)

    return _locate_output(info, dest_dir, base_name, mode)


def _locate_output(info: dict[str, Any] | None, dest_dir: Path, base_name: str, mode: str) -> Path:
    for rd in (info or {}).get("requested_downloads") or []:
        fp = rd.get("filepath")
        if fp and Path(fp).exists():
            return Path(fp)

    allowed = {"video": (".mp4", ".mkv", ".webm"), "mp3": (".mp3",), "m4a": (".m4a", ".mp4")}[mode]
    for p in sorted(dest_dir.iterdir()):
        if p.name.startswith(base_name + ".") and p.suffix.lower() in allowed:
            return p
    raise DownloaderError("The download finished but no file was produced.")
