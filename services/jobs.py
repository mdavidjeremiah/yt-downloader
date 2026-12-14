"""In-memory job queue, progress bookkeeping, packaging and cleanup.

Jobs live in process memory, so run uvicorn with a single worker process.
Each job downloads its items one after another inside a small thread pool
(``MAX_CONCURRENT_JOBS`` jobs at a time); a failure on one item is recorded
and the rest carry on.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import downloader
from .config import Settings

log = logging.getLogger("ytdl.jobs")

TERMINAL_STATUSES = {"done", "failed", "cancelled"}
_ITEM_FINISHED = {"done", "failed", "cancelled"}


class JobNotFound(Exception):
    pass


class JobExpired(Exception):
    pass


@dataclass
class ItemState:
    index: int
    video_id: str
    title: str
    base_name: str
    status: str = "pending"      # pending | downloading | processing | done | failed | cancelled
    progress: float = 0.0
    message: str = ""
    error: str | None = None
    speed: float | None = None
    eta: int | None = None
    path: Path | None = None


@dataclass
class Job:
    id: str
    items: list[ItemState]
    quality: int
    mode: str
    label: str
    is_playlist: bool
    status: str = "queued"       # queued | running | packaging | done | failed | cancelled
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    expires_at: float | None = None
    output_path: Path | None = None
    output_filename: str | None = None
    output_size: int | None = None
    download_count: int = 0
    cancel_event: threading.Event = field(default_factory=threading.Event)


def make_base_name(index: int, title: str, width: int, numbered: bool) -> str:
    clean = downloader.sanitize_filename(title)
    return f"{index:0{width}d} - {clean}" if numbered else clean


class JobManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._jobs: dict[str, Job] = {}
        self._expired: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_concurrent_jobs, thread_name_prefix="ytdl-job"
        )
        settings.download_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ API
    def create(self, *, items: list[dict[str, Any]], quality: int, mode: str, label: str,
               is_playlist: bool, playlist_size: int = 0) -> str:
        width = max(2, len(str(max([playlist_size] + [i["index"] for i in items]))))
        states: list[ItemState] = []
        seen: set[str] = set()
        for it in items:
            base = make_base_name(it["index"], it.get("title") or it["id"], width, is_playlist)
            if base in seen:  # extremely unlikely, but never let two files collide
                base = f"{base} [{it['id']}]"
            seen.add(base)
            states.append(ItemState(index=it["index"], video_id=it["id"],
                                    title=it.get("title") or it["id"], base_name=base))
        job = Job(id=uuid.uuid4().hex, items=states, quality=quality, mode=mode,
                  label=label or ("Playlist" if is_playlist else states[0].title),
                  is_playlist=is_playlist)
        with self._lock:
            self._jobs[job.id] = job
        self._executor.submit(self._run, job)
        return job.id

    def get(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                return job
            if job_id in self._expired:
                raise JobExpired(job_id)
        raise JobNotFound(job_id)

    def snapshot(self, job_id: str) -> dict[str, Any]:
        job = self.get(job_id)
        now = time.time()
        with self._lock:
            items = [{
                "index": i.index, "id": i.video_id, "title": i.title, "status": i.status,
                "progress": round(i.progress, 1), "message": i.message, "error": i.error,
                "speed": i.speed, "eta": i.eta,
                "filename": i.path.name if i.path else None,
            } for i in job.items]
            total = len(job.items)
            done = sum(1 for i in job.items if i.status == "done")
            failed = sum(1 for i in job.items if i.status == "failed")
            cancelled = sum(1 for i in job.items if i.status == "cancelled")
            pct = sum(100.0 if i.status in _ITEM_FINISHED else i.progress for i in job.items) / max(total, 1)
            if job.status == "packaging":
                pct = min(pct, 99.0)
            if job.status == "done":
                pct = 100.0
            output = None
            if job.status == "done" and job.output_filename:
                output = {"filename": job.output_filename, "size": job.output_size}
            return {
                "id": job.id, "status": job.status, "error": job.error,
                "label": job.label, "mode": job.mode, "quality": job.quality,
                "is_playlist": job.is_playlist,
                "total": total, "completed": done, "failed": failed, "cancelled": cancelled,
                "progress": round(pct, 1), "items": items, "output": output,
                "expires_in": max(0, int(job.expires_at - now)) if job.expires_at else None,
            }

    def cancel_or_discard(self, job_id: str) -> None:
        """Cancel a running job, or immediately delete a finished one's files."""
        job = self.get(job_id)
        if job.status in TERMINAL_STATUSES:
            self._remove(job)
        else:
            job.cancel_event.set()

    def mark_downloaded(self, job_id: str) -> None:
        """Shorten the remaining lifetime once the user has fetched the file.

        We keep a short grace period instead of deleting instantly so browser
        retries, resumed transfers and double-clicks don't hit a 404.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            job.download_count += 1
            if job.expires_at is not None:
                job.expires_at = min(job.expires_at, time.time() + self.settings.post_download_grace_seconds)

    # -------------------------------------------------------------- cleanup
    def cleanup(self) -> int:
        """Remove expired jobs and any orphaned job directories. Returns jobs removed."""
        now = time.time()
        with self._lock:
            expired = [j for j in self._jobs.values() if j.expires_at and j.expires_at <= now]
        for job in expired:
            self._remove(job)

        with self._lock:
            known = set(self._jobs)
        try:
            for child in self.settings.download_dir.iterdir():
                if child.name in known or not child.is_dir():
                    continue
                if now - child.stat().st_mtime > self.settings.file_ttl_seconds:
                    shutil.rmtree(child, ignore_errors=True)
        except FileNotFoundError:
            self.settings.download_dir.mkdir(parents=True, exist_ok=True)
        return len(expired)

    def purge_all(self) -> None:
        """Delete everything in the download directory (startup / shutdown)."""
        try:
            for child in self.settings.download_dir.iterdir():
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
        self.settings.download_dir.mkdir(parents=True, exist_ok=True)

    def shutdown(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                job.cancel_event.set()
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _remove(self, job: Job) -> None:
        with self._lock:
            self._jobs.pop(job.id, None)
            self._expired[job.id] = time.time()
            while len(self._expired) > 1000:
                self._expired.popitem(last=False)
        shutil.rmtree(self.settings.download_dir / job.id, ignore_errors=True)
        log.info("Removed job %s", job.id)

    # --------------------------------------------------------------- worker
    def _run(self, job: Job) -> None:
        job_dir = self.settings.download_dir / job.id
        try:
            if job.cancel_event.is_set():
                self._finish(job, "cancelled", error="Cancelled.")
                return
            with self._lock:
                job.status = "running"
            job_dir.mkdir(parents=True, exist_ok=True)

            for item in job.items:
                if job.cancel_event.is_set():
                    self._update(item, status="cancelled", message="Cancelled")
                    continue
                self._run_item(job, item, job_dir)

            if job.cancel_event.is_set():
                shutil.rmtree(job_dir, ignore_errors=True)
                self._finish(job, "cancelled", error="Cancelled.")
                return

            ok = [i for i in job.items if i.status == "done"]
            bad = [i for i in job.items if i.status == "failed"]
            if not ok:
                shutil.rmtree(job_dir, ignore_errors=True)
                msg = ("The video couldn't be downloaded." if len(job.items) == 1
                       else "None of the selected videos could be downloaded.")
                self._finish(job, "failed", error=msg)
                return

            if len(job.items) == 1:
                out = ok[0].path
                filename = out.name
            else:
                with self._lock:
                    job.status = "packaging"
                out = self._build_zip(job, job_dir, ok, bad)
                filename = downloader.sanitize_filename(job.label or "download") + ".zip"
            self._finish(job, "done", output_path=out, output_filename=filename)
        except Exception:  # noqa: BLE001
            log.exception("Job %s crashed", job.id)
            shutil.rmtree(job_dir, ignore_errors=True)
            self._finish(job, "failed", error="Something went wrong on the server while preparing your download.")

    def _run_item(self, job: Job, item: ItemState, job_dir: Path) -> None:
        self._update(item, status="downloading", progress=0.0, message="Starting…")

        def on_progress(**kw: Any) -> None:
            self._update(item, **kw)

        try:
            path = downloader.download_item(
                video_id=item.video_id, dest_dir=job_dir, base_name=item.base_name,
                quality=job.quality, mode=job.mode,
                progress_cb=on_progress, cancel_event=job.cancel_event,
            )
            self._update(item, status="done", progress=100.0, message="", path=path, speed=None, eta=None)
        except Exception as exc:  # noqa: BLE001  (per-video fault tolerance)
            self._purge_partials(job_dir, item.base_name)
            if job.cancel_event.is_set():
                self._update(item, status="cancelled", message="Cancelled", speed=None, eta=None)
                return
            if isinstance(exc, downloader.DownloaderError):
                reason = str(exc)
            else:
                reason = downloader.friendly_error(exc)
            log.warning("Item %s failed in job %s: %s", item.video_id, job.id, exc)
            self._update(item, status="failed", error=reason, message="", speed=None, eta=None)

    def _update(self, item: ItemState, **fields: Any) -> None:
        with self._lock:
            if item.status == "done" and fields.get("status") != "done":
                return  # never regress a finished item
            for key, value in fields.items():
                setattr(item, key, value)

    @staticmethod
    def _purge_partials(job_dir: Path, base_name: str) -> None:
        try:
            for p in job_dir.iterdir():
                if p.name.startswith(base_name + "."):
                    p.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _build_zip(job: Job, job_dir: Path, ok: list[ItemState], bad: list[ItemState]) -> Path:
        zip_path = job_dir / "bundle.zip"
        # Videos are already compressed, so store them instead of wasting CPU on deflate.
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for item in ok:
                zf.write(item.path, arcname=item.path.name)
            if bad:
                lines = ["These items could not be downloaded:", ""]
                for item in bad:
                    lines.append(f"{item.index}. {item.title}")
                    lines.append(f"   {item.error}")
                zf.writestr("_failed.txt", "\n".join(lines) + "\n")
        for item in ok:  # free the disk space the individual files used
            item.path.unlink(missing_ok=True)
        return zip_path

    def _finish(self, job: Job, status: str, *, error: str | None = None,
                output_path: Path | None = None, output_filename: str | None = None) -> None:
        now = time.time()
        lifetime = self.settings.file_ttl_seconds if status == "done" else min(self.settings.file_ttl_seconds, 300)
        with self._lock:
            job.status = status
            job.error = error
            job.output_path = output_path
            job.output_filename = output_filename
            job.output_size = output_path.stat().st_size if output_path and output_path.exists() else None
            job.finished_at = now
            job.expires_at = now + lifetime
