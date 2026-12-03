"""「QQ / 本地导入」页（V2.1）：QQ 缓存「轻量扫描 → 预览勾选 → 正式导入」两步流程 + 本地文件夹导入。

设计要点（对应 V2.1 规格书 §二/§三 与 V2 §一.5）
------------------------------------------------
* **两阶段**：先把扫描（只读文件头/体积/尺寸/时间，不转码）与导入拆开；
  扫描完成后弹预览窗口勾选确认，只对选中的表情转码入库。
* **零风控**：只读 NTQQ 磁盘缓存目录，绝不注入 QQ 进程 / 不解密 ``nt_db``。
* **不阻塞 UI**：扫描与转码都在 ``QThreadPool`` 工作线程执行，进度通过 Qt 信号回主线程。
* 子目录勾选（personal_emoji 默认勾选，emoji-recv / marketface 默认不勾选）+ 时间范围筛选。
"""

from __future__ import annotations

import traceback
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..core.converter import ConversionSettings
from ..core.qq_importer import (
    EmojiSubdir,
    ImportOutcome,
    StickerImporter,
    detect_qq_accounts,
    list_emoji_subdirs,
    resolve_emoji_root,
    scan_candidates,
)
from ..models import AppConfig
from ..storage.library import PackStore

__all__ = ["QqImportTab"]

_LAZY_HINT = (
    "提示：NTQQ 收藏表情默认云端懒加载。若扫描结果偏少，请先在电脑端 QQ 打开表情收藏面板"
    "从头滑到底部，再回到这里点击扫描。"
)

_GUIDE = (
    "纯净抓收藏 3 步：\n"
    "1. QQ 设置 → 存储管理里清理缓存（不影响云端收藏）；\n"
    "2. 打开 QQ 收藏表情面板，从头滑到底部让收藏重新加载；\n"
    "3. 勾选 emoji-recv 并选择「最近 5 分钟」点击扫描，即可精准抓取刚加载的那批。"
)

#: 时间范围选项： (显示文本, 分钟数或 None/-1)
_TIME_OPTIONS = [
    ("全部时间", None),
    ("最近 5 分钟", 5),
    ("最近 15 分钟", 15),
    ("最近 1 小时", 60),
    ("最近 24 小时", 1440),
    ("自定义分钟…", -1),
]


# --------------------------------------------------------------------------- #
# 工作线程
# --------------------------------------------------------------------------- #
class _Signals(QObject):
    """工作线程 → GUI 线程的唯一通道。"""

    busy = Signal(bool)
    progress = Signal(int, int, str)
    import_done = Signal(object, str)   # ImportOutcome|None, error
    scan_done = Signal(object, str)     # ScanResult|None, error


class _Worker(QRunnable):
    """通用后台任务：执行一个返回值的可调用，并把结果投递到指定信号。"""

    def __init__(self, signals: _Signals, fn, done_signal: str) -> None:
        super().__init__()
        self.signals = signals
        self._fn = fn
        self._done_signal = done_signal

    def emit_safe(self, name: str, *args: object) -> bool:
        try:
            getattr(self.signals, name).emit(*args)
            return True
        except (RuntimeError, AttributeError):
            return False

    def run(self) -> None:  # noqa: D401
        self.emit_safe("busy", True)
        try:
            result = self._fn()
            self.emit_safe(self._done_signal, result, "")
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.emit_safe(self._done_signal, None, f"操作失败：{type(exc).__name__}: {exc}"[:300])
        finally:
            self.emit_safe("busy", False)


