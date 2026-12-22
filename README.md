# vidprism

> **Prism（棱镜）隐喻**：把同一条视频（任意 URL、B 站、YouTube 或本地视频文件）折射成「轻量信息包 / 控体积原生视频 / 轻音轨 / 场景切换拼图」四道标准货架，让运行在不同宿主环境中的 AI Agent 自主挑选最契合自身工具边界的通道消费视频内容。

[English](./README.en.md)

---

## 为什么做 `vidprism`？

1. **模型多模态能力 ≠ Agent 宿主工具能力**：同一个支持原生视听的模型，在 Antigravity（`read_file` 支持读 `.mp4`，上限 100 MB）和本地 Codex（仅 `view_image` 读图）中的输入边界截然不同。同仓自带的 `SKILL.md` 会引导 Agent 先自查宿主能力再挑货架。
2. **原生视频体积与时长护栏**：`watch` 优先直拉合规流免重编码，超限时自动按 `--max-mb`（默认 `80 MB`）预算压制可播 H.264/AAC `.mp4`；超过 20 分钟的长视频默认启用安全护栏，引导用 `--start`/`--end` 精准切片。
3. **还原非口播视频的视觉与声音细节**：动画、二创 MV、实机演示、桌面电影往往没有软字幕，纯文本/字幕流水线会丢掉绝大部分精髓；`vidprism` 将原生视频、轻音轨和带时间戳场景拼图做成平级原语。
4. **通用底座 + B 站一等公民**：底层基于 `yt-dlp` 覆盖通用链接与离线本地 `.mp4`；内置极薄只读 B 站增强层（`b23.tv` 等短链展开、多 P、封面与全量互动统计、章节分段、`danmaku.xml` 高能时间段与热词摘要、基于匿名 `spi` + WBI 签名的置顶评含追评/热评以及软/AI 字幕缓存）。零 MCP 配置，跨 Agent 复用。

---

## 安装

需要 Python 3.10+。

```bash
# 推荐：直接从 GitHub 安装并附带 [ffmpeg] 可选依赖（基于 imageio-ffmpeg，免手动安装 ffmpeg）
uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"

# 或通过 uvx 免安装直接运行
uvx --from "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git" vidprism info BV1SvUTzGEzD

# 或使用 pipx / pip（若系统 PATH 已有 ffmpeg，可省略 [ffmpeg]）
pipx install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"
pip install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"
```

### 安装 Agent Skill（`SKILL.md`）

```bash
npx skills add Jerry-FaGe/vidprism
```

或将根目录 `SKILL.md` 复制到 `~/.agents/skills/vidprism/SKILL.md`，即可在 Antigravity、Codex、Claude Code、DeepSeek Harness 中自动发现。

---

## 快速上手

所有命令默认向 `stdout` 输出省 token 的紧凑 **YAML**（加 `--json` 切 JSON）。下载与生成的媒体产物默认落在系统标准用户缓存目录（支持 `VIDPRISM_CACHE_DIR` 或 `--out` 覆盖），绝不污染当前 Git 工作区。

```bash
# 第 0 档：先拉轻量信息包（1-3 秒，无 ffmpeg/无 Cookie 均可用）
vidprism info BV1SvUTzGEzD
vidprism info ./local_cut.mp4

# 第 1 档：控体积原生视频（默认 <= 80 MB，<= 720p，20 分钟长片护栏）
vidprism watch BV1SvUTzGEzD --max-mb 80
vidprism watch <长视频链接> --start 05:00 --end 09:30

# 第 2 档：轻音轨（默认 64k 单声道 m4a，10 分钟约 4.8 MB）
vidprism listen <target> --bitrate 64k --start 00:00 --end 10:00

# 第 3 档：场景切换拼图（支持任意 COLS×ROWS 矩阵，最高 10x10，默认 +0.85s 落稳避开转场重影）+ 单帧原画放大
vidprism frames BV1SvUTzGEzD --grid 3x3 --max-sheets 4
vidprism frames BV1SvUTzGEzD --grid 4x3 --start 01:00 --end 03:30
vidprism frames BV1SvUTzGEzD --at 01:42 --at 02:36

# 缓存检查与清理
vidprism clean --dry-run
vidprism clean --older-than 7
vidprism clean
```

---

## 工程边界与安全设计

- **`ffmpeg` 探测优先级**：`FFMPEG_PATH` → 系统 `PATH` → `imageio-ffmpeg`（`vidprism[ffmpeg]`）。未安装 `ffmpeg` 时，`info` 照常可用，媒体处理命令优雅降级返回退出码 `3` 及跨平台安装命令，绝不裸抛栈追踪。
- **Cookie 默认匿名、显式启用**：`--cookies <cookies.txt>` → `VIDPRISM_COOKIES` → 显式 `--cookies-from-browser <browser>` → 匿名模式，默认绝不主动窥探浏览器数据库。
- **与 [`bilibili-cli`](https://github.com/jackwener/bilibili-cli) 正交软协作**：`vidprism` 专注多模态看片，刻意不做扫码登录、全站搜索、动态与点赞投币；如本机同时装有 `bili`，Agent 可自然联动。

---

## 开发与测试

```bash
uv sync --all-extras --dev
uv run pytest -v              # 离线单元测试与合成视频测试
uv run pytest -v -m smoke     # 真实网络端到端验收测试
uv run ruff check src tests
uv run mypy src
```

## 开源协议

[MIT](./LICENSE)
