"""Select and clean cache entries."""

from __future__ import annotations

from typing import Any

import click

from ..cache import clean_cache, get_cache_root
from ..errors import ErrorCode, VidprismError
from ..models import build_envelope
from ..target import resolve_target
from .common import common_output_options, run_structured


@click.command("clean")
@click.option(
    "--target",
    "target_filter",
    type=str,
    default=None,
    help="Clean cache for a specific target (URL, BV ID, local path, or canonical_id).",
)
@click.option(
    "--older-than",
    "older_than_days",
    type=float,
    default=None,
    help="Only delete cache entries older than N days.",
)
@click.option(
    "--dry-run", is_flag=True, default=False, help="Preview cache entries to be removed without deleting."
)
@common_output_options
@run_structured("clean")
def clean_cmd(
    target_filter: str | None,
    older_than_days: float | None,
    dry_run: bool,
    as_json: bool,
    as_yaml: bool,
    verbose: bool,
) -> dict[str, Any]:
    """Inspect or clean vidprism's user cache directory."""
    del as_json, as_yaml, verbose
    target_id: str | None = None
    if target_filter:
        if (get_cache_root() / target_filter).is_dir() or target_filter.startswith(
            ("bili_", "yt_", "local_", "url_")
        ):
            target_id = target_filter
        else:
            spec = resolve_target(target_filter)
            target_id = spec.source.canonical_id

    report = clean_cache(
        target_id=target_id,
        older_than_days=older_than_days,
        dry_run=dry_run,
    )
    if report["failed_count"]:
        error = VidprismError(
            f"Failed to remove {report['failed_count']} cache entries. See entries for details.",
            code=ErrorCode.CACHE_CLEAN_FAILED,
            component="clean",
            fallback="Close programs using the files, check permissions and retry.",
            extra=report,
        )
        if not report["removed_count"]:
            raise error
        return build_envelope("clean", status="partial", payload=report, degraded=[error.to_degraded()])
    return build_envelope("clean", status="ok", payload=report)
