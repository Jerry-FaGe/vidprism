"""Unit tests for output formatting, timecodes, and flexible grid parsing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from vidprism.errors import ErrorCode, VidprismError
from vidprism.output import (
    format_filename_ts,
    format_filename_ts_ms,
    format_hms,
    format_hms_ms,
    format_payload,
    parse_grid,
    parse_timecode,
)


def test_subprocess_emits_utf8_even_under_gbk_stdio(tmp_path: Path) -> None:
    """Simulate Chinese Windows default cp936/gbk pipe and verify CLI still outputs valid UTF-8."""
    env = os.environ.copy()
    env.pop("PYTHONUTF8", None)
    env["PYTHONIOENCODING"] = "gbk"
    env["VIDPRISM_CACHE_DIR"] = str(tmp_path / "cache")

    # 1. `--help` contains em-dash `—` which must decode cleanly as UTF-8.
    help_proc = subprocess.run(
        [sys.executable, "-m", "vidprism", "--help"],
        capture_output=True,
        env=env,
        check=False,
    )
    assert help_proc.returncode == 0
    help_text = help_proc.stdout.decode("utf-8")
    assert "vidprism — Multimodal video prism CLI" in help_text

    # 2. Structured JSON output with Chinese filename must be UTF-8, NOT GBK bytes.
    zh_file = tmp_path / "测试中文视频.mp4"
    zh_file.write_bytes(b"0" * 64)
    info_proc = subprocess.run(
        [sys.executable, "-m", "vidprism", "info", str(zh_file), "--json"],
        capture_output=True,
        env=env,
        check=False,
    )
    assert info_proc.returncode == 0
    payload = json.loads(info_proc.stdout.decode("utf-8"))
    assert payload["metadata"]["title"] == "测试中文视频"


def test_format_payload_yaml_and_json() -> None:
    sample = {"status": "ok", "title": "测试视频", "nested": {"mb": 12.5}}
    as_yaml = format_payload(sample, fmt="yaml")
    assert "测试视频" in as_yaml
    assert yaml.safe_load(as_yaml) == sample

    as_json = format_payload(sample, fmt="json")
    assert "测试视频" in as_json
    assert json.loads(as_json) == sample


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", 0.0),
        ("90", 90.0),
        ("90.5", 90.5),
        ("01:30", 90.0),
        ("02:36.5", 156.5),
        ("01:02:03", 3723.0),
        (45, 45.0),
    ],
)
def test_parse_timecode_valid(raw: str | int, expected: float) -> None:
    assert parse_timecode(raw) == pytest.approx(expected)


@pytest.mark.parametrize("bad", ["", "-5", "abc", "1:2:3:4", "01:-10"])
def test_parse_timecode_invalid(bad: str) -> None:
    with pytest.raises(VidprismError) as exc_info:
        parse_timecode(bad)
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT


def test_format_hms_and_filename_ts() -> None:
    assert format_hms(0) == "00:00"
    assert format_hms(156) == "02:36"
    assert format_hms(3723) == "01:02:03"
    assert format_filename_ts(156) == "00-02-36"
    assert format_hms_ms(0) == "00:00.000"
    assert format_hms_ms(3.6) == "00:03.600"
    assert format_hms_ms(59.9999) == "01:00.000"
    assert format_hms_ms(3723.125) == "01:02:03.125"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0.0, "00-00-00_000"),
        (59.5, "00-00-59_500"),
        (59.9999, "00-01-00_000"),
        (60.5, "00-01-00_500"),
        (83.5, "00-01-23_500"),
        (83.85, "00-01-23_850"),
        (84.5, "00-01-24_500"),
        (85.5, "00-01-25_500"),
        (86.5, "00-01-26_500"),
        (3723.125, "01-02-03_125"),
    ],
)
def test_format_filename_ts_ms_no_rounding_collision(seconds: float, expected: str) -> None:
    assert format_filename_ts_ms(seconds) == expected


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("1x1", (1, 1)),
        ("2x2", (2, 2)),
        ("3x2", (3, 2)),
        ("3x3", (3, 3)),
        ("4x3", (4, 3)),
        ("5X4", (5, 4)),
        ("6×4", (6, 4)),
        ("10x10", (10, 10)),
    ],
)
def test_parse_grid_flexible(spec: str, expected: tuple[int, int]) -> None:
    assert parse_grid(spec) == expected


@pytest.mark.parametrize("bad", ["", "3", "0x3", "3x0", "11x3", "3x11", "axb"])
def test_parse_grid_invalid(bad: str) -> None:
    with pytest.raises(VidprismError) as exc_info:
        parse_grid(bad)
    assert exc_info.value.code == ErrorCode.INVALID_ARGUMENT
