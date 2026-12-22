"""Real-network & real-media end-to-end smoke tests (run via `uv run pytest -v -m smoke`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from vidprism.cli import cli
from vidprism.errors import ErrorCode, ExitCode

pytestmark = pytest.mark.smoke

SAMPLE_SHORT_BILI = "BV1SvUTzGEzD"
SAMPLE_LONG_BILI = "BV1icyPzPE3n"


def test_smoke_case1_bilibili_visual_short() -> None:
    runner = CliRunner()

    # 1. info
    r_info = runner.invoke(cli, ["info", SAMPLE_SHORT_BILI, "--json"])
    assert r_info.exit_code == 0, r_info.output
    info = json.loads(r_info.output)
    assert info["status"] in {"ok", "partial"}
    assert info["source"]["bvid"] == SAMPLE_SHORT_BILI
    assert info["budget_hints"]["duration_bucket"] == "short"
    assert info["community"]["danmaku_summary"]["total_fetched"] > 0

    # 2. watch --max-mb 80
    r_watch = runner.invoke(cli, ["watch", SAMPLE_SHORT_BILI, "--max-mb", "80", "--json"])
    assert r_watch.exit_code == 0, r_watch.output
    watch = json.loads(r_watch.output)
    art = watch["artifact"]
    assert Path(art["path"]).is_file()
    assert art["size_mb"] <= 80.0

    # 3. frames flexible 4x3 + scene_hybrid
    r_frames = runner.invoke(cli, ["frames", SAMPLE_SHORT_BILI, "--grid", "4x3", "--max-sheets", "1", "--json"])
    assert r_frames.exit_code == 0, r_frames.output
    frames = json.loads(r_frames.output)
    assert frames["sampling"]["strategy"] == "scene_hybrid"
    assert frames["sampling"]["scene_candidates_found"] >= 5
    assert Path(frames["sheets"][0]["path"]).is_file()

    # 4. frames --at zoom
    r_at = runner.invoke(cli, ["frames", SAMPLE_SHORT_BILI, "--at", "01:26", "--json"])
    assert r_at.exit_code == 0, r_at.output
    at_data = json.loads(r_at.output)
    assert Path(at_data["frames"][0]["path"]).is_file()


def test_smoke_case2_bilibili_long_guardrail_and_slices() -> None:
    runner = CliRunner()

    # 1. info reports long guardrail
    r_info = runner.invoke(cli, ["info", SAMPLE_LONG_BILI, "--json"])
    assert r_info.exit_code == 0, r_info.output
    info = json.loads(r_info.output)
    assert info["budget_hints"]["long_video_guardrail"] is True

    # 2. bare watch blocked by guardrail
    r_guard = runner.invoke(cli, ["watch", SAMPLE_LONG_BILI, "--json"])
    assert r_guard.exit_code == int(ExitCode.RUNTIME_ERROR)
    guard = json.loads(r_guard.output)
    assert guard["degraded"][0]["code"] == ErrorCode.LONG_VIDEO_GUARDRAIL

    # 3. listen sliced 00:00-01:00
    r_listen = runner.invoke(cli, ["listen", SAMPLE_LONG_BILI, "--start", "00:00", "--end", "01:00", "--json"])
    assert r_listen.exit_code == 0, r_listen.output
    listen = json.loads(r_listen.output)
    assert Path(listen["artifact"]["path"]).is_file()
    assert listen["artifact"]["size_mb"] <= 2.0


def test_smoke_case3_local_offline_and_clean(sample_multiscene_mp4: Path) -> None:
    runner = CliRunner()

    r_info = runner.invoke(cli, ["info", str(sample_multiscene_mp4), "--json"])
    assert r_info.exit_code == 0
    r_watch = runner.invoke(
        cli,
        ["watch", str(sample_multiscene_mp4), "--max-mb", "1.0", "--start", "00:02", "--end", "00:08", "--json"],
    )
    assert r_watch.exit_code == 0
    assert json.loads(r_watch.output)["artifact"]["size_mb"] <= 1.0

    r_listen = runner.invoke(cli, ["listen", str(sample_multiscene_mp4), "--json"])
    assert r_listen.exit_code == 0
    r_frames = runner.invoke(cli, ["frames", str(sample_multiscene_mp4), "--grid", "3x2", "--json"])
    assert r_frames.exit_code == 0
    assert json.loads(r_frames.output)["sampling"]["strategy"] == "scene_hybrid"

    r_clean = runner.invoke(cli, ["clean", "--json"])
    assert r_clean.exit_code == 0
    assert json.loads(r_clean.output)["remaining_count"] == 0
