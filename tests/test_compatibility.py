"""Public entry points and on-disk formats shared with vidprism 0.3.2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from vidprism import auth, cache
from vidprism.cli import cli, main
from vidprism.media_tools import MediaTools
from vidprism.models import CookieConfig, SourceInfo, TargetSpec
from vidprism.pipelines.frames import run_frames


def test_public_commands_and_imports() -> None:
    assert callable(main)
    assert callable(auth.import_cookies_from_file)
    assert callable(auth.start_bilibili_qr_login)
    assert callable(cache.publish_artifact_batch)
    assert set(cli.commands) == {"info", "watch", "listen", "frames", "auth", "clean"}
    runner = CliRunner()
    for name in cli.commands:
        result = runner.invoke(cli, [name, "--help"])
        assert result.exit_code == 0, result.output
        assert "--help" in result.output
    for name in ("status", "login", "import", "sync-bili", "logout"):
        result = runner.invoke(cli, ["auth", name, "--help"])
        assert result.exit_code == 0, result.output
        assert "--json" in result.output


def test_legacy_frame_cache_hit_without_decoder(tmp_path: Path) -> None:
    # Independent v1 fixture catches changes to key generation and ownership.
    key = "9e3808d4a799daf42c0a555012eb62e3"
    params = {"at_ms": 1250, "img_format": "png"}
    source = SourceInfo(input="sample.mp4", kind="local", canonical_id="local_sample")
    assert cache.build_artifact_cache_key(source.canonical_id, "frames_at", params) == key
    name = "frame_00-00-01_250.png"
    path = tmp_path / name
    path.write_bytes(b"legacy")
    frame = {
        "time_sec": 1.25,
        "time_hms": "00:01",
        "path": "old/" + name,
        "width": 10,
        "height": 10,
        "size_mb": 0.0,
    }
    entry = {
        "schema_version": 1,
        "canonical_id": source.canonical_id,
        "command": "frames_at",
        "params": params,
        "files": [name],
        "file_sizes": {name: 6},
        "payload": {"frame": frame},
        "warnings": ["cached warning"],
    }
    owner = {"schema_version": 1, "canonical_id": source.canonical_id, "cache_key": key}
    index = {"index_version": 1, "entries": {key: entry}, "file_owners": {name: owner}}
    index_path = tmp_path / ".vidprism_cache.json"
    index_path.write_text(json.dumps(index), encoding="utf-8")
    result = run_frames(
        TargetSpec(source),
        cookies=CookieConfig(),
        tools=MediaTools(None, None, "missing"),
        out_dir=tmp_path,
        at_timestamps=[1.25, 1.25],
        img_format="png",
    )
    assert result == {
        "command": "frames",
        "status": "ok",
        "source": source.to_dict(),
        "mode": "single_frame",
        "cached": True,
        "frames": [{**frame, "path": str(path)}] * 2,
        "warnings": ["cached warning"],
        "degraded": [],
    }
    assert json.loads(index_path.read_text(encoding="utf-8")) == index


@pytest.mark.parametrize(("flag", "first", "second"), [("--frame", "48", "12"), ("--at", "20", "1.25")])
def test_single_frame_mixed_hits_match_cold_and_warm_results(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    flag: str,
    first: str,
    second: str,
) -> None:
    def extract(out: str, values: str) -> dict:
        result = CliRunner().invoke(
            cli,
            [
                "frames",
                str(sample_multiscene_mp4),
                flag,
                values,
                "--out",
                str(tmp_path / out),
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    values = f"{first},{second},{first}"
    extract("shared", first)
    mixed = extract("shared", values)
    warm = extract("shared", values)
    cold = extract("fresh", values)
    assert not mixed["cached"] and not cold["cached"] and warm["cached"]
    assert warm == {**mixed, "cached": True}
    assert mixed["frames"][0] == mixed["frames"][2] != mixed["frames"][1]
    for data in (cold, mixed):
        for frame in data["frames"]:
            frame["path"] = Path(frame["path"]).name
    assert mixed == cold
    if flag == "--at":
        assert len(mixed["warnings"]) == 1 and "clamped" in mixed["warnings"][0]


def test_repeated_frame_selectors_keep_order_and_ignore_empty_fields(sample_multiscene_mp4: Path) -> None:
    result = CliRunner().invoke(
        cli,
        ["frames", str(sample_multiscene_mp4), "--frame", " 4, ,2,", "--frame", "4,0", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert [frame["frame_index"] for frame in json.loads(result.output)["frames"]] == [4, 2, 4, 0]


@pytest.mark.parametrize(("flag", "value"), [("--frame", " , "), ("--at", ""), ("--at", " , ")])
def test_empty_only_frame_selectors_raise_invalid_argument(
    sample_multiscene_mp4: Path,
    flag: str,
    value: str,
) -> None:
    result = CliRunner().invoke(
        cli,
        ["frames", str(sample_multiscene_mp4), flag, value, "--json"],
    )
    assert result.exit_code == 2, result.output
    data = json.loads(result.output)
    assert data["status"] == "error"
    assert data["degraded"][0]["code"] == "INVALID_ARGUMENT"
