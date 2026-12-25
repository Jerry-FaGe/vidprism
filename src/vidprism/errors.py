"""Structured error codes, exit codes, and graceful degradation helpers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    """CLI process exit codes."""

    OK = 0
    USAGE = 2
    MISSING_DEPENDENCY = 3
    RUNTIME_ERROR = 4


class ErrorCode:
    """Stable machine-readable error and degradation codes."""

    MEDIA_PROBE_FAILED = "MEDIA_PROBE_FAILED"
    FFMPEG_MISSING = "FFMPEG_MISSING"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    SUBTITLE_UNAVAILABLE = "SUBTITLE_UNAVAILABLE"
    DANMAKU_UNAVAILABLE = "DANMAKU_UNAVAILABLE"
    COMMENTS_UNAVAILABLE = "COMMENTS_UNAVAILABLE"
    LONG_VIDEO_GUARDRAIL = "LONG_VIDEO_GUARDRAIL"
    DOWNLOAD_FAILED = "DOWNLOAD_FAILED"
    INVALID_TARGET = "INVALID_TARGET"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    NOT_FOUND = "NOT_FOUND"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    TRANSCODE_FAILED = "TRANSCODE_FAILED"
    COOKIE_ERROR = "COOKIE_ERROR"
    NETWORK_ERROR = "NETWORK_ERROR"
    CACHE_PUBLISH_FAILED = "CACHE_PUBLISH_FAILED"
    CACHE_CLEAN_FAILED = "CACHE_CLEAN_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


def ffmpeg_install_hint() -> dict[str, str]:
    """Cross-platform installation hints for ffmpeg."""
    return {
        "uv_extra": 'uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"',
        "pip_extra": 'pip install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"',
        "windows": "winget install Gyan.FFmpeg",
        "macos": "brew install ffmpeg",
        "linux": "sudo apt install ffmpeg",
    }


@dataclass(slots=True)
class DegradedItem:
    """Represents a degraded capability or structured failure reason."""

    component: str
    code: str
    message: str
    fallback: str | None = None
    install_hint: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "component": self.component,
            "code": self.code,
            "message": self.message,
        }
        if self.fallback:
            payload["fallback"] = self.fallback
        if self.install_hint:
            payload["install_hint"] = self.install_hint
        return payload


class VidprismError(Exception):
    """Structured error raised by vidprism pipelines and caught cleanly at the CLI edge."""

    def __init__(
        self,
        message: str,
        *,
        code: str = ErrorCode.INTERNAL_ERROR,
        component: str = "vidprism",
        exit_code: ExitCode = ExitCode.RUNTIME_ERROR,
        fallback: str | None = None,
        install_hint: dict[str, str] | None = None,
        warnings: list[str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.component = component
        self.exit_code = exit_code
        self.fallback = fallback
        self.install_hint = install_hint
        self.warnings = list(warnings or [])
        self.extra = dict(extra or {})

    def to_degraded(self) -> DegradedItem:
        return DegradedItem(
            component=self.component,
            code=self.code,
            message=self.message,
            fallback=self.fallback,
            install_hint=self.install_hint,
        )


def make_ffmpeg_missing_error(command: str, reason: str) -> VidprismError:
    """Create a consistent structured error when ffmpeg is required but missing."""
    return VidprismError(
        f"{reason} requires ffmpeg, but no ffmpeg binary was found via FFMPEG_PATH, system PATH, or imageio-ffmpeg.",
        code=ErrorCode.FFMPEG_MISSING,
        component="ffmpeg",
        exit_code=ExitCode.MISSING_DEPENDENCY,
        fallback="Install ffmpeg (or vidprism[ffmpeg]), or use `vidprism info <target>` which works without ffmpeg.",
        install_hint=ffmpeg_install_hint(),
        extra={"command": command},
    )
