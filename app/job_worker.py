"""Detached worker process for Web UI downloads (immune to cPanel Passenger thread freeze)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from app.config import settings
from app.downloader import DownloadCancelledError, download_media
from app.security import sign_token


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    tmp.replace(path)


def run_job_by_id(job_id: str) -> None:
    jobs_dir = settings.download_dir / ".jobs"
    cancel_dir = settings.download_dir / ".cancel"
    task_path = jobs_dir / f"{job_id}.task.json"
    state_path = jobs_dir / f"{job_id}.json"
    flag_path = cancel_dir / f"{job_id}.cancel"

    if not task_path.is_file():
        return

    task = json.loads(task_path.read_text(encoding="utf-8"))
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {
        "job_id": job_id,
        "source_url": task["source_url"],
        "format_id": task["format_id"],
        "title": task["title"],
        "status": "downloading",
        "progress": 0.0,
        "downloaded_bytes": 0,
        "total_bytes": None,
        "speed_bps": None,
        "file_path": None,
        "file_name": None,
        "file_size": None,
        "download_token": None,
        "error": None,
        "created_at": time.time(),
        "updated_at": time.time(),
    }

    last_write = [0.0]

    def _progress(pct: float, downloaded: int, total: int | None, speed: float | None) -> None:
        now = time.time()
        if now - last_write[0] < 0.7 and pct < 99.0:
            return
        last_write[0] = now
        state["status"] = "processing" if pct >= 99.5 else "downloading"
        state["progress"] = round(pct, 2)
        state["downloaded_bytes"] = downloaded
        state["total_bytes"] = total
        state["speed_bps"] = speed
        state["updated_at"] = now
        try:
            _write_json_atomic(state_path, state)
        except Exception:
            pass

    state["status"] = "downloading"
    state["updated_at"] = time.time()
    _write_json_atomic(state_path, state)

    try:
        saved_path = download_media(
            source_url=task["source_url"],
            media_url=task["media_url"],
            format_id=task["format_id"],
            title=task["title"],
            ext=task.get("ext", "mp4"),
            protocol=task.get("protocol", "http"),
            headers=task.get("headers") or {},
            output_dir=settings.download_dir,
            progress_cb=_progress,
            cancel_check=flag_path.exists,
        )
        size = saved_path.stat().st_size
        token = sign_token({"file": saved_path.name}, settings.app_secret)
        state.update(
            {
                "status": "done",
                "progress": 100.0,
                "file_path": str(saved_path),
                "file_name": saved_path.name,
                "file_size": size,
                "downloaded_bytes": size,
                "total_bytes": size,
                "download_token": token,
                "updated_at": time.time(),
            }
        )
        _write_json_atomic(state_path, state)
    except DownloadCancelledError:
        state.update({"status": "cancelled", "error": "Cancelled by user.", "updated_at": time.time()})
        _write_json_atomic(state_path, state)
    except Exception as exc:
        state.update({"status": "error", "error": str(exc), "updated_at": time.time()})
        _write_json_atomic(state_path, state)
    finally:
        flag_path.unlink(missing_ok=True)
        task_path.unlink(missing_ok=True)


if __name__ == "__main__":
    if len(sys.argv) >= 2:
        run_job_by_id(sys.argv[1])
