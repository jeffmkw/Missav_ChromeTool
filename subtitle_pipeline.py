# -*- coding: utf-8 -*-
"""字幕流水线编排层：入库后的 ASR 转录 + 翻译触发。

复用 ../tool_video_transcript（vtrans），本文件只做编排，不实现 ASR/翻译逻辑：

    wav 剥离（16kHz 单声道进缓存树）→ vtrans 转录（no-diarize）→
    确保 translate_queue.py 守护在跑（翻译+导出 zh.srt/ja.srt 由它负责）

两种用法：
1. 入库钩子（download_missav.py / download_missav_nas.py 调用）：
       import subtitle_pipeline as sp
       sp.arm(asr=True, translate=True)      # 启动时按配置武装
       sp.on_video_shelved(video_path)       # 每部入库成功后调用，后台异步处理
2. 命令行：
       python3 subtitle_pipeline.py run <视频> [--no-asr] [--no-translate] [--force]
       python3 subtitle_pipeline.py retry <视频> [--force]     # 单片补拉
       python3 subtitle_pipeline.py backfill [--library DIR] [--run] [--limit N]

配置（本仓库 .env，均有默认值）：
    SUBTITLE_ASR=true                  # 开关：入库后自动 ASR
    SUBTITLE_TRANSLATE=true            # 开关：ASR 后自动翻译（依赖翻译队列）
    SUBTITLE_TRANSLATE_BASE=           # OpenAI 兼容接口地址（默认读 vtrans/.env 的 LLM_BASE_URL）
    SUBTITLE_TRANSLATE_KEY=            # API key（同上回退）
    SUBTITLE_TRANSLATE_MODEL=          # 模型名（同上回退）
    SUBTITLE_TRANSLATE_MAX_SEGMENTS=1200  # 每请求最大段数（备注见 .env.example）
    SUBTITLE_ASR_SLOTS=2               # ASR 并发上限（跨 worker 进程生效）
    SUBTITLE_WAV_CACHE=/vol4/1000/workzone_HDD/媒体项目/缓存
    SUBTITLE_LIBRARY_DIR=              # 片库根（默认 NAS_JAV_LIBRARY_DIR），算 wav 缓存相对路径用

注意：本脚本会被 tool_video_transcript 的 venv python 执行（worker 模式），
因为 vtrans 依赖只装在那个 venv 里。解析器加载不依赖 vtrans，Windows 本机可安全 import。
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
LOG_DIR = PROJECT_ROOT / "logs"
LOG_FILE = LOG_DIR / "subtitle_pipeline.log"

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".ts", ".m4v", ".mov", ".flv"}
DEFAULT_WAV_CACHE = Path("/vol4/1000/workzone_HDD/媒体项目/缓存")

# ---------------------------------------------------------------- 配置

_armed: dict | None = None  # 入库钩子模式：None=未武装（钩子 no-op）


def _load_dotenv(path: Path) -> None:
    """读 .env，不覆盖已有环境变量。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def load_settings() -> dict:
    """读 .env 返回字幕配置。"""
    _load_dotenv(PROJECT_ROOT / ".env")
    return {
        "asr": _env_bool("SUBTITLE_ASR", False),
        "translate": _env_bool("SUBTITLE_TRANSLATE", False),
        "online": _env_bool("SUBTITLE_ONLINE", True),
        "base": os.environ.get("SUBTITLE_TRANSLATE_BASE", ""),
        "key": os.environ.get("SUBTITLE_TRANSLATE_KEY", ""),
        "model": os.environ.get("SUBTITLE_TRANSLATE_MODEL", ""),
        "max_segments": _env_int("SUBTITLE_TRANSLATE_MAX_SEGMENTS", 1200),
        "asr_slots": _env_int("SUBTITLE_ASR_SLOTS", 2),
        "wav_cache": Path(os.environ.get("SUBTITLE_WAV_CACHE", str(DEFAULT_WAV_CACHE))),
        "library": Path(os.environ.get("SUBTITLE_LIBRARY_DIR")
                        or os.environ.get("NAS_JAV_LIBRARY_DIR", "")),
        "vtrans_dir": Path(os.environ.get("VTRANS_PROJECT_DIR",
                                          str(PROJECT_ROOT.parent / "tool_video_transcript"))),
    }


