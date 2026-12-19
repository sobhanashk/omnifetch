"""Background download job manager with automatic expired file cleanup."""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.config import settings
from app.downloader import DownloadCancelledError, download_media
from app.models import DownloadJob
from app.security import sign_token


class JobManager:
    """Thread-safe download job tracker."""

    def __init__(self, max_workers: int = 4) -> None:
        self._jobs: dict[str, DownloadJob] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=max_workers)
        self._cancel_dir = settings.download_dir / ".cancel"
        self._cancel_dir.mkdir(parents=True, exist_ok=True)

    def _cancel_flag(self, job_id: str) -> Path:
        return self._cancel_dir / f"{job_id}.cancel"

    def cancel_job(self, job_id: str) -> bool:
        """Request cancellation of a running/queued job."""
        self._cancel_dir.mkdir(parents=True, exist_ok=True)
        self._cancel_flag(job_id).write_text("1", encoding="utf-8")
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status in {"queued", "downloading", "processing"}:
                job.status = "cancelled"
                job.error = "Cancelled by user."
                job.updated_at = time.time()
                return True
        return True

    def cleanup_expired_files(self) -> None:
        """Delete downloaded files older than FILE_TTL_SECONDS."""
        cutoff = time.time() - settings.file_ttl_seconds
        try:
            for item in settings.download_dir.iterdir():
                if item.is_file() and item.stat().st_mtime < cutoff:
                    item.unlink(missing_ok=True)
        except Exception:
            pass

    def start_job(
        self,
        source_url: str,
        media_url: str,
        format_id: str,
        title: str,
        ext: str = "mp4",
        protocol: str = "http",
        headers: dict[str, str] | None = None,
    ) -> DownloadJob:
        """Queue a download job and return immediately."""
        self.cleanup_expired_files()
        now = time.time()
        job_id = uuid.uuid4().hex[:12]
        job = DownloadJob(
            job_id=job_id,
            source_url=source_url,
            format_id=format_id,
            title=title or "Video",
            status="queued",
            created_at=now,
            updated_at=now,
        )
        with self._lock:
            self._jobs[job_id] = job

        self._pool.submit(
            self._run_job,
            job_id,
            source_url,
            media_url,
            format_id,
            title,
            ext,
            protocol,
            headers or {},
        )
        return job

    def _run_job(
        self,
        job_id: str,
        source_url: str,
        media_url: str,
        format_id: str,
        title: str,
        ext: str,
        protocol: str,
        headers: dict[str, str],
    ) -> None:
        def _progress(pct: float, downloaded: int, total: int | None, speed: float | None) -> None:
            with self._lock:
                job = self._jobs.get(job_id)
                if not job:
                    return
                job.status = "processing" if pct >= 99.5 else "downloading"
                job.progress = pct
                job.downloaded_bytes = downloaded
                job.total_bytes = total
                job.speed_bps = speed
                job.updated_at = time.time()

        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].status = "downloading"
                self._jobs[job_id].updated_at = time.time()

        flag_path = self._cancel_flag(job_id)
        try:
            saved_path: Path = download_media(
                source_url=source_url,
                media_url=media_url,
                format_id=format_id,
                title=title,
                ext=ext,
                protocol=protocol,
                headers=headers,
                output_dir=settings.download_dir,
                progress_cb=_progress,
                cancel_check=flag_path.exists,
            )
            size = saved_path.stat().st_size
            token = sign_token({"file": saved_path.name}, settings.app_secret)
            with self._lock:
                job = self._jobs[job_id]
                job.status = "done"
                job.progress = 100.0
                job.file_path = str(saved_path)
                job.file_name = saved_path.name
                job.file_size = size
                job.downloaded_bytes = size
                job.total_bytes = size
                job.download_token = token
                job.updated_at = time.time()
        except DownloadCancelledError:
            with self._lock:
                job = self._jobs[job_id]
                job.status = "cancelled"
                job.error = "Cancelled by user."
                job.updated_at = time.time()
        except Exception as exc:
            with self._lock:
                job = self._jobs[job_id]
                job.status = "error"
                job.error = str(exc)
                job.updated_at = time.time()
        finally:
            flag_path.unlink(missing_ok=True)

    def get_job(self, job_id: str) -> DownloadJob | None:
        with self._lock:
            return self._jobs.get(job_id)


job_manager = JobManager()
