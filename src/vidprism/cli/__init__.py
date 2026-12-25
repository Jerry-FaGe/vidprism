"""Command-line entry points."""

from __future__ import annotations

from .auth import (
    auth_group,
    auth_import_cmd,
    auth_login_cmd,
    auth_logout_cmd,
    auth_status_cmd,
    auth_sync_bili_cmd,
)
from .clean import clean_cmd
from .frames import frames_cmd
from .main import cli, main
from .media import info_cmd, listen_cmd, watch_cmd

__all__ = [
    "auth_group",
    "auth_import_cmd",
    "auth_login_cmd",
    "auth_logout_cmd",
    "auth_status_cmd",
    "auth_sync_bili_cmd",
    "clean_cmd",
    "cli",
    "frames_cmd",
    "info_cmd",
    "listen_cmd",
    "main",
    "watch_cmd",
]
