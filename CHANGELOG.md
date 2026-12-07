# Changelog

本文件记录项目的重要变更，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)。

## [2026-12-08]

### Changed

- 文档：`README.md`、`PROJECT_PROGRESS.md`、`字幕流水线集成计划.md`、`CLAUDE.md`（本地）、`download_missav.py` / `download_missav_nas.py` 文件头——统一字幕顺序为 **ASR → 在线对齐 → LLM 兜底**；写明 **仅 NAS 下载入口** 默认 `arm()` 自动出字幕，本机下载需 `subtitle_pipeline.py` 补拉。

## [2026-11-25]

### Added
- **字幕流水线**：NAS 下载入库后自动出中文字幕，按执行顺序：**本地 ASR → 在线字幕对齐 → LLM 翻译兜底**（中文优先用在线人翻，对不齐才进队列）
  - 新增 `subtitle_pipeline.py`（编排层）：入库钩子自动触发；`run` 单片前台跑、`retry` 单片补拉、`backfill` 全库扫补（默认 dry-run）、`sweeper` 常驻守护定期扫库自动补 ASR
  - 新增 `online_subtitles.py`：subtitlecat.com（免登录、国内直连）按番号下载现成中文字幕，用本地 ASR 转录做**语音活动互相关对齐**，自动计算并应用时间轴偏移（±180s，实测正确恢复 +144.5s / +126.5s / -5.5s 等偏移）；对齐不可信（歧义/覆盖率不足）一律走兜底，不出错字幕
  - 本地 ASR：SenseVoiceSmall + VAD 切窗（复用 `tool_video_transcript`），worker 并发槽位限流（`SUBTITLE_ASR_SLOTS`）
  - 兜底 LLM 翻译：`tool_video_transcript/scripts/translate_queue.py`，接口用户自配（任意 OpenAI 兼容服务，`SUBTITLE_TRANSLATE_BASE/KEY/MODEL`），多片合并批译 + AIMD 自适应 + 断流抢救
  - 常驻守护（supervisor 模式，崩溃 60s 自动拉起、flock 防重复）：`tool_video_transcript/scripts/queue_supervisor.sh`（翻译队列）、`scripts/asr_sweeper_supervisor.sh`（ASR 清扫）
  - 新增开关（`.env`）：`SUBTITLE_ASR` / `SUBTITLE_ONLINE` / `SUBTITLE_TRANSLATE`（均默认开）；NAS 入口对应 `--no-asr` / `--no-translate` 临时覆盖
  - 翻译队列可选每日请求预算 `VTRANS_TRANSLATE_DAILY_BUDGET`（默认 0 不限）
  - 字幕产物：视频同目录 `{主名}.zh.srt`（中文）+ `{主名}.ja.srt`（日语原文），飞牛/Emby 按后缀识别语言

### Changed
  - `download_missav.py` / `download_missav_nas.py`：入库成功后调字幕钩子（best-effort，失败不影响下载）；**仅 NAS 入口** `download_missav_nas.py` 启动时 `subtitle_pipeline.arm()`，本机下载默认不武装
  - 翻译队列重构：删除免费档每日配额/熔断/睡到次日逻辑（接口用户自配后不预设限额），并发/间隔/段数上限全部环境变量化（`VTRANS_TRANSLATE_*`）
  - 失败留痕：ASR/翻译失败写任务目录 `.sp_failed` 标记，`backfill` 扫描优先捞曾失败的

### Notes
- 字幕流水线详细设计与实测数据见 `字幕流水线集成计划.md`（含 13/13 对齐零错误的真值验证记录）
- wav 缓存树（`SUBTITLE_WAV_CACHE`）属主为 colwer，其他用户运行会自动回退任务目录本地抽音频
- 2026-11-25 起片库中文字幕覆盖 3887/3939（98.7%），剩余为 ASR 积压与无音轨片

