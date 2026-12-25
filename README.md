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

### 方式一：交给 AI Agent 一键安装（推荐）

直接把下面这句话发给你的 AI Agent（Antigravity、Codex、Claude Code、DeepSeek Harness 等），让它按本页指引自动完成安装与自检：

```text
请阅读 https://github.com/Jerry-FaGe/vidprism 的安装指引，帮我在本机安装 vidprism CLI 和全局 Agent Skill，并运行自检确认可用。
```

<details>
<summary>🤖 给 AI Agent 的标准安装流程（Agent 可直接按此执行）</summary>

1. **检查本机工具链**：探测 `uv`、`pipx`、`pip`、`npx` 以及系统 `PATH` 中是否已有 `ffmpeg`。
2. **安装 `vidprism` CLI**（按优先级择一执行；若系统 `PATH` 已有 `ffmpeg`，可去掉 `[ffmpeg]`，否则保留以通过 `imageio-ffmpeg` 免配置开箱）：
   - 优先 `uv`：`uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"`
   - 备选 `pipx`：`pipx install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"`
   - 备选 `pip`：`pip install --user "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"`
3. **注册全局 Agent Skill（`SKILL.md`）**：
   - 若本机有 `npx`：`npx skills add Jerry-FaGe/vidprism -g -y`
   - 若无 `npx`（纯 Python 环境）：直接拉取 `https://raw.githubusercontent.com/Jerry-FaGe/vidprism/main/SKILL.md` 保存到 `~/.agents/skills/vidprism/SKILL.md`（Windows 为 `%USERPROFILE%\.agents\skills\vidprism\SKILL.md`）。
4. **验收并汇报**：
   - 运行 `vidprism --version` 确认命令已在 `PATH` 中生效（若刚装完 `uv tool` 未生效，提示用户刷新终端或执行 `uv tool update-shell`）。
   - 向用户汇报已安装版本、`ffmpeg` 来源方式与 Skill 安装路径；同时温和告知用户：**不登录即可直接使用大部分功能**，若想进一步解锁 B 站 AI/CC 字幕、完整热评或更高画质，可按需选择现在或之后执行 `vidprism auth login` 扫码登录（如本机已登录 `bilibili-cli`，`vidprism` 会自动复用其凭据，无需重复扫码）。**不要在安装阶段强制登录或主动读取浏览器 Cookie。**

</details>

### 方式二：手动安装

#### 1. 安装 CLI

```bash
# 推荐：直接从 GitHub 安装并附带 [ffmpeg] 可选依赖（基于 imageio-ffmpeg，免手动安装 ffmpeg）
uv tool install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"

# 或通过 uvx 免安装直接运行
uvx --from "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git" vidprism info BV1SvUTzGEzD

# 或使用 pipx / pip（若系统 PATH 已有 ffmpeg，可省略 [ffmpeg]）
pipx install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"
pip install "vidprism[ffmpeg] @ git+https://github.com/Jerry-FaGe/vidprism.git"
```

#### 2. 安装 Agent Skill（`SKILL.md`）

```bash
# 推荐：加 -g 全局注册到 ~/.agents/skills/，跨项目自动发现
npx skills add Jerry-FaGe/vidprism -g
```

| 常用参数 | 说明 |
|---|---|
| `-g` | 全局安装（用户级，跨所有项目复用） |
| `-y` | 非交互模式，适合 Agent 自动执行 |
| `-a <agent>` | 仅安装到指定 Agent 宿主 |

如果只安装了 `SKILL.md` 而尚未安装 CLI，Agent 在首次使用时也会按 `SKILL.md` 引导通过 `uvx` 临时运行或询问你代为安装。也可手动将根目录 `SKILL.md` 复制到 `~/.agents/skills/vidprism/SKILL.md`。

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

# 第 2 档：轻音轨（默认 64k 单声道 m4a，10 分钟约 4.8 MB；也支持 16kHz PCM wav 对接 ASR/音频分析）
vidprism listen <target> --bitrate 64k --start 00:00 --end 10:00
vidprism listen <target> --format wav --sample-rate 16000

