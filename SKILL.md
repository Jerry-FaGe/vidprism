---
name: vidprism
description: >
  Multimodal video prism CLI for AI agents (Bilibili / B站 / BV / b23.tv, YouTube, generic video URLs,
  and local video files). Always fetch lightweight metadata, subtitles, danmaku peaks, and comments first,
  then selectively consume size-capped MP4 video, lightweight audio, or flexible scene-change contact sheets
  based on your current host's actual file-reading capabilities (看视频 / 审片 / 抽帧拼图).
tags:
  - video
  - multimodal
  - bilibili
  - b站
  - youtube
  - contact-sheet
  - audio
  - cli
---

# vidprism Skill

Refract any video (URL, Bilibili `BV`/`av`/`b23.tv`, YouTube, or local `.mp4`/`.mkv`/`.mov`) into four agent-friendly shelves:
- `info` (Shelf 0): metadata, chapters, stream estimates, subtitles, Bilibili danmaku high-energy peaks & hot/pinned comments, budget hints.
- `watch` (Shelf 1): size-capped playable `.mp4` (`--max-mb 80`, `--start`/`--end` slicing, 20-min guardrail).
- `listen` (Shelf 2): lightweight mono audio (`.m4a`/`.mp3` ~4.8 MB/10 min, or 16 kHz PCM `.wav` for ASR/DSP).
- `frames` (Shelf 3): scene-change/fixed-fps/frame-range contact sheets (`--grid`, `--density dense`, `--fps`, `--frame-range`) + `--at` / `--frame` native-res zoom.

## 1. Host Capability Self-Check (Do This First)

**Model capability ≠ host tool capability.** Before picking a media shelf, inspect the file-reading tools actually declared in your current environment:

| Host Profile | Declared File Input Capability | Shelves You Can Consume |
|---|---|---|
| **Profile A — Native Video + Audio** | Reads `.mp4` + `.m4a`/`.mp3` + images (e.g. Antigravity `read_file`, ~100 MB cap) | `info`, `watch` (`--max-mb 80`), `listen`, `frames` |
| **Profile B — Audio + Image** | Reads audio + images, no `.mp4` video | `info`, `listen`, `frames` |
| **Profile C — Image-Only** | Reads images only (e.g. local Codex `view_image`, image-only Read) | `info`, `frames` (sheets + `--at` zoom). **Never run `watch` to read `.mp4`.** |
| **Profile D — Text-Only** | Text tools only | `info` (metadata, cached subtitles, danmaku peaks, hot comments) |

> **Verify delivered perception, not just tool declarations**: On your first call to a host video/audio tool, confirm you actually perceive the frames or sound. If the host only returns a file path, metadata, or an opaque placeholder (e.g. `[attachment audio/wav]` or `audio omitted`), immediately downgrade your active profile (treat video+audio as frames-only, or route audio through subtitles / local ASR via `listen --format wav`).

## 2. Workflow: Start Light, Escalate on Demand

1. **Always start with Shelf 0 (`info`)** (fast, works without `ffmpeg` or cookies):
   ```bash
   vidprism info <target>
   ```
2. **Inspect the returned clues** (`subtitles.available`, `subtitles.login_required`, `metadata.duration_sec`, `chapters`, `community.danmaku_summary.high_energy_peaks`, `budget_hints`) and pick the right shelf for your profile and video type:
   - **When to offer optional Bilibili login (`vidprism auth login`) — targeted triggers only**:
     - `subtitles.login_required: true` (especially for talks/podcasts/lyrics or audio-less hosts): Bilibili has subtitles behind login. Offer `vidprism auth login` (or reuse `bilibili-cli`). If `login_required: false`, no soft subtitles exist — never nag for login.
     - User specifically asks for full comment discussion / >3 hot comments, or anonymous comments hit `-352` / `RATE_LIMITED`.
     - Anonymous Bilibili stream is capped `<= 480p` (blurry code/slides) or download hits HTTP 412/auth error.
     - Otherwise, when anonymous mode already delivers clean media & info (e.g. `BV1SvUTzGEzD`), proceed directly without interrupting for login.
   - **Speech / Lecture / Tutorial WITH soft subtitles**: Read `subtitles.saved_path` (or `excerpt`) first. Only escalate to `frames` for slides/code/charts, or `watch --start/--end` for specific visual demos.
   - **Speech / Podcast WITHOUT subtitles**:
     - Profile A/B → `vidprism listen <target>` (slice long videos with `--start`/`--end`, using `chapters` and `high_energy_peaks` when present).
     - Profile C (or when your host/model omits/placeholders audio input) → Skip `listen` unless you plan to feed the audio (`--format wav --sample-rate 16000` for clean PCM) into a local ASR/transcription tool or audio analysis script; otherwise use `vidprism frames <target>` and tell the user audio cannot be heard directly.
   - **Visual-Heavy / Animation / MV / Gameplay / Desktop Film / Video Review (no soft subtitles, e.g. `BV1SvUTzGEzD`)**:
     - Profile A (≤ 15–20 min) → `vidprism watch <target> --max-mb 80`, then read the output `.mp4` directly to experience visuals, editing, music, and SFX together.
     - Profile A (> 20 min) → Use `chapters` + `high_energy_peaks` (and optionally `vidprism frames <target>`) to pinpoint key segments, then `vidprism watch <target> --start MM:SS --end MM:SS`.
     - Profile C → `vidprism frames <target> --grid 3x3` (add `--density dense` for fast-cut MVs/kinetic typography, `--fps 1..240` / `--interval` for dense scans, or `--frame-range 383:390` for frame-exact motion review), then `--at 01:42,02:36` or `--frame 385,386` to inspect native-res stills.
   - **Local video review (`./cut.mp4`)**: Same workflow works completely offline.