# --------------------------------------------------------------------------- #
# 页签
# --------------------------------------------------------------------------- #
class QqImportTab(QWidget):
    """QQ 缓存 / 本地文件夹 导入页（两阶段）。"""

    packs_changed = Signal()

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
        self._signals.import_done.connect(self._on_import_done)
        self._signals.scan_done.connect(self._on_scan_done)
        self._signals.busy.connect(self._set_busy)
        self._job_holder: list[QRunnable] = []
        self._local_folder: str = ""
        self._subdir_checks: list[tuple[EmojiSubdir, QCheckBox]] = []
        self._scanning = False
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

        # ---- QQ 缓存（两阶段）----
        qq_box = QGroupBox("① 扫描 NTQQ 表情缓存（先预览，再导入）")
        qv = QVBoxLayout(qq_box)
        qv.setSpacing(8)

        acc_row = QHBoxLayout()
        acc_row.addWidget(QLabel("QQ 账号："))
        self._account_combo = QComboBox()
        self._account_combo.setMinimumWidth(320)
        self._account_combo.currentIndexChanged.connect(self._on_account_changed)
        acc_row.addWidget(self._account_combo, 1)
        self._refresh_btn = QPushButton("刷新")
        self._refresh_btn.clicked.connect(self._populate_accounts)
        acc_row.addWidget(self._refresh_btn)
        self._manual_btn = QPushButton("手动选择目录…")
        self._manual_btn.clicked.connect(self._choose_qq_root)
        acc_row.addWidget(self._manual_btn)
        qv.addLayout(acc_row)

        # 子目录复选框（可滚动）
        sub_head = QHBoxLayout()
        sub_head.addWidget(QLabel("扫描子目录："))
        self._sub_all_btn = QPushButton("全选")
        self._sub_all_btn.clicked.connect(lambda: self._set_subdirs(True))
        self._sub_none_btn = QPushButton("全不选")
        self._sub_none_btn.clicked.connect(lambda: self._set_subdirs(False))
        sub_head.addWidget(self._sub_all_btn)
        sub_head.addWidget(self._sub_none_btn)
        sub_head.addStretch(1)
        qv.addLayout(sub_head)

        self._sub_area = QScrollArea()
        self._sub_area.setWidgetResizable(True)
        self._sub_area.setMaximumHeight(120)
        self._sub_host = QWidget()
        self._sub_layout = QVBoxLayout(self._sub_host)
        self._sub_layout.setContentsMargins(2, 2, 2, 2)
        self._sub_layout.setSpacing(2)
        self._sub_area.setWidget(self._sub_host)
        qv.addWidget(self._sub_area)

        # 时间范围 + 扫描按钮
        opt_row = QHBoxLayout()
        opt_row.addWidget(QLabel("时间范围："))
        self._time_combo = QComboBox()
        for text, minutes in _TIME_OPTIONS:
            self._time_combo.addItem(text, minutes)
        opt_row.addWidget(self._time_combo)
        opt_row.addStretch(1)
        self._scan_btn = QPushButton("开始扫描")
        self._scan_btn.setMinimumHeight(34)
        self._scan_btn.clicked.connect(self._start_scan)
        opt_row.addWidget(self._scan_btn)
        qv.addLayout(opt_row)

        guide = QLabel(_GUIDE)
        guide.setWordWrap(True)
        guide.setStyleSheet("color:#9AA0A6;")
        qv.addWidget(guide)
        outer.addWidget(qq_box)

        # ---- 本地文件夹导入（直接导入，用户显式选择）----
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

        # ---- 进度 / 结果 ----
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        outer.addWidget(self._progress)
        self._status = QLabel("就绪")
        self._status.setStyleSheet("color:#B8BDC4;")
        self._status.setWordWrap(True)
        outer.addWidget(self._status)
        outer.addStretch(1)

    # ------------------------------------------------------------------ #
    # 账号 / 子目录
    # ------------------------------------------------------------------ #
    def set_config(self, config: AppConfig) -> None:
        self._config = config
        self._populate_accounts()

    @Slot()
    def _populate_accounts(self) -> None:
        hint_root = (self._config.qq_data_root or "").strip() or None
        try:
            accounts = detect_qq_accounts(hint_root)
        except Exception:  # noqa: BLE001
            accounts = []
        self._account_combo.blockSignals(True)
        self._account_combo.clear()
        if not accounts:
            self._account_combo.addItem("未检测到 QQ 表情缓存，请点「手动选择目录」", userData=None)
        else:
            for acc in accounts:
                self._account_combo.addItem(acc.label, userData=acc)
        self._account_combo.blockSignals(False)
        self._on_account_changed(self._account_combo.currentIndex())
        self._refresh_pack_combos()

    @Slot(int)
    def _on_account_changed(self, _index: int) -> None:
        acc = self._account_combo.currentData()
        self._rebuild_subdirs(acc)

    def _rebuild_subdirs(self, account) -> None:
        # 清空旧复选框
        while self._sub_layout.count():
            item = self._sub_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._subdir_checks = []
        if account is None:
            self._sub_layout.addWidget(QLabel("（请先选择 QQ 账号）"))
            self._scan_btn.setEnabled(False)
            return
        try:
            subs = list_emoji_subdirs(resolve_emoji_root(account))
        except Exception:  # noqa: BLE001
            subs = []
        if not subs:
            self._sub_layout.addWidget(QLabel("该目录下没有可扫描的子目录"))
            self._scan_btn.setEnabled(False)
            return
        any_suggested = any(s.suggested for s in subs)
        for sub in subs:
            cb = QCheckBox(f"{sub.name}  [{sub.file_count} 个文件]" + (f"  — {sub.note}" if sub.note else ""))
            cb.setChecked(sub.suggested if any_suggested else True)
            self._sub_layout.addWidget(cb)
            self._subdir_checks.append((sub, cb))
        self._sub_layout.addStretch(1)
        self._scan_btn.setEnabled(True)

    def _set_subdirs(self, state: bool) -> None:
        for _sub, cb in self._subdir_checks:
            cb.setChecked(state)

    def _selected_subdir_paths(self) -> list[str]:
        return [str(sub.path) for sub, cb in self._subdir_checks if cb.isChecked()]

    def _refresh_pack_combos(self) -> None:
        try:
            packs = self._store.list_packs()
        except Exception:  # noqa: BLE001
            packs = []
        names = [p.name for p in packs]
        current = self._local_pack_combo.currentText().strip()
        self._local_pack_combo.blockSignals(True)
        self._local_pack_combo.clear()
        self._local_pack_combo.addItems(names)
        self._local_pack_combo.setCurrentText(current or "local_folder")
        self._local_pack_combo.blockSignals(False)

    # ------------------------------------------------------------------ #
    # 选择目录
    # ------------------------------------------------------------------ #
    @Slot()
    def _choose_qq_root(self) -> None:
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
        self._account_combo.blockSignals(True)
        self._account_combo.clear()
        for acc in accounts:
            self._account_combo.addItem(acc.label, userData=acc)
        self._account_combo.blockSignals(False)
        self._on_account_changed(self._account_combo.currentIndex())
        self._status.setText(f"已定位 {len(accounts)} 个账号")

    @Slot()
    def _choose_local_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择要导入的文件夹", self._local_folder or "")
        if not path:
            return
        self._local_folder = path
        self._folder_label.setText(path)
        self._folder_label.setStyleSheet("color:#E6E7EA;")
        from pathlib import Path as _P

        self._local_pack_combo.setCurrentText(_P(path).name or "local_folder")

    # ------------------------------------------------------------------ #
    # 阶段 1：扫描
    # ------------------------------------------------------------------ #
    def _current_recent_minutes(self) -> Optional[int]:
        value = self._time_combo.currentData()
        if value == -1:  # 自定义
            minutes, ok = QInputDialog.getInt(self, "自定义时间范围", "只看最近多少分钟内落盘的文件：", 30, 1, 43200, 1)
            return minutes if ok else None
        return value

    @Slot()
    def _start_scan(self) -> None:
        if self._scanning:
            return
        acc = self._account_combo.currentData()
        if acc is None:
            self._status.setText("请先选择一个 QQ 账号（或手动选择目录）")
            return
        paths = self._selected_subdir_paths()
        if not paths:
            self._status.setText("请至少勾选一个要扫描的子目录")
            return
        recent = self._current_recent_minutes()

        def _task():
            return scan_candidates(paths, recent_minutes=recent, compute_md5=True, strict=True)

        self._scanning = True
        self._progress.setRange(0, 0)  # 忙碌态
        self._status.setText("正在轻量扫描（只读文件头/体积/尺寸/时间，不转码）…")
        self._scan_account = acc
        worker = _Worker(self._signals, _task, "scan_done")
        self._job_holder.append(worker)
        self._pool.start(worker)

    @Slot(object, str)
    def _on_scan_done(self, result, error: str) -> None:
        self._scanning = False
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setFormat("%p%")
        if error or result is None:
            self._status.setText(error or "扫描失败")
            return
        # 与库全局 MD5 去重：已存在的从候选里剔除，仅统计
        try:
            existing = self._store.md5_index()
        except Exception:  # noqa: BLE001
            existing = {}
        candidates = result.candidates
        new_candidates = [c for c in candidates if c.md5 not in existing]
        skipped_existing = len(candidates) - len(new_candidates)
        self._status.setText(
            f"扫描完成：发现 {len(candidates)} 张候选，其中库中已存在 {skipped_existing} 张。"
        )
        if not new_candidates:
            self._status.setText(
                f"没有新的可导入表情（已过滤杂图 {result.filtered} 张、"
                f"跳过库中已存在 {skipped_existing} 张）。可尝试换用「最近 5 分钟」精准抓取。"
            )
            return
        # 打开预览窗口
        from .import_preview_dialog import ImportPreviewDialog

        acc = getattr(self, "_scan_account", None)
        default_pack = f"qq_{acc.qq_id}" if acc is not None else "qq_collection"
        try:
            pack_names = [p.name for p in self._store.list_packs()]
        except Exception:  # noqa: BLE001
            pack_names = []
        dlg = ImportPreviewDialog(
            new_candidates,
            filtered=result.filtered,
            skipped_existing=skipped_existing,
            pack_names=pack_names,
            default_pack=default_pack,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            self._status.setText("已取消导入（未选中任何表情）")
            return
        self._run_import(dlg.result_sources, dlg.result_pack, acc)

    # ------------------------------------------------------------------ #
    # 阶段 2：导入
    # ------------------------------------------------------------------ #
    def _run_import(self, sources, pack_name: str, acc) -> None:
        if not sources:
            return
        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))
        title = f"QQ收藏 {acc.qq_id}" if acc is not None else pack_name

        def _task() -> ImportOutcome:
            return importer.import_sources(
                sources, pack_name, pack_title=title, source="qq_cache",
                progress_cb=lambda d, t, m: self._signals.progress.emit(d, t, m),
            )

        self._progress.setRange(0, len(sources))
        self._progress.setValue(0)
        self._status.setText(f"正在转码入库 {len(sources)} 张…")
        worker = _Worker(self._signals, _task, "import_done")
        self._job_holder.append(worker)
        self._pool.start(worker)

    def _start_folder_import(self) -> None:
        if not self._local_folder:
            self._status.setText("请先选择一个本地文件夹")
            return
        pack_name = self._local_pack_combo.currentText().strip() or "local_folder"
        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))

        def _task() -> ImportOutcome:
            return importer.import_folder(
                self._local_folder, pack_name, pack_title=pack_name,
                progress_cb=lambda d, t, m: self._signals.progress.emit(d, t, m),
            )

        self._progress.setRange(0, 0)
        self._status.setText("正在扫描并导入本地文件夹…")
        worker = _Worker(self._signals, _task, "import_done")
        self._job_holder.append(worker)
        self._pool.start(worker)

    # ------------------------------------------------------------------ #
    # 信号
    # ------------------------------------------------------------------ #
    @Slot(int, int, str)
    def _on_progress(self, done: int, total: int, message: str) -> None:
        if total > 0:
            self._progress.setRange(0, total)
            self._progress.setValue(done)
            self._progress.setFormat(f"{done}/{total}  %p%")
        else:
            self._progress.setRange(0, 0)
        self._status.setText(message)

    @Slot(object, str)
    def _on_import_done(self, outcome, error: str) -> None:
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
                    self._manual_btn, self._folder_btn, self._sub_all_btn, self._sub_none_btn):
            btn.setEnabled(not busy)

    # ------------------------------------------------------------------ #
    # 供外部调用（拖放/剪贴板复用）
    # ------------------------------------------------------------------ #
    def import_files_into(self, pack_name: str, files: list[str]) -> None:
        """把一批本地文件直接导入指定分组（供拖放等外部场景调用，宽松阈值）。"""
        from ..core.qq_importer import build_sources_from_paths

        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))
        sources = build_sources_from_paths(files)

        def _task() -> ImportOutcome:
            return importer.import_sources(
                sources, pack_name,
                progress_cb=lambda d, t, m: self._signals.progress.emit(d, t, m),
            )

        worker = _Worker(self._signals, _task, "import_done")
        self._job_holder.append(worker)
        self._pool.start(worker)
