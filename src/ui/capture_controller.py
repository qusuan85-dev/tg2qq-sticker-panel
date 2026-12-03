"""全局「随手收图」控制器：剪贴板 → 导入收件箱分组，并通过信号回主线程提示。

对应 V2 规格书 §三.模块3。设计要点
----------------------------------
* **CF_HDROP 优先**：先从剪贴板读文件路径（``src.win32.clipboard.read_files``），
  这样从 QQ/微信聊天框右键复制出来的 GIF 动图、带透明通道的图片能**完整保留**；
  仅当没有可用文件时，回退读位图（截图 / 浏览器复制图片）。
* **不阻塞 UI**：剪贴板读取很快，在 GUI 线程做；转码入库慢，放到工作线程。
* 结果（新增 / 跳过重复 / 无图）通过 Qt 信号回主线程，由主程序弹托盘/Toast 提示。
"""

from __future__ import annotations

import io
import traceback
from typing import Callable, Optional

from PySide6.QtCore import QBuffer, QIODevice, QObject, QRunnable, QThreadPool, Signal, Slot
from PySide6.QtGui import QGuiApplication, QImage

from ..core.converter import ConversionSettings
from ..core.qq_importer import ImportOutcome, StickerImporter, build_sources_from_paths
from ..models import AppConfig
from ..storage.library import PackStore

__all__ = ["CaptureController"]


class _Signals(QObject):
    """工作线程 → GUI 线程。"""

    finished = Signal(object)   # ImportOutcome|None（None 表示无可用图片/出错）
    error = Signal(str)
    info = Signal(str)          # 无图 / 提示类消息（无需导入）


class _CaptureWorker(QRunnable):
    """在工作线程执行一次导入（files 分支 或 image 分支）。"""

    def __init__(self, signals: _Signals, fn: Callable[[], ImportOutcome]) -> None:
        super().__init__()
        self.signals = signals
        self._fn = fn

    def emit_safe(self, name: str, *args: object) -> bool:
        try:
            getattr(self.signals, name).emit(*args)
            return True
        except (RuntimeError, AttributeError):
            return False

    def run(self) -> None:  # noqa: D401
        try:
            outcome = self._fn()
            self.emit_safe("finished", outcome)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.emit_safe("error", f"收录失败：{type(exc).__name__}: {exc}"[:300])


def qimage_to_pil(image: QImage):
    """把 QImage 无损转成 PIL ``Image``（RGBA）。用 QBuffer 走 PNG 编码最稳。"""
    from PIL import Image as _Image

    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    data = bytes(buffer.data())
    buffer.close()
    return _Image.open(io.BytesIO(data)).convert("RGBA")


class CaptureController(QObject):
    """管理剪贴板收图的读取与后台导入。

    信号：
      * :attr:`captured` —— 导入完成，携带 :class:`ImportOutcome`
      * :attr:`failed` —— 出错，中文原因
      * :attr:`skipped` —— 没有可收录的图片，中文提示
    """

    captured = Signal(object)   # ImportOutcome
    failed = Signal(str)
    skipped = Signal(str)

    def __init__(
        self,
        config: AppConfig,
        store: Optional[PackStore] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._store = store if store is not None else PackStore()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._signals = _Signals(self)
        self._signals.finished.connect(self._on_finished)
        self._signals.error.connect(self.failed.emit)
        self._signals.info.connect(self.skipped.emit)
        self._job_holder: list[QRunnable] = []

    def set_config(self, config: AppConfig) -> None:
        self._config = config

    # ------------------------------------------------------------------ #
    # 触发（必须在 GUI 线程调用：要访问 QClipboard）
    # ------------------------------------------------------------------ #
    @Slot()
    def capture(self) -> None:
        """读取当前剪贴板并触发导入。CF_HDROP 优先，位图回退。"""
        from ..win32 import clipboard

        inbox = (self._config.default_inbox_pack or "local_inbox").strip() or "local_inbox"

        # ---- 优先级 1：文件路径（保留动图 / 透明通道）----
        try:
            paths = clipboard.read_files()
        except Exception:  # noqa: BLE001 - 剪贴板读失败不致命
            paths = []
        if paths:
            sources = build_sources_from_paths(paths)
            if sources:
                self._dispatch_files(sources, inbox, pack_title="待整理")
                return

        # ---- 优先级 2：位图回退 ----
        image = self._read_clipboard_image()
        if image is not None:
            self._dispatch_image(image, inbox)
            return

        self.skipped.emit("剪贴板里没有可收录的图片或 GIF，请先复制一张图片再试")

    def _read_clipboard_image(self) -> Optional[QImage]:
        """从 Qt 剪贴板读位图；无图返回 ``None``。"""
        try:
            clip = QGuiApplication.clipboard()
            if clip is None:
                return None
            image = clip.image()
            if image is None or image.isNull():
                return None
            return image
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------ #
    # 分派到工作线程
    # ------------------------------------------------------------------ #
    def _dispatch_files(self, sources, inbox: str, *, pack_title: str) -> None:
        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))

        def _task() -> ImportOutcome:
            return importer.import_sources(sources, inbox, pack_title=pack_title, source="custom")

        self._start(_task)

    def _dispatch_image(self, image: QImage, inbox: str) -> None:
        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))
        try:
            pil_image = qimage_to_pil(image)
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"读取剪贴板图片失败：{type(exc).__name__}")
            return

        def _task() -> ImportOutcome:
            return importer.import_pil_image(pil_image, inbox, pack_title="待整理")

        self._start(_task)

    def _start(self, fn: Callable[[], ImportOutcome]) -> None:
        worker = _CaptureWorker(self._signals, fn)
        self._job_holder.append(worker)
        self._pool.start(worker)

    @Slot(object)
    def _on_finished(self, outcome: ImportOutcome) -> None:
        # 清掉已完成的 worker 引用（只保留最后一个，避免无限增长）
        if len(self._job_holder) > 8:
            self._job_holder = self._job_holder[-2:]
        self.captured.emit(outcome)
