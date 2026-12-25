# vidprism 架构与维护指南

命令行程序和 `python -m vidprism` 共用 [CLI 入口](../src/vidprism/cli/main.py)。源码位于 `src/vidprism/`。修改行为时，先按下表定位代码和测试。

| 要改的行为 | 主要实现 | 回归测试 |
| --- | --- | --- |
| 参数、输出格式、退出码 | `cli/common.py`、各命令模块、`output.py` | `tests/test_cli.py`、`tests/test_compatibility.py` |
| 时间戳或帧号单帧查询 | `pipelines/frames/singles.py`、`extraction.py` | `tests/frames/test_singles.py`、`test_timeline.py` |
| 拼图选帧和排版 | `pipelines/frames/sampling.py`、`tiles.py`、`rendering.py`、`sheets.py` | `tests/frames/` |
| 缓存命中、重名和并发发布 | `cache/keys.py`、`index.py`、`naming.py`、`artifacts.py` | `tests/cache/` |
| 缓存清理与报告 | `cache/lifecycle.py`、`cli/clean.py` | `tests/cache/test_lifecycle.py` |
| 登录、验证、凭据选择与同步 | `auth/service.py`、`auth/` 下的适配模块、`cookies.py` | `tests/auth/` |
| 本地媒体探测与降级 | `media_tools.py`、`providers/local.py` | `tests/test_media_tools.py`、`tests/test_info.py` |

## 依赖与公共接口

- `cli/` 负责 Click 选项、终端交互和结构化输出。命令调用媒体流水线、认证服务或缓存清理函数。业务模块不导入 CLI。
- `pipelines/` 组合数据源、缓存与媒体工具。`providers/` 获取本地或远端数据。缓存模块只处理来源标识、命令、参数和文件，无需了解采样、编码或登录流程。
- `models.py` 和 `errors.py` 定义共享类型。各包的 `__init__.py` 显式导出兼容接口，包括 `vidprism.cli:main` 和 `vidprism.pipelines.frames.run_frames`。测试替换依赖时，修改调用点实际引用的符号。

## 抽帧与时间轴

[run_frames](../src/vidprism/pipelines/frames/pipeline.py) 调用 `validation.py` 校验参数。一次调用共享一个 `FrameContext`。拼图用同一份 `SheetOptions` 计算缓存键和生成图片，避免采样参数的舍入规则分叉。

- `--at` 使用整数毫秒，`--frame` 使用从零开始的整数帧号。单帧查询先去重并批量查缓存，只解码缺失项。结果按原请求顺序展开，保留重复帧与越界警告。
- 拼图先由 `tiles.py` 获取视频并选择采样方式，再由 `extraction.py` 解码、`rendering.py` 排版。`sheets.py` 负责缓存和最终返回值。远端已截取片段时，片内寻址与原视频显示时间分别计算。

## 缓存 v1 与发布边界

[缓存契约版本](../src/vidprism/cache/keys.py) 和 [索引格式版本](../src/vidprism/cache/index.py) 当前均为 `1`。前者参与缓存键计算，后者标识索引文件格式。日常代码提交和应用版本升级无需同步递增这两个值。

1. 编码、下载和渲染先生成临时文件。发布时，[publish_artifact_batch](../src/vidprism/cache/artifacts.py) 获取输出目录锁，读取索引并复查可复用项，避免重复发布其他进程刚完成的产物。
2. 在同一把锁内分配文件名，保护无归属文件。逐个原子替换目标文件，每批最多写一次 `.vidprism_cache.json`。读取时校验缓存键、来源、命令、版本、文件归属和字节数。字节数相同的内容改动无法通过长度检查发现。
3. 提交前出现异常时，按相反顺序移除新文件、恢复旧文件。若回滚本身失败，错误中会给出未恢复的路径和可用备份位置。断电、强制结束进程、其他程序绕过目录锁写入均可能留下不完整的批次。
4. 索引写入失败时，纯新增产物保留并返回警告。若本批覆盖已有索引记录的文件，则报告 `CACHE_PUBLISH_FAILED` 并尝试回滚，避免旧元数据指向新内容。

### 单机开发期间的更新流程

正式发布前保持缓存契约 v1。每次更新本机使用的 CLI 后，运行以下命令清理并复查用户缓存。开发测试使用临时目录，执行测试无需清空真实缓存。

```bash
vidprism clean
vidprism clean --dry-run --json
```

`clean` 处理当前用户缓存根目录下的条目，环境变量 `VIDPRISM_CACHE_DIR` 可以覆盖根目录。外部 `--out` 目录里的文件和索引会保留。验证不兼容的开发改动时可使用新的临时输出目录。开始支持其他用户后，若改动会导致旧结果被误用，应在发布前评估升级契约版本或迁移数据。

清理失败时，检查 `entries` 中标为 `failed` 的条目。部分成功返回 `partial` 和退出码 `0`，全部失败返回 `error` 和退出码 `4`。两种情况都会返回 `CACHE_CLEAN_FAILED`。

## 登录与凭据

[认证服务](../src/vidprism/auth/service.py) 协调扫码、验证、保存和同步。`auth/qr.py` 负责二维码与单次查询。交互模式持续轮询并通过回调通知终端，`--poll` 每次只查询一次。二维码和提示写入标准错误，标准输出保留给 YAML 或 JSON。

`auth import` 默认进行一次在线验证。明确判定无效时保留原凭据。`--no-verify` 仍检查本地文件和必需字段，跳过在线验证，返回的 `account.verified` 为 `null`。需要确认有效性时运行 `vidprism auth status`。

## 验收

```bash
uv sync --locked --all-extras --dev
uv run --locked ruff check src tests
uv run --locked mypy src
uv run --locked pytest -q
uv run --locked pytest -q -m smoke
uv build
```

默认测试使用合成视频和隔离的缓存、配置及凭据目录。`smoke` 包含两个访问 B 站的用例和一个本地端到端用例。仅验证本地流程可运行 `uv run --locked pytest -q -m smoke -k local`。

修改缓存格式或命令入口后，在独立环境安装构建出的 wheel。用旧版和新版依次处理同一个文件、同一组参数和同一个临时输出目录，再换空目录交换写入与读取顺序。两次读取都应命中，除 `cached` 外返回内容一致，索引保持不变。
