"""End-to-end CLI runner tests covering all 5 commands, exit codes, and structured degradation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from vidprism.cli import cli
from vidprism.errors import ErrorCode, ExitCode
from vidprism.media_tools import MediaTools


def test_cli_full_local_workflow_and_clean(sample_multiscene_mp4: Path, tmp_path: Path) -> None:
    runner = CliRunner()

    # 1. info (default YAML)
    r_info = runner.invoke(cli, ["info", str(sample_multiscene_mp4)])
    assert r_info.exit_code == 0
    info_data = yaml.safe_load(r_info.output)
    assert info_data["status"] == "ok"
    assert info_data["command"] == "info"
    assert info_data["budget_hints"]["ffmpeg_available"] is True

    # 2. watch with clip and --json
    r_watch = runner.invoke(
        cli,
        ["watch", str(sample_multiscene_mp4), "--max-mb", "1.0", "--start", "00:01", "--end", "00:06", "--json"],
    )
    assert r_watch.exit_code == 0
    watch_data = json.loads(r_watch.output)
    assert watch_data["status"] == "ok"
    assert Path(watch_data["artifact"]["path"]).is_file()
    assert watch_data["artifact"]["size_mb"] <= 1.0

    # 3. listen (m4a + wav 16kHz)
    r_listen = runner.invoke(
        cli,
        ["listen", str(sample_multiscene_mp4), "--bitrate", "48k", "--start", "0", "--end", "5", "--json"],
    )
    assert r_listen.exit_code == 0
    listen_data = json.loads(r_listen.output)
    assert Path(listen_data["artifact"]["path"]).is_file()

    r_wav = runner.invoke(
        cli,
        ["listen", str(sample_multiscene_mp4), "--format", "wav", "--sample-rate", "16000", "--start", "0", "--end", "3", "--json"],
    )
    assert r_wav.exit_code == 0
    wav_data = json.loads(r_wav.output)
    assert wav_data["artifact"]["format"] == "wav"
    assert wav_data["artifact"]["sample_rate"] == 16000
    assert Path(wav_data["artifact"]["path"]).is_file()

    # 4. frames (flexible grid 4x2 + explicit --out)
    out_dir = tmp_path / "custom_out"
    r_frames = runner.invoke(
        cli,
        ["frames", str(sample_multiscene_mp4), "--grid", "4x2", "--max-sheets", "1", "--out", str(out_dir), "--json"],
    )
    assert r_frames.exit_code == 0
    frames_data = json.loads(r_frames.output)
    assert frames_data["grid"] == "4x2"
    assert Path(frames_data["sheets"][0]["path"]).parent == out_dir.resolve()

    # 5. frames --at repeatable & comma-separated + --fps fixed scan
    r_at = runner.invoke(
        cli,
        ["frames", str(sample_multiscene_mp4), "--at", "00:02,00:07", "--at", "10", "--json"],
    )
    assert r_at.exit_code == 0
    at_data = json.loads(r_at.output)
    assert at_data["mode"] == "single_frame"
    assert len(at_data["frames"]) == 3

    r_fps = runner.invoke(
        cli,
        ["frames", str(sample_multiscene_mp4), "--grid", "3x2", "--max-sheets", "2", "--fps", "0.5", "--json"],
    )
    assert r_fps.exit_code == 0
    fps_data = json.loads(r_fps.output)
    assert fps_data["sampling"]["strategy"] == "fixed_interval"
    assert fps_data["sampling"]["interval_sec"] == pytest.approx(2.0)

    # 6. clean with --target matching url_ / arbitrary canonical_id
    r_clean = runner.invoke(cli, ["clean", "--json"])
    assert r_clean.exit_code == 0
    clean_data = json.loads(r_clean.output)
    assert clean_data["removed_count"] >= 1
    assert clean_data["remaining_count"] == 0


def test_cli_clean_target_matches_url_and_generic_canonical_id(isolated_cache_dir: Path) -> None:
    runner = CliRunner()
    url_dir = isolated_cache_dir / "url_deadbeef1234"
    gen_dir = isolated_cache_dir / "example_abcdef123456"
    url_dir.mkdir(parents=True)
    gen_dir.mkdir(parents=True)
    (url_dir / "a.bin").write_bytes(b"1234")
    (gen_dir / "b.bin").write_bytes(b"5678")

    r1 = runner.invoke(cli, ["clean", "--target", "url_deadbeef1234", "--json"])
    assert r1.exit_code == 0
    assert json.loads(r1.output)["removed_count"] == 1
    assert not url_dir.exists()
    assert gen_dir.exists()

    r2 = runner.invoke(cli, ["clean", "--target", "example_abcdef123456", "--json"])
    assert r2.exit_code == 0
    assert json.loads(r2.output)["removed_count"] == 1
    assert not gen_dir.exists()


def test_cli_structured_error_outputs_never_print_traceback(
    sample_multiscene_mp4: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CliRunner()

    # Invalid local file -> exit code 2 + structured YAML error
    r_missing = runner.invoke(cli, ["info", "./no_such_video_xyz.mp4"])
    assert r_missing.exit_code == int(ExitCode.USAGE)
    assert "Traceback" not in r_missing.output
    err = yaml.safe_load(r_missing.output)
    assert err["status"] == "error"
    assert err["degraded"][0]["code"] == ErrorCode.NOT_FOUND

    # Long video guardrail -> exit code 4 + structured JSON error
    r_guard = runner.invoke(cli, ["watch", str(sample_multiscene_mp4), "--max-duration", "3", "--json"])
    assert r_guard.exit_code == int(ExitCode.RUNTIME_ERROR)
    guard_err = json.loads(r_guard.output)
    assert guard_err["status"] == "error"
    assert guard_err["degraded"][0]["code"] == ErrorCode.LONG_VIDEO_GUARDRAIL

    # Missing ffmpeg on frames -> exit code 3 + install_hint
    missing_tools = MediaTools(ffmpeg_path=None, ffprobe_path=None, ffmpeg_source="missing")
    monkeypatch.setattr("vidprism.pipelines.frames.pipeline.detect_media_tools", lambda *a, **kw: missing_tools)
    r_ff = runner.invoke(cli, ["frames", str(sample_multiscene_mp4), "--no-cache", "--json"])
    assert r_ff.exit_code == int(ExitCode.MISSING_DEPENDENCY)
    ff_err = json.loads(r_ff.output)
    assert ff_err["status"] == "error"
    assert ff_err["degraded"][0]["code"] == ErrorCode.FFMPEG_MISSING
    assert "uv_extra" in ff_err["degraded"][0]["install_hint"]


@pytest.mark.parametrize(
    ("command", "options"),
    [("frames", ("--fps", "2", "--grid", "2x2")), ("listen", ("--format", "wav")), ("watch", ())],
)
def test_cli_subsecond_clip_ranges_cached_separately(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    command: str,
    options: tuple[str, ...],
) -> None:
    """Adjacent half-second --start/--end ranges must never collide across frames, listen, or watch."""
    runner = CliRunner()
    out = tmp_path / command

    def run_clip(start: str, end: str) -> tuple[Path, bool, float]:
        res = runner.invoke(
            cli,
            [command, str(sample_multiscene_mp4), *options, "--start", start, "--end", end, "--out", str(out), "--json"],
        )
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)
        assert data["status"] == "ok"
        if command == "frames":
            return Path(data["sheets"][0]["path"]), data["cached"], data["sheets"][0]["frames"][0]["time_sec"]
        artifact = data["artifact"]
        return Path(artifact["path"]), artifact["cached"], artifact["clip_range"]["start_sec"]

    first = run_clip("1.50", "3.50")
    second = run_clip("2.50", "4.50")
    assert first[0] != second[0]
    assert first[1:] == (False, 1.5)
    assert second[1:] == (False, 2.5)
    assert run_clip("1.50", "3.50") == (first[0], True, 1.5)
    assert run_clip("2.50", "4.50") == (second[0], True, 2.5)



def test_cli_auth_poll_waiting_and_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    from vidprism.auth import service

    replies = iter([{"state": "waiting", "message": "Waiting"}, {"state": "expired", "message": "Expired"}])
    monkeypatch.setattr(service, "poll_bilibili_qr_once", lambda key: next(replies))
    args = ["auth", "login", "--poll", "sample-key", "--json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["status"] == "partial" and data["state"] == "waiting"
    assert data["next_command"] == "vidprism auth login --poll sample-key"
    expired = CliRunner().invoke(cli, args)
    assert expired.exit_code == int(ExitCode.RUNTIME_ERROR)
    detail = json.loads(expired.output)["degraded"][0]
    assert detail["code"] == ErrorCode.AUTH_REQUIRED and "--no-wait" in detail["fallback"]


def test_interactive_login_announces_scan_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from vidprism.auth import service

    replies = iter([{"state": "scanned"}, {"state": "scanned"}, {"state": "success", "cookies": {}}])
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda seconds: None))
    monkeypatch.setattr(service, "poll_bilibili_qr_once", lambda key: next(replies))
    monkeypatch.setattr(service, "finalize_bilibili_login", lambda *a, **kw: {"authenticated": True})
    monkeypatch.setattr("vidprism.cli.auth.start_bilibili_qr_login", lambda: {
        "qrcode_key": "sample-key", "qr_image_path": "test.png", "qr_ascii": "test-qr",
    })
    result = CliRunner().invoke(cli, ["auth", "login", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["authenticated"]
    assert result.stderr.count("QR scanned!") == 1
