"""Shared cache test helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from click.testing import CliRunner

from vidprism.cli import cli


def _invoke(src: Path, cmd: str, *args: str, out: Path | None = None, code: int = 0) -> dict[str, Any]:
    output = ["--out", str(out)] if out is not None else []
    res = CliRunner().invoke(cli, [cmd, str(src), *args, *output, "--json"])
    assert res.exit_code == code, res.output or repr(res.exception)
    data = json.loads(res.output)
    assert data["status"] == ("ok" if code == 0 else "error"), data
    return data


def _file_of(data: dict[str, Any]) -> Path:
    if "sheets" in data:
        return Path(data["sheets"][0]["path"])
    if "frames" in data:
        return Path(data["frames"][0]["path"])
    return Path(data["artifact"]["path"])


def _is_cached(data: dict[str, Any]) -> bool:
    return bool(data.get("artifact", data)["cached"])
