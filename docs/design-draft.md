# vidprism — 开源调研与设计初稿

> **Prism（棱镜）隐喻**：把同一条视频折射成「原生视频 / 轻音轨 / 场景拼图 / 文本与社区信息」几道光谱，让搭载不同模型、运行在不同宿主环境中的 AI Agent 自己挑选最合适的通道消费视频内容。
>
> 通用底层面向任意视频链接与本地视频文件，同时把 **Bilibili（B 站）体验作为一等公民** 打磨到位。

---

## 一、项目缘起与真实痛点

这个想法来自实际使用多种 AI Agent 审片、看 B 站视频时连续踩中的 4 个工程现实问题：

1. **模型多模态能力 ≠ Agent 宿主工具能力**
   - 同一个支持原生视听的模型，在不同宿主里的输入能力差异极大：例如某些 CLI 宿主（如本地 Codex）只暴露图片读取工具（`view_image`），而另一些宿主（如 Antigravity 的 `read_file`）原生支持读取 `.mp4` 视频和音频文件。
   - 模型在没有引导时，容易误判自己当前宿主的实际文件输入边界。
2. **原生视频宿主缺少体积与时长护栏**
   - 宿主原生读视频通常有严格的单文件体积上限（例如 Antigravity 为 100 MB）以及上下文成本约束。
   - 一条 4 分钟的 B 站 1080p60 视频很容易超过 110 MB 直接报错；而 30–60 分钟的长视频即便压缩进体积上限，直接整片塞进上下文也会迅速耗尽 token。
3. **纯文本/字幕流水线在「非口播视频」上会失真**
   - 动画、二创 MV、实机演示、桌面电影等视频往往**没有软字幕**，核心信息与情绪全部藏在画面硬字幕、镜头语言、配乐和拟音里（典型案例：B 站短片 `BV1SvUTzGEzD`）。只抽软字幕或纯做 ASR 会丢失几乎全部精髓。
4. **纯图片宿主缺少“省 token 且可读”的视觉原语**
   - 如果直接抽几十张散图，既浪费工具调用次数又撑爆视觉上下文；模型真正需要的是「场景切换检测 + 带时间戳的 3×3 / 4×4 拼图（contact sheet）+ 按需单帧高清放大」。

---

## 二、开源生态竞品调研（避免重复造轮子）

在动手前，对 **Agent CLI/Skills、MCP Server、DeepSeek Harness、QQ 机器人（AstrBot / NoneBot2 / Koishi）** 四个生态做了横向调研：

