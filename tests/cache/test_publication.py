"""Failure handling while publishing files and their v1 index under one lock."""

from __future__ import annotations

from pathlib import Path

import pytest

from vidprism import cache
from vidprism.cache import files, index
from vidprism.errors import VidprismError


def _item(stage: Path, key: str, *values: bytes) -> cache.ArtifactPublishItem:
    stage.mkdir(exist_ok=True)
    paths = []
    for i, value in enumerate(values, 1):
        file = stage / f"{key}_{i}.png"
        file.write_bytes(value)
        paths.append(file)
    return cache.ArtifactPublishItem(
        canonical_id="local_sample",
        command="sheets",
        params={"key": key},
        staged_files=paths,
        preferred_prefix=key,
        reuse_existing=False,
    )


def _contents(folder: Path) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes() for path in folder.iterdir() if path.name != cache.ARTIFACT_LOCK_FILENAME
    }


@pytest.mark.parametrize("failure", ["move", "payload", "index"])
def test_failed_batch_restores_existing_and_removes_new_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    stage, out = tmp_path / "stage", tmp_path / "out"
    cache.publish_artifact_batch(out, [_item(stage, "old", b"old1", b"old2")])
    (out / "unrelated.txt").write_bytes(b"keep")
    before = _contents(out)
    new = _item(stage, "new", b"first")
    overwrite = _item(stage, "old", b"new1", b"new2")

    if failure == "move":
        overwrite.staged_files[-1].unlink()
    elif failure == "payload":

        def fail_payload(paths: list[Path]) -> dict:
            assert paths[0].read_bytes() == b"new1"
            raise ValueError("metadata failed")

        overwrite.payload_builder = fail_payload
    else:
        monkeypatch.setattr(index, "save_index", lambda *a: "index write failed")

    with pytest.raises((OSError, ValueError, VidprismError)):
        cache.publish_artifact_batch(out, [new, overwrite])
    assert _contents(out) == before
    assert cache.lookup_artifact_cache(
        out, canonical_id="local_sample", command="sheets", params={"key": "old"}
    )


def test_successful_overwrite_without_hardlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage, out = tmp_path / "stage", tmp_path / "out"
    cache.publish_artifact_batch(out, [_item(stage, "a", b"old")])
    before = set(_contents(out))

    def no_links(*args, **kwargs):
        raise OSError("links unsupported")

    monkeypatch.setattr(files.os, "link", no_links)
    saved, warnings = cache.publish_artifact_batch(out, [_item(stage, "a", b"new")])
    assert not warnings and saved[0].paths[0].read_bytes() == b"new"
    assert set(_contents(out)) == before


def test_failed_replace_without_hardlinks_cleans_backup_and_preserves_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage, out = tmp_path / "stage", tmp_path / "out"
    cache.publish_artifact_batch(out, [_item(stage, "a", b"old")])
    before = _contents(out)
    target = out / "a_01.png"

    def no_links(*args, **kwargs):
        raise OSError("links unsupported")

    real_replace = files.replace_with_retry

    def locked_target(src: Path, dst: Path, **kwargs) -> None:
        if dst == target:
            raise PermissionError("target locked")
        real_replace(src, dst, **kwargs)

    monkeypatch.setattr(files.os, "link", no_links)
    monkeypatch.setattr(files, "replace_with_retry", locked_target)
    with pytest.raises(PermissionError, match="target locked"):
        cache.publish_artifact_batch(out, [_item(stage, "a", b"new")])
    assert _contents(out) == before
    assert not list(out.glob(".vidprism_backup.*"))
