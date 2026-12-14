"""FastAPI app: HTTP layer only. All yt-dlp work lives in services/."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import re
import shutil
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from services import downloader
from services.config import BASE_DIR, settings
from services.jobs import JobExpired, JobManager, JobNotFound

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ytdl.app")

manager = JobManager(settings)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")


# ------------------------------------------------------------------ lifecycle
async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(settings.cleanup_interval_seconds)
        try:
            await asyncio.to_thread(manager.cleanup)
        except Exception:  # noqa: BLE001
            log.exception("Cleanup pass failed")


@asynccontextmanager
async def lifespan(_: FastAPI):
    manager.purge_all()  # nothing from a previous run is reachable any more
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        manager.shutdown()
        manager.purge_all()


app = FastAPI(title="YouTube Downloader", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.exception_handler(RequestValidationError)
async def _validation_handler(_: Request, __: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": "That request wasn't valid. Check the link and your options, then try again."},
    )


# --------------------------------------------------------------------- models
class InfoRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    single_only: bool = False


class ItemIn(BaseModel):
    id: str
    index: int = Field(ge=1, le=100_000)
    title: str = Field(default="", max_length=300)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        if not downloader.VIDEO_ID_RE.match(v):
            raise ValueError("invalid video id")
        return v


class JobRequest(BaseModel):
    items: list[ItemIn] = Field(min_length=1)
    quality: int = 1080
    mode: Literal["video", "mp3", "m4a"] = "video"
    label: str = Field(default="", max_length=200)
    is_playlist: bool = False
    playlist_size: int = Field(default=0, ge=0, le=100_000)

    @field_validator("quality")
    @classmethod
    def _check_quality(cls, v: int) -> int:
        if v not in downloader.SUPPORTED_QUALITIES:
            raise ValueError("unsupported quality")
        return v


# ---------------------------------------------------------------------- pages
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    asset_v = int(max((BASE_DIR / "static" / n).stat().st_mtime for n in ("app.js", "styles.css")))
    return templates.TemplateResponse(request, "index.html", {"asset_v": asset_v})


# ------------------------------------------------------------------------ API
@app.get("/api/health")
def health():
    return {
        "ffmpeg": downloader.ffmpeg_available(),
        "yt_dlp_version": downloader.ytdlp_version(),
        "ttl_minutes": settings.file_ttl_seconds // 60,
        "max_items": settings.max_items_per_job,
    }


@app.post("/api/info")
def api_info(req: InfoRequest):
    """Inspect a link (sync def -> runs in FastAPI's thread pool, not the event loop)."""
    try:
        return downloader.fetch_info(req.url, single_only=req.single_only)
    except downloader.InvalidURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except downloader.ExtractionError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/jobs", status_code=202)
def create_job(req: JobRequest):
    if not downloader.ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="FFmpeg isn't installed on the server, so videos can't be merged or converted. See the README.",
        )
    if len(req.items) > settings.max_items_per_job:
        raise HTTPException(
            status_code=400,
            detail=f"You can download at most {settings.max_items_per_job} videos at once. Deselect a few and retry.",
        )
    free_mb = shutil.disk_usage(settings.download_dir).free // (1024 * 1024)
    if free_mb < settings.min_free_disk_mb:
        raise HTTPException(status_code=503, detail="The server is low on disk space. Please try again later.")

    seen: set[str] = set()
    items = []
    for it in req.items:  # drop duplicate video IDs, keep playlist order
        if it.id in seen:
            continue
        seen.add(it.id)
        items.append({"id": it.id, "index": it.index, "title": it.title})
    items.sort(key=lambda i: i["index"])

    job_id = manager.create(
        items=items, quality=req.quality, mode=req.mode, label=req.label.strip(),
        is_playlist=req.is_playlist, playlist_size=req.playlist_size,
    )
    return {"job_id": job_id}


def _get_job(job_id: str):
    if not _JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=404, detail="Download not found.")
    try:
        return manager.get(job_id)
    except JobExpired:
        raise HTTPException(status_code=410, detail="This download has expired and its files were removed.")
    except JobNotFound:
        raise HTTPException(status_code=404, detail="Download not found.")


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str):
    _get_job(job_id)
    return JSONResponse(manager.snapshot(job_id), headers={"Cache-Control": "no-store"})


@app.get("/api/jobs/{job_id}/file")
def job_file(job_id: str):
    job = _get_job(job_id)
    if job.status != "done" or not job.output_path or not job.output_path.exists():
        raise HTTPException(status_code=409, detail="The file isn't ready yet.")
    manager.mark_downloaded(job_id)
    filename = job.output_filename or job.output_path.name
    media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return FileResponse(job.output_path, filename=filename, media_type=media_type,
                        headers={"Cache-Control": "no-store"})


@app.delete("/api/jobs/{job_id}", status_code=202)
def cancel_job(job_id: str):
    """Cancel a running job, or discard a finished one's files right away."""
    _get_job(job_id)
    manager.cancel_or_discard(job_id)
    return {"ok": True}