| 生态 | 代表项目 | 核心能力 | 边界与未覆盖之处 |
|---|---|---|---|
| **Agent CLI + Skill** | [`jackwener/bilibili-cli`](https://github.com/jackwener/bilibili-cli) | 非常成熟的 B 站 CLI + `SKILL.md`（支持 `npx skills add`、`uv tool install`）。覆盖搜索、视频信息、字幕、评论、登录态（浏览器 Cookie / 扫码 `bili login`）、互动、`--yaml` 省 token，以及基于 `PyAV` 的 `[audio]`（偏 ASR 分段） | 定位偏**平台浏览、社区互动与文本优先**；刻意不做视频下载、控体积压制与画面拼图 |
| **本地视频分析 / MCP** | [`cctv2333/vidlens`](https://github.com/cctv2333/vidlens) / `dsh-vidlens` | 本地优先的视频取证分析工具（MCP Server + DSH 插件）：字幕、抽帧、OCR、声音标签、B 站公开评论，强调不下载整片 | 偏重 MCP 架构与“拆解取证”范式，不向原生视频/音频宿主交付控体积成片或音轨 |
| **看图型 MCP** | [`Liber1917/bilibili-watch-mcp`](https://github.com/Liber1917/bilibili-watch-mcp) | 基于 `yt-dlp`，提取字幕、弹幕、关键帧拼图（contact sheet）与单帧高清图 | 绑定 MCP 配置；无原生视频控体积通道与纯音轨模式，无跨宿主模态指引 |
| **文本型 MCP** | [`huccihuang/bilibili-mcp-server`](https://github.com/huccihuang/bilibili-mcp-server) / [`lesir831/bilibili-video-info-mcp`](https://github.com/lesir831/bilibili-video-info-mcp) | 元数据、字幕、弹幕、评论检索（需 `SESSDATA`） | 纯文本，不含音视频与画面消费 |
| **DeepSeek Harness** | [`moxingovo/dsh-bilibili`](https://github.com/moxingovo/dsh-bilibili) | 面向 DSH 的插件：搜索、元数据、字幕、播放直链、实拍抽帧、全量弹幕、评论（匿名 + 可选 `SESSDATA`） | 绑定 DSH 插件体系；仍停留在“文本 + 抽帧”范式 |
| **ClawHub / 笔记流** | `bilibili-summarizer` / `bilibili-video-notes-skill` | 面向网课/口播的总结与笔记流水线（字幕/ASR + 去重抽帧 + 导出文档） | 流程写死为“生成文字笔记”，无法发挥原生视听模型能力 |
| **QQ 机器人生态** | AstrBot (`biliread` / `Bilibili-Full-Featured` / `bilibili_ai_bot`)、NoneBot2 (`bilichat` / `parsehub`)、Koishi (`bilibili-videolink-card`) | 实战沉淀丰富的 B 站短链解析、卡片、热评、弹幕词云与风控降级经验 | 强耦合 IM 机器人框架，无法直接作为通用编程 Agent Skill 使用 |

### 调研结论：真正的差异化定位

- **绝不重复造的轮子**：不从零重搓大而全的 B 站社区互动客户端（如关注、点赞、投币、WBI 全量社区接口），这部分 [`jackwener/bilibili-cli`](https://github.com/jackwener/bilibili-cli) 已经非常成熟。
- **`vidprism` 的核心空白点**：
  1. **零 MCP、纯 `SKILL.md` + 轻量 CLI**：一次安装即可跨 Antigravity、Codex、Claude Code、DeepSeek Harness 等主流 Agent 复用。
  2. **把「原生视频控体积/切片」「轻音轨」「场景拼图 + 单帧放大」「元数据/字幕/弹幕/热评」做成平级的一等货架**，明确把“选哪种模态”的判断权交还给 Agent 自身。
  3. **通用底座 + B 站一等体验**：底层兼容任意 URL（B 站、YouTube、X 等，经由 `yt-dlp`）与**本地视频文件**（本地剪辑样片审阅也能直接受益），同时把 B 站特有的多 P、短链（`b23.tv`）、软/AI 字幕、高能弹幕、热评与登录态体验做透（且支持与 `bilibili-cli` 优雅协作）。

---

## 三、核心设计原则

1. **决策归模型，原语归工具**
   - 工具不做死板的 `if/else` 替模型决定模态；工具只提供干净、可预测、token 友好的多模态交付物原语。
   - `SKILL.md` 充当**「宿主避坑与决策手册」**：引导模型先自查当前宿主的文件读取工具支持哪些格式与上限，先拉轻量信息包再按视频类型和用户需求决定是否升级到视频/音频/拼图。
2. **先轻后重，可控预算**
   - 默认先用 1–2 秒拉取轻量的第 0 档文本信息包，再按需获取媒体。
   - 对长视频提供明确的安全护栏：避免整片下载压垮磁盘与上下文，优先支持 `--start` / `--end` 精准区间切片。
3. **优雅降级，跨平台开源友好**
   - 不能假设所有开源用户的环境都装齐了全部依赖或配置了浏览器 Cookie。
   - 缺失 `ffmpeg` / `yt-dlp` / 登录态时，返回清晰的结构化状态与可用降级路径，而不是直接崩溃。
   - 凭据与临时媒体文件严格隔离在用户本地配置/缓存目录，绝不污染项目仓库。

---

## 四、初步能力模型（给 Agent 的 4 个标准货架）

> 以下为初步构想，具体命令名、参数与输出格式待新会话中细化定稿。

1. **`info`（第 0 档：统一信息包，所有宿主必用）**
   - 输出紧凑的结构化文本（YAML/JSON）：标题、作者、时长、分辨率/可用流概览、简介、标签、多 P 列表、软字幕可用性。
   - B 站增强：置顶评论与热评摘要、高密度弹幕摘要、软/AI 字幕拉取。
   - 辅助线索：提示该视频是否有可用软字幕、总时长与预估各档位体积，帮模型决定下一步。
2. **`watch`（第 1 档：原生视频 + 音频，面向支持原生读视频的宿主）**
   - 优先直拉接近目标体积的合适清晰度流（如 720p30，尽量免重编码提速）。
   - 若超过 `--max-mb`（默认如 `80` MB，给 100 MB 上限留余量），自动调用 `ffmpeg` 按目标码率缩放压制。
   - 支持 `--start` / `--end` 区间切片，应对长视频精看。
3. **`listen`（第 2 档：轻量音轨，面向支持音频输入的宿主或口播/播客场景）**
   - 导出低体积单声道音轨（如 `64k` `.m4a` / `.mp3`，10 分钟约 4–5 MB），支持 `--start` / `--end` 切片。
4. **`frames`（第 3 档：视觉拼图 + 单帧精看，面向仅图片宿主或快速浏览长片）**
   - 结合场景切换检测（scene change）与兜底均匀采样，自动拼接带时间戳的 `3×3` / `4×4` 高清拼图（contact sheet），用极少图片覆盖全片。
   - 提供 `--at 02:36`（或时间段）单帧原分辨率抽取，用于放大阅读拼图中看不清的小字/硬字幕。

---

## 五、B 站非视频信息的边界切分（已初步敲定）

坚持 **「单装 `vidprism` 即可闭环看片 + 与 `bilibili-cli` 正交软协作」**，不硬依赖上游、也不重造平台级轮子：

1. **第一层：视频本体附带信息 → `vidprism` 内置（零额外依赖）**
   - 直接通过底层 `yt-dlp` 一次获取：标题、UP 主、发布时间、时长、简介、标签、多 P 列表、可用清晰度流与预估文件体积、软字幕，以及 B 站原生弹幕（`danmaku.xml`，用于生成高频弹幕/高能时间段摘要）。
   - 与 YouTube / 本地视频保持统一数据结构，无需二次请求。
2. **第二层：B 站特有社区信息 → 轻内置只读增强 + 软协作 `bilibili-cli`**
   - **`vidprism` 自身只内置极薄一层只读接口**：拉取热评 Top N（含置顶与 UP 主追评）、在用户提供 `--cookies` 时补齐完整登录态评论与软/AI 字幕。匿名状态下如受 B 站风控或条数限制，清晰回报降级状态。
   - **明确不做的边界**：不内置扫码登录（`bili login`）、全站搜索、UP 主动态/关注、点赞投币收藏等平台级社区与写操作功能。
   - **与 `bilibili-cli` 软协作**：在 `SKILL.md` 中注明，如果用户本机同时装有 `jackwener/bilibili-cli`，需要找视频、看动态、或免额外配置读取完整账号态社区数据时，Agent 可自然配合调用；未安装时 `vidprism` 仍能独立覆盖 90% 以上的 B 站看片需求。

---

## 六、已拍板的架构决策

以下决策已全部确认，新会话可直接按此落地工程骨架与 MVP：

1. **技术栈与分发形态**
   - **Python 正式包**（`pyproject.toml`，支持 `uvx` / `pipx` / `pip` 安装），将 `yt-dlp`、`Pillow`、轻量 HTTP 客户端等直接作为 Python 依赖自动随包装好，大幅降低开源用户门槛。
   - 同仓附带标准 **`SKILL.md`**（支持 `npx skills add` 及 `~/.agents/skills/` 跨 Agent 自动发现，覆盖 Antigravity、Codex、Claude Code、DeepSeek Harness 等）。
   - 结构化文本输出默认采用省 token 的紧凑格式（如 YAML / 精简 JSON，支持 `--json` / `--yaml` 切换）。
2. **`ffmpeg` 与外部二进制依赖策略**
   - 探测优先级：`FFMPEG_PATH` 环境变量 → 系统 `PATH` → 可选额外依赖 `vidprism[ffmpeg]`（基于 `imageio-ffmpeg` 提供免手动安装的内置二进制）。
   - 若本机均未就绪：`info` 等元数据/文本能力照常可用；`watch` / `listen` / `frames` 优雅降级并输出清晰的跨平台安装指引（`winget` / `brew` / `apt` 或 `uv tool install "vidprism[ffmpeg]"`），绝不裸抛栈追踪。
3. **缓存、临时文件与工作区洁净度**
   - 下载与生成的视频、音轨、拼图默认落到**用户缓存目录**（如 `~/.cache/vidprism/<视频ID>/` 或系统标准缓存目录），按视频 ID 自动复用，避免同视频连续调用 `info` → `frames` → `watch` 时重复下载。
   - 支持 `--out <dir>` 显式覆盖输出位置，并提供 `vidprism clean` 清理缓存。
   - 严禁在当前工作目录悄悄生成临时媒体文件，避免污染用户 Git 仓库。
4. **Cookie / 登录态边界（默认安全、显式启用）**
   - 优先级：`--cookies <path>` → `VIDPRISM_COOKIES` 环境变量 → 显式指定 `--cookies-from-browser <browser>` → 匿名降级。
   - 默认不主动窥探浏览器数据库（规避隐私顾虑以及 Windows 新版 Chrome App-Bound Encryption 导致的默认报错），匿名状态下遇到 B 站登录限制时给出结构化提示。
5. **文档与 `SKILL.md` 语言定位**
   - **双语文档**：英文为主 `README.md` + 中文 `README.zh-CN.md`。
   - **`SKILL.md`**：使用简洁、低 token 消耗的英文编写，同时保留 B 站 / Bilibili 等中英双语触发关键词，兼顾全球与中文 Agent 生态。

---

## 七、MVP 范围与首个验收清单

建议第一阶段 MVP 聚焦把 4 个标准货架 + `clean` 跑通，并用三类真实样例做端到端验收：

1. **无软字幕、强画面+配乐的 B 站中短视频**（如 `BV1SvUTzGEzD`）：验证 `info`（含弹幕摘要与热评）、`watch --max-mb 80`（自动控体积压制）、`frames`（场景检测 3×3 时间戳拼图 + `--at` 单帧高清放大）。
2. **有软字幕 / 口播为主的 B 站中长视频**：验证 `info` 软字幕拉取、`listen` 轻音轨与 `--start` / `--end` 长视频区间切片护栏。
3. **本地 `.mp4` 视频文件**：验证脱离网络的通用能力（直接走 `watch` 压缩切片、`listen`、`frames`）。

并分别在 **原生视频宿主（Antigravity）** 与 **仅图片宿主（如本地 Codex）** 上实测验证 `SKILL.md` 是否能正确引导模型自主挑选合适通道。
