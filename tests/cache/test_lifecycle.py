"""Cache lifecycle checks."""

from __future__ import annotations

import json
import time
from pathlib import Path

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
