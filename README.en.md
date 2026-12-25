# vidprism

> **Prism metaphor**: Refract any video (URL, Bilibili, YouTube, or local file) into four clean, token-budgeted channels — **Metadata & Community Signals / Size-Capped Native Video / Lightweight Audio / Scene-Change Contact Sheets** — so AI agents running in different host environments can pick the exact modality their tools actually support.

[简体中文](./README.md)

---

## Why `vidprism`?

1. **Model multimodality ≠ Host tool capability**: The same multimodal model may run inside a native video host (e.g. Antigravity `read_file` with a 100 MB cap) or an image-only host (e.g. local Codex `view_image`). `vidprism` ships a `SKILL.md` that teaches agents to self-check their host tools before fetching media.
2. **Size & duration guardrails for native video hosts**: Automatically picks or transcodes playable H.264/AAC `.mp4` under `--max-mb` (default `80 MB`) and protects long videos (> 20 min) with a slicing guardrail (`--start`/`--end`).
3. **Preserves non-talking-head videos**: Animations, MVs, gameplay demos, and desktop films without soft subtitles lose their essence in subtitle-only pipelines. `vidprism` treats native video, audio, and timestamped visual sheets as first-class siblings.
4. **Universal core + first-class Bilibili experience**: Powered by `yt-dlp` for arbitrary URLs and offline local files, with built-in read-only Bilibili enrichment (`b23.tv` expansion, multi-P, cover thumbnails, full engagement stats, chapters/`view_points`, danmaku high-energy peaks, hot/pinned comments with follow-up replies via anonymous `spi` + WBI signing, and soft/AI subtitle caching). Zero MCP setup required.

---

## Installation

Requires Python 3.10+.

### Option 1: Let Your AI Agent Install It (Recommended)

Paste this prompt into any terminal-capable AI agent (Antigravity, Codex, Claude Code, DeepSeek Harness, etc.):

```text
Please follow the installation instructions at https://github.com/Jerry-FaGe/vidprism to install the vidprism CLI and global Agent Skill on this machine, then verify it works.
```

<details>
<summary>🤖 Standard Installation Steps for AI Agents</summary>

1. **Inspect local toolchain**: Check availability of `uv`, `pipx`, `pip`, `npx`, and whether `ffmpeg` is already on `PATH`.
2. **Install the `vidprism` CLI** (keep `[ffmpeg]` to bundle `imageio-ffmpeg` unless system `ffmpeg` is already installed):
   - Preferred (`uv`): `uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"`
   - Fallback (`pipx`): `pipx install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"`
   - Fallback (`pip`): `pip install --user "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"`
3. **Register the global Agent Skill (`SKILL.md`)**:
   - With `npx`: `npx skills add Jerry-FaGe/vidprism -g -y`
   - Without `npx`: fetch `https://raw.githubusercontent.com/Jerry-FaGe/vidprism/main/SKILL.md` and save it to `~/.agents/skills/vidprism/SKILL.md`.
4. **Verify & report**:
   - Run `vidprism --version` (if `uv tool` bin dir is not yet on `PATH`, suggest `uv tool update-shell` or restarting the shell).
   - Report the installed version, `ffmpeg` source, and skill path to the user. Gently let them know that **most features work anonymously out of the box**, and they can optionally sign in via `vidprism auth login` now or later to unlock Bilibili AI/CC subtitles, full hot comments, and higher quality (if `bilibili-cli` is already logged in, `vidprism` reuses it automatically). **Never force login or probe browser cookies during installation.**

</details>

### Option 2: Manual Installation

#### 1. Install the CLI

```bash
# Recommended: install from GitHub with bundled ffmpeg (imageio-ffmpeg, zero manual ffmpeg setup)
uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"

# Or run ephemerally with uvx
uvx --from "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git" vidprism info BV1SvUTzGEzD

# Or with pipx / pip (if system ffmpeg is already on PATH, [ffmpeg] is optional)
pipx install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"
pip install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"
```

#### 2. Install the Agent Skill (`SKILL.md`)

```bash
# Recommended: -g installs globally under ~/.agents/skills/ for cross-project discovery
npx skills add Jerry-FaGe/vidprism -g
```

| Flag | Description |
|---|---|
| `-g` | Install globally (user-level, shared across projects) |
| `-y` | Non-interactive mode (ideal for agent execution) |
| `-a <agent>` | Target a specific agent host |

