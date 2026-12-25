"""FFmpeg availability and bounded decoding for dense frame requests."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from vidprism.cookies import CookieConfig
from vidprism.errors import ErrorCode, ExitCode, VidprismError
from vidprism.media_tools import MediaTools
from vidprism.models import ClipRange
from vidprism.pipelines.frames import (
    FrameRange,
    run_frames,
)
from vidprism.target import resolve_target


def test_frames_missing_ffmpeg_degrades(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    missing = MediaTools(ffmpeg_path=None, ffprobe_path=None, ffmpeg_source="missing")
    with pytest.raises(VidprismError) as exc_info:
        run_frames(spec, cookies=CookieConfig(), tools=missing, no_cache=True)
    assert exc_info.value.code == ErrorCode.FFMPEG_MISSING
    assert exc_info.value.exit_code == ExitCode.MISSING_DEPENDENCY


@pytest.mark.parametrize("rate", [24, 30, 60])
def test_frames_same_rate_dense_sampling_preserves_all_ten_frames(rate: int, tmp_path: Path) -> None:
    from vidprism.media_tools import detect_media_tools, run_ffmpeg

    tools = detect_media_tools()
    if not tools.ffmpeg_available:
        pytest.skip("Requires FFmpeg")
    src = tmp_path / f"ramp_{rate}.mp4"
    ramp = f"nullsrc=s=192x144:r={rate}:d=2,geq=lum='32+mod(N,30)*7':cb=128:cr=128"
    run_ffmpeg(
        [
            "-y",
            "-f",
            "lavfi",
            "-i",
            ramp,
            "-an",
            "-c:v",
            "libx264",
            "-qp",
            "0",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        tools,
    )
    spec = resolve_target(str(src))
    exact = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / f"exact_{rate}",
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        frame_range=FrameRange(0, 9),
    )
    timed = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / f"timed_{rate}",
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        fps=float(rate),
        clip_range=ClipRange(start_sec=0.0, end_sec=round(10 / rate, 3)),
    )

    def _tile_centers(res: dict[str, object]) -> list[int]:
        sheets = res["sheets"]
        assert isinstance(sheets, list)
        with Image.open(sheets[0]["path"]) as sheet:
            return [int(sheet.getpixel((102 + 198 * (i % 5), 118 + 150 * (i // 5)))[0]) for i in range(10)]

    ref = _tile_centers(exact)
    assert len(set(ref)) == 10
    assert _tile_centers(timed) == pytest.approx(ref, abs=2)


@pytest.mark.parametrize("start", [0.0, 3.5])
def test_frames_dense_decode_stops_near_requested_window(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start: float,
) -> None:
    import re

    from vidprism.media_tools import run_ffmpeg as real_run_ffmpeg
    from vidprism.pipelines.frames import extraction

    timeline: list[float] = []

    def _observe(args: list[str], *pos: object, **kw: object) -> object:
        copied = list(args)
        if kw.get("reason") == "dense single-pass frame extraction":
            vf_idx = copied.index("-vf") + 1
            copied[vf_idx] = "showinfo@upstream=checksum=0," + copied[vf_idx]
        proc = real_run_ffmpeg(copied, *pos, **kw)  # type: ignore[arg-type]
        timeline.extend(
            float(t) for t in re.findall(r"showinfo@upstream.*?pts_time:\s*([0-9.]+)", proc.stderr or "")
        )
        proc.stderr = "\n".join(
            line for line in (proc.stderr or "").splitlines() if "showinfo@upstream" not in line
        )
        return proc

    monkeypatch.setattr(extraction, "run_ffmpeg", _observe)
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_frames(
        spec,
        cookies=CookieConfig(),
        out_dir=tmp_path / f"win_{start}",
        grid="5x2",
        tile_width=192,
        max_sheets=1,
        img_format="png",
        fps=10.0,
        clip_range=ClipRange(start_sec=start, end_sec=start + 1.0),
    )
    assert res["sampling"]["frames_selected"] == 10
    assert timeline and timeline[-1] <= start + 2.0
