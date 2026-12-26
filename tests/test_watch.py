"""Unit tests for Shelf 1 (`watch`): fast-path, size-capped transcoding, clipping, cache, and guardrails."""

from __future__ import annotations

from pathlib import Path

import pytest

from vidprism.cache import get_video_cache_dir
from vidprism.cookies import CookieConfig
from vidprism.errors import ErrorCode, ExitCode, VidprismError
from vidprism.media_tools import MediaTools, detect_media_tools, run_ffmpeg
from vidprism.models import ClipRange
from vidprism.pipelines.watch import run_watch
from vidprism.target import resolve_target


def test_watch_rejects_muted_cached_source_and_requires_audio(
    sample_multiscene_mp4: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = detect_media_tools()
    spec = resolve_target("BV1MUTEDTEST")
    cache_dir = get_video_cache_dir(spec.source.canonical_id, create=True)
    source_dir = cache_dir / "source"
    source_dir.mkdir(parents=True, exist_ok=True)

    # Create a real video-only (no audio) MP4 pretending to be a poisoned `video_h720.mp4`.
    poisoned = source_dir / "video_h720.mp4"
    run_ffmpeg(
        ["-y", "-i", str(sample_multiscene_mp4), "-an", "-c:v", "copy", str(poisoned)],
        tools,
        command="test",
        reason="create muted test mp4",
    )

    download_called = False

    def fake_download(url, dest_dir, *, pre_download_check=None, **kwargs):
        nonlocal download_called
        download_called = True
        if pre_download_check:
            pre_download_check(
                {
                    "duration": 12.0,
                    "formats": [
                        {"vcodec": "avc1", "acodec": "none"},
                        {"vcodec": "none", "acodec": "mp4a"},
                    ],
                }
            )
        # Return proper muxed file with audio
        good = dest_dir / "video_h720.mp4"
        good.write_bytes(sample_multiscene_mp4.read_bytes())
        return good, False

    monkeypatch.setattr("vidprism.pipelines.watch.download_remote_media", fake_download)
    res = run_watch(spec, cookies=CookieConfig(), max_mb=80.0)
    assert download_called is True
    assert res["artifact"]["audio_codec"] == "aac"

    # Also ensure that if a download itself yields a muted file while remote has audio, watch fails cleanly!
    def fake_bad_download(url, dest_dir, *, pre_download_check=None, **kwargs):
        if pre_download_check:
            pre_download_check(
                {"duration": 12.0, "formats": [{"vcodec": "avc1", "acodec": "mp4a"}]}
            )
        bad = dest_dir / "video_h720.mp4"
        run_ffmpeg(
            ["-y", "-i", str(sample_multiscene_mp4), "-an", "-c:v", "copy", str(bad)],
            tools,
            command="test",
            reason="create muted download mp4",
        )
        return bad, False

    monkeypatch.setattr("vidprism.pipelines.watch.download_remote_media", fake_bad_download)
    with pytest.raises(VidprismError) as exc_info:
        run_watch(spec, cookies=CookieConfig(), max_mb=80.0, no_cache=True)
    assert exc_info.value.code == ErrorCode.DOWNLOAD_FAILED


def test_watch_local_fast_path_and_cache_reuse(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res1 = run_watch(spec, cookies=CookieConfig(), max_mb=80.0, max_height=720)
    assert res1["status"] == "ok"
    art1 = res1["artifact"]
    assert Path(art1["path"]).is_file()
    assert art1["size_mb"] <= 80.0
    assert art1["transcoded"] is False
    assert art1["cached"] is False

    # Second identical call hits cache immediately
    res2 = run_watch(spec, cookies=CookieConfig(), max_mb=80.0, max_height=720)
    assert res2["artifact"]["cached"] is True
    assert res2["artifact"]["path"] == art1["path"]


def test_watch_local_clip_and_size_cap_transcode(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    res = run_watch(
        spec,
        cookies=CookieConfig(),
        max_mb=0.5,
        max_height=240,
        clip_range=ClipRange(start_sec=3.0, end_sec=8.0),
    )
    assert res["status"] == "ok"
    art = res["artifact"]
    assert art["transcoded"] is True
    assert art["size_mb"] <= 0.5
    assert art["duration_sec"] == pytest.approx(5.0, abs=0.8)
    assert art["resolution"] is not None and art["resolution"].endswith("x240")
    assert art["clip_range"]["label"] == "00:03-00:08"


def test_watch_long_video_guardrail_and_override(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))

    # Set max_duration_sec=5 on a 12s video -> guardrail should refuse!
    with pytest.raises(VidprismError) as exc_info:
        run_watch(spec, cookies=CookieConfig(), max_duration_sec=5.0, allow_long=False)
    assert exc_info.value.code == ErrorCode.LONG_VIDEO_GUARDRAIL
    assert exc_info.value.exit_code == ExitCode.RUNTIME_ERROR

    # Passing --allow-long succeeds
    res = run_watch(spec, cookies=CookieConfig(), max_duration_sec=5.0, allow_long=True)
    assert res["status"] == "ok"


def test_watch_missing_ffmpeg_degradation_on_clip(sample_multiscene_mp4: Path) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    missing_tools = MediaTools(ffmpeg_path=None, ffprobe_path=None, ffmpeg_source="missing")

    # Fast-path local compliant MP4 without trim works even without ffmpeg!
    fast_res = run_watch(spec, cookies=CookieConfig(), tools=missing_tools, max_mb=80.0, no_cache=True)
    assert fast_res["status"] == "ok"
    assert Path(fast_res["artifact"]["path"]).is_file()

    # Clipping requires ffmpeg -> returns structured FFMPEG_MISSING
    with pytest.raises(VidprismError) as exc_info:
        run_watch(
            spec,
            cookies=CookieConfig(),
            tools=missing_tools,
            clip_range=ClipRange(start_sec=1.0, end_sec=4.0),
            no_cache=True,
        )
    assert exc_info.value.code == ErrorCode.FFMPEG_MISSING
    assert exc_info.value.exit_code == ExitCode.MISSING_DEPENDENCY


def test_watch_duration_guardrail_consistent_across_cold_warm_nocache(
    sample_multiscene_mp4: Path,
) -> None:
    spec = resolve_target(str(sample_multiscene_mp4))
    clip = ClipRange(start_sec=1.0, end_sec=2.03)
    cold = run_watch(spec, cookies=CookieConfig(), clip_range=clip, max_duration_sec=1.03)
    warm = run_watch(spec, cookies=CookieConfig(), clip_range=clip, max_duration_sec=1.03)
    fresh = run_watch(spec, cookies=CookieConfig(), clip_range=clip, max_duration_sec=1.03, no_cache=True)
    assert cold["status"] == warm["status"] == fresh["status"] == "ok"
    assert cold["artifact"]["cached"] is False
    assert warm["artifact"]["cached"] is True
    assert cold["artifact"]["transcoded"] is True
    assert warm["artifact"]["transcoded"] is True


def test_watch_budget_precision_matches_encoder_strategy(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    from vidprism.media_tools import probe_media

    spec = resolve_target(str(sample_multiscene_mp4))
    clip = ClipRange(start_sec=0.0, end_sec=3.0)
    run_watch(spec, cookies=CookieConfig(), clip_range=clip, max_mb=9.9999)
    warm = run_watch(spec, cookies=CookieConfig(), clip_range=clip, max_mb=10.0)
    fresh = run_watch(
        spec,
        cookies=CookieConfig(),
        clip_range=clip,
        max_mb=10.0,
        no_cache=True,
        out_dir=tmp_path / "fresh",
    )
    tools = detect_media_tools()
    ch_warm = probe_media(Path(warm["artifact"]["path"]), tools=tools).audio_channels
    ch_fresh = probe_media(Path(fresh["artifact"]["path"]), tools=tools).audio_channels
    assert ch_warm is not None and ch_warm == ch_fresh == 2


def test_watch_remote_already_trimmed_uses_clip_duration_for_guardrail(
    sample_multiscene_mp4: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_spec = resolve_target(str(sample_multiscene_mp4))
    cut = run_watch(local_spec, cookies=CookieConfig(), clip_range=ClipRange(1.0, 3.0))
    cut_path = Path(cut["artifact"]["path"])

    def fake_download(url: str, dest_dir: Path, *, pre_download_check=None, **kwargs):
        assert pre_download_check is not None
        pre_download_check({"duration": 12.0, "formats": [{"acodec": "aac", "vcodec": "h264"}]})
        return cut_path, True

    monkeypatch.setattr("vidprism.pipelines.watch.download_remote_media", fake_download)
    remote_spec = resolve_target("https://example.invalid/trimmed_test.mp4")
    res = run_watch(
        remote_spec,
        cookies=CookieConfig(),
        clip_range=ClipRange(1.0, 3.0),
        max_duration_sec=5.0,
    )
    assert res["status"] == "ok"
    assert res["artifact"]["duration_sec"] < 5.0


def test_watch_near_eof_clip_never_publishes_videoless_mp4(sample_multiscene_mp4: Path) -> None:
    from vidprism.media_tools import probe_media

    spec = resolve_target(str(sample_multiscene_mp4))
    try:
        res = run_watch(spec, cookies=CookieConfig(), clip_range=ClipRange(11.99, 12.01))
    except VidprismError as exc:
        assert exc.code in {ErrorCode.INVALID_ARGUMENT, ErrorCode.TRANSCODE_FAILED}
    else:
        assert probe_media(Path(res["artifact"]["path"])).has_video is True


def test_watch_rejected_silent_cache_replaced_by_new_audio_stream(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vidprism.media_tools import probe_media

    tools = detect_media_tools()
    muted = tmp_path / "muted.mp4"
    run_ffmpeg(["-y", "-i", str(sample_multiscene_mp4), "-an", "-c:v", "copy", str(muted)], tools)
    calls: list[str] = []

    def fake_download(url: str, dest_dir: Path, *, pre_download_check=None, **kw):
        has_aac = bool(calls)
        calls.append("aac" if has_aac else "none")
        assert pre_download_check is not None
        pre_download_check({"duration": 12.0, "formats": [{"vcodec": "h264", "acodec": calls[-1]}]})
        dest_dir.mkdir(parents=True, exist_ok=True)
        p = dest_dir / "video_h720.mp4"
        p.write_bytes((sample_multiscene_mp4 if has_aac else muted).read_bytes())
        return p, False

    monkeypatch.setattr("vidprism.pipelines.watch.download_remote_media", fake_download)
    out_dir = tmp_path / "shared_out"
    spec = resolve_target("https://example.invalid/updated_audio.mp4")

    first = run_watch(spec, cookies=CookieConfig(), out_dir=out_dir)["artifact"]
    assert probe_media(Path(first["path"]), tools=tools).has_audio is False

    # Switch internal cache so silent marker is absent and remote now offers AAC audio.
    monkeypatch.setenv("VIDPRISM_CACHE_DIR", str(tmp_path / "fresh_internal"))
    second = run_watch(spec, cookies=CookieConfig(), out_dir=out_dir)["artifact"]
    assert calls == ["none", "aac"]
    assert second["cached"] is False
    assert probe_media(Path(second["path"]), tools=tools).has_audio is True


def test_watch_oversize_soft_budget_reuses_cache_without_reencoding(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vidprism.pipelines import watch as watch_mod

    tools = detect_media_tools()
    long_video = tmp_path / "loop32s.mp4"
    run_ffmpeg(["-y", "-stream_loop", "2", "-i", str(sample_multiscene_mp4), "-c", "copy", str(long_video)], tools)

    transcode_calls = 0
    orig_transcode = watch_mod._transcode_size_capped

    def counted_transcode(*args, **kwargs):
        nonlocal transcode_calls
        transcode_calls += 1
        return orig_transcode(*args, **kwargs)

    monkeypatch.setattr(watch_mod, "_transcode_size_capped", counted_transcode)
    spec = resolve_target(str(long_video))
    clip = ClipRange(0.0, 32.0)

    first = run_watch(spec, cookies=CookieConfig(), max_mb=0.12, clip_range=clip)
    assert first["artifact"]["cached"] is False
    assert first["warnings"]
    assert transcode_calls == 1

    second = run_watch(spec, cookies=CookieConfig(), max_mb=0.12, clip_range=clip)
    assert second["artifact"]["cached"] is True
    assert second["warnings"]
    assert transcode_calls == 1


def test_watch_silent_video_near_eof_never_publishes_zero_stream_mp4(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
) -> None:
    tools = detect_media_tools()
    ffmpeg_only = MediaTools(ffmpeg_path=tools.ffmpeg_path, ffprobe_path=None, ffmpeg_source=tools.ffmpeg_source)
    silent = tmp_path / "silent.mp4"
    run_ffmpeg(["-y", "-i", str(sample_multiscene_mp4), "-an", "-c:v", "copy", str(silent)], tools)

    spec = resolve_target(str(silent))
    out_dir = tmp_path / "out_silent"
    with pytest.raises(VidprismError) as exc_info:
        run_watch(
            spec,
            cookies=CookieConfig(),
            tools=ffmpeg_only,
            out_dir=out_dir,
            clip_range=ClipRange(11.99, 12.01),
        )
    assert exc_info.value.code == ErrorCode.TRANSCODE_FAILED
    assert not (out_dir / ".vidprism_cache.json").exists()