# ---------------------------------------------------------------- vtrans 接入（惰性）

def _vtrans_paths(settings: dict):
    """(sys.path 注入后的 vtrans 模块, vtrans 项目根, venv python)。"""
    vtrans_dir: Path = settings["vtrans_dir"]
    if not (vtrans_dir / "vtrans").is_dir():
        raise RuntimeError(f"找不到 vtrans 项目: {vtrans_dir}（用 VTRANS_PROJECT_DIR 指定）")
    if str(vtrans_dir) not in sys.path:
        sys.path.insert(0, str(vtrans_dir))
    venv_py = vtrans_dir / ".venv" / "bin" / "python"
    interpreter = str(venv_py if venv_py.exists() else sys.executable)
    return vtrans_dir, interpreter


def _import_vtrans(settings: dict):
    _vtrans_paths(settings)
    from vtrans.config import load_config  # noqa: WPS347
    from vtrans.pipeline import find_videos, task_dir_for  # noqa: WPS347
    return load_config, find_videos, task_dir_for


# ---------------------------------------------------------------- 失败标记

def _fail_marker(task_dir: Path) -> Path:
    return task_dir / ".sp_failed"


def _mark_failed(task_dir: Path, step: str, error: str) -> None:
    _fail_marker(task_dir).write_text(json.dumps({
        "step": step, "error": error[:500],
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, ensure_ascii=False), encoding="utf-8")


def _clear_failed(task_dir: Path) -> None:
    _fail_marker(task_dir).unlink(missing_ok=True)


# ---------------------------------------------------------------- wav 剥离

class _NoAudioError(Exception):
    """视频无音轨。"""


def _has_audio_stream(ffprobe: str, video: Path) -> bool:
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True, timeout=300,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _strip_wav(settings: dict, video: Path, config) -> Path | None:
    """把音轨剥成 16kHz 单声道 wav 进缓存树。

    返回: wav 路径；片库外的视频返回 None（转录时任务目录本地抽）；
    无音轨视频抛 _NoAudioError（写 .noaudio 标记）；剥离失败抛 RuntimeError。
    幂等：已有非空 wav / .noaudio 标记直接短路。
    """
    library: Path = settings["library"]
    cache: Path = settings["wav_cache"]
    wav_path = None
    if library and str(library) not in {"/", ""}:
        try:
            rel = video.resolve().relative_to(library.resolve())
            wav_path = cache / rel.with_suffix(".wav")
        except ValueError:
            wav_path = None
    noaudio = (wav_path.with_suffix(".noaudio") if wav_path else None)
    if noaudio and noaudio.exists():
        raise _NoAudioError("cached .noaudio marker")
    if wav_path is None:
        return None  # 片库外的视频不剥缓存，转录时从任务目录抽
    if wav_path.is_file() and wav_path.stat().st_size > 0:
        return wav_path
    if not _has_audio_stream(config.ffprobe_bin, video):
        wav_path.parent.mkdir(parents=True, exist_ok=True)
        noaudio.write_text("no audio stream", encoding="utf-8")
        raise _NoAudioError("no audio stream")
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [config.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
         "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav_path)],
        capture_output=True, text=True, timeout=1800,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 剥离失败: {proc.stderr[-300:]}")
    return wav_path


def _export_original_srt(config, video: Path, task_dir: Path) -> None:
    """不翻译时直接导出原文 SRT（翻译队列只导出已翻译任务，未翻译的由这里兜）。

    含日语 → {主名}.ja.srt；纯外语 → {主名}.en.srt（飞牛靠后缀识别语言）。
    """
    from vtrans.asr import load_segments  # noqa: WPS347
    from vtrans.pipeline import write_srt  # noqa: WPS347
    from vtrans.translate import is_japanese  # noqa: WPS347
    segments = [s for s in load_segments(task_dir / "transcript.json") if s.text.strip()]
    if not segments:
        return
    suffix = ".ja.srt" if any(is_japanese(s.text) for s in segments) else ".en.srt"
    out = write_srt(video.with_name(video.stem + suffix), segments, drop_junk=True)
    print(f"[字幕] 原文导出 → {out}", flush=True)


# ---------------------------------------------------------------- 单视频处理

def process_video(video: Path, *, asr: bool, translate: bool,
                  force: bool = False, settings: dict | None = None,
                  online: bool | None = None) -> bool:
    """对一部已入库视频跑 剥wav → ASR → 在线字幕 → （兜底）翻译队列。

    优先级：在线中文字幕（免费、人翻质量）> LLM 翻译队列 > 只出原文。
    返回是否成功。任何失败写 .sp_failed 标记并返回 False（不抛异常）。
    """
    settings = settings or load_settings()
    if online is None:
        online = settings.get("online", True)
    load_config, _, task_dir_for = _import_vtrans(settings)
    config = load_config()
    video = Path(video).resolve()
    task_dir = task_dir_for(config, video)
    task_dir.mkdir(parents=True, exist_ok=True)
    _clear_failed(task_dir)

    try:
        if asr:
            wav = None
            try:
                wav = _strip_wav(settings, video, config)
            except _NoAudioError:
                if not (task_dir / "transcript.json").exists():
                    _mark_failed(task_dir, "asr", "no audio stream")
                    print(f"[字幕] {video.name}: 无音轨，跳过", flush=True)
                    return False
            except (OSError, RuntimeError) as exc:
                # 缓存树不可写（权限/属主不符）→ 回退任务目录本地抽音频，流程不断
                print(f"[字幕] {video.name}: 缓存树剥离失败（{str(exc)[:80]}），"
                      f"回退任务目录本地抽音频", flush=True)
            from vtrans.pipeline import transcribe_video  # noqa: WPS347
            print(f"[字幕] {video.name}: ASR 转录...", flush=True)
            transcribe_video(config, video, no_diarize=True,
                             force=force, external_wav=wav)
        ja_srt = video.with_name(video.stem + ".ja.srt")
        zh_srt = video.with_name(video.stem + ".zh.srt")

        zh_done = False
        transcript_path = task_dir / "transcript.json"
        if online and transcript_path.exists() and not zh_srt.exists():
            try:
                from online_subtitles import fetch_aligned_zh  # noqa: WPS347
                from vtrans.asr import load_segments  # noqa: WPS347

                segments = load_segments(transcript_path)
                duration = max((s.end for s in segments), default=0.0)
                res = fetch_aligned_zh(video.stem, segments, duration)
            except Exception as exc:  # noqa: BLE001
                print(f"[在线字幕] {video.name}: 异常（{str(exc)[:80]}），走兜底", flush=True)
                res = None
            if res:
                srt_text, meta = res
                zh_srt.write_text(srt_text, encoding="utf-8")
                (task_dir / ".online_zh.json").write_text(
                    json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
                print(f"[字幕] {video.name}: 在线字幕 → {zh_srt}", flush=True)
                zh_done = True

        if zh_done:
            if not ja_srt.exists():
                _export_original_srt(config, video, task_dir)
        elif translate:
            ensure_queue_running(settings)
        elif asr and not ja_srt.exists():
            _export_original_srt(config, video, task_dir)
        print(f"[字幕] {video.name}: 完成（ja={'有' if ja_srt.exists() else '待队列'}"
              f"，zh={'有' if zh_srt.exists() else '待队列'}）", flush=True)
        return True
    except Exception as exc:  # noqa: BLE001
        step = "translate" if (task_dir / "transcript.json").exists() else "asr"
        _mark_failed(task_dir, step, str(exc))
        print(f"[字幕失败] {video.name} ({step}): {exc}", flush=True)
        return False


# ---------------------------------------------------------------- ASR 并发槽

def _acquire_slot(n_slots: int) -> object:
    """跨进程 ASR 并发限制：slot 目录里抢一个 flock 文件，抢不到就轮询等。"""
    slot_dir = LOG_DIR / ".asr_slots"
    slot_dir.mkdir(parents=True, exist_ok=True)
    handles = []
    while True:
        for i in range(n_slots):
            f = open(slot_dir / f"slot-{i}", "w")  # noqa: SIM115
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                handles.append(f)
                return f
            except OSError:
                f.close()
        time.sleep(5)


# ---------------------------------------------------------------- 翻译队列守护

def _queue_env(settings: dict) -> dict:
    """worker → 队列守护 的翻译配置（自填的优先，缺项回退 vtrans/.env 的 LLM_*）。

    VTRANS_TRANSLATE_* 环境变量（段数上限/预算/并发等）原样转发给队列。
    """
    env = dict(os.environ)
    if settings["base"]:
        env["LLM_BASE_URL"] = settings["base"]
    if settings["key"]:
        env["LLM_API_KEY"] = settings["key"]
    if settings["model"]:
        env["LLM_MODEL"] = settings["model"]
    env["VTRANS_TRANSLATE_MAX_SEGS"] = str(settings["max_segments"])
    for k, v in os.environ.items():
        if k.startswith("VTRANS_TRANSLATE_"):
            env.setdefault(k, v)
    return env


def ensure_queue_running(settings: dict) -> None:
    """确保 translate_queue.py 守护在跑；没在跑就 nohup 拉起（幂等）。"""
    vtrans_dir, interpreter = _vtrans_paths(settings)
    out = subprocess.run(["pgrep", "-f",
                          "scripts/translate_queue.py|_queue_delayed_start"],
                         capture_output=True, text=True)
    if out.returncode == 0 and out.stdout.strip():
        return
    LOG_DIR.mkdir(exist_ok=True)
    log = open(LOG_DIR / "translate_queue.log", "ab")  # noqa: SIM115
    subprocess.Popen(
        [interpreter, "-u", str(vtrans_dir / "scripts" / "translate_queue.py")],
        stdout=log, stderr=subprocess.STDOUT, cwd=str(vtrans_dir),
        env=_queue_env(settings), start_new_session=True,
    )
    print("[字幕] 翻译队列未在运行，已拉起守护", flush=True)


# ---------------------------------------------------------------- 入库钩子

def arm(asr: bool | None = None, translate: bool | None = None) -> dict:
    """下载进程启动时调用：按 .env/参数武装钩子。返回生效配置。"""
    global _armed
    s = load_settings()
    if asr is not None:
        s["asr"] = asr
    if translate is not None:
        s["translate"] = translate
    if s["translate"] and not s["asr"]:
        print("警告: SUBTITLE_TRANSLATE=true 但 SUBTITLE_ASR=false，翻译无产物，已自动关闭翻译",
              file=sys.stderr)
        s["translate"] = False
    _armed = s
    return s


def on_video_shelved(video_path) -> None:
    """入库成功挂接点（download_missav 每处 shelve 后调用）。best-effort，绝不抛异常。"""
    if not _armed or not (_armed["asr"] or _armed["translate"]):
        return
    try:
        _, interpreter = _vtrans_paths(_armed)
        LOG_DIR.mkdir(exist_ok=True)
        log = open(LOG_FILE, "ab")  # noqa: SIM115
        args = [interpreter, "-u", str(PROJECT_ROOT / "subtitle_pipeline.py"),
                "worker", str(video_path)]
        if not _armed["asr"]:
            args.append("--no-asr")
        if not _armed["translate"]:
            args.append("--no-translate")
        subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT,
                         cwd=str(PROJECT_ROOT), start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[字幕钩子] 启动 worker 失败（不影响下载）: {exc}", file=sys.stderr)


# ---------------------------------------------------------------- worker / backfill CLI

def _worker_main(args) -> int:
    settings = load_settings()
    asr, translate = args.asr, args.translate
    online = args.online if args.online is not None else settings["online"]
    if not asr and not translate and not online:
        print("worker: --no-asr 且 --no-translate 且 --no-online，无事可做")
        return 0
    slot = _acquire_slot(settings["asr_slots"]) if asr else None
    try:
        ok = process_video(Path(args.video), asr=asr, translate=translate,
                           force=args.force, settings=settings, online=online)
    finally:
        if slot is not None:
            slot.close()
    return 0 if ok else 1


def _scan_backfill(library: Path, settings: dict) -> list[dict]:
    """扫片库：找出缺字幕的片子及其所需动作。"""
    load_config, find_videos, task_dir_for = _import_vtrans(settings)
    config = load_config()
    actions = []
    for video in find_videos(library):
        ja = video.with_name(video.stem + ".ja.srt")
        zh = video.with_name(video.stem + ".zh.srt")
        task_dir = task_dir_for(config, video)
        failed = _fail_marker(task_dir).exists() if task_dir.exists() else False
        want_sub = settings["online"] or settings["translate"]
        if zh.exists() or not want_sub:
            continue
        need = []
        if not ja.exists():
            need.append("asr")
        need.append("sub")  # 在线字幕 和/或 翻译兜底，worker 自行决定路径
        if need:
            actions.append({"video": str(video), "need": need, "failed": failed})
    actions.sort(key=lambda a: not a["failed"])  # 失败标记的排前面
    return actions


def _backfill_main(args) -> int:
    settings = load_settings()
    library = Path(args.library) if args.library else settings["library"]
    if not library or not library.is_dir():
        print(f"错误: 片库目录不存在: {library}", file=sys.stderr)
        return 1
    if not (settings["asr"] or settings["online"] or settings["translate"]):
        print("ASR/在线字幕/翻译全部关闭（.env 三个开关），无事可做")
        return 0
    actions = _scan_backfill(library, settings)
    if args.limit:
        actions = actions[: args.limit]
    n_asr = sum(1 for a in actions if "asr" in a["need"])
    print(f"待补拉 {len(actions)} 部（需 ASR {n_asr}，补字幕 {len(actions) - n_asr}）")
    for a in actions:
        flag = " [曾失败]" if a["failed"] else ""
        print(f"  [{'+'.join(a['need'])}] {a['video']}{flag}")
    if not args.run:
        print("\ndry-run：加 --run 实跑")
        return 0
    _, interpreter = _vtrans_paths(settings)
    LOG_DIR.mkdir(exist_ok=True)
    launched = 0
    for a in actions:
        cmd = [interpreter, "-u", str(PROJECT_ROOT / "subtitle_pipeline.py"),
               "worker", a["video"]]
        if "asr" not in a["need"]:
            cmd.append("--no-asr")
        if not settings["translate"]:
            cmd.append("--no-translate")
        if not settings["online"]:
            cmd.append("--no-online")
        log = open(LOG_FILE, "ab")  # noqa: SIM115
        subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                         cwd=str(PROJECT_ROOT), start_new_session=True)
        launched += 1
    print(f"已启动 {launched} 个字幕 worker（ASR 并发上限 {settings['asr_slots']}，后台执行）")
    return 0


# ---------------------------------------------------------------- sweeper 常驻清扫

def _worker_running(video: str) -> bool:
    """是否有处理该视频的 worker 在跑（/proc 比对，路径含空格/特殊字符时 pgrep 不可靠）。"""
    for p in Path("/proc").iterdir():
        if not p.name.isdigit():
            continue
        try:
            cmd = (p / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "ignore")
        except OSError:
            continue
        if "subtitle_pipeline.py" in cmd and " worker " in f" {cmd} " and str(video) in cmd:
            return True
    return False


def _sweeper_main(args) -> int:
    """常驻循环：定期扫片库，给缺 ASR 的片子自动拉起 worker。

    与 backfill 的区别：backfill 是一次性手动命令，sweeper 是常驻守护——
    新入库但钩子没触发（如下载器非 NAS 入口）、历史积压、失败重试都由它兜底。
    ASR 并发由 worker 内部槽位自然限流，每轮最多拉起 20 个防异常风暴。
    """
    settings = load_settings()
    interval = args.interval
    _, interpreter = _vtrans_paths(settings)
    print(f"[sweeper] 启动，每 {interval}s 扫一轮（片库 {settings['library']}）", flush=True)
    while True:
        try:
            actions = _scan_backfill(settings["library"], settings)
            asr_actions = [a for a in actions if "asr" in a["need"]]
            sub_actions = [a for a in actions if "asr" not in a["need"]]
            if sub_actions and settings["translate"]:
                ensure_queue_running(settings)
            launched = skipped_running = 0
            for a in asr_actions:
                if launched >= 20:
                    break
                if _worker_running(a["video"]):
                    skipped_running += 1
                    continue
                cmd = [interpreter, "-u", str(PROJECT_ROOT / "subtitle_pipeline.py"),
                       "worker", a["video"]]
                if not settings["translate"]:
                    cmd.append("--no-translate")
                if not settings["online"]:
                    cmd.append("--no-online")
                LOG_DIR.mkdir(exist_ok=True)
                log = open(LOG_FILE, "ab")  # noqa: SIM115
                subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                 cwd=str(PROJECT_ROOT), start_new_session=True)
                launched += 1
            print(f"[sweeper] {time.strftime('%m-%d %H:%M')} 扫描：待ASR {len(asr_actions)}"
                  f"（在跑跳过 {skipped_running}，新拉起 {launched}）；"
                  f"待字幕 {len(sub_actions)}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[sweeper] 扫描异常（{str(exc)[:100]}），下轮继续", flush=True)
        time.sleep(interval)


def main() -> int:
    ap = argparse.ArgumentParser(description="字幕流水线编排（wav 剥离 → ASR → 翻译队列）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_w = sub.add_parser("worker", help="处理一部视频（入库钩子后台调用）")
    p_w.add_argument("video")
    p_w.add_argument("--no-asr", dest="asr", action="store_false", default=None)
    p_w.add_argument("--no-translate", dest="translate", action="store_false", default=None)
    p_w.add_argument("--no-online", dest="online", action="store_false", default=None)
    p_w.add_argument("--force", action="store_true", help="忽略已有转录结果重来")

    p_r = sub.add_parser("run", help="前台处理一部视频")
    p_r.add_argument("video")
    p_r.add_argument("--no-asr", dest="asr", action="store_false", default=None)
    p_r.add_argument("--no-translate", dest="translate", action="store_false", default=None)
    p_r.add_argument("--no-online", dest="online", action="store_false", default=None)
    p_r.add_argument("--force", action="store_true")

    p_retry = sub.add_parser("retry", help="单片补拉（等价 run，语义上是重试失败片）")
    p_retry.add_argument("video")
    p_retry.add_argument("--force", action="store_true")

    p_b = sub.add_parser("backfill", help="扫片库补拉缺字幕的片子（默认 dry-run）")
    p_b.add_argument("--library", help="片库目录（默认 .env 的 SUBTITLE_LIBRARY_DIR）")
    p_b.add_argument("--run", action="store_true", help="实跑（启动 worker + 确保队列）")
    p_b.add_argument("--limit", type=int, help="最多处理 N 部")

    p_s = sub.add_parser("sweeper", help="常驻守护：定期扫库自动补 ASR/字幕")
    p_s.add_argument("--interval", type=int, default=1800, help="扫描间隔秒（默认 1800）")

    args = ap.parse_args()
    settings = load_settings()

    if args.cmd == "worker":
        if args.asr is None:
            args.asr = settings["asr"] or not settings["translate"]
        if args.translate is None:
            args.translate = settings["translate"]
        return _worker_main(args)
    if args.cmd == "run":
        if args.asr is None:
            args.asr = settings["asr"] or not settings["translate"]
        if args.translate is None:
            args.translate = settings["translate"]
        if args.online is None:
            args.online = settings["online"]
        ok = process_video(Path(args.video), asr=args.asr, translate=args.translate,
                           force=args.force, settings=settings, online=args.online)
        return 0 if ok else 1
    if args.cmd == "retry":
        return 0 if process_video(Path(args.video), asr=True,
                                  translate=settings["translate"],
                                  force=args.force, settings=settings) else 1
    if args.cmd == "backfill":
        return _backfill_main(args)
    if args.cmd == "sweeper":
        return _sweeper_main(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
