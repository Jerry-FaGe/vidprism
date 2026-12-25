"""Index ownership, file size checks, write failures and batch I/O."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from vidprism import cache
from vidprism.cache import index as cache_index

from .helpers import _file_of, _invoke, _is_cached


def test_index_disagrees_with_file_owner_misses_and_regenerates(
    sample_multiscene_mp4: Path,
    sample_static_mp4: Path,
    tmp_path: Path,
) -> None:
    folder = tmp_path / "shared"
    opts = ("--at", "1", "--format", "png")
    a = _invoke(sample_multiscene_mp4, "frames", *opts, out=folder)
    b = _invoke(sample_static_mp4, "frames", *opts, out=folder)
    expected_a = _file_of(a).read_bytes()
    assert expected_a != _file_of(b).read_bytes()

    index_file = folder / cache.ARTIFACT_INDEX_FILENAME
    data = json.loads(index_file.read_text(encoding="utf-8"))
    key_a = data["file_owners"][_file_of(a).name]["cache_key"]
    key_b = data["file_owners"][_file_of(b).name]["cache_key"]
    assert key_a != key_b

    # Corrupt A's entry so it points at B's file while B still owns that file.
    data["entries"][key_a]["files"] = [_file_of(b).name]
    data["entries"][key_a]["file_sizes"] = {_file_of(b).name: _file_of(b).stat().st_size}
    data["entries"][key_a]["payload"]["frame"]["path"] = str(_file_of(b))
    index_file.write_text(json.dumps(data), encoding="utf-8")

    retry = _invoke(sample_multiscene_mp4, "frames", *opts, out=folder)
    assert not _is_cached(retry)
    assert _file_of(retry).read_bytes() == expected_a


def test_truncated_cached_image_is_not_served(sample_multiscene_mp4: Path) -> None:
    cold = _invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png")
    img_path = _file_of(cold)
    img_path.write_bytes(img_path.read_bytes()[:16])

    warm = _invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png")
    assert not _is_cached(warm)
    with Image.open(_file_of(warm)) as im:
        im.load()


def test_cache_index_save_failure_emits_warning(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cache_index,
        "save_index",
        lambda output_dir, index: "Failed to persist cache index (.vidprism_cache.json): simulated error",
    )
    res = _invoke(sample_multiscene_mp4, "frames", "--at", "1", "--format", "png", out=tmp_path / "ro")
    assert any("Failed to persist cache index" in w for w in res["warnings"])


def test_batch_frame_index_uses_constant_index_io(
    sample_multiscene_mp4: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = {"load": 0, "save": 0}
    orig_load = cache_index.load_index
    orig_save = cache_index.save_index

    def counted_load(output_dir: Path) -> dict[str, Any]:
        counts["load"] += 1
        return orig_load(output_dir)

    def counted_save(output_dir: Path, index: dict[str, Any]) -> str | None:
        counts["save"] += 1
        return orig_save(output_dir, index)

    monkeypatch.setattr(cache_index, "load_index", counted_load)
    monkeypatch.setattr(cache_index, "save_index", counted_save)

    batch_arg = ",".join(str(i) for i in range(40))
    out_dir = tmp_path / "batch40"
    cold = _invoke(sample_multiscene_mp4, "frames", "--frame", batch_arg, out=out_dir)
    assert not _is_cached(cold) and len(cold["frames"]) == 40
    assert counts["load"] <= 2 and counts["save"] == 1

    counts["load"] = 0
    counts["save"] = 0
    warm = _invoke(sample_multiscene_mp4, "frames", "--frame", batch_arg, out=out_dir)
    assert _is_cached(warm) and len(warm["frames"]) == 40
    assert counts["load"] == 1 and counts["save"] == 0
