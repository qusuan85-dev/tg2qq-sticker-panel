"""「QQ / 本地导入」页：扫描 NTQQ 本地表情缓存 或 任意本地文件夹，批量导入为面板套图。

设计要点（对应 V2 规格书 §三.模块1/2 与 §一.5）
----------------------------------------------
* **零风控**：只读 NTQQ 磁盘缓存目录，绝不注入 QQ 进程 / 不解密 ``nt_db``。
* **不阻塞 UI**：扫描缓存、MD5、转码、缩略图全部在 ``QThreadPool`` 工作线程执行，
  进度通过 Qt 信号回主线程刷新进度条与状态。
* 复用 :class:`src.core.qq_importer.StickerImporter` 的魔数识别、MD5 去重与转码归一化。
* 页面顶部展示「懒加载」操作提示，避免用户漏抓未滚动的收藏表情。
"""

from __future__ import annotations

import traceback
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.converter import ConversionSettings
from ..core.qq_importer import (
    ImportOutcome,
    StickerImporter,
    detect_qq_accounts,
    resolve_emoji_root,
)
from ..models import AppConfig
from ..storage.library import PackStore

__all__ = ["QqImportTab"]

_LAZY_HINT = (
    "提示：NTQQ 收藏表情默认云端懒加载，导入前请先在电脑端 QQ 打开表情收藏面板"
    "并从头滑动到底部，再点击扫描即可完整获取。"
)


# --------------------------------------------------------------------------- #
# 工作线程
# --------------------------------------------------------------------------- #
class _Signals(QObject):
    """工作线程 → GUI 线程的唯一通道。"""

    progress = Signal(int, int, str)   # done, total, message
    done = Signal(object, str)         # ImportOutcome|None, 中文错误（空=成功）
    busy = Signal(bool)                # True=开始忙, False=空闲


class _ImportWorker(QRunnable):
    """在后台执行一次导入（QQ 缓存 或 本地文件夹）。"""

    def __init__(self, signals: _Signals, task) -> None:
        super().__init__()
        self.signals = signals
        self._task = task  # 返回 ImportOutcome 的无参可调用

    def emit_safe(self, name: str, *args: object) -> bool:
        try:
            getattr(self.signals, name).emit(*args)
            return True
        except (RuntimeError, AttributeError):
            return False

    def run(self) -> None:  # noqa: D401 - QRunnable 协议
        self.emit_safe("busy", True)
        try:
            outcome: ImportOutcome = self._task()
            self.emit_safe("done", outcome, "")
        except Exception as exc:  # noqa: BLE001 - 只回短中文，不甩堆栈
            traceback.print_exc()
            self.emit_safe("done", None, f"导入失败：{type(exc).__name__}: {exc}"[:300])
        finally:
            self.emit_safe("busy", False)


