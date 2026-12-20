"""Data models for extracted media formats, extraction results, and download jobs."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class MediaFormat:
    """Represents a single downloadable or streamable video/audio candidate."""

    format_id: str
    url: str
    ext: str = "mp4"
    quality: str = "unknown"
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    tbr: float | None = None
    filesize: int | None = None
    vcodec: str | None = None
    acodec: str | None = None
    protocol: str = "http"  # http | hls | dash | ytdlp
    is_audio_only: bool = False
    is_video_only: bool = False
    has_audio: bool = True
    source_engine: str = "unknown"
    headers: dict[str, str] = field(default_factory=dict)
    proxy_url: str | None = None
    note: str = ""

    def label(self) -> str:
        """Human-readable label for UI and Telegram inline buttons."""
        parts: list[str] = []
        if self.is_audio_only:
            parts.append("Audio")
        elif self.width and self.height:
            parts.append(f"{min(self.width, self.height)}p")
        elif self.height:
            parts.append(f"{self.height}p")
        elif self.quality and self.quality != "unknown":
            parts.append(self.quality)
        else:
            parts.append("Video")

        parts.append(self.ext.upper())
        if self.protocol in {"hls", "dash"}:
            parts.append(self.protocol.upper())
        if self.is_video_only:
            parts.append("no-audio")
        if self.filesize:
            mb = self.filesize / (1024 * 1024)
            parts.append(f"{mb:.1f}MB")
        return " · ".join(parts)

    def score(self) -> tuple[int, int, float, int]:
        """Sort key putting playable MP4/HLS video+audio highest."""
        has_av = 1 if (not self.is_audio_only and self.has_audio) else 0
        non_audio = 0 if self.is_audio_only else 1
        height = self.height or 0
        tbr = self.tbr or 0.0
        mp4_bonus = 1 if self.ext == "mp4" else 0
        return (non_audio, has_av, float(height), tbr + mp4_bonus)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["label"] = self.label()
        return data


@dataclass
class HostOption:
    """Represents a clickable third-party video host/mirror discovered on a page."""

    name: str
    url: str
    provider: str = "embed"
    referer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExtractResult:
    """Normalized extraction result returned across all extractors."""

    source_url: str
    title: str = "Video"
    platform: str = "web"
    extractor: str = "pipeline"
    thumbnail: str | None = None
    duration: float | None = None
    uploader: str | None = None
    formats: list[MediaFormat] = field(default_factory=list)
    hosts: list[HostOption] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    engines_tried: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_url": self.source_url,
            "title": self.title,
            "platform": self.platform,
            "extractor": self.extractor,
            "thumbnail": self.thumbnail,
            "duration": self.duration,
            "uploader": self.uploader,
            "formats": [f.to_dict() for f in self.formats],
            "hosts": [h.to_dict() for h in self.hosts],
            "warnings": self.warnings,
            "engines_tried": self.engines_tried,
        }


@dataclass
class DownloadJob:
    """Tracks asynchronous server-side download/remux progress."""

    job_id: str
    source_url: str
    format_id: str
    title: str
    status: str = "queued"  # queued | downloading | processing | done | error
    progress: float = 0.0
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: float | None = None
    file_path: str | None = None
    file_name: str | None = None
    file_size: int | None = None
    download_token: str | None = None
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "source_url": self.source_url,
            "format_id": self.format_id,
            "title": self.title,
            "status": self.status,
            "progress": round(self.progress, 2),
            "downloaded_bytes": self.downloaded_bytes,
            "total_bytes": self.total_bytes,
            "speed_bps": self.speed_bps,
            "file_name": self.file_name,
            "file_size": self.file_size,
            "download_token": self.download_token,
            "error": self.error,
        }
