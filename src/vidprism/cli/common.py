"""Shared CLI options, clip parsing, and structured output handling."""

from __future__ import annotations

import functools
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import click

from ..errors import DegradedItem, ErrorCode, ExitCode, VidprismError
from ..models import ClipRange, SourceInfo, build_envelope
from ..output import OutputFormat, emit_payload, parse_timecode

F = TypeVar("F", bound=Callable[..., Any])


def resolve_output_format(as_json: bool) -> OutputFormat:
    return "json" if as_json else "yaml"


def build_clip_range(start: str | None, end: str | None) -> ClipRange | None:
    if start is None and end is None:
        return None
    start_sec = parse_timecode(start) if start is not None else 0.0
    end_sec = parse_timecode(end) if end is not None else None
    return ClipRange(start_sec=start_sec, end_sec=end_sec)


def common_output_options(func: F) -> F:
    func = click.option(
        "--json",
        "as_json",
        is_flag=True,
        default=False,
        help="Emit structured output as JSON (default is compact YAML).",
    )(func)
    func = click.option(
        "--yaml",
        "as_yaml",
        is_flag=True,
        default=False,
        help="Emit structured output as compact YAML (default).",
    )(func)
    func = click.option(
        "-v",
        "--verbose",
        is_flag=True,
        default=False,
        help="Write diagnostic logs to stderr (stdout remains strictly structured).",
    )(func)
    return func


def common_target_options(func: F) -> F:
    func = common_output_options(func)
    func = click.option(
        "-p",
        "--part",
        type=int,
        default=None,
        help="Part number for multi-P videos (1-indexed, e.g. Bilibili ?p=2).",
    )(func)
    func = click.option(
        "--cookies",
        "cookies_file",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        help="Path to Netscape cookies.txt (priority 1; overrides VIDPRISM_COOKIES).",
    )(func)
    func = click.option(
        "--cookies-from-browser",
        type=str,
        default=None,
        help="Explicitly read cookies from browser (e.g. chrome, edge, firefox). Never enabled by default.",
    )(func)
    func = click.option(
        "--anonymous",
        is_flag=True,
        default=False,
        help="Force anonymous mode, ignoring saved vidprism or bilibili-cli credentials.",
    )(func)
    func = click.option(
        "--out",
        "out_dir",
        type=click.Path(file_okay=False, path_type=Path),
        default=None,
        help="Override output directory for generated files (defaults to OS user cache).",
    )(func)
    return func


def run_structured(command_name: str) -> Callable[[F], F]:
    """Catch VidprismError and unexpected failures and emit clean structured output on stdout."""

    def decorator(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> None:
            fmt = resolve_output_format(bool(kwargs.get("as_json", False)))
            verbose = bool(kwargs.get("verbose", False))
            try:
                result = func(*args, **kwargs)
                emit_payload(result, fmt=fmt)
                sys.exit(int(ExitCode.OK))
            except VidprismError as exc:
                source_obj = exc.extra.get("source")
                source = source_obj if isinstance(source_obj, SourceInfo) else None
                payload = {k: v for k, v in exc.extra.items() if k not in {"source", "command"}}
                envelope = build_envelope(
                    command_name,
                    status="error",
                    source=source,
                    payload=payload or None,
                    warnings=exc.warnings,
                    degraded=[exc.to_degraded()],
                )
                emit_payload(envelope, fmt=fmt)
                sys.exit(int(exc.exit_code))
            except SystemExit:
                raise
            except Exception as exc:
                if verbose:
                    traceback.print_exc(file=sys.stderr)
                envelope = build_envelope(
                    command_name,
                    status="error",
                    degraded=[
                        DegradedItem(
                            component=command_name,
                            code=ErrorCode.INTERNAL_ERROR,
                            message=f"Unexpected error: {exc}",
                            fallback="Re-run with --verbose to inspect diagnostics on stderr.",
                        )
                    ],
                )
                emit_payload(envelope, fmt=fmt)
                sys.exit(int(ExitCode.RUNTIME_ERROR))

        return wrapper  # type: ignore[return-value]

    return decorator
