"""Shelf 3 (`frames`): scene-change hybrid contact sheets, `--at` zoom, and native `--frame` indexing."""

from __future__ import annotations

from ...media_tools import detect_media_tools, probe_media
from ...providers.ytdlp import download_remote_media
from .extraction import (
    count_video_frames,
    detect_scene_changes,
    extract_frames_by_index,
    extract_frames_by_timestamps_dense,
    extract_single_frame_file,
    should_use_dense_single_pass,
)
from .models import (
    DEFAULT_SCENE_SETTLE_SEC,
    DensityMode,
    FrameRange,
    ImageFormat,
    SelectedFrame,
    parse_frame_index,
    parse_frame_range,
)
from .pipeline import run_frames
from .rendering import _GUTTER, compose_contact_sheet, default_tile_width, should_use_subsecond_labels
from .sampling import (
    compute_desired_frame_count,
    select_fixed_interval_timestamps,
    select_frame_range_indices,
    select_hybrid_timestamps,
)
from .source import _acquire_video_for_frames

__all__ = [
    "DEFAULT_SCENE_SETTLE_SEC",
    "DensityMode",
    "FrameRange",
    "ImageFormat",
    "SelectedFrame",
    "_GUTTER",
    "_acquire_video_for_frames",
    "compose_contact_sheet",
    "compute_desired_frame_count",
    "count_video_frames",
    "default_tile_width",
    "detect_media_tools",
    "detect_scene_changes",
    "download_remote_media",
    "extract_frames_by_index",
    "extract_frames_by_timestamps_dense",
    "extract_single_frame_file",
    "parse_frame_index",
    "parse_frame_range",
    "probe_media",
    "run_frames",
    "select_fixed_interval_timestamps",
    "select_frame_range_indices",
    "select_hybrid_timestamps",
    "should_use_dense_single_pass",
    "should_use_subsecond_labels",
]
