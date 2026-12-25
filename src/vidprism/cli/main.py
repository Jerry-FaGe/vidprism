"""Console entry point and explicit command registration."""

from __future__ import annotations

import click

from .. import __version__
from ..output import ensure_utf8_stdio
from .auth import auth_group
from .clean import clean_cmd
from .frames import frames_cmd
from .media import info_cmd, listen_cmd, watch_cmd


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="vidprism")
def cli() -> None:
    """vidprism — Multimodal video prism CLI for AI agents.

    Inspect lightweight metadata first (`info`), then pick the channel that fits your host:
    `watch` (size-capped MP4), `listen` (lightweight audio), or `frames` (contact sheets & zoom).
    """


for command in (info_cmd, watch_cmd, listen_cmd, frames_cmd, auth_group, clean_cmd):
    cli.add_command(command)


def main() -> None:
    ensure_utf8_stdio()
    cli()