## 3. Command Quick Reference

All commands default to token-efficient **YAML** on stdout (pass `--json` when strict JSON is needed). Artifacts are cached under the OS user cache dir — never polluting the working repo.

```bash
# Shelf 0: Inspect first (supports BV/av, b23.tv, full URL, local file, -p N for multi-P)
vidprism info BV1SvUTzGEzD
vidprism info "https://b23.tv/xxxxxx" -p 2 --full-subtitles

# Shelf 1: Native video (default <= 80 MB, <= 720p, 20-min guardrail)
vidprism watch BV1SvUTzGEzD --max-mb 80
vidprism watch <long_url> --start 05:00 --end 09:30

# Shelf 2: Lightweight mono audio (~4.8 MB / 10 min at 64k) or 16 kHz PCM WAV for ASR/DSP
vidprism listen <target> --bitrate 64k --start 00:00 --end 10:00
vidprism listen <target> --format wav --sample-rate 16000

# Shelf 3: Contact sheets (any COLS×ROWS up to 10x10; auto millisecond/frame labels) + native-res zoom
vidprism frames <target> --grid 3x3 --max-sheets 4
vidprism frames <target> --grid 4x3 --density dense --max-sheets 6
vidprism frames <target> --grid 4x4 --fps 1 --max-sheets 8 --start 00:00 --end 02:00
vidprism frames <target> --frame-range 383:390 --grid 4x2
vidprism frames <target> --at 01:42,02:36
vidprism frames <target> --frame 385,386,387 --format png

# Optional Bilibili login & credential management (for chat agents, use two-step --no-wait + --poll)
vidprism auth status
vidprism auth login --no-wait              # Returns qr_image_path + qrcode_key immediately
vidprism auth login --poll <qrcode_key>    # Finalizes login after user scans & confirms
vidprism auth sync-bili                    # Share vidprism login with bilibili-cli
vidprism auth logout

# Cache inspection & cleanup
vidprism clean --dry-run
vidprism clean --older-than 7
```

## 4. First-Run Setup, Guardrails & Auth Etiquette

- **If `vidprism` is not on `PATH` yet**:
  - Run ephemerally with zero install via `uvx`: `uvx --from "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git" vidprism <command> ...`
  - Or offer to install globally for the user: `uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"` (bundles `ffmpeg` via `imageio-ffmpeg`; fallback `pipx`/`pip`).
- **In-chat Bilibili QR login (non-blocking)**: Never run blocking `vidprism auth login` blindly in a chat turn. Run `vidprism auth login --no-wait`, show `qr_image_path` to the user (or share its path/image), wait for the user to scan & confirm on mobile Bilibili, then call `vidprism auth login --poll <qrcode_key>`.
- **Degraded output (`status: partial` or `error`)**: Always read `degraded[].code` and `degraded[].fallback`.
  - `MEDIA_PROBE_FAILED` means the installed tools could not identify the streams. Treat audio and video availability as unknown.
  - For `CACHE_CLEAN_FAILED`, check `failed_count` and report the entries whose action is `failed`. A partial cleanup can exit successfully.
  - For `CACHE_PUBLISH_FAILED`, check the diagnostic for any backup paths before retrying. Preserve those backups if rollback failed.
  - `FFMPEG_MISSING` (exit `3`): `info` still works; suggest `uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"` or system `ffmpeg` from `install_hint`.
  - `LONG_VIDEO_GUARDRAIL` (exit `4`): Narrow with `--start`/`--end`, or skim via `frames`/`listen` (only use `--allow-long` when truly needed).
  - `RATE_LIMITED` / `AUTH_REQUIRED`: Offer `vidprism auth login` (or user-provided `--cookies`). Never silently scrape browser cookie databases (`--cookies-from-browser` is strictly opt-in). Pass `--anonymous` to temporarily bypass saved credentials.

## 5. Soft Collaboration with `bilibili-cli`

`vidprism` intentionally focuses on **multimodal video consumption**, not platform browsing or write actions. If `bili` (`jackwener/bilibili-cli`) is also installed on this machine:
- Use `bili` for Bilibili search, UP feeds/dynamics/favorites, or platform interactions, and pass the resulting `BV` ID to `vidprism` for multimodal viewing.
- **Bidirectional credential reuse**: If the user already logged in with `bili login`, `vidprism` automatically reuses `~/.bilibili-cli/credential.json` with zero extra setup. Conversely, if `vidprism` is logged in and `bili` is not yet logged in, ask the user and run `vidprism auth sync-bili` so `bili` can reuse the session without scanning QR twice. When `bili` is not installed, `vidprism` works completely standalone.