# 第 3 档：接触表拼图（任意 COLS×ROWS 矩阵，支持 --density dense、高频 --fps/--interval、帧区间 --frame-range，短片自动毫秒/帧号标注）+ 原画单帧
vidprism frames BV1SvUTzGEzD --grid 3x3 --max-sheets 4
vidprism frames BV1SvUTzGEzD --grid 4x3 --density dense --max-sheets 6
vidprism frames BV1SvUTzGEzD --grid 4x4 --fps 1 --max-sheets 8 --start 00:00 --end 02:00
vidprism frames ./cut_60fps.mp4 --frame-range 383:390 --grid 4x2
vidprism frames BV1SvUTzGEzD --at 01:42,02:36
vidprism frames ./cut_60fps.mp4 --frame 385,386,387 --format png

# 缓存检查与清理
vidprism clean --dry-run
vidprism clean --older-than 7
vidprism clean

# 可选：B 站登录管理（不登录也能用大部分功能；登录后解锁 AI/CC 字幕、完整热评与更高画质）
vidprism auth status                       # 查看当前登录态与凭据来源
vidprism auth login                        # 终端 B 站扫码登录（Agent 对话中可用 --no-wait + --poll）
vidprism auth import ./cookies.txt         # 或导入 Netscape cookies.txt
vidprism auth sync-bili                    # 将已登录态同步给 bilibili-cli 复用
vidprism auth logout                       # 清除 vidprism 托管凭据（加 --all 一并清除 bilibili-cli）
```

---

## 工程边界与安全设计

- **`ffmpeg` 探测优先级**：`FFMPEG_PATH` → 系统 `PATH` → `imageio-ffmpeg`（`vidprism[ffmpeg]`）。未安装 `ffmpeg` 时，`info` 照常可用，媒体处理命令优雅降级返回退出码 `3` 及跨平台安装命令，绝不裸抛栈追踪。
- **登录态与 Cookie 优先级（默认安全、显式登录）**：`--cookies` → `VIDPRISM_COOKIES` → 显式 `--cookies-from-browser` → `vidprism` 托管凭据（`vidprism auth login` / `import`）→ 已有 `bilibili-cli` 凭据（`~/.bilibili-cli/credential.json` 自动复用）→ 匿名模式（随时可传 `--anonymous` 强制匿名）。默认绝不主动窥探浏览器数据库。
- **与 [`bilibili-cli`](https://github.com/jackwener/bilibili-cli) 双向凭据互通与软协作**：`vidprism` 专注多模态看片，不做全站搜索、动态与点赞投币；如已用 `bili login` 登录，`vidprism` 自动复用其凭据；反之若本机装了 `bili` 且尚未登录，`vidprism auth login` 会自动同步（未装 `bili` 时不乱建目录，日后安装可运行 `vidprism auth sync-bili` 一键共享）。
- **并发写入与缓存校验**。多个进程共用 `--out` 时，vidprism 在同一把目录锁内分配文件名、逐个原子替换文件并更新 `.vidprism_cache.json`。复用前会校验文件归属和字节数。批量发布遇到异常时会尝试回滚，断电或进程被强制结束时无法保证整批恢复。
- **缓存清理**。`vidprism clean` 只处理用户缓存根目录下的条目，外部 `--out` 目录会保留。先用 `--dry-run` 预览。删除失败时查看 `failed_count` 和 `entries` 中的错误详情。

---

## 开发与测试

[架构与维护指南](./docs/architecture.md) 介绍模块分工、缓存 v1 的兼容边界和各类改动的验证方法。

```bash
uv sync --all-extras --dev
uv run pytest -v              # 离线单元测试与合成视频测试
uv run pytest -v -m smoke     # 真实网络端到端验收测试
uv run ruff check src tests
uv run mypy src
```

## 开源协议

[MIT](./LICENSE)
