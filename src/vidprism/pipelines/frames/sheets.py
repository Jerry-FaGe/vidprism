"""Cache identity, layout and batch publication for contact sheets."""

from __future__ import annotations

import math
import tempfile
from pathlib import Path
from typing import Any

from ...cache import (
    ArtifactPublishItem,
    clip_cache_tag,
    lookup_artifact_cache,
    publish_artifact_batch,
)
from ...models import build_envelope
from .models import (
    FrameContext,
    SheetOptions,
)
from .rendering import compose_contact_sheet
from .tiles import collect_tiles


def _sheet_identity(options: SheetOptions) -> tuple[dict[str, Any], str]:
    c_tag = clip_cache_tag(options.clip_range)
    prefix = f"sheet_{options.cols}x{options.rows}_ms{options.max_sheets}"
    sheet_params: dict[str, Any] = {
        "grid": f"{options.cols}x{options.rows}",
        "max_sheets": options.max_sheets,
        "tile_width": options.tile_width,
        "img_format": options.img_format,
    }
    if options.frame_range is not None:
        sheet_params["mode"] = "frame_range"
        sheet_params["start_frame"] = options.frame_range.start_frame
        sheet_params["end_frame"] = options.frame_range.end_frame
        preferred_prefix = f"{prefix}_f{options.frame_range.start_frame}-{options.frame_range.end_frame}_w{options.tile_width}"
    elif options.interval_us is not None:
        sheet_params["clip"] = c_tag
        sheet_params["mode"] = "fixed"
        sheet_params["interval_us"] = options.interval_us
        iv_tag = (
            f"{options.interval_us // 1000}ms"
            if options.interval_us % 1000 == 0
            else f"{options.interval_us}us"
        )
        preferred_prefix = f"{prefix}_iv{iv_tag}_w{options.tile_width}_{c_tag}"
    else:
        sheet_params["clip"] = c_tag
        sheet_params["mode"] = "scene"
        sheet_params["density"] = options.density
        sheet_params["scene_threshold"] = options.scene_threshold
        sheet_params["scene_settle"] = options.scene_settle
        thresh_tag = f"{int(round(options.scene_threshold * 1000)):03d}"
        settle_tag = f"{int(round(options.scene_settle * 1000)):04d}"
        density_tag = f"_d{options.density}" if options.density != "auto" else ""
        preferred_prefix = f"{prefix}{density_tag}_t{thresh_tag}_s{settle_tag}_w{options.tile_width}_{c_tag}"
    return sheet_params, preferred_prefix


def run_contact_sheets(ctx: FrameContext, options: SheetOptions) -> dict[str, Any]:
    target = ctx.target
    warnings = list(target.warnings)
    output_dir = ctx.output_dir
    no_cache = ctx.no_cache
    sheet_params, preferred_prefix = _sheet_identity(options)
    cached_sheet_entry = (
        None
        if no_cache
        else lookup_artifact_cache(
            output_dir,
            canonical_id=target.source.canonical_id,
            command="frames_sheet",
            params=sheet_params,
        )
    )
    if cached_sheet_entry is not None:
        payload_out = dict(cached_sheet_entry["payload"])
        sheets_cached = payload_out.get("sheets") or []
        for sheet_item, fname in zip(sheets_cached, cached_sheet_entry["files"], strict=True):
            sheet_item["path"] = str(output_dir / fname)
        payload_out["cached"] = True
        cached_warnings = [str(w) for w in (cached_sheet_entry.get("warnings") or [])]
        return build_envelope(
            "frames",
            status="ok",
            source=target.source,
            payload=payload_out,
            warnings=warnings + cached_warnings,
        )

    with tempfile.TemporaryDirectory(prefix="vidprism_tiles_") as tmp:
        tmp_dir = Path(tmp)
        tiles = collect_tiles(ctx, options, tmp_dir)
        cells_per_sheet = options.cols * options.rows
        total_sheets = math.ceil(len(tiles.images) / cells_per_sheet)
        staged_sheets: list[Path] = []
        sheet_specs: list[tuple[int, int, float, str, list[dict[str, Any]]]] = []
        for sheet_idx in range(total_sheets):
            chunk = tiles.images[sheet_idx * cells_per_sheet : (sheet_idx + 1) * cells_per_sheet]
            staged_file = tmp_dir / f"sheet_{sheet_idx + 1:02d}.{options.img_format}"
            w, h, frames_meta = compose_contact_sheet(
                chunk,
                cols=options.cols,
                rows=options.rows,
                tile_width=options.tile_width,
                sheet_index=sheet_idx + 1,
                total_sheets=total_sheets,
                canonical_id=target.source.canonical_id,
                out_path=staged_file,
                img_format=options.img_format,
            )
            t_start = frames_meta[0]["time_hms"] if frames_meta else "00:00"
            t_end = frames_meta[-1]["time_hms"] if frames_meta else "00:00"
            size_mb = round(staged_file.stat().st_size / (1024 * 1024), 3)
            staged_sheets.append(staged_file)
            sheet_specs.append((w, h, size_mb, f"{t_start}-{t_end}", frames_meta))

        def _build_sheet_payload(final_paths: list[Path]) -> dict[str, Any]:
            sheets_out: list[dict[str, Any]] = []
            for idx_s, (final_file, spec) in enumerate(zip(final_paths, sheet_specs, strict=True), start=1):
                w_s, h_s, size_s, trange_s, fmeta_s = spec
                sheets_out.append(
                    {
                        "index": idx_s,
                        "path": str(final_file),
                        "width": w_s,
                        "height": h_s,
                        "size_mb": size_s,
                        "time_range": trange_s,
                        "frames": fmeta_s,
                    }
                )
            return {
                "mode": "contact_sheet",
                "grid": f"{options.cols}x{options.rows}",
                "tile_width": options.tile_width,
                "sampling": tiles.sampling,
                "sheets": sheets_out,
                "cached": False,
            }

        published, index_warnings = publish_artifact_batch(
            output_dir,
            [
                ArtifactPublishItem(
                    canonical_id=target.source.canonical_id,
                    command="frames_sheet",
                    params=sheet_params,
                    staged_files=staged_sheets,
                    preferred_prefix=preferred_prefix,
                    prefix_ext=options.img_format,
                    payload_builder=_build_sheet_payload,
                    warnings=tiles.warnings,
                    reuse_existing=not no_cache,
                )
            ],
        )

    pub = published[0]
    payload_final = dict(pub.payload)
    payload_final["cached"] = pub.reused_existing
    for sheet_item, final_file in zip(payload_final.get("sheets") or [], pub.paths, strict=True):
        sheet_item["path"] = str(final_file)

    return build_envelope(
        "frames",
        status="ok",
        source=target.source,
        payload=payload_final,
        warnings=warnings + list(pub.warnings) + index_warnings,
    )
