"""File-backed background download job manager (multi-worker cPanel Passenger safe)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from app.config import settings
from app.models import DownloadJob


class JobManager:
    """Disk-persisted download job tracker using detached worker processes."""

    def __init__(self, max_workers: int = 4) -> None:
        self.max_workers = max_workers
        self._jobs_dir = settings.download_dir / ".jobs"
        self._cancel_dir = settings.download_dir / ".cancel"
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        self._cancel_dir.mkdir(parents=True, exist_ok=True)

    def _state_path(self, job_id: str) -> Path:
        return self._jobs_dir / f"{job_id}.json"

    def _task_path(self, job_id: str) -> Path:
        return self._jobs_dir / f"{job_id}.task.json"

    def _cancel_flag(self, job_id: str) -> Path:
        return self._cancel_dir / f"{job_id}.cancel"

    def _write_state(self, job: DownloadJob) -> None:
        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "job_id": job.job_id,
            "source_url": job.source_url,
            "format_id": job.format_id,
            "title": job.title,
            "status": job.status,
            "progress": job.progress,
            "downloaded_bytes": job.downloaded_bytes,
            "total_bytes": job.total_bytes,
            "speed_bps": job.speed_bps,
            "file_path": job.file_path,
            "file_name": job.file_name,
            "file_size": job.file_size,
            "download_token": job.download_token,
            "error": job.error,
            "created_at": job.created_at,
            "updated_at": job.updated_at,
        }
        tmp = self._state_path(job.job_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(self._state_path(job.job_id))

    def cleanup_expired_files(self) -> None:
        """Delete downloaded files and old job metadata older than FILE_TTL_SECONDS."""
        cutoff = time.time() - settings.file_ttl_seconds
        for directory in (settings.download_dir, self._jobs_dir, self._cancel_dir):
            try:
                for item in directory.iterdir():
                    if item.is_file() and item.stat().st_mtime < cutoff:
                        item.unlink(missing_ok=True)
            except Exception:
                pass

    def cancel_job(self, job_id: str) -> bool:
        """Request cancellation of a running/queued job across workers."""
        if not re.fullmatch(r"[0-9a-f]{12}", job_id):
            return False
        self._cancel_dir.mkdir(parents=True, exist_ok=True)
        self._cancel_flag(job_id).write_text("1", encoding="utf-8")
        job = self.get_job(job_id)
        if job and job.status in {"queued", "downloading", "processing"}:
            job.status = "cancelled"
            job.error = "Cancelled by user."
            job.updated_at = time.time()
            self._write_state(job)
        return True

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
        """Persist job and launch detached worker process."""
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
        self._write_state(job)
        self._task_path(job_id).write_text(
            json.dumps(
                {
                    "source_url": source_url,
                    "media_url": media_url,
                    "format_id": format_id,
                    "title": title or "Video",
                    "ext": ext,
                    "protocol": protocol,
                    "headers": headers or {},
                }
            ),
            encoding="utf-8",
        )

        popen_kwargs: dict[str, object] = {
            "cwd": str(settings.base_dir),
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
        else:
            popen_kwargs["start_new_session"] = True

        subprocess.Popen([sys.executable, "-m", "app.job_worker", job_id], **popen_kwargs)
        return job

    def get_job(self, job_id: str) -> DownloadJob | None:
        if not re.fullmatch(r"[0-9a-f]{12}", job_id):
            return None
        path = self._state_path(job_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return DownloadJob(**data)
        except Exception:
            return None


job_manager = JobManager()