### Changed
- **采集定稿后再下载（2026-11-01）**
  - **修改原因**：下载完成后再拼 NFO，和网页上的资料对不齐；也不再把成片交给 javsp 刮削
  - 采集时资料齐全（番号、标题、女优、类型、发行日期、简介、发行商、封面）才写入项目 `pending/{番号}/`：`movie.nfo`、`poster.jpg`、`fanart.jpg`、`metadata.json`、`job.json`，清单标 `ready`
  - 缺任何一项标 `incomplete`，不下载。导演、男优、标签、日文标题、系列有则写入
  - 下载只负责分片、合并、用成片补时长，再把该目录搬到 `{JAV_LIBRARY_DIR}/JAV/{女优}/[番号] 标题/`。本机与 NAS 两条下载都如此，不再送入 `_incoming`
  - 视频缓存在 `.env` 的硬盘目录（`DOWNLOAD_DIR` / `NAS_DOWNLOAD_DIR`）。刮削文件留在项目 `pending/`，清空下载缓存不会丢掉已采资料
  - 扩展 `4.3.3`：按详情行采集；简介跳过广告条，有「显示更多」时先点开再读；女优名去掉括号中的别名
  - 扩展更新后需在 `chrome://extensions` 点「重新加载」

### Added
- **MissAV 元数据与入库模式（2026-10-27）**
  - 采集扩展将标题/演员/类别/日期/封面等元数据写入 `check_list2.json`；扩展代码更新后需在 `chrome://extensions` 点「重新加载」
  - 下载后若条目带实质元数据（封面/演员/类别/日期/片商/系列/简介等任一），直接生成 `JAV_LIBRARY_DIR/JAV/{女优}/[番号] 标题/{番号}.mp4`、`movie.nfo`、`poster.jpg`、`fanart.jpg`、`metadata.json`
  - 封面右侧裁剪：横版按宽度 × 0.528 裁右侧写 `poster.jpg`，完整图写 `fanart.jpg`；无 JavSP 也可用
  - `metadata.json` 含 `source`、`scrape_needed`、`errors` 与规范化元数据；`scrape_needed=true`/`errors` 表示建议补充刮削，**不算视频下载失败**
  - 新增依赖 `Pillow>=10.0`（保留 httpx/rich）

### Changed
- **入库流程对接 javsp 刮削（2026-10-21）**
  - **修改原因**：① 成片整理 workflow 已从 Windows 本机迁移到飞牛 NAS（下载、入库、刮削全在 NAS 完成）；② 为兼容 NAS 上 javsp 刮削器的工作流程——javsp 递归扫描片库后按 `JAV/{女优}/[番号] 标题/` 重组归档，片库内再按番号前缀分文件夹（`JAV/{PREFIX}/`）已无意义且会被刮削移空
  - **新优先级**：MissAV 元数据为主入库路径（带实质元数据直达 `JAV/{女优}/[番号] 标题/`，生成 NFO/封面/JSON），JavSP 刮削仅作**可选兜底**处理旧清单/仅标题条目，移入 `_incoming/`
  - 具体变更：片库内不再按番号前缀分文件夹，识别出番号的成片统一平铺到 `JAV/_incoming/`，交由 NAS 上的 javsp 容器刮削后自动归档
  - `missav_tab_check.py`：`move_mp4_to_jav_library()` 入库目标改为 `{jav_root}/_incoming/`；`extract_code_prefix()` 保留仅作展示/日志用途
  - `organize_jav_files.py`：入库目标由 `{PREFIX}` 改为 `_incoming`（新增 `INCOMING_FOLDER` 常量）
  - 无法识别番号的文件仍进 `_UNKNOWN/`（javsp 刮削时也会把识别失败的影片自动移至片库 `_UNKNOWN/`，javsp 侧已配置忽略该目录避免重复扫描）

### Notes
- 日常流程：`--collect` 写入 `pending/{番号}/` → `--download-only` 下载并搬入片库 `JAV/{女优}/[番号] 标题/`
- 路径只在 `.env` 配置：`DOWNLOAD_DIR`、`JAV_LIBRARY_DIR`、`NAS_DOWNLOAD_DIR`、`NAS_JAV_LIBRARY_DIR`。`pending/` 固定在项目目录内
- 去重扫描：`--sync-downloaded` 指向片库（如 `JAV_LIBRARY_DIR` 或 `NAS_JAV_LIBRARY_DIR`）

## [2026-07-18]

### Added
- 新增本地片库名单 `downloaded_jav.txt`：可从本地目录扫描已有片子（`--sync-downloaded`）
- 采集时，本地已有的番号会自动跳过；下载成功后会把番号记进名单
- 采集时终端即时打印每条上报结果（新增、更新、本地已有、清单已有、清晰度忽略）

### Changed
- 下载兜底探测也同时支持这两种清晰度写法
- 默认下载速度提升：同时下 4 部，每部 20 个分片线程依然不会被反爬

### Fixed
- Chrome 扩展升级到 `4.1.0`：能识别更多清晰度路径（如 `720p`、`1280x720`），不再只认一种写法