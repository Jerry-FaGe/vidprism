"""Ownership of user files and same-language subtitles in shared directories."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from vidprism.cli import cli
from vidprism.pipelines import info

from .helpers import _file_of, _invoke


def test_info_out_preserves_project_meta_and_isolates_same_language_subtitles(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    meta = project / "meta.json"
    original = b'{"project": "rough cut"}'
    meta.write_bytes(original)
    _invoke(sample_multiscene_mp4, "info", out=project)
    assert meta.read_bytes() == original

    def fake_extract(url: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "raw": {"duration": 5, "subtitles": {"zh": [{"ext": "vtt", "url": url}]}},
            "parts": None,
            "danmaku_url": None,
        }

    monkeypatch.setattr(info, "extract_remote_info", fake_extract)
    monkeypatch.setattr(
        info,
        "fetch_subtitle_text_from_tracks",
        lambda tracks: tracks[0]["url"].split("/")[-1],
    )
    shared = tmp_path / "subtitles"
    runner = CliRunner()
    ra = runner.invoke(
        cli, ["info", "https://example.invalid/A", "--out", str(shared), "--anonymous", "--json"]
    )
    rb = runner.invoke(
        cli, ["info", "https://example.invalid/B", "--out", str(shared), "--anonymous", "--json"]
    )
    assert ra.exit_code == 0 and rb.exit_code == 0
    ja = json.loads(ra.output)
    jb = json.loads(rb.output)
    pa = Path(ja["subtitles"]["saved_path"])
    pb = Path(jb["subtitles"]["saved_path"])
    assert pa != pb
    assert (pa.read_text(encoding="utf-8"), pb.read_text(encoding="utf-8")) == ("A", "B")


@pytest.mark.parametrize("kind", ["at", "sheet", "listen", "watch"])
@pytest.mark.parametrize("named_like_source", [False, True])
def test_external_destination_named_like_canonical_id_never_overwrites_unowned_files(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    kind: str,
    named_like_source: bool,
) -> None:
    from vidprism.target import resolve_target

    cmd, opts = {
        "at": ("frames", ("--at", "1", "--format", "png")),
        "sheet": (
            "frames",
            ("--grid", "5x2", "--tile-width", "160", "--max-sheets", "1", "--frame-range", "0:9"),
        ),
        "listen": ("listen", ("--format", "wav")),
        "watch": ("watch", ()),
    }[kind]
    ref_path = _file_of(_invoke(sample_multiscene_mp4, cmd, *opts, out=tmp_path / "ref"))
    cid = resolve_target(str(sample_multiscene_mp4)).source.canonical_id
    folder = tmp_path / "ext" / (cid if named_like_source else "ordinary")
    folder.mkdir(parents=True)
    sentinel_file = folder / ref_path.name
    sentinel_bytes = b"pre-existing unowned user file"
    sentinel_file.write_bytes(sentinel_bytes)

    saved_path = _file_of(_invoke(sample_multiscene_mp4, cmd, *opts, out=folder))
    assert sentinel_file.read_bytes() == sentinel_bytes
    assert saved_path != sentinel_file and saved_path.is_file()
