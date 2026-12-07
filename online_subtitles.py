# -*- coding: utf-8 -*-
"""在线中文字幕（subtitlecat.com）：搜索番号 → 下载 zh-CN srt → ASR 对齐定偏移。

subtitlecat 免登录、免 VPN 直连。流程：
    1. extract_code:  从视频主名提取番号（如 MKMP-005）
    2. search:        GET index.php?search=<番号>，结果做"精确条目"过滤
                      （排除 MKMP-248 匹配 MKMP-005 这类模糊结果）
    3. detail:        GET 条目页，解析 -zh-CN.srt 下载链接
    4. download:      GET srt 文件本体
    5. align:         ASR 段 vs 字幕段 → 各自生成"语音活动信号" →
                      ±180s 互相关取峰值 = 时间偏移（跨语言无关，纯信号方法）
    6. apply:         偏移写回 srt，产出 {主名}.zh.srt

对齐置信度用"覆盖率"判定：最佳偏移下 字幕语音时长∩ASR语音时长 / min(两者总时长)。
覆盖率 < 0.5 视为版本不匹配（片源剪切不同，单一偏移救不了），返回 None 走兜底。

礼貌延迟：相邻请求间隔 ≥1s。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://www.subtitlecat.com"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

MAX_LAG_S = 180          # 对齐搜索的最大偏移（秒）
MIN_COVERAGE = 0.5       # 低于此覆盖率判定为版本不匹配
MAX_CANDIDATES = 3       # 最多尝试几个候选条目
HZ = 2                   # 活动信号采样率（2Hz 足够且快）

_last_req = 0.0


def _get(url: str, timeout: int = 30, retries: int = 2) -> bytes:
    """带礼貌延迟的 GET；5xx 指数退避重试（站点偶发 500 抖动）。"""
    global _last_req
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        wait = 1.0 - (time.time() - _last_req)
        if wait > 0:
            time.sleep(wait)
        _last_req = time.time()
        req = urllib.request.Request(url, headers=UA)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code < 500 or attempt == retries:
                raise
            time.sleep(15 * (attempt + 1))
    raise last_exc  # type: ignore[misc]


class OnlineSubError(Exception):
    """在线字幕获取/对齐失败（可重试或走兜底）。"""


# ---------------------------------------------------------------- 番号提取

def extract_code(stem: str) -> str | None:
    """'[MKMP-005] タイトル' / 'MKMP-005' / 'MKMP005' → 'MKMP-005'。

    取第一个 字母+数字 组合，规范化连字符。提取不到返回 None。
    """
    m = re.search(r"([A-Za-z]{2,12})[-_]?(\d{2,6})", stem)
    if not m:
        return None
    return f"{m.group(1).upper()}-{m.group(2)}"


# ---------------------------------------------------------------- 搜索与下载

def _entry_name(path: str) -> str:
    """'subs/664/CAWD-623%20xx.html' → 解码后的条目名 'CAWD-623 xx'。"""
    return urllib.parse.unquote(path).removesuffix(".html").split("/")[-1]


def _is_exact(name: str, code: str) -> bool:
    """条目名是否精确对应该番号（容忍尾部描述，排除别的片）。"""
    if name == code or name.startswith(code + " "):
        return True
    # 番号紧跟非 ASCII 字符（如 'MKMP-005小'、'CAWD-623（無码）'）
    if re.match(rf"^{re.escape(code)}[^\x00-\x7F]", name):
        return True
    # 番号 + 短字母后缀（如 'NITR-315-ja'、'ABP-710.FHD'、'HUNTA-344V2'）
    # 必须以番号完整开头、后跟分隔符/字母且不含其他数字——不会误吞别的片
    if re.match(rf"^{re.escape(code)}[-_.]?\s*[A-Za-z]{{1,6}}$", name):
        return True
    return False


def search_entries(code: str) -> list[str]:
    """搜索番号 → 精确匹配的条目相对路径列表（失败抛 OnlineSubError）。"""
    html = _get(f"{BASE}/index.php?search={urllib.parse.quote(code)}").decode("utf-8", "replace")
    paths = re.findall(r'subs/\d+/[^"<>]+\.html', html)
    exact = [p for p in dict.fromkeys(paths) if _is_exact(_entry_name(p), code)]
    return exact[:MAX_CANDIDATES]


def detail_zh_links(entry_path: str) -> list[str]:
    """条目详情页 → zh-CN srt 相对路径列表。"""
    html = _get(f"{BASE}/{entry_path}").decode("utf-8", "replace")
    return list(dict.fromkeys(re.findall(r'subs/\d+/[^<>"\s]*-zh-CN\.srt', html)))


def download_srt(rel_path: str) -> str:
    """下载 srt 正文（utf-8，去 BOM）。"""
    raw = _get(f"{BASE}/{rel_path}", timeout=60)
    return raw.decode("utf-8-sig", "replace")


# ---------------------------------------------------------------- SRT 解析与时间轴

def parse_srt_ts(ts: str) -> float:
    hms, ms = ts.strip().split(",")
    h, m, s = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def parse_srt(text: str) -> list[dict]:
    """解析 SRT → [{start, end, text}]（容忍序号缺失/空行）。"""
    blocks = re.split(r"\n\s*\n", text.strip())
    segs = []
    for block in blocks:
        lines = block.strip().splitlines()
        time_lines = [i for i, ln in enumerate(lines) if "-->" in ln]
        if not time_lines:
            continue
        i = time_lines[0]
        start_s, end_s = (t.strip() for t in lines[i].split("-->", 1))
        try:
            segs.append({
                "start": parse_srt_ts(start_s),
                "end": parse_srt_ts(end_s),
                "text": " ".join(ln.strip() for ln in lines[i + 1:] if ln.strip()),
            })
        except ValueError:
            continue
    return segs


def _fmt_ts(t: float) -> str:
    if t < 0:
        t = 0
    ms = int(round(t * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def shift_srt(text: str, offset: float) -> str:
    """把 srt 全部时间戳平移 offset 秒（负偏移钳到 0），其余原样保留。"""
    out = []
    for block in re.split(r"(\n\s*\n)", text.strip()):
        if not block.strip():
            continue
        lines = block.splitlines()
        for i, ln in enumerate(lines):
            if "-->" in ln:
                a, b = ln.split("-->", 1)
                try:
                    new_a = _fmt_ts(parse_srt_ts(a) + offset)
                    new_b = _fmt_ts(parse_srt_ts(b) + offset)
                    lines[i] = f"{new_a} --> {new_b}"
                except ValueError:
                    pass
                break
        out.append("\n".join(lines))
    return "\n\n".join(out) + "\n"


# ---------------------------------------------------------------- ASR 对齐

def _activity(segments: list, duration: float) -> tuple[list[int], int]:
    """段列表 → (0/1 活动信号, 总活动采样数)。segments: 有 start/end 属性或键。"""
    n = int(duration * HZ) + 1
    sig = [0] * n
    total = 0
    for s in segments:
        start = getattr(s, "start", None) if not isinstance(s, dict) else s.get("start")
        end = getattr(s, "end", None) if not isinstance(s, dict) else s.get("end")
        if end is None or start is None:
            continue
        a, b = int(max(0, start) * HZ), min(n, int(end * HZ) + 1)
        for t in range(max(0, a), b):
            if sig[t] == 0:
                sig[t] = 1
                total += 1
    return sig, total


def _is_moan_line(text: str) -> bool:
    """喘息/碎片行（中日通用）：去标点后 <4 字，或单字符占比 ≥60%（'嗯嗯嗯嗯'）。"""
    stripped = re.sub(r"[、。.,!？?…・\s~〜～]", "", text or "")
    if len(stripped) < 4:
        return True
    top = max(stripped.count(c) for c in set(stripped))
    return top / len(stripped) >= 0.6


def _corr_best(a: list[int], b: list[int], max_lag: int):
    """互相关：返回 (最佳lag, 最佳overlap, ±15s外次峰overlap)。"""
    n = len(a)
    best_lag, best_ov = 0, -1
    overlaps = {}
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            ov = sum(x & y for x, y in zip(a[lag:], b[:n - lag]))
        else:
            ov = sum(x & y for x, y in zip(a[:n + lag], b[-lag:]))
        overlaps[lag] = ov
        if ov > best_ov:
            best_ov, best_lag = ov, lag
    second = max((ov for lg, ov in overlaps.items() if abs(lg - best_lag) > 15 * HZ),
                 default=0)
    return best_lag, best_ov, second


def align_offset(asr_segments, sub_segments: list[dict],
                 duration: float) -> tuple[float, float] | None:
    """互相关求时间偏移。返回 (offset秒, 覆盖率)；不匹配/歧义返回 None。

    offset 语义：字幕时间 + offset = 视频实际时间。
    两轮策略：
    1. 对话轮——双方剔除喘息行后相关（喘息是周期性信号，是假峰根源；
       对话分布无周期，峰形唯一）。任一方对话采样不足则跳过此轮。
    2. 全量轮——对话太少（全篇喘息的片子）才用，歧义阈值收紧到 0.7。
    歧义拒绝：±15s 外存在 ≥阈值×主峰的次峰 → 不可信，走兜底。
    """
    if not sub_segments:
        return None
    max_lag = min(MAX_LAG_S * HZ, int(duration * HZ))
    sub_total = sum(max(0.0, s["end"] - s["start"]) for s in sub_segments)
    asr_total = sum(max(0.0, (getattr(s, "end", 0) or 0) - (getattr(s, "start", 0) or 0))
                    for s in asr_segments)

    def _run(filtered: bool, ambiguity: float) -> tuple[float, float] | None:
        if filtered:
            a_segs = [s for s in asr_segments
                      if not _is_moan_line(getattr(s, "text", "") or "")]
            b_segs = [s for s in sub_segments if not _is_moan_line(s.get("text", ""))]
        else:
            a_segs, b_segs = list(asr_segments), list(sub_segments)
        a, ta = _activity(a_segs, duration)
        b, tb = _activity(b_segs, duration)
        if ta < 30 or tb < 30:
            return None
        best_lag, best_ov, second = _corr_best(a, b, max_lag)
        if best_ov <= 0 or second >= ambiguity * best_ov:
            return None
        coverage = best_ov / max(1, min(ta, tb))
        if coverage < MIN_COVERAGE:
            return None
        return best_lag / HZ, coverage

    # 对话轮（要求双方都有足够对话量）
    dialogue_rich = (sub_total >= 60 and asr_total >= 60
                     and sum(1 for s in sub_segments if not _is_moan_line(s.get("text", ""))) >= 20
                     and sum(1 for s in asr_segments
                             if not _is_moan_line(getattr(s, "text", "") or "")) >= 10)
    if dialogue_rich:
        r = _run(True, 0.8)
        if r:
            return r
    return _run(False, 0.7)


def _dice_bigram(a: str, b: str) -> float:
    """字符 bigram Dice 相似度（日文文本匹配用）。"""
    a, b = a.replace(" ", ""), b.replace(" ", "")
    if len(a) < 2 or len(b) < 2:
        return 0.0
    ba = {a[i:i + 2] for i in range(len(a) - 1)}
    bb = {b[i:i + 2] for i in range(len(b) - 1)}
    if not ba or not bb:
        return 0.0
    return 2 * len(ba & bb) / (len(ba) + len(bb))


def _anchor_verify(asr_segments, sub_zh_link: str, offset: float,
                   log) -> bool:
    """时间偏移的文本级复核：下载同条目 -ja 变体（与 zh-CN 同一时间轴），
    用 ASR 的日语对话段做锚点比对。

    喘息/过短段不做锚点。≥3 个锚点且 ≥60% 文本相似才算通过。
    -ja 变体下载不到时退回信号级结论（视为通过）。
    """
    ja_link = sub_zh_link.replace("-zh-CN.srt", "-ja.srt")
    if ja_link == sub_zh_link:
        return True
    try:
        ja_text = download_srt(ja_link)
    except Exception:  # noqa: BLE001
        return True  # 无 ja 变体，信号级结论兜底
    ja_segs = parse_srt(ja_text)
    for s in ja_segs:  # 应用同样的时间偏移
        s["start"] += offset
        s["end"] += offset
    try:
        from vtrans.translate import is_japanese  # noqa: WPS347
    except ImportError:
        return True

    anchors, matched = 0, 0
    for s in asr_segments:
        text = (s.text or "").strip()
        if len(text) < 4 or not is_japanese(text):
            continue
        # 跳过喘息噪声（单字符占比 ≥60%）
        stripped = re.sub(r"[、。.,!？?…・\s]", "", text)
        if not stripped or max(stripped.count(c) for c in set(stripped)) / len(stripped) >= 0.6:
            continue
        anchors += 1
        best = 0.0
        for j in ja_segs:
            ov = min(s.end, j["end"]) - max(s.start, j["start"])
            if ov <= 0:
                continue
            best = max(best, _dice_bigram(text, j["text"]))
        if best >= 0.4:
            matched += 1
    if anchors < 3:
        return True  # 对话锚点太少（全篇喘息的片子），信信号级
    ok = matched / anchors >= 0.6
    log(f"  [复核] 锚点 {matched}/{anchors} 文本匹配" + ("" if ok else " → 拒绝该偏移"))
    return ok


# ---------------------------------------------------------------- 主流程

def fetch_aligned_zh(stem: str, asr_segments, video_duration: float,
                     log=print) -> tuple[str, dict] | None:
    """对一部已 ASR 的视频找在线中文字幕并对齐。成功返回 (srt正文, 元信息)。"""
    code = extract_code(stem)
    if not code:
        log(f"[在线字幕] {stem}: 提取不到番号，跳过")
        return None
    try:
        entries = search_entries(code)
    except Exception as exc:  # noqa: BLE001
        log(f"[在线字幕] {code}: 搜索失败（{str(exc)[:60]}），走兜底")
        return None
    if not entries:
        log(f"[在线字幕] {code}: 无精确条目，走兜底")
        return None
    duration = max(video_duration,
                   max((s.end for s in asr_segments), default=0.0) + MAX_LAG_S)
    for entry in entries:
        try:
            links = detail_zh_links(entry)
        except Exception as exc:  # noqa: BLE001
            log(f"[在线字幕] {code}: 详情页失败（{str(exc)[:60]}）")
            continue
        for link in links:
            try:
                text = download_srt(link)
            except Exception as exc:  # noqa: BLE001
                log(f"[在线字幕] {code}: 下载失败（{str(exc)[:60]}）")
                continue
            sub_segs = parse_srt(text)
            aligned = align_offset(asr_segments, sub_segs, duration)
            if aligned is None:
                log(f"[在线字幕] {code}: {_entry_name(entry)} 对不齐（版本不匹配？），试下一个")
                continue
            offset, coverage = aligned
            if not _anchor_verify(asr_segments, link, offset, log):
                continue  # 假峰（周期性喘息信号），试下一个候选
            meta = {
                "code": code, "entry": _entry_name(entry),
                "source": f"{BASE}/{link}", "offset_s": offset,
                "coverage": round(coverage, 3),
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            log(f"[在线字幕] {code}: 命中 {_entry_name(entry)}，"
                f"偏移 {offset:+.1f}s，覆盖率 {coverage:.0%}")
            return shift_srt(text, offset), meta
    log(f"[在线字幕] {code}: {len(entries)} 个候选均未通过，走兜底")
    return None
