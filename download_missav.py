# -*- coding: utf-8 -*-
"""
终端执行指南
------------
1. 安装依赖（首次）:
   pip install -r requirements.txt

2. 配置项目根 .env（无则首次运行会从 .env.example 自动生成）:
   DOWNLOAD_DIR=本机临时下载目录
   JAV_LIBRARY_DIR=本机成片入库目录

3. 同步片库名单（可选）:
   python download_missav.py --sync-downloaded
   python download_missav.py --sync-downloaded "你的片库路径"

4. 采集（仅本机；扩展自动上报，无需点导出）:
   python download_missav.py --collect
   → Chrome 打开视频 Tab，逐个点击播放
   → 扩展嗅探 surrit …/{uuid}/{任意清晰度}/video.m3u8 后写入 check_list2.json
   → 改扩展后须在 chrome://extensions 点「重新加载」
   → 番号已在 downloaded_jav.txt 中的会自动跳过
   → 终端按 Enter 结束采集

5. 本机下载（临时目录 DOWNLOAD_DIR；成片自动入库 JAV_LIBRARY_DIR）:
   python download_missav.py --download-only
   python download_missav.py --download-only --workers 20 --parallel 4
   python download_missav.py --download-only --shutdown
   → 路径见 .env；开始前扫描片库，已有番号跳过
   → 只下载清单里 ready、且 pending/{番号}/ 已有 NFO 和封面的条目
   → 合并后把 mp4 放进该目录，补上时长，整夹搬到
     {JAV_LIBRARY_DIR}/JAV/{女优}/[番号] 标题/
   → 本入口不武装字幕流水线（入库后不出字幕）；补字幕见 subtitle_pipeline.py 或改用 NAS 下载
   → 资料不全的 incomplete 不会下载
   → --max-segments 测试：不入库、不登记
   → 默认开启进度页（http://127.0.0.1:8777）；--no-web 可关闭

6. NAS 宿主机下载（Python urllib 拉 CDN；采集仍用上面 --collect）:
   python3 download_missav_nas.py --download-only
   python3 download_missav_nas.py --download-only --no-web
   python3 download_missav_nas.py --download-only --max-segments 5 --no-web
   → 入库后按 .env 自动 ASR → 在线字幕 → LLM 兜底（见 README 字幕流水线）；--no-asr / --no-translate 可关
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

from download_func import (
    DOWNLOAD_DIR,
    DownloadError,
    DownloadResult,
    bootstrap_workspace,
    download,
    download_from_tab,
    download_url,
    merge_hls_to_mp4,
    resolve_jav_library_dir,
    segments_task_dir,
)
from download_progress_web import (
    DEFAULT_WEB_PORT,
    ProgressStore,
    ProgressWebServer,
)
from missav_metadata import (
    MetadataPackageError,
    PackageResult,
    shelve_pending_dir,
)
from missav_tab_check import (
    CHECK_LIST2_JSON,
    DOWNLOADED_JAV_FILE,
    EXTENSION_DIR,
    CheckList2Entry,
    TabCheckError,
    TabItem,
    append_downloaded_jav,
    collect_from_extension,
    extract_code_from_url,
    is_code_downloaded,
    load_check_list2,
    load_downloaded_jav,
    normalize_code,
    pending_dir_for_code,
    save_check_list2,
    sync_downloaded_jav_from_dir,
)

MAX_PARALLEL_TASKS = 4
SEGMENT_WORKERS = 20

# 批次结束后失败回查：低并发多轮重试，消化 probe/播放列表的瞬时网络抖动
# 前 RETRY_SHORT_ROUNDS 轮短间隔，后 RETRY_LONG_ROUNDS 轮长间隔，仍失败写错误日志
RETRY_SHORT_ROUNDS = 5
RETRY_LONG_ROUNDS = 5
RETRY_SHORT_WAIT_S = 60
RETRY_LONG_WAIT_S = 600
RETRY_PARALLEL = 1
RETRY_WORKERS = 5
FAILED_LOG_DIR = Path(__file__).resolve().parent / "logs"

PHASE_LABELS = {
    "parse": "解析页面",
    "probe": "探测 m3u8",
    "segments": "下载分片",
    "merge": "合并 mp4",
}

PROGRESS_COLUMNS = (
    SpinnerColumn(),
    TextColumn("[bold blue]{task.description}"),
    BarColumn(bar_width=32),
    MofNCompleteColumn(),
    TaskProgressColumn(),
    TimeElapsedColumn(),
    TimeRemainingColumn(),
)


def _short_label(text: str, width: int = 42) -> str:
    if len(text) <= width:
        return text
    return text[: width // 2 - 1] + "…" + text[-(width // 2 - 2) :]


def _phase_desc(title: str, phase: str, done: int = 0, total: int = 0) -> str:
    label = PHASE_LABELS.get(phase, phase)
    name = _short_label(title)
    if phase == "segments" and total > 0:
        return f"[{label}] {name}  {done}/{total}"
    return f"[{label}] {name}"


def _download_item(
    item: TabItem,
    output_dir: Path,
    max_segments: int | None,
    workers: int,
    on_progress,
    on_phase=None,
    *,
    keep_segments: bool = False,
    merge_mp4: bool = False,
) -> DownloadResult:
    if item.video_uuid and item.m3u8_url and item.quality:
        return download_from_tab(
            item.page_url,
            item.video_uuid,
            item.title,
            m3u8_url=item.m3u8_url,
            quality=item.quality,
            output_dir=output_dir,
            max_segments=max_segments,
            workers=workers,
            on_progress=on_progress,
            on_phase=on_phase,
            merge_mp4=merge_mp4,
            keep_segments=keep_segments,
        )
    if item.video_uuid:
        return download_from_tab(
            item.page_url,
            item.video_uuid,
            item.title,
            uuids=item.uuid_candidates,
            output_dir=output_dir,
            max_segments=max_segments,
            workers=workers,
            on_progress=on_progress,
            on_phase=on_phase,
            merge_mp4=merge_mp4,
            keep_segments=keep_segments,
        )
    return download(
        item.page_url,
        output_dir=output_dir,
        max_segments=max_segments,
        workers=workers,
        on_progress=on_progress,
        merge_mp4=merge_mp4,
        keep_segments=keep_segments,
    )


def _download_segments_with_progress(
    progress: Progress,
    task_id,
    item: TabItem,
    output_dir: Path,
    max_segments: int | None,
    workers: int,
    progress_lock: threading.Lock,
    store: ProgressStore | None = None,
) -> DownloadResult:
    """只下载分片，不合并；完成后进度切到「合并」排队态。"""
    title = item.title or item.page_url
    key = item.page_url

    def on_phase(phase: str) -> None:
        if store is not None:
            store.set_phase(key, phase)
        with progress_lock:
            if phase == "segments":
                progress.update(
                    task_id,
                    description=_phase_desc(title, phase, 0, 1),
                    completed=0,
                    total=1,
                )
            else:
                progress.update(
                    task_id,
                    description=_phase_desc(title, phase),
                    completed=0,
                    total=1,
                )

    def on_progress(done: int, total: int) -> None:
        if store is not None:
            store.set_progress(key, done, total)
        with progress_lock:
            progress.update(
                task_id,
                description=_phase_desc(title, "segments", done, total),
                completed=done,
                total=total,
            )

    result = _download_item(
        item,
        output_dir,
        max_segments,
        workers,
        on_progress,
        on_phase=on_phase,
        merge_mp4=False,
    )
    if store is not None:
        store.set_phase(key, "merge")
    with progress_lock:
        progress.update(
            task_id,
            description=_phase_desc(result.title, "merge"),
            completed=0,
            total=1,
        )
    return result


def _merge_with_progress(
    progress: Progress,
    task_id,
    result: DownloadResult,
    output_dir: Path,
    progress_lock: threading.Lock,
    *,
    keep_segments: bool = False,
    store: ProgressStore | None = None,
) -> DownloadResult:
    """在独立线程中合并 mp4，不占用下载并行槽。"""
    if store is not None:
        store.set_phase(result.page_url, "merge")
    with progress_lock:
        progress.update(
            task_id,
            description=_phase_desc(result.title, "merge"),
            completed=0,
            total=1,
        )
    mp4_path = merge_hls_to_mp4(
        result.task_dir,
        Path(output_dir),
        result.title,
        keep_segments=keep_segments,
    )
    result.mp4_path = mp4_path
    if not keep_segments:
        result.task_dir = mp4_path.parent
    if store is not None:
        store.mark_done(
            result.page_url,
            done=result.downloaded_segments,
            total=max(result.total_segments, result.downloaded_segments, 1),
        )
    with progress_lock:
        progress.update(
            task_id,
            description=f"[完成] {_short_label(result.title)}",
            completed=result.downloaded_segments,
            total=max(result.total_segments, result.downloaded_segments, 1),
        )
    return result


def _result_from_existing_segments(item: TabItem, output_dir: Path) -> DownloadResult:
    """download_done 续跑：用已有分片目录构造 DownloadResult，只合并。"""
    title = item.title or item.page_url
    task_dir = segments_task_dir(output_dir, title)
    m3u8_file = task_dir / "index.m3u8"
    if not m3u8_file.is_file():
        raise DownloadError(f"download_done 但缺少分片播放列表: {m3u8_file}")
    index_dir = task_dir / "index"
    n = len(list(index_dir.glob("*.ts"))) if index_dir.is_dir() else 0
    return DownloadResult(
        page_url=item.page_url,
        title=title,
        video_uuid=item.video_uuid or "",
        quality=item.quality or "",
        m3u8_url=item.m3u8_url or "",
        task_dir=task_dir,
        total_segments=n,
        downloaded_segments=n,
    )


def _run_download_merge_pipeline(
    download_items: list[TabItem],
    merge_only_items: list[TabItem],
    output_dir: Path,
    max_segments: int | None,
    parallel: int,
    workers: int,
    *,
    keep_segments: bool = False,
    on_download_start=None,
    on_segments_done=None,
    on_success=None,
    on_failure=None,
    store: ProgressStore | None = None,
) -> tuple[list[DownloadResult], list[tuple[str, Exception]]]:
    """
    下载与合并流水线：
    - merge_only_items: 已是 download_done，只合并
    - download_items: downloading/ready，先下分片再合并
    - 分片下完即释放下载槽；合并在独立线程池
    """
    results: list[DownloadResult] = []
    errors: list[tuple[str, Exception]] = []
    progress_lock = threading.Lock()
    all_items = list(merge_only_items) + list(download_items)

    if store is not None:
        store.reset(
            [(item.page_url, item.title or item.page_url) for item in all_items],
            output_dir=str(output_dir),
            parallel=parallel,
            workers=workers,
        )

    with Progress(*PROGRESS_COLUMNS, transient=False) as progress:
        task_ids = {
            item.page_url: progress.add_task(
                f"[排队] {_short_label(item.title or item.page_url)}",
                total=1,
            )
            for item in all_items
        }

        def do_download(item: TabItem) -> DownloadResult:
            if on_download_start:
                on_download_start(item)
            return _download_segments_with_progress(
                progress,
                task_ids[item.page_url],
                item,
                output_dir,
                max_segments,
                workers,
                progress_lock,
                store=store,
            )

        def do_merge(result: DownloadResult) -> DownloadResult:
            return _merge_with_progress(
                progress,
                task_ids[result.page_url],
                result,
                output_dir,
                progress_lock,
                keep_segments=keep_segments,
                store=store,
            )

        def mark_fail(item: TabItem, exc: Exception) -> None:
            errors.append((item.page_url, exc))
            if store is not None:
                store.mark_failed(item.page_url, str(exc))
            if on_failure:
                on_failure(item, exc)
            with progress_lock:
                progress.update(
                    task_ids[item.page_url],
                    description=f"[失败] {_short_label(item.title or item.page_url)}",
                )

        with ThreadPoolExecutor(max_workers=parallel) as download_pool:
            with ThreadPoolExecutor(max_workers=parallel) as merge_pool:
                merge_futs: dict = {}

                # 优先提交「只合并」任务
                for item in merge_only_items:
                    try:
                        dl_result = _result_from_existing_segments(item, output_dir)
                        if store is not None:
                            store.set_progress(
                                item.page_url,
                                dl_result.downloaded_segments,
                                max(dl_result.total_segments, 1),
                            )
                            store.set_phase(item.page_url, "merge")
                        with progress_lock:
                            progress.update(
                                task_ids[item.page_url],
                                description=_phase_desc(
                                    item.title or item.page_url, "merge"
                                ),
                                completed=0,
                                total=1,
                            )
                        merge_futs[merge_pool.submit(do_merge, dl_result)] = item
                    except Exception as exc:
                        mark_fail(item, exc)

                download_futs = {
                    download_pool.submit(do_download, item): item
                    for item in download_items
                }

                for fut in as_completed(download_futs):
                    item = download_futs[fut]
                    try:
                        dl_result = fut.result()
                        if on_segments_done:
                            on_segments_done(item, dl_result)
                        merge_futs[merge_pool.submit(do_merge, dl_result)] = item
                    except Exception as exc:
                        mark_fail(item, exc)

                for fut in as_completed(merge_futs):
                    item = merge_futs[fut]
                    try:
                        result = fut.result()
                        if on_success:
                            on_success(item, result)
                            results.append(result)
                        else:
                            results.append(result)
                    except Exception as exc:
                        mark_fail(item, exc)

    return results, errors


def run_parallel(
    items: list[TabItem],
    output_dir: Path,
    max_segments: int | None,
    parallel: int,
    workers: int,
    *,
    keep_segments: bool = False,
    enable_web: bool = True,
    web_port: int = DEFAULT_WEB_PORT,
    web_host: str = "127.0.0.1",
) -> list[DownloadResult]:
    store: ProgressStore | None = None
    web: ProgressWebServer | None = None
    results: list[DownloadResult] = []
    errors: list[tuple[str, Exception]] = []
    if enable_web:
        store = ProgressStore()
        web = ProgressWebServer(store, host=web_host, port=web_port)
        print(f"进度页: {web.start()}")

    try:
        results, errors = _run_download_merge_pipeline(
            download_items=items,
            merge_only_items=[],
            output_dir=output_dir,
            max_segments=max_segments,
            parallel=parallel,
            workers=workers,
            keep_segments=keep_segments,
            store=store,
        )
    finally:
        if web is not None:
            web.stop()

    print(f"\n完成 {len(results)}/{len(items)} 个任务")
    for r in results:
        dest = r.mp4_path or r.task_dir
        print(f"  OK {r.title}")
        print(f"    → {dest}")
    for url, exc in errors:
        print(f"  FAIL {_short_label(url)}: {exc}", file=sys.stderr)

    if errors and not results:
        raise DownloadError(f"全部 {len(errors)} 个任务失败")
    return results


def resolve_pending_dir(pending_dir: str) -> Path | None:
    """解析清单里的 pending_dir。相对路径相对项目根。目录里没有 movie.nfo 则视为未定稿。"""
    raw = str(pending_dir or "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    if not (path / "movie.nfo").is_file() or not (path / "metadata.json").is_file():
        return None
    return path


def _subtitle_hook(video_path) -> None:
    """入库成功后触发字幕流水线（best-effort，失败绝不影响下载）。

    只有 NAS 入口（download_missav_nas.py）用 --asr/--translate 武装过才生效；
    本机入口未武装时是 no-op。
    """
    try:
        import subtitle_pipeline

        subtitle_pipeline.on_video_shelved(video_path)
    except Exception:
        pass


def _package_or_move_to_library(
    mp4_path: Path | str,
    entry: CheckList2Entry,
    jav_library_dir: Path | str,
) -> tuple[Path, PackageResult]:
    """把成片放进采集时写好的待下载目录，再整夹搬进片库。"""
    pending = resolve_pending_dir(entry.pending_dir)
    if pending is None:
        code = entry.code or extract_code_from_url(entry.page_url) or entry.page_url
        raise MetadataPackageError(f"缺少待下载目录，请重新采集: {code}")
    package_result = shelve_pending_dir(pending, mp4_path, jav_library_dir)
    return package_result.video_path, package_result


def run_download_only(
    entries: list[CheckList2Entry],
    output_dir: Path,
    max_segments: int | None,
    parallel: int = MAX_PARALLEL_TASKS,
    workers: int = SEGMENT_WORKERS,
    *,
    keep_segments: bool = False,
    enable_web: bool = True,
    web_port: int = DEFAULT_WEB_PORT,
    web_host: str = "127.0.0.1",
    jav_library_dir: Path | None = None,
) -> list[DownloadResult]:
    merge_only_entries: list[CheckList2Entry] = []
    download_entries: list[CheckList2Entry] = []
    demoted = 0
    skipped_library = 0
    skipped_incomplete = 0

    if jav_library_dir is not None:
        if not jav_library_dir.is_dir():
            raise DownloadError(f"片库目录不存在: {jav_library_dir}")
        codes_n, videos_n, no_code_n = sync_downloaded_jav_from_dir(
            jav_library_dir,
            DOWNLOADED_JAV_FILE,
        )
        print(
            f"片库已扫描: {codes_n} 个番号"
            f"（视频 {videos_n}，未能抽番号 {no_code_n}）→ {DOWNLOADED_JAV_FILE.name}"
        )

    downloaded_codes = load_downloaded_jav()

    for entry in entries:
        if not entry.video_uuid:
            continue
        code = entry.code or extract_code_from_url(entry.page_url)
        if entry.code is None and code:
            entry.code = code
        if is_code_downloaded(code, downloaded_codes):
            if entry.status != "downloaded":
                entry.status = "downloaded"
                skipped_library += 1
            continue
        if resolve_pending_dir(entry.pending_dir) is None:
            entry.status = "incomplete"
            skipped_incomplete += 1
            continue
        if entry.status == "download_done":
            title = entry.title or entry.page_url
            task_dir = segments_task_dir(output_dir, title)
            if (task_dir / "index.m3u8").is_file():
                merge_only_entries.append(entry)
            else:
                # 分片目录丢了，退回重新下载
                entry.status = "ready"
                demoted += 1
                download_entries.append(entry)
        elif entry.status == "downloading":
            download_entries.append(entry)
        elif entry.status in ("ready", "failed"):
            # failed 也重试：上次失败不意味着永久失败（如 CDN 临时抽风）
            download_entries.append(entry)

    # downloading 优先于 ready，failed 最后
    _order = {"downloading": 0, "ready": 1, "failed": 2}
    download_entries.sort(key=lambda e: _order.get(e.status, 3))

    if skipped_library or demoted or skipped_incomplete:
        save_check_list2(entries)
    if skipped_library:
        print(f"片库已有，跳过 {skipped_library} 条（已标为 downloaded）")
    if skipped_incomplete:
        print(f"资料未定稿，跳过 {skipped_incomplete} 条（已标为 incomplete，请重新 --collect）")
    if demoted:
        print(f"有 {demoted} 条 download_done 缺少分片，已退回 ready 重新下载")

    if not merge_only_entries and not download_entries:
        raise DownloadError(
            "checklist2 中没有可处理条目"
            "（需要 ready / downloading / download_done / failed，且 pending 目录已有 NFO）\n"
            "请先运行 --collect，在 Chrome 打开影片页并点播放"
        )

    all_by_url = {e.page_url.rstrip("/"): e for e in entries}
    merge_only_items = [e.to_tab_item() for e in merge_only_entries]
    download_items = [e.to_tab_item() for e in download_entries]
    checklist_lock = threading.Lock()
    total_n = len(merge_only_items) + len(download_items)

    print(
        f"\n开始批量下载 {total_n} 个任务"
        f"（只合并 {len(merge_only_items)}，下载 {len(download_items)}；"
        f"视频并行 {parallel}，每视频分片线程 {workers}"
        f"{'' if max_segments is None else f'，测试限 {max_segments} 分片'}）"
    )

    store: ProgressStore | None = None
    web: ProgressWebServer | None = None
    results: list[DownloadResult] = []
    errors: list[tuple[str, Exception]] = []
    if enable_web:
        store = ProgressStore()
        web = ProgressWebServer(store, host=web_host, port=web_port)
        print(f"进度页: {web.start()}")

    print(f"输出目录: {output_dir}")
    if jav_library_dir is not None:
        print(f"片库目录: {jav_library_dir}")
    print("优先级: download_done(只合并) > downloading(续下) > ready")

    def persist_checklist() -> None:
        with checklist_lock:
            save_check_list2(entries)

    def on_download_start(item: TabItem) -> None:
        entry = all_by_url.get(item.page_url.rstrip("/"))
        if entry and entry.status != "downloading":
            entry.status = "downloading"
            persist_checklist()

    def on_segments_done(item: TabItem, _result: DownloadResult) -> None:
        entry = all_by_url.get(item.page_url.rstrip("/"))
        if entry:
            entry.status = "download_done"
            persist_checklist()

    def on_success(item: TabItem, result: DownloadResult) -> None:
        entry = all_by_url.get(item.page_url.rstrip("/"))
        if not entry:
            return
        code = entry.code or extract_code_from_url(entry.page_url)
        if code:
            entry.code = code

        # 限分片测试：不入库、不登记
        if max_segments is not None:
            entry.status = "ready"
            persist_checklist()
            print(f"  [测试] 限分片，未入库未登记: {result.mp4_path or result.task_dir}")
            return

        package_result = None
        if result.mp4_path and code and jav_library_dir is not None:
            try:
                final_path, package_result = _package_or_move_to_library(
                    result.mp4_path,
                    entry,
                    jav_library_dir,
                )
                result.mp4_path = final_path
                if package_result is not None:
                    _subtitle_hook(final_path)
                    print(
                        f"  [入库] {code} → {final_path}"
                        f" (scrape_needed={package_result.scrape_needed}"
                        f" errors={package_result.errors})"
                    )
                    if package_result.scrape_needed:
                        print(
                            f"  [提示] {code} 元数据不完整，建议二次刮削: {', '.join(package_result.errors)}"
                        )
                else:
                    print(f"  [入库] {code} → {final_path}")
            except Exception as exc:
                # 入库异常：先标 failed 并 persist，再抛出，避免 on_failure
                # 把 download_done 当合并失败删除分片；不覆盖已有文件
                entry.status = "failed"
                persist_checklist()
                raise

        entry.status = "downloaded"
        if code:
            append_downloaded_jav(code)
            downloaded_codes.add(normalize_code(code))
        persist_checklist()

    def on_failure(item: TabItem, exc: Exception) -> None:
        entry = all_by_url.get(item.page_url.rstrip("/"))
        if not entry:
            return
        msg = str(exc)
        if entry.status == "download_done":
            # 合并失败：缓存分片可能已损坏（如上次中断留下半截 .ts），删掉重下，
            # 避免下次运行又走"只合并"反复失败
            title = entry.title or entry.page_url
            shutil.rmtree(segments_task_dir(output_dir, title), ignore_errors=True)
            entry.status = "ready"
        else:
            entry.status = "failed"
        persist_checklist()

    try:
        results, errors = _run_download_merge_pipeline(
            download_items=download_items,
            merge_only_items=merge_only_items,
            output_dir=output_dir,
            max_segments=max_segments,
            parallel=parallel,
            workers=workers,
            keep_segments=keep_segments,
            on_download_start=on_download_start,
            on_segments_done=on_segments_done,
            on_success=on_success,
            on_failure=on_failure,
            store=store,
        )

        persist_checklist()

        # ---- 失败回查：低并发多轮重试（短间隔 ×N + 长间隔 ×N），再写错误日志 ----
        err_by_url = {url.rstrip("/"): exc for url, exc in errors}
        if max_segments is None:
            total_rounds = RETRY_SHORT_ROUNDS + RETRY_LONG_ROUNDS
            for round_idx in range(1, total_rounds + 1):
                # failed：本轮下载/合并失败；ready：合并失败后退段重下
                pending_entries = [
                    e
                    for e in (*download_entries, *merge_only_entries)
                    if e.status in ("failed", "ready")
                ]
                if not pending_entries:
                    break
                print(
                    f"\n[回查] 第 {round_idx}/{total_rounds} 轮低并发重试: "
                    f"{len(pending_entries)} 个失败任务"
                    f"（parallel={RETRY_PARALLEL}, workers={RETRY_WORKERS}）"
                )
                round_results, retry_errors = _run_download_merge_pipeline(
                    download_items=[e.to_tab_item() for e in pending_entries],
                    merge_only_items=[],
                    output_dir=output_dir,
                    max_segments=max_segments,
                    parallel=RETRY_PARALLEL,
                    workers=RETRY_WORKERS,
                    keep_segments=keep_segments,
                    on_download_start=on_download_start,
                    on_segments_done=on_segments_done,
                    on_success=on_success,
                    on_failure=on_failure,
                    store=store,
                )
                results.extend(round_results)
                for url, exc in retry_errors:
                    err_by_url[url.rstrip("/")] = exc
                persist_checklist()
                if not retry_errors:
                    break
                wait_s = (
                    RETRY_SHORT_WAIT_S
                    if round_idx <= RETRY_SHORT_ROUNDS
                    else RETRY_LONG_WAIT_S
                )
                if round_idx < total_rounds:
                    print(
                        f"[回查] 仍失败 {len(retry_errors)} 个，"
                        f"{wait_s} 秒后第 {round_idx + 1} 轮"
                    )
                    time.sleep(wait_s)
            errors = [
                (
                    e.page_url,
                    err_by_url.get(e.page_url.rstrip("/"), "未知错误"),
                )
                for e in (*download_entries, *merge_only_entries)
                if e.status == "failed"
            ]

        print(f"\n完成 {len(results)}/{total_n} 个任务")
        for r in results:
            dest = r.mp4_path or r.task_dir
            print(f"  OK {r.title}")
            print(f"    → {dest}")
        if errors:
            for url, exc in errors:
                print(f"  FAIL {_short_label(url)}: {exc}", file=sys.stderr)
            # 重试耗尽仍失败：写错误日志，便于人工排查
            FAILED_LOG_DIR.mkdir(parents=True, exist_ok=True)
            log_path = (
                FAILED_LOG_DIR / f"download_failed_{datetime.now():%Y%m%d_%H%M%S}.log"
            )
            log_lines = [
                f"# {datetime.now():%Y-%m-%d %H:%M:%S} 下载失败 {len(errors)} 个任务",
                "# 字段：page_url\terror",
            ]
            log_lines += [f"{url}\t{exc}" for url, exc in errors]
            log_path.write_text(
                "\n".join(log_lines) + "\n", encoding="utf-8"
            )
            print(f"  错误日志: {log_path}")

        # 临时目录回查：报告残留（未完成任务保留供下次续传）
        leftovers = sorted(
            p.name for p in output_dir.glob("*.m3u8") if p.is_dir()
        )
        if leftovers:
            print(
                f"[回查] {output_dir} 残留 {len(leftovers)} 个临时目录"
                "（未完成任务，保留供续传）"
            )
    finally:
        if web is not None:
            web.stop()

    if errors and not results:
        raise DownloadError(f"全部 {len(errors)} 个任务失败")
    return results


def request_system_shutdown(delay_seconds: int = 60) -> None:
    """下载正常结束后请求关机；Windows 可用 shutdown /a 取消。"""
    delay_seconds = max(0, int(delay_seconds))
    if sys.platform == "win32":
        print(
            f"\n下载结束，{delay_seconds} 秒后关机"
            "（取消请另开终端执行: shutdown /a）"
        )
        subprocess.run(
            [
                "shutdown",
                "/s",
                "/t",
                str(delay_seconds),
                "/c",
                "MissAV download-only 完成，即将关机",
            ],
            check=False,
        )
        return

    minutes = max(1, (delay_seconds + 59) // 60)
    print(f"\n下载结束，约 {minutes} 分钟后关机（取消: shutdown -c）")
    subprocess.run(["shutdown", "-h", f"+{minutes}"], check=False)


def run_single_url(
    page_url: str,
    output_dir: Path,
    max_segments: int | None,
    workers: int = SEGMENT_WORKERS,
    *,
    keep_segments: bool = False,
    video_uuid: str | None = None,
    title: str | None = None,
) -> DownloadResult:
    if not video_uuid:
        raise DownloadError(
            "单条下载必须提供 --uuid（已移除 Playwright 页面解析）。\n"
            "请用 --collect 采集，或手动指定 --uuid 与可选 --title"
        )

    progress_lock = threading.Lock()
    title_holder = {"title": title or page_url}

    with Progress(*PROGRESS_COLUMNS, transient=False) as progress:
        task_id = progress.add_task("[探测 m3u8] …", total=1)

        def on_phase(phase: str) -> None:
            with progress_lock:
                t = title_holder["title"]
                if phase == "segments":
                    progress.update(
                        task_id,
                        description=_phase_desc(t, phase, 0, 1),
                        completed=0,
                        total=1,
                    )
                else:
                    progress.update(
                        task_id,
                        description=_phase_desc(t, phase),
                        completed=0,
                        total=1,
                    )

        def on_progress(done: int, total: int) -> None:
            with progress_lock:
                progress.update(
                    task_id,
                    description=_phase_desc(title_holder["title"], "segments", done, total),
                    completed=done,
                    total=total,
                )

        result = download_url(
            page_url,
            output_dir=output_dir,
            max_segments=max_segments,
            workers=workers,
            on_progress=on_progress,
            on_phase=on_phase,
            merge_mp4=True,
            keep_segments=keep_segments,
            video_uuid=video_uuid,
            title=title,
        )
        title_holder["title"] = result.title

        with progress_lock:
            progress.update(
                task_id,
                description=f"[完成] {_short_label(result.title)}",
                completed=result.downloaded_segments,
                total=max(result.total_segments, result.downloaded_segments, 1),
            )
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description="MissAV 下载入口")
    parser.add_argument("--url", default=None, help="下载单个 missav 页面 URL（须配合 --uuid）")
    parser.add_argument(
        "--uuid",
        default=None,
        help="已知 surrit UUID（单条 --url 下载必填）",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="视频完整标题（与 --uuid 同用）",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="下载临时根目录（默认 .env 的 DOWNLOAD_DIR）",
    )
    parser.add_argument(
        "--max-segments",
        type=int,
        default=None,
        help="最多下载分片数（默认不限，下载全量；测试时可设为 5）",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="下载全部分片（默认行为，可省略）",
    )
    parser.add_argument(
        "--collect",
        action="store_true",
        help="主采集：持续接收扩展自动上报（点播放即可）→ check_list2.json；Enter 结束",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="读 checklist2 批量下载（独立；需先 --collect）",
    )
    parser.add_argument(
        "--check-list",
        default=str(CHECK_LIST2_JSON),
        help="checklist2 JSON 路径",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=SEGMENT_WORKERS,
        help=f"每个视频的分片下载线程数（默认 {SEGMENT_WORKERS}）",
    )
    parser.add_argument(
        "--parallel",
        type=int,
        default=MAX_PARALLEL_TASKS,
        help=f"同时下载的视频数（默认 {MAX_PARALLEL_TASKS}）",
    )
    parser.add_argument(
        "--keep-segments",
        action="store_true",
        help="合并 mp4 后保留分片目录（默认删除）",
    )
    parser.add_argument(
        "--no-web",
        action="store_true",
        help="关闭本地下载进度页（默认开启，地址打印在「开始批量下载」下方）",
    )
    parser.add_argument(
        "--shutdown",
        action="store_true",
        help="仅配合 --download-only：本批正常结束后约 60 秒关机（Windows 取消: shutdown /a）",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=DEFAULT_WEB_PORT,
        help=f"进度页端口（默认 {DEFAULT_WEB_PORT}）",
    )
    parser.add_argument(
        "--web-host",
        default="127.0.0.1",
        help="进度页监听地址（默认 127.0.0.1；局域网访问可设 0.0.0.0）",
    )
    parser.add_argument(
        "--sync-downloaded",
        nargs="?",
        const="",
        default=None,
        metavar="DIR",
        help=(
            f"扫描片库目录写入 {DOWNLOADED_JAV_FILE.name}"
            "（默认读取 .env 的 JAV_LIBRARY_DIR）"
        ),
    )
    parser.add_argument(
        "--no-shelve",
        action="store_true",
        help="下载完成后不搬入片库（默认把 pending 目录整夹搬入 JAV_LIBRARY_DIR）",
    )
    args = parser.parse_args()

    for msg in bootstrap_workspace():
        print(msg)

    check_list_path = Path(args.check_list)
    max_segments = None if args.full or args.max_segments is None else args.max_segments

    try:
        if args.sync_downloaded is not None:
            if args.sync_downloaded:
                sync_dir = Path(args.sync_downloaded)
            else:
                sync_dir = resolve_jav_library_dir()
            codes_n, videos_n, no_code_n = sync_downloaded_jav_from_dir(
                sync_dir,
                DOWNLOADED_JAV_FILE,
            )
            print(
                f"已同步 {DOWNLOADED_JAV_FILE}: {codes_n} 个番号"
                f"（视频 {videos_n}，未能抽番号 {no_code_n}）"
            )
            return

        # 仅下载入库时需要片库路径；纯采集不强制
        need_library = bool(args.download_only or args.url) and not args.no_shelve
        jav_library_dir = resolve_jav_library_dir() if need_library else None

        output_dir = Path(args.output) if args.output else DOWNLOAD_DIR
        output_dir.mkdir(parents=True, exist_ok=True)

        if args.collect:
            print("采集：等待扩展自动上报（点播放即可）…")
            print(f"扩展目录: {EXTENSION_DIR}")
            result = collect_from_extension(
                output_json=check_list_path,
            )
            ready = sum(1 for item in result.items if item.status == "ready")
            incomplete = sum(1 for item in result.items if item.status == "incomplete")
            print(
                f"可下载（ready）: {ready} 条；资料不全（incomplete）: {incomplete} 条。"
                "有空后运行: --download-only"
            )
            return

        if args.url:
            result = run_single_url(
                args.url,
                output_dir,
                max_segments,
                args.workers,
                keep_segments=args.keep_segments,
                video_uuid=args.uuid,
                title=args.title,
            )
            dest = result.mp4_path or result.task_dir
            if (
                max_segments is None
                and result.mp4_path
                and jav_library_dir is not None
            ):
                code = extract_code_from_url(args.url)
                pending = pending_dir_for_code(code) if code else None
                if code and pending is not None and resolve_pending_dir(str(pending)) is not None:
                    shelved = shelve_pending_dir(pending, result.mp4_path, jav_library_dir)
                    dest = shelved.video_path
                    append_downloaded_jav(code)
                    _subtitle_hook(dest)
                    print(f"[入库] {code} → {dest}")
                else:
                    print(f"未入库（没有待下载目录）: {result.mp4_path}")
            print(f"\n完成: {result.title}")
            print(f"文件: {dest}")
            return

        if args.download_only:
            entries = load_check_list2(json_path=check_list_path)
            if not entries:
                raise DownloadError(
                    f"checklist2 为空: {check_list_path}\n"
                    "请先运行 --collect"
                )
            run_download_only(
                entries,
                output_dir,
                max_segments,
                parallel=args.parallel,
                workers=args.workers,
                keep_segments=args.keep_segments,
                enable_web=not args.no_web,
                web_port=args.web_port,
                web_host=args.web_host,
                jav_library_dir=jav_library_dir,
            )
            if args.shutdown:
                request_system_shutdown()
            return

        # 无参数时等同 --collect
        print("采集：等待扩展自动上报（点播放即可）…")
        print(f"扩展目录: {EXTENSION_DIR}")
        result = collect_from_extension(
            output_json=check_list_path,
        )
        ready = sum(1 for item in result.items if item.status == "ready")
        incomplete = sum(1 for item in result.items if item.status == "incomplete")
        print(
            f"可下载（ready）: {ready} 条；资料不全（incomplete）: {incomplete} 条。"
            "有空后运行: --download-only"
        )

    except (DownloadError, TabCheckError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