Even if you only install `SKILL.md` first, agents can run `vidprism` ephemerally via `uvx` or offer to install it on first use. You can also copy `SKILL.md` manually to `~/.agents/skills/vidprism/SKILL.md`.

---

## Quick Start

All commands output token-efficient **YAML** by default (`--json` for JSON). Downloaded and generated media are cached under your OS cache directory (`platformdirs`, overrideable via `VIDPRISM_CACHE_DIR` or `--out`) and never pollute your Git workspace.

```bash
# 0. Inspect first (1-3s, works without ffmpeg or cookies)
vidprism info BV1SvUTzGEzD
vidprism info ./local_cut.mp4

# 1. Native video channel (size-capped MP4 <= 80 MB, <= 720p)
vidprism watch BV1SvUTzGEzD --max-mb 80
vidprism watch <long_url> --start 05:00 --end 09:30

# 2. Lightweight audio channel (~4.8 MB/10 min at 64k mono, or 16 kHz PCM wav for ASR/DSP)
vidprism listen <target> --bitrate 64k --start 00:00 --end 10:00
vidprism listen <target> --format wav --sample-rate 16000

# 3. Visual contact sheets (any COLS×ROWS up to 10x10; --density dense, high-fps --fps/--interval, --frame-range, auto ms/frame labels) + native-res zoom
vidprism frames BV1SvUTzGEzD --grid 3x3 --max-sheets 4
vidprism frames BV1SvUTzGEzD --grid 4x3 --density dense --max-sheets 6
vidprism frames BV1SvUTzGEzD --grid 4x4 --fps 1 --max-sheets 8 --start 00:00 --end 02:00
vidprism frames ./cut_60fps.mp4 --frame-range 383:390 --grid 4x2
vidprism frames BV1SvUTzGEzD --at 01:42,02:36
vidprism frames ./cut_60fps.mp4 --frame 385,386,387 --format png

# 4. Cache management
vidprism clean --dry-run
vidprism clean --older-than 7
vidprism clean

# 5. Optional Bilibili authentication (anonymous works for most features; login unlocks AI/CC subtitles, full hot comments & higher res)
vidprism auth status                       # Check current auth source & account status
vidprism auth login                        # Bilibili Web QR login (use --no-wait + --poll in agent chats)
vidprism auth import ./cookies.txt         # Or import a Netscape cookies.txt
vidprism auth sync-bili                    # Share vidprism login with bilibili-cli
vidprism auth logout                       # Clear vidprism credentials (--all also clears bilibili-cli)
```

---

## Key Design Boundaries

- **`ffmpeg` resolution priority**: `FFMPEG_PATH` → system `PATH` → `imageio-ffmpeg` (`vidprism[ffmpeg]`). When absent, `info` continues to work and media commands exit with code `3` and structured cross-platform install hints (never raw tracebacks).
- **Safe opt-in authentication chain**: `--cookies` → `VIDPRISM_COOKIES` → explicit `--cookies-from-browser` → managed `vidprism` login (`vidprism auth login`/`import`) → existing `bilibili-cli` credentials (`~/.bilibili-cli/credential.json`) → anonymous mode (pass `--anonymous` anytime to force anonymous). Never sniffs browser cookie databases by default.
- **Bidirectional credential interop with [`bilibili-cli`](https://github.com/jackwener/bilibili-cli)**: `vidprism` stays focused on multimodal video consumption (no site search, feeds, or write actions). If `bili login` was already used, `vidprism` reuses it automatically; conversely, `vidprism auth login` auto-syncs to `bilibili-cli` when installed without credentials (never touches `~/.bilibili-cli` if not installed; run `vidprism auth sync-bili` anytime later).
- **Concurrent writes and cache validation**. Processes sharing `--out` hold a directory lock while choosing names, replacing individual files atomically and updating `.vidprism_cache.json`. Cache reads check ownership and byte counts. A failed publication attempts to roll back the batch. A power loss or forced termination can interrupt recovery.
- **Cache cleanup**. Use `vidprism clean --dry-run` to preview removal. Cleanup only acts on entries under the user cache root. External `--out` directories are preserved. Check `failed_count` and `entries` for deletion errors.

---

## Development

The [architecture guide (Chinese)](./docs/architecture.md) covers module responsibilities, v1 cache compatibility and targeted tests.

```bash
uv sync --all-extras --dev
uv run pytest -v              # Offline unit & synthetic media tests
uv run pytest -v -m smoke     # Real-network E2E tests
uv run ruff check src tests
uv run mypy src
```

## License

[MIT](./LICENSE)
