"""Public cache APIs shared by the CLI, media pipelines and providers."""

from __future__ import annotations

from .artifacts import (
    ArtifactPublishItem,
    PublishedArtifact,
    lookup_artifact_cache,
    lookup_artifact_cache_batch,
    publish_artifact_batch,
    store_artifact_cache,
)
from .index import ARTIFACT_INDEX_FILENAME
from .keys import CACHE_SCHEMA_VERSION, build_artifact_cache_key, clip_cache_tag
from .lifecycle import META_FILENAME, CacheEntry, clean_cache, list_cache_entries, touch_cache_meta
from .locking import ARTIFACT_LOCK_FILENAME, artifact_index_lock
from .naming import allocate_artifact_path, allocate_artifact_prefix
from .paths import (
    ENV_CACHE_DIR_VAR,
    find_cached_source,
    get_cache_root,
    get_video_cache_dir,
    is_intermediate_download_file,
    resolve_output_dir,
)

__all__ = [
    "ARTIFACT_INDEX_FILENAME",
    "ARTIFACT_LOCK_FILENAME",
    "ArtifactPublishItem",
    "CACHE_SCHEMA_VERSION",
    "CacheEntry",
    "ENV_CACHE_DIR_VAR",
    "META_FILENAME",
    "PublishedArtifact",
    "allocate_artifact_path",
    "allocate_artifact_prefix",
    "artifact_index_lock",
    "build_artifact_cache_key",
    "clean_cache",
    "clip_cache_tag",
    "find_cached_source",
    "get_cache_root",
    "get_video_cache_dir",
    "is_intermediate_download_file",
    "list_cache_entries",
    "lookup_artifact_cache",
    "lookup_artifact_cache_batch",
    "publish_artifact_batch",
    "resolve_output_dir",
    "store_artifact_cache",
    "touch_cache_meta",
]
