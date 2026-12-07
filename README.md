# MissAV 视频采集下载

## 解决了missav不能使用各种工具下载的问题
- 仓鼠症朋友们又有救了
- missav不能下载的原因，经鉴定之后是因为nurrit的反爬问题，本工具通过获取浏览器中uuID的形式解决了此问题
- 这是一个单机小工具：Chrome 里点播放，扩展自动把地址和页面资料记下来；有空再批量下成 mp4
- 采集在你自己的 Windows 电脑上。下载可以在这台电脑上跑，也可以在 NAS 上跑
- 开 MissAV 需要梯子，下载不需要梯子
- 刮削已经能用！采集时就会写好 NFO 和封面，不需要再靠别的刮削器
- JAVSP可以作为补充，但是确实没必要再折腾一次了！
- **NAS 下载入库后自动出中文字幕**：本地 ASR → 在线字幕下载与时间轴对齐（免梯子）→ LLM 翻译兜底，详见 [字幕流水线](#字幕流水线)（本机 `download_missav.py` 下载默认不挂字幕钩子，需手动 `subtitle_pipeline.py`）

---

## 使用指南

0. **前置**：安装依赖 + ffmpeg（合并 mp4 用，需在 PATH 里能直接跑 `ffmpeg`）
1. **Chrome 扩展**：`chrome://extensions` → 开开发者模式 → 「加载已解压的扩展程序」→ 选本仓库 `chrome_extension` 文件夹
2. **采集**
   1. 准备好要下载的 tab，用 Chrome 统一打开之后，关掉所有页面
   2. 终端执行：`python download_missav.py --collect`
   3. 重新打开所有 tab（`Ctrl+Shift+T`）
   4. 逐个点播放。资料齐全会写入 `pending/{番号}/`，终端标为 `ready`
   5. 采完后按 Enter 结束采集
   6. 如果没有嗅探到：先点一下播放；还不行请提交 issue，我看看是不是出了新格式
3. **下载**：本机 `python download_missav.py --download-only`；成片要自动出字幕请用 [NAS 下载](#nas-download)（`.env` 字幕开关默认开）
4. 改过扩展后，到 `chrome://extensions` 点「重新加载」
### 关于参数的问题请去问你的 AI
---

## 我最后决定让AI写一个详细介绍
**但是我依然建议你直接问你的AI比较好**

## 第一步：采集

```powershell
pip install -r requirements.txt
python download_missav.py --collect
```

1. Chrome 打开 MissAV 影片页，**点一下播放**
2. 扩展抓到 m3u8，并读取页面上的标题、女优、类型、日期、简介、发行商和封面
3. 这些都有时，写入 `pending/{番号}/`，清单标为 `ready`
4. 缺任何一项则标为 `incomplete`，不会下载
5. 采够了，回终端按 **Enter** 结束

`pending/{番号}/` 里会有：

- `movie.nfo`
- `poster.jpg`、`fanart.jpg`
- `metadata.json`
- `job.json`

导演、男优、标签、日文标题、系列，页面上有就会写上。女优名如果带括号，括号里的别名会去掉。有「显示更多」时，扩展会先点开再读简介。

```mermaid
sequenceDiagram
  participant You as 你
  participant Chrome as Chrome扩展
  participant Script as collect脚本
  participant Pending as pending目录
  You->>Script: 运行 --collect
  You->>Chrome: 打开视频并点播放
  Chrome->>Script: 上报地址和页面资料
  Script->>Pending: 资料齐全则写入 NFO 和封面
  You->>Script: Enter 结束
```

---

## 第二步：下载

```powershell
python download_missav.py --download-only
```

只下载清单里 `ready`、并且 `pending/{番号}/` 已经有 NFO 和封面的条目。

- 默认最多同时下 4 个视频，每个视频 20 个分片线程
- 视频先下到 `.env` 里的 `DOWNLOAD_DIR`（硬盘）。没配则落在项目内 `downloads/`
- 下完一个会马上合并 mp4，**需要 ffmpeg**；合并时下载槽可以接下一个
- 合并后把时长写进 NFO，再把 `pending/{番号}/` 整夹搬到 `{JAV_LIBRARY_DIR}/JAV/{女优}/[番号] 标题/`
- **本机这条命令只负责下载入库**，不会自动跑 ASR/字幕；字幕请走 NAS `download_missav_nas.py --download-only`，或入库后手动 `subtitle_pipeline.py retry <mp4>`
- 片库目录在 `.env` 的 `JAV_LIBRARY_DIR`。NAS 上跑则用 `NAS_DOWNLOAD_DIR` 和 `NAS_JAV_LIBRARY_DIR`
- 默认开进度页，终端会打印地址，自己点开即可（一般是 `http://127.0.0.1:8777`）
- 不想要网页：加 `--no-web`

NAS 上跑见 [NAS 下载](#nas-download)。

```mermaid
flowchart TD
  start[读 check_list2] --> queue[只要 ready]
  queue --> down[下分片到硬盘]
  down --> merge[合并mp4]
  merge --> move[搬入片库]
  move --> next[下一个任务]
  down -.->|槽位空出| next
```

---

<a id="nas-download"></a>

## NAS 下载

采集还是在 Windows 上做。下载改到 NAS 宿主机跑 `download_missav_nas.py`。

NAS 上用 Python urllib 拉分片。系统 curl 容易被 Cloudflare 403。

`.env` 要填：

- `NAS_DOWNLOAD_DIR`：下载用的硬盘目录
- `NAS_JAV_LIBRARY_DIR`：片库

SSH 前台跑，断开就会停。批量用 nohup：

```bash
ssh user@<NAS地址>
cd /path/to/download_from_missav
mkdir -p logs
nohup python3 -u download_missav_nas.py --download-only \
  >> logs/missav_nas_$(date +%Y%m%d_%H%M%S).log 2>&1 &
echo "started pid $!"
```

进度页：`http://<NAS地址>:8777`

**入库后字幕（默认自动）**：进程启动时会按 `.env` 武装字幕钩子（`SUBTITLE_ASR` / `SUBTITLE_ONLINE` / `SUBTITLE_TRANSLATE`，默认均为开）。每部片子 shelve 成功后后台起 worker，日志应出现一行 `字幕流水线: ASR=开 …`；观测 `logs/subtitle_pipeline.log`、`logs/translate_queue.log`。LLM 兜底需配 `SUBTITLE_TRANSLATE_*` 或 `tool_video_transcript/.env` 的 `LLM_*`。

本机 `--collect` 更新清单之后，要**重启**这个进程才会吃到新条目（启动时只读一次 `check_list2.json`）：

```bash
pgrep -af download_missav_nas || echo "未在跑"
pkill -f download_missav_nas.py || true
sleep 1
# 确认已退出后再 nohup 启动（命令同上）
```

批次结束后会对失败任务低并发多轮重试，仍失败的写入 `logs/download_failed_*.log`（分片可续传）。

可选 NAS 参数：`--asr` / `--no-asr`、`--translate` / `--no-translate`（覆盖 `.env` 字幕开关）。

更细的说明在 `download_missav_nas.py` 文件最上面。

[回到使用指南](#使用指南)

---

<a id="依赖与配置"></a>

## 依赖与配置清单（开源部署版）

> 面向新部署的完整清单。已在 NAS 上跑通的实例**无需任何操作**；换机器/新装时对照。

### 1. 系统依赖

| 依赖 | 用途 | 安装 |
|---|---|---|
| Python 3.11+ | 主程序 | — |
| `ffmpeg` + `ffprobe` | 合并 mp4、剥离音频 | PATH 里能直接跑 `ffmpeg` 即可 |
| Python 包 | `pip install -r requirements.txt` | 下载侧 |
| ASR 框架 | 与仓库**同级**的 `tool_video_transcript` 项目（本仓库未内置；NAS/本机各一份，`.venv` + funasr + torch） | 字幕侧 |

### 2. 模型权重（ASR）

- SenseVoiceSmall + fsmn-vad（约 1GB），首次运行由 funasr 从 **ModelScope 自动下载**（国内直连免梯子）
- 默认 CPU 转写（一部 2 小时片约 2-4 小时）；有 N 卡设 `VTRANS_DEVICE=cuda` 提速
- 在线字幕站与本地 ASR **不需要 LLM API**；仅走 **LLM 翻译兜底** 时需自配 OpenAI 兼容接口

### 3. 需要自行填写的配置

**`.env`（本仓库）：**

| 配置 | 必填 | 说明 |
|---|---|---|
| `DOWNLOAD_DIR` / `JAV_LIBRARY_DIR` | 本机 | 下载临时目录 / 片库 |
| `NAS_DOWNLOAD_DIR` / `NAS_JAV_LIBRARY_DIR` | NAS | 同上 |
| `SUBTITLE_ASR` | 否 | 入库后自动 ASR（默认开） |
| `SUBTITLE_ONLINE` | 否 | 优先下载在线中文字幕（默认开） |
| `SUBTITLE_TRANSLATE` | 否 | LLM 翻译兜底（默认开） |
| `SUBTITLE_TRANSLATE_BASE / KEY / MODEL` | **用翻译时必填** | 任意 OpenAI 兼容接口（OpenRouter / DeepSeek / Gemini / 自建均可）；留空则读 `tool_video_transcript/.env` 的 `LLM_*` |
| `SUBTITLE_TRANSLATE_MAX_SEGMENTS` | 否 | 每个翻译请求的最大段数，默认 1200 按 super-vl 实测；**换模型务必按 .env 里的公式重算**（模型输出速度 × 网关超时 ÷ 每段 token） |
| `SUBTITLE_ASR_SLOTS` | 否 | ASR 并发数，NAS 4 核 CPU 建议 2 |
| `SUBTITLE_WAV_CACHE` | 否 | wav 缓存树位置，默认 `/vol4/.../缓存` |
| `VTRANS_PROJECT_DIR` | 否 | `tool_video_transcript` 路径，默认同级目录 |

**性能旋钮（环境变量，均可选）：** `VTRANS_TRANSLATE_WORKERS`（并发，付费接口可调大）、`VTRANS_TRANSLATE_INTERVAL_S`、`VTRANS_TRANSLATE_DAILY_BUDGET`（每日请求预算，默认 0 不限——用免费模型时建议设为服务商日限的 95%）

### 4. 网络要求

| 目标 | 直连 | 说明 |
|---|---|---|
| subtitlecat.com（在线字幕） | ✅ 国内直连 | 免登录、无 API |
| ModelScope（模型权重） | ✅ 国内直连 | 仅首次下载 |
| LLM 接口（OpenRouter 等） | ⚠️ 视服务商 | OpenRouter 在部分地区需代理；DeepSeek 等国内服务直连 |

### 5. 运行注意事项

- **磁盘**：wav 缓存每部 2 小时片约 230MB，长期会增长，需自行清理
- **权限**：wav 缓存树属主与运行下载守护的用户一致最佳；其他用户自动回退任务目录本地抽音频（功能无损）
- **最佳实践**：字幕相关守护（`queue_supervisor.sh` / `asr_sweeper_supervisor.sh`）均为可选组件——不开也能用，入库钩子照样给新片出字幕，只是历史积压不会自动补

[回到使用指南](#使用指南)

---

<a id="字幕流水线"></a>

## 字幕流水线（2026-11-25）

**在 NAS 上**跑 `download_missav_nas.py --download-only` 且 `.env` 开关为开时，片子入库后会自动出中文字幕（无需再挂第二条命令）：

```
入库 → ① 本地 ASR 转录 → ② 在线字幕下载并对齐（免费） → ③ LLM 翻译兜底
```

- **① 本地 ASR**：SenseVoiceSmall 转写日语，生成 `transcript.json`（约 2–4 小时/部，CPU）；必要时导出 `{主名}.ja.srt`
- **② 在线字幕**：subtitlecat.com 按番号搜现成中文字幕（免登录、国内直连）。用 ① 的转录做**语音活动互相关对齐**，自动计算并应用时间偏移（片源版本差几分钟也能对上）；命中则写 `{主名}.zh.srt`，**不再走 ③**
- **③ 翻译兜底**：② 找不到或对不齐时，`tool_video_transcript/scripts/translate_queue.py` 日→中（任意 OpenAI 兼容接口，`SUBTITLE_TRANSLATE_BASE/KEY/MODEL`）；也可把 `BASE` 指到本机 Unsloth/vLLM 等本地服务

本机 `download_missav.py --download-only` **不会**在启动时 `arm()` 钩子；片库已有成片可用下文「手动命令」补拉。

产物（视频同目录，飞牛/Emby 按后缀识别语言）：`{主名}.zh.srt`（中文）+ `{主名}.ja.srt`（日语）

### 开关（`.env`，默认全开）

| 配置 | 说明 |
|---|---|
| `SUBTITLE_ASR` | 是否转录（日语原文） |
| `SUBTITLE_ONLINE` | 是否优先下载在线中文字幕 |
| `SUBTITLE_TRANSLATE` | 对不齐/找不到时是否 LLM 翻译兜底（需配接口） |
| `SUBTITLE_TRANSLATE_BASE / KEY / MODEL` | LLM 接口（留空则读 `tool_video_transcript/.env` 的 LLM_*） |

NAS 下载入口可用 `--no-asr` / `--no-translate` 临时覆盖。字幕步骤全部 best-effort，**失败不影响下载**。

### 手动命令（NAS 上）

```bash
cd /path/to/download_from_missav
# 单片补拉 / 全库扫补（默认只打印清单，加 --run 实跑）
python3 subtitle_pipeline.py retry "/vol1/.../[番号] 标题/番号.mp4"
python3 subtitle_pipeline.py backfill
# 常驻守护（自动清 ASR 积压，supervisor 防崩溃）——可选
nohup bash scripts/asr_sweeper_supervisor.sh >> logs/asr_sweeper_supervisor.log 2>&1 &
nohup bash ../tool_video_transcript/scripts/queue_supervisor.sh >> logs/queue_supervisor.log 2>&1 &
```

[回到使用指南](#使用指南)

---

### 任务状态（中断了也不怕）

```mermaid
flowchart LR
  incomplete[incomplete资料不全] --> ready[ready待下]
  ready --> downloading[downloading下载中]
  downloading --> download_done[download_done待合并]
  download_done --> downloaded[downloaded完成]
```

`incomplete` 不会进入下载。补全页面资料后重新采集，才会变成 `ready`。

下次再跑时的优先顺序：

1. `download_done` → **只合并**，不再下分片
2. `downloading` → **接着下**
3. `ready` → 新任务

---

## 常用参数

| 参数 | 干啥用 |
|------|--------|
| `--workers 20` | 每个视频分片线程数（默认 20） |
| `--parallel 4` | 同时下载几个视频（默认 4） |
| `--max-segments 5` | 只下前几片，测通流程用，不入库 |
| `--no-web` | 关掉进度页 |
| `--web-port 8777` | 改进度页端口 |
| `--output 某目录` | 换视频临时目录（默认 `.env` 的 `DOWNLOAD_DIR`） |
| `--check-list 路径` | 换 checklist JSON（默认 `check_list2.json`） |
| `--keep-segments` | 合并后保留分片目录（默认删） |
| `--no-shelve` | 下完不搬入片库 |
| `--url URL --uuid UUID` | 单条下载，跳过采集清单 |
| `--title 标题` | 配合 `--url --uuid` 指定文件名 |

**仅 `download_missav_nas.py`：**

| 参数 | 干啥用 |
|------|--------|
| `--asr` / `--no-asr` | 覆盖 `.env`：入库后是否自动 ASR |
| `--translate` / `--no-translate` | 覆盖 `.env`：在线字幕失败时是否走 LLM 兜底 |

---

## 文件大概长什么样

| 东西 | 说明 |
|------|------|
| `chrome_extension/` | Chrome 扩展 |
| `pending/{番号}/` | 采集定稿的 NFO 和封面（已 gitignore） |
| `check_list2.json` | 采集清单（本机文件，已 gitignore） |
| `downloaded_jav.txt` | 片库已有番号缓存，下载前跳过重复（已 gitignore） |
| `subtitle_pipeline.py` / `online_subtitles.py` | 字幕编排与在线字幕对齐 |
| `.env` | 本机路径（由 `.env.example` 生成，勿提交） |
| `.env.example` | 配置模板（可提交） |
| `missav.ws_cookies.txt` | Cookie（敏感，勿提交） |

`.env` 里要填的路径：

| 配置 | 用途 |
|------|------|
| `DOWNLOAD_DIR` | 本机下载用的硬盘目录 |
| `JAV_LIBRARY_DIR` | 本机片库 |
| `NAS_DOWNLOAD_DIR` | NAS 下载用的硬盘目录 |
| `NAS_JAV_LIBRARY_DIR` | NAS 片库 |

`pending/` 不用配，就在项目目录里。

---

## 一句话上手

```powershell
pip install -r requirements.txt
# 确保 ffmpeg 在 PATH；Chrome 加载 chrome_extension
python download_missav.py --collect          # 点播放，顺手刮削
python download_missav.py --download-only    # 本机下完入库（不自动字幕）
# NAS 上：download_missav_nas.py --download-only → 入库 + 自动字幕（见 NAS 下载）
```

更细的终端说明写在 `download_missav.py` / `download_missav_nas.py` 文件最上面。

---

## 免责声明

本工具仅供个人学习与技术研究。请遵守所在地法律法规及目标网站服务条款，勿用于任何侵权或商业用途。下载什么、存哪里、怎么用，你自己决定并自行承担后果。