# --------------------------------------------------------------------------- #
# 页签
# --------------------------------------------------------------------------- #
class QqImportTab(QWidget):
    """QQ 缓存 / 本地文件夹 导入页。"""

    packs_changed = Signal()  #: 导入成功后发出，供面板/管理页刷新

    def __init__(
        self,
        config: AppConfig,
        store: Optional[PackStore] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config = config
        self._store = store if store is not None else PackStore()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._signals = _Signals(self)
        self._signals.progress.connect(self._on_progress)
        self._signals.done.connect(self._on_done)
        self._signals.busy.connect(self._set_busy)
        self._job_holder: list[QRunnable] = []  # 自持引用防 GC
        self._local_folder: str = ""
        self._build_ui()
        self._populate_accounts()

    # ------------------------------------------------------------------ #
    # 界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        outer.setSpacing(10)

        hint = QLabel(_LAZY_HINT)
        hint.setWordWrap(True)
        hint.setStyleSheet(
            "QLabel{background:#2A2F3A;color:#F0C36D;border:1px solid #4A4326;"
            "border-radius:8px;padding:8px 10px;}"
        )
        outer.addWidget(hint)

        # --- QQ 缓存导入 ---
        qq_box = QGroupBox("① 扫描 NTQQ 收藏表情")
        qv = QVBoxLayout(qq_box)
        qv.setSpacing(8)

        acc_row = QHBoxLayout()
        acc_row.addWidget(QLabel("QQ 账号："))
        self._account_combo = QComboBox()
        self._account_combo.setMinimumWidth(360)
        acc_row.addWidget(self._account_combo, 1)
        self._refresh_btn = QPushButton("刷新")
        self._refresh_btn.clicked.connect(self._populate_accounts)
        acc_row.addWidget(self._refresh_btn)
        self._manual_btn = QPushButton("手动选择目录…")
        self._manual_btn.clicked.connect(self._choose_qq_root)
        acc_row.addWidget(self._manual_btn)
        qv.addLayout(acc_row)

        opt_row = QHBoxLayout()
        self._marketface_cb = QCheckBox("同时扫描商城表情（marketface）")
        opt_row.addWidget(self._marketface_cb)
        opt_row.addStretch(1)
        opt_row.addWidget(QLabel("导入到分组："))
        self._qq_pack_combo = QComboBox()
        self._qq_pack_combo.setEditable(True)
        self._qq_pack_combo.setMinimumWidth(200)
        opt_row.addWidget(self._qq_pack_combo)
        qv.addLayout(opt_row)

        self._scan_btn = QPushButton("扫描并导入 QQ 表情")
        self._scan_btn.setMinimumHeight(34)
        self._scan_btn.clicked.connect(self._start_qq_import)
        qv.addWidget(self._scan_btn)
        outer.addWidget(qq_box)

        # --- 本地文件夹导入 ---
        folder_box = QGroupBox("② 导入本地文件夹 / 拖入图片")
        fv = QVBoxLayout(folder_box)
        fv.setSpacing(8)
        path_row = QHBoxLayout()
        self._folder_label = QLabel("未选择文件夹")
        self._folder_label.setWordWrap(True)
        self._folder_label.setStyleSheet("color:#9AA0A6;")
        path_row.addWidget(self._folder_label, 1)
        self._folder_btn = QPushButton("选择文件夹…")
        self._folder_btn.clicked.connect(self._choose_local_folder)
        path_row.addWidget(self._folder_btn)
        fv.addLayout(path_row)

        f_row = QHBoxLayout()
        f_row.addWidget(QLabel("导入到分组："))
        self._local_pack_combo = QComboBox()
        self._local_pack_combo.setEditable(True)
        self._local_pack_combo.setMinimumWidth(220)
        f_row.addWidget(self._local_pack_combo, 1)
        self._folder_import_btn = QPushButton("导入此文件夹")
        self._folder_import_btn.clicked.connect(self._start_folder_import)
        f_row.addWidget(self._folder_import_btn)
        fv.addLayout(f_row)
        outer.addWidget(folder_box)

        # --- 进度 / 结果 ---
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setTextVisible(True)
        outer.addWidget(self._progress)
        self._status = QLabel("就绪")
        self._status.setStyleSheet("color:#B8BDC4;")
        self._status.setWordWrap(True)
        outer.addWidget(self._status)
        outer.addStretch(1)

    # ------------------------------------------------------------------ #
    # 账号 / 分组下拉
    # ------------------------------------------------------------------ #
    def set_config(self, config: AppConfig) -> None:
        """配置变更时同步（qq_data_root 可能换了，需要重新探测账号）。"""
        self._config = config
        self._populate_accounts()

    @Slot()
    def _populate_accounts(self) -> None:
        """探测本机 QQ 账号并填充下拉框（文件系统操作，很快，可同步执行）。"""
        hint_root = (self._config.qq_data_root or "").strip() or None
        try:
            accounts = detect_qq_accounts(hint_root)
        except Exception:  # noqa: BLE001 - 探测失败只提示，不崩页
            accounts = []
        self._account_combo.clear()
        if not accounts:
            self._account_combo.addItem("未检测到 QQ 表情缓存，请点「手动选择目录」", userData=None)
            self._scan_btn.setEnabled(False)
        else:
            self._scan_btn.setEnabled(True)
            for acc in accounts:
                self._account_combo.addItem(acc.label, userData=acc)
        self._refresh_pack_combos()

    def _refresh_pack_combos(self) -> None:
        """把现有分组填进两个目标分组下拉，同时保留用户已输入的名字。"""
        try:
            packs = self._store.list_packs()
        except Exception:  # noqa: BLE001
            packs = []
        names = [p.name for p in packs]
        for combo, default in (
            (self._qq_pack_combo, "qq_collection"),
            (self._local_pack_combo, "local_folder"),
        ):
            current = combo.currentText().strip()
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(names)
            if current:
                combo.setCurrentText(current)
            else:
                combo.setCurrentText(default)
            combo.blockSignals(False)

    # ------------------------------------------------------------------ #
    # 选择目录
    # ------------------------------------------------------------------ #
    @Slot()
    def _choose_qq_root(self) -> None:
        """手动指定 ``Tencent Files`` 或某个 QQ 号目录（数据目录被自定义过的用户）。"""
        start = (self._config.qq_data_root or "").strip()
        path = QFileDialog.getExistingDirectory(self, "选择 Tencent Files 或 QQ 号目录", start)
        if not path:
            return
        try:
            accounts = detect_qq_accounts(path)
        except Exception:  # noqa: BLE001
            accounts = []
        if not accounts:
            self._status.setText("该目录下没有找到 nt_qq/nt_data/Emoji，请选择 Tencent Files 或 QQ 号目录")
            return
        self._account_combo.clear()
        for acc in accounts:
            self._account_combo.addItem(acc.label, userData=acc)
        self._scan_btn.setEnabled(True)
        self._status.setText(f"已定位 {len(accounts)} 个账号，可开始扫描")

    @Slot()
    def _choose_local_folder(self) -> None:
        start = self._local_folder or ""
        path = QFileDialog.getExistingDirectory(self, "选择要导入的文件夹", start)
        if not path:
            return
        self._local_folder = path
        self._folder_label.setText(path)
        self._folder_label.setStyleSheet("color:#E6E7EA;")
        # 用文件夹名作默认分组名
        from pathlib import Path as _P

        self._local_pack_combo.setCurrentText(_P(path).name or "local_folder")

    # ------------------------------------------------------------------ #
    # 启动导入
    # ------------------------------------------------------------------ #
    def _settings(self) -> ConversionSettings:
        return ConversionSettings.from_config(self._config)

    @Slot()
    def _start_qq_import(self) -> None:
        acc = self._account_combo.currentData()
        if acc is None:
            self._status.setText("请先选择一个 QQ 账号（或手动选择目录）")
            return
        pack_name = self._qq_pack_combo.currentText().strip() or f"qq_{acc.qq_id}"
        include_mf = self._marketface_cb.isChecked()
        importer = StickerImporter(self._store, self._settings())

        def _task() -> ImportOutcome:
            return importer.import_qq_cache(
                acc,
                pack_name,
                pack_title=f"QQ收藏 {acc.qq_id}",
                include_marketface=include_mf,
                progress_cb=lambda d, t, m: self._signals.progress.emit(d, t, m),
            )

        self._status.setText(f"正在扫描 {resolve_emoji_root(acc)} …")
        self._run(_task)

    @Slot()
    def _start_folder_import(self) -> None:
        if not self._local_folder:
            self._status.setText("请先选择一个本地文件夹")
            return
        pack_name = self._local_pack_combo.currentText().strip() or "local_folder"
        importer = StickerImporter(self._store, self._settings())

        def _task() -> ImportOutcome:
            return importer.import_folder(
                self._local_folder,
                pack_name,
                pack_title=pack_name,
                progress_cb=lambda d, t, m: self._signals.progress.emit(d, t, m),
            )

        self._run(_task)

    def _run(self, task) -> None:
        worker = _ImportWorker(self._signals, task)
        self._job_holder.append(worker)
        self._progress.setValue(0)
        self._pool.start(worker)

    # ------------------------------------------------------------------ #
    # 信号处理
    # ------------------------------------------------------------------ #
    @Slot(int, int, str)
    def _on_progress(self, done: int, total: int, message: str) -> None:
        if total > 0:
            self._progress.setRange(0, total)
            self._progress.setValue(done)
            self._progress.setFormat(f"{done}/{total}  %p%")
        else:
            # 扫描阶段未知总量：显示忙碌
            self._progress.setRange(0, 0)
        self._status.setText(message)

    @Slot(object, str)
    def _on_done(self, outcome: Optional[ImportOutcome], error: str) -> None:
        if error:
            self._progress.setRange(0, 100)
            self._progress.setValue(0)
            self._progress.setFormat("失败")
            self._status.setText(error)
            return
        if outcome is None:
            return
        self._progress.setRange(0, 100)
        self._progress.setValue(100)
        self._progress.setFormat("完成")
        self._status.setText(f"【{outcome.pack_name}】{outcome.summary()}")
        self._refresh_pack_combos()
        if outcome.added > 0:
            self.packs_changed.emit()

    @Slot(bool)
    def _set_busy(self, busy: bool) -> None:
        for btn in (self._scan_btn, self._folder_import_btn, self._refresh_btn,
                    self._manual_btn, self._folder_btn):
            btn.setEnabled(not busy)

    # ------------------------------------------------------------------ #
    # 供外部调用：直接导入一批文件（拖放 / 剪贴板收图复用）
    # ------------------------------------------------------------------ #
    def import_files_into(self, pack_name: str, files: list[str]) -> None:
        """把一批本地文件导入指定分组（供拖放等外部场景调用）。"""
        importer = StickerImporter(self._store, self._settings())
        from ..core.qq_importer import build_sources_from_paths

        sources = build_sources_from_paths(files)

        def _task() -> ImportOutcome:
            return importer.import_sources(
                sources, pack_name,
                progress_cb=lambda d, t, m: self._signals.progress.emit(d, t, m),
            )

        self._run(_task)
