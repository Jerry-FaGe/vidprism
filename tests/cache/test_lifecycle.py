"""Cache age filtering, cleanup failures and concurrent removal."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from vidprism.cache import (
    CACHE_SCHEMA_VERSION,
    clean_cache,
    get_video_cache_dir,
    list_cache_entries,
    touch_cache_meta,
)
from vidprism.models import SourceInfo


def test_cache_lifecycle_and_clean_filters(isolated_cache_dir: Path) -> None:
    src_old = SourceInfo(input="BV1OLD000001", kind="bilibili", canonical_id="bili_BV1OLD000001")
    src_new = SourceInfo(input="BV1NEW000002", kind="bilibili", canonical_id="bili_BV1NEW000002")

    d_old = get_video_cache_dir(src_old.canonical_id)
    d_new = get_video_cache_dir(src_new.canonical_id)
    (d_old / "watch.mp4").write_bytes(b"x" * 2048)
    (d_new / "watch.mp4").write_bytes(b"y" * 4096)

    touch_cache_meta(d_old, src_old)
    touch_cache_meta(d_new, src_new)

    # Backdate old entry to 10 days ago and verify schema version is recorded
    meta_path = d_old / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["cache_schema_version"] == CACHE_SCHEMA_VERSION
    meta["last_used_at"] = time.time() - 10 * 86400
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    entries = list_cache_entries(isolated_cache_dir)
    assert len(entries) == 2

    # Dry run older-than 5 days should only match old entry without deleting
    dry = clean_cache(cache_root=isolated_cache_dir, older_than_days=5, dry_run=True)
    assert dry["removed_count"] == 1
    assert dry["remaining_count"] == 1
    assert d_old.exists()

    # Actual older-than 5 days removes only old entry
    res = clean_cache(cache_root=isolated_cache_dir, older_than_days=5, dry_run=False)
    assert res["removed_count"] == 1
    assert not d_old.exists()
    assert d_new.exists()

    # Clean remaining all
    res_all = clean_cache(cache_root=isolated_cache_dir, dry_run=False)
    assert res_all["removed_count"] == 1
    assert res_all["remaining_count"] == 0
    assert not d_new.exists()


@pytest.mark.parametrize("mixed", [False, True])
def test_clean_reports_locked_entries_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    isolated_cache_dir: Path,
    mixed: bool,
) -> None:
    from click.testing import CliRunner

    from vidprism.cache import lifecycle
    from vidprism.cli import cli

    locked = get_video_cache_dir("local_busy")
    (locked / "keep.bin").write_bytes(bytes(1024 * 1024))
    (locked / "removed.bin").write_bytes(bytes(1024 * 1024))
    if mixed:
        (get_video_cache_dir("local_ready") / "other.bin").write_bytes(bytes(1024 * 1024))
    remove = lifecycle.shutil.rmtree

    def fail_busy(path: Path, *args, **kwargs) -> None:
        if path == locked:
            (locked / "removed.bin").unlink()
            if not kwargs.get("ignore_errors"):
                raise PermissionError("file in use")
            return
        remove(path, *args, **kwargs)

    monkeypatch.setattr(lifecycle.shutil, "rmtree", fail_busy)
    preview = clean_cache(dry_run=True)
    assert preview["removed_count"] == 1 + int(mixed)
    assert (locked / "removed.bin").exists()
    result = CliRunner().invoke(cli, ["clean", "--json"])
    data = json.loads(result.output)
    assert data["status"] == ("partial" if mixed else "error")
    assert result.exit_code == (0 if mixed else 4)
    assert data["failed_count"] == 1 and data["remaining_count"] == 1
    assert data["removed_count"] == int(mixed)
    assert data["remaining_mb"] == 1 and data["freed_mb"] == 1 + int(mixed)
    assert data["entries"][0]["action"] == "failed"
    assert data["degraded"][0]["code"] == "CACHE_CLEAN_FAILED"
    assert "file in use" in data["entries"][0]["error"]
    assert (locked / "keep.bin").exists()
    assert not (isolated_cache_dir / "local_ready").exists()


@pytest.mark.parametrize(
    "meta",
    [b"[]", b"\xff", b'{"last_used_at": true}', b'{"last_used_at": Infinity}'],
)
def test_unreadable_metadata_falls_back_to_disk_timestamp(meta: bytes) -> None:
    folder = get_video_cache_dir("local_damaged")
    (folder / "meta.json").write_bytes(meta)
    assert clean_cache(older_than_days=7)["remaining_count"] == 1
    assert clean_cache()["removed_count"] == 1


def test_concurrent_clean_does_not_count_already_removed_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    from vidprism.cache import lifecycle

    get_video_cache_dir("local_gone")
    delete = lifecycle.shutil.rmtree

    def race(path: Path) -> None:
        delete(path)  # A different process finished first.
        delete(path)

    monkeypatch.setattr(lifecycle.shutil, "rmtree", race)
    report = clean_cache()
    assert report["failed_count"] == report["removed_count"] == report["remaining_count"] == 0
    assert not report["entries"]
