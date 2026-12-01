"""导入任务调度器：把"下载"与"转码"串成一条带进度回调的流水线。

对应规格书 §3 的 ``pipeline.py``（下载 + 转码任务调度器：多核并发、进度回调、失败重试）。

一次完整导入的步骤
------------------
1. 解析用户输入（链接或短名）；
2. 拉取套图元数据 ``getStickerSet``；
3. **增量**下载：``meta.json`` 里已转码成功的贴纸直接跳过，只拉新增的；
4. 并发转码新增的那些（``converter.convert_many``，线程池 ``min(4, cpu)`）；
5. 合并成新的 :class:`StickerPack` 并原子写回 ``meta.json``；
6. 可选地清理 ``raw/`` 原文件。

两个容易写错的地方
------------------
* **文件名冲突**：成品按序号命名（``media/005.gif``）。套图更新后 Telegram 可能插入新贴纸，
  导致新贴纸的序号与"某张旧贴纸仍然引用的文件名"撞车。若直接覆盖就毁掉了旧贴纸。
  这里用 :meth:`ImportPipeline._allocate_stem` 分配"第一个未被占用"的序号，既保持
  常规导入得到整齐的 001..N，又保证更新时绝不覆盖任何在用的文件。
* **UI 线程**：本模块所有方法都是**阻塞**的（网络 + ffmpeg），必须在工作线程调用；
  进度通过回调抛回，由 UI 自己 ``QMetaObject.invokeMethod`` / signal 转到主线程。
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .. import config as app_config
from ..models import AppConfig, StickerItem, StickerPack
from ..storage.library import PackStore, sanitize_pack_name
from . import converter
from .converter import ConversionResult, ConversionSettings
from .tg_downloader import (
    ApiError,
    InvalidPackLinkError,
    InvalidTokenError,
    NetworkError,
    PackNotFoundError,
    ProxyError,
    StickerMeta,
    TgDownloader,
    TgError,
    parse_pack_name,
)

__all__ = [
    "ImportErrorInfo",
    "ImportPipeline",
    "ImportProgress",
    "ImportResult",
    "STAGE_DOWNLOAD",
    "STAGE_CONVERT",
    "STAGE_DONE",
]

#: 进度阶段标识
STAGE_DOWNLOAD = "download"
STAGE_CONVERT = "convert"
STAGE_DONE = "done"

#: 进度回调签名：``(stage, done, total, message) -> None``（在工作线程中被调用）
ProgressCallback = Callable[[str, int, int, str], None]


@dataclass
class ImportProgress:
    """一次进度事件的快照（方便日志与 UI 直接消费）。"""

    stage: str
    done: int
    total: int
    message: str

    @property
    def percent(self) -> int:
        """百分比（0-100）；``total`` 为 0 时返回 0 而不是除零。"""
        if self.total <= 0:
            return 0
        return int(min(100, max(0, self.done * 100 // self.total)))


@dataclass(frozen=True)
class ImportErrorInfo:
    """单张贴纸的失败信息。"""

    file_unique_id: str
    reason: str


@dataclass
class ImportResult:
    """一次导入的最终结果。"""

    pack: StickerPack
    pack_dir: Path
    downloaded: int = 0
    skipped: int = 0
    converted: int = 0
    failed: list[ImportErrorInfo] = field(default_factory=list)
    elapsed_s: float = 0.0
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        """是否至少没有整体失败（单张失败不算整体失败）。"""
        return bool(self.pack.items)

    def summary(self) -> str:
        """一行中文摘要，供日志/界面展示。"""
        parts = [
            f"套图「{self.pack.title or self.pack.name}」共 {len(self.pack.items)} 张",
            f"新下载 {self.downloaded}",
            f"转码 {self.converted}",
            f"跳过 {self.skipped}",
        ]
        if self.failed:
            parts.append(f"失败 {len(self.failed)}")
        if self.cancelled:
            parts.append("（已取消）")
        parts.append(f"耗时 {self.elapsed_s:.1f}s")
        return "，".join(parts)


class ImportPipeline:
    """下载 + 转码的编排器。

    :param config: 应用配置（Token / 代理 / 转码参数都从这里读）。
    :param store: 本地贴纸库；默认指向 ``data/packs``。
    :param downloader: 允许注入（测试时用 mock），默认按配置新建。
    """

    def __init__(
        self,
        config: AppConfig,
        *,
        store: Optional[PackStore] = None,
        downloader: Optional[TgDownloader] = None,
        keep_raw: bool = False,
    ) -> None:
        self.config = config.validated()
        self.store = store or PackStore()
        self.settings: ConversionSettings = ConversionSettings.from_config(self.config)
        self.downloader = downloader or TgDownloader(self.config)
        #: 转码成功后是否删除 raw/ 原文件（默认删，省磁盘；排查问题时可置 True 保留）
        self.keep_raw = keep_raw

    # ------------------------------------------------------------------ #
    # 公开入口
    # ------------------------------------------------------------------ #

    def import_pack(
        self,
        user_input: str,
        *,
        progress: Optional[ProgressCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> ImportResult:
        """导入/更新一个贴纸包。

        :param user_input: ``https://t.me/addstickers/xxx`` 或直接 ``xxx``。
        :raises InvalidPackLinkError: 输入不是合法链接。
        :raises InvalidTokenError: Token 无效。
        :raises PackNotFoundError: 套图不存在。
        :raises ProxyError: 代理不通。
        :raises NetworkError: 网络异常。
        :raises ApiError: 其它 API 错误。
        """
        started = time.perf_counter()
        name = parse_pack_name(user_input)

        if not self.config.has_token:
            raise InvalidTokenError(
                "尚未填写 Bot Token：请到 @BotFather 创建机器人并复制 Token 填入设置页"
            )
        self._ensure_ffmpeg()

        existing = self.store.load_pack(name)
        pack_info = self.downloader.get_sticker_set(name)

        pack_dir = self.store.pack_dir(name)
        pack_dir.mkdir(parents=True, exist_ok=True)

        ready = existing.by_unique_id() if existing else {}
        to_fetch = [meta for meta in pack_info.stickers if not self._is_ready(ready.get(meta.file_unique_id))]

        # ---- 步骤 3：增量下载 -------------------------------------------------
        self._emit(progress, STAGE_DOWNLOAD, 0, len(pack_info.stickers),
                   f"开始下载：共 {len(pack_info.stickers)} 张，需新增 {len(to_fetch)} 张")
        raw_by_uid: dict[str, Path] = {}
        if to_fetch:
            stats = self._download(name, pack_info, existing, pack_dir, progress, cancel_event)
            raw_by_uid = self._collect_raw_paths(pack_dir, to_fetch)
            downloaded = stats.downloaded if hasattr(stats, "downloaded") else len(raw_by_uid)
            download_failures = list(getattr(stats, "failures", []) or [])
        else:
            downloaded = 0
            download_failures = []
        self._emit(progress, STAGE_DOWNLOAD, len(pack_info.stickers), len(pack_info.stickers),
                   "下载完成")

        # ---- 步骤 4：并发转码新增的贴纸 ---------------------------------------
        items: list[StickerItem] = []
        reserved: set[str] = set()
        # 先把"已就绪"的旧条目原样搬过来，并登记它们占用的文件名
        for old in (existing.items if existing else []):
            if old.is_ready:
                reserved.add(self._stem_of(old.media_file))
                reserved.add(self._stem_of(old.thumb_file))

        result = ImportResult(pack=StickerPack(name=pack_info.name, title=pack_info.title,
                                               sticker_type=pack_info.sticker_type),
                              pack_dir=pack_dir,
                              downloaded=downloaded,
                              skipped=len(pack_info.stickers) - len(to_fetch))
        for failure_uid, reason in download_failures:
            result.failed.append(ImportErrorInfo(failure_uid, reason))

        convert_tasks: list[tuple[Path, int, str, StickerMeta]] = []
        for position, meta in enumerate(pack_info.stickers, start=1):
            old = ready.get(meta.file_unique_id)
            if self._is_ready(old):
                # 已转码成功：直接复用（保留旧 filename，套图重排也不会破坏文件）
                assert old is not None
                items.append(StickerItem(
                    index=position,
                    file_unique_id=old.file_unique_id,
                    emoji=meta.emoji or old.emoji,
                    source_format=old.source_format,
                    media_file=old.media_file,
                    thumb_file=old.thumb_file,
                    is_animated=old.is_animated,
                    note=old.note,
                ))
                continue

            raw_path = raw_by_uid.get(meta.file_unique_id)
            if raw_path is None or not raw_path.is_file():
                result.failed.append(ImportErrorInfo(meta.file_unique_id, "源文件未下载成功"))
                continue
            stem = self._allocate_stem(position, meta.source_format, reserved)
            convert_tasks.append((raw_path, int(stem), meta.source_format, meta))

        converted_map: dict[str, ConversionResult] = {}
        if convert_tasks:
            self._emit(progress, STAGE_CONVERT, 0, len(convert_tasks), f"开始转码：{len(convert_tasks)} 张")
            by_stem = {int(stem): meta for _raw, stem, _fmt, meta in convert_tasks}

            def _convert_progress(done: int, total: int, message: str) -> None:
                self._emit(progress, STAGE_CONVERT, done, total, message)

            outcomes = converter.convert_many(
                [(raw, stem, fmt) for raw, stem, fmt, _meta in convert_tasks],
                pack_dir,
                self.settings,
                progress=_convert_progress,
            )
            for stem, outcome, error in outcomes:
                meta = by_stem.get(stem)
                if meta is None:
                    continue
                if outcome is None:
                    result.failed.append(ImportErrorInfo(meta.file_unique_id, error or "转码失败"))
                else:
                    converted_map[meta.file_unique_id] = outcome
                    result.converted += 1

            # 转码结果按套图原始顺序插回 items
            for position, meta in enumerate(pack_info.stickers, start=1):
                outcome = converted_map.get(meta.file_unique_id)
                if outcome is None:
                    continue
                items.append(StickerItem(
                    index=position,
                    file_unique_id=meta.file_unique_id,
                    emoji=meta.emoji,
                    source_format=meta.source_format,  # type: ignore[arg-type]
                    media_file=outcome.media_file,
                    thumb_file=outcome.thumb_file,
                    is_animated=outcome.is_animated,
                ))

        # ---- 步骤 5：落盘 -----------------------------------------------------
        items.sort(key=lambda item: item.index)
        for position, item in enumerate(items, start=1):
            item.index = position
        result.pack.items = items
        result.pack.touch()
        self.store.save_pack(result.pack)

        # ---- 步骤 6：清理 raw/ ------------------------------------------------
        if not self.keep_raw:
            self._clean_raw(pack_dir)

        result.elapsed_s = time.perf_counter() - started
        result.cancelled = bool(cancel_event and cancel_event.is_set())
        self._emit(progress, STAGE_DONE, len(pack_info.stickers), len(pack_info.stickers),
                   result.summary())
        return result

    def sync_pack(
        self,
        name: str,
        *,
        progress: Optional[ProgressCallback] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> ImportResult:
        """重新同步一个已导入的套图（"一键更新"按钮）。"""
        pack = self.store.load_pack(name)
        if pack is None:
            raise PackNotFoundError(f"本地没有这个套图：{name}")
        return self.import_pack(name, progress=progress, cancel_event=cancel_event)

    # ------------------------------------------------------------------ #
    # 内部辅助
    # ------------------------------------------------------------------ #

    def _ensure_ffmpeg(self) -> None:
        """转码前先确认 ffmpeg 能力，缺失时抛出可读中文异常（规格书 §6.2）。"""
        info = converter.check_ffmpeg()
        if not info.ok:
            raise ApiError(info.summary(), description=info.summary())

    def _download(
        self,
        name: str,
        pack_info,
        existing: Optional[StickerPack],
        pack_dir: Path,
        progress: Optional[ProgressCallback],
        cancel_event: Optional[threading.Event],
    ):
        """调用下载器，并把它的进度回调转成我们的四元组进度。"""

        def _download_progress(done: int, total: int, message: str) -> None:
            self._emit(progress, STAGE_DOWNLOAD, done, total, message)

        return self.downloader.download_pack_sync(
            name,
            dest_dir=pack_dir,
            existing=existing,
            progress=_download_progress,
            cancel_event=cancel_event,
        )

    def _collect_raw_paths(self, pack_dir: Path, metas: list[StickerMeta]) -> dict[str, Path]:
        """把 ``file_unique_id`` 映射到下载器落盘的 raw 文件。

        下载器按 ``raw/{position:03d}{ext}`` 命名；这里按同样的规则反推，
        并做一次存在性校验（不存在的条目会在转码阶段被记为失败）。
        """
        mapping: dict[str, Path] = {}
        for meta in metas:
            candidate = pack_dir / "raw" / f"{meta.position:03d}.{meta.source_format}"
            mapping[meta.file_unique_id] = candidate
        return mapping

    @staticmethod
    def _is_ready(item: Optional[StickerItem]) -> bool:
        """``meta.json`` 里记录的条目是否已完成转码。"""
        return bool(item is not None and item.is_ready and item.file_unique_id)

    @staticmethod
    def _stem_of(relative: str) -> str:
        """``media/005.gif`` → ``005``；拿不到序号时返回空串。"""
        if not relative:
            return ""
        stem = os.path.splitext(os.path.basename(relative))[0]
        return stem if stem.isdigit() else ""

    def _allocate_stem(self, position: int, source_format: str, reserved: set[str]) -> str:
        """分配一个未被占用的三位序号，避免更新套图时覆盖旧贴纸的文件。

        正常首次导入时 001..N 全部空闲，因此会拿到与套图顺序一致的整齐编号；
        只有"新贴纸恰好排进了旧贴纸的序号"时才会顺延。
        """
        candidate = int(position)
        while True:
            if f"{candidate:03d}" not in reserved:
                reserved.add(f"{candidate:03d}")
                return f"{candidate:03d}"
            candidate += 1

    @staticmethod
    def _clean_raw(pack_dir: Path) -> None:
        """删除 ``raw/`` 下的原文件（转码已成功，保留只会占磁盘）。"""
        raw_dir = pack_dir / "raw"
        if not raw_dir.is_dir():
            return
        for entry in raw_dir.iterdir():
            try:
                if entry.is_file():
                    entry.unlink()
                elif entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass

    @staticmethod
    def _emit(
        progress: Optional[ProgressCallback],
        stage: str,
        done: int,
        total: int,
        message: str,
    ) -> None:
        """安全地调用进度回调：回调里的异常不能中断导入流程。"""
        if progress is None:
            return
        try:
            progress(stage, done, total, message)
        except Exception:  # noqa: BLE001 - UI 回调的 bug 不该让导入失败
            pass
