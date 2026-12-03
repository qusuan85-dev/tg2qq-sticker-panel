"""「QQ / 本地导入」页（V2.2）：本地缓存扫描（两阶段）+ OneBot 11 精准拉取 + 本地文件夹导入。

三个子标签：
1. **本地缓存扫描**：勾选子目录 + 时间范围 + 过滤 QQ 默认/系统表情 → 扫描 → 预览 → 导入；
2. **OneBot 精准拉取**：经 NapCat/LLOneBot 的 OneBot 11 HTTP 接口拉取账号云端收藏 →
   下载到临时目录 → 复用同一预览勾选弹窗 → 导入（source="onebot"）；
3. **本地文件夹**：直接选目录导入（宽松阈值，不启用哈希白名单）。

所有耗时操作在 QThreadPool 工作线程执行，进度经 Qt 信号回主线程。
"""

from __future__ import annotations

import shutil
import threading
import traceback
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.converter import ConversionSettings
from ..core.onebot_importer import OneBotClient, OneBotConn, OneBotFetchResult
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

_ONEBOT_HINT = (
    "需在 NapCat / LLOneBot 中开启 OneBot 11 HTTP Server（仅在本地通信，不上传任何数据）。"
    "下方接口地址默认 http://127.0.0.1:3000。"
)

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
    busy = Signal(bool)
    progress = Signal(int, int, str)
    import_done = Signal(object, str)     # ImportOutcome|None, error
    scan_done = Signal(object, str)       # ScanResult|None, error
    onebot_test = Signal(object, str)     # OneBotConn|None, error
    onebot_fetch = Signal(object, str)    # OneBotFetchResult|None, error


class _Worker(QRunnable):
    """通用后台任务：执行一个返回值可调用，把结果投递到指定信号。"""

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
            msg = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
            self.emit_safe(self._done_signal, None, str(msg)[:400])
        finally:
            self.emit_safe("busy", False)


# --------------------------------------------------------------------------- #
# 页签
# --------------------------------------------------------------------------- #
class QqImportTab(QWidget):
    """QQ 缓存 / OneBot / 本地文件夹 导入页。"""

    packs_changed = Signal()

    def __init__(self, config: AppConfig, store: Optional[PackStore] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = config
        self._store = store if store is not None else PackStore()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._signals = _Signals(self)
        self._signals.progress.connect(self._on_progress)
        self._signals.import_done.connect(self._on_import_done)
        self._signals.scan_done.connect(self._on_scan_done)
        self._signals.onebot_test.connect(self._on_onebot_test)
        self._signals.onebot_fetch.connect(self._on_onebot_fetch)
        self._signals.busy.connect(self._set_busy)
        self._job_holder: list[QRunnable] = []
        self._local_folder: str = ""
        self._subdir_checks: list[tuple[EmojiSubdir, QCheckBox]] = []
        self._scanning = False
        self._scan_account = None
        self._onebot_cancel: Optional[threading.Event] = None
        self._onebot_temp: Optional[Path] = None
        self._pending_onebot_temp: Optional[Path] = None
        self._build_ui()
        self._populate_accounts()
        self._load_onebot_fields()

    # ------------------------------------------------------------------ #
    # 界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        outer.setSpacing(8)

        self._modes = QTabWidget()
        self._modes.addTab(self._build_local_scan_tab(), "本地缓存扫描")
        self._modes.addTab(self._build_onebot_tab(), "OneBot 接口精准拉取")
        self._modes.addTab(self._build_folder_tab(), "本地文件夹导入")
        outer.addWidget(self._modes, 1)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        outer.addWidget(self._progress)
        self._status = QLabel("就绪")
        self._status.setStyleSheet("color:#B8BDC4;")
        self._status.setWordWrap(True)
        outer.addWidget(self._status)

    # -- 子页 1：本地缓存扫描 --
    def _build_local_scan_tab(self) -> QWidget:
        page = QWidget()
        qv = QVBoxLayout(page)
        qv.setContentsMargins(6, 6, 6, 6)
        qv.setSpacing(8)

        hint = QLabel(_LAZY_HINT)
        hint.setWordWrap(True)
        hint.setStyleSheet(
            "QLabel{background:#2A2F3A;color:#F0C36D;border:1px solid #4A4326;"
            "border-radius:8px;padding:8px 10px;}"
        )
        qv.addWidget(hint)

        acc_row = QHBoxLayout()
        acc_row.addWidget(QLabel("QQ 账号："))
        self._account_combo = QComboBox()
        self._account_combo.setMinimumWidth(300)
        self._account_combo.currentIndexChanged.connect(self._on_account_changed)
        acc_row.addWidget(self._account_combo, 1)
        self._refresh_btn = QPushButton("刷新")
        self._refresh_btn.clicked.connect(self._populate_accounts)
        acc_row.addWidget(self._refresh_btn)
        self._manual_btn = QPushButton("手动选择目录…")
        self._manual_btn.clicked.connect(self._choose_qq_root)
        acc_row.addWidget(self._manual_btn)
        qv.addLayout(acc_row)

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
        self._sub_area.setMaximumHeight(110)
        self._sub_host = QWidget()
        self._sub_layout = QVBoxLayout(self._sub_host)
        self._sub_layout.setContentsMargins(2, 2, 2, 2)
        self._sub_layout.setSpacing(2)
        self._sub_area.setWidget(self._sub_host)
        qv.addWidget(self._sub_area)

        self._filter_system_cb = QCheckBox("过滤 QQ 默认/系统表情（仅保留哈希缓存）")
        self._filter_system_cb.setChecked(True)
        self._filter_system_cb.setToolTip(
            "开启后只保留文件名像 MD5 哈希缓存的个人收藏，过滤小黄脸/超级表情/图标/雪碧图")
        qv.addWidget(self._filter_system_cb)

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
        qv.addStretch(1)
        return page

    # -- 子页 2：OneBot --
    def _build_onebot_tab(self) -> QWidget:
        page = QWidget()
        v = QVBoxLayout(page)
        v.setContentsMargins(6, 6, 6, 6)
        v.setSpacing(8)

        hint = QLabel(_ONEBOT_HINT)
        hint.setWordWrap(True)
        hint.setStyleSheet(
            "QLabel{background:#23303A;color:#8FD3E8;border:1px solid #2C4A57;"
            "border-radius:8px;padding:8px 10px;}"
        )
        v.addWidget(hint)

        form = QGroupBox("OneBot 11 HTTP 配置")
        fv = QVBoxLayout(form)
        fv.setSpacing(6)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("API 地址："))
        self._onebot_url_edit = QLineEdit()
        self._onebot_url_edit.setPlaceholderText("http://127.0.0.1:3000")
        row1.addWidget(self._onebot_url_edit, 1)
        fv.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Access Token："))
        self._onebot_token_edit = QLineEdit()
        self._onebot_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._onebot_token_edit.setPlaceholderText("可选，未开启鉴权可留空")
        row2.addWidget(self._onebot_token_edit, 1)
        row2.addWidget(QLabel("拉取数量："))
        self._onebot_count_spin = QSpinBox()
        self._onebot_count_spin.setRange(1, 2000)
        self._onebot_count_spin.setValue(500)
        row2.addWidget(self._onebot_count_spin)
        fv.addLayout(row2)

        row3 = QHBoxLayout()
        row3.addWidget(QLabel("目标分组："))
        self._onebot_pack_combo = QComboBox()
        self._onebot_pack_combo.setEditable(True)
        self._onebot_pack_combo.setMinimumWidth(220)
        row3.addWidget(self._onebot_pack_combo, 1)
        fv.addLayout(row3)

        btn_row = QHBoxLayout()
        self._onebot_test_btn = QPushButton("测试连接")
        self._onebot_test_btn.clicked.connect(self._onebot_test_connection)
        btn_row.addWidget(self._onebot_test_btn)
        self._onebot_fetch_btn = QPushButton("拉取并预览")
        self._onebot_fetch_btn.setMinimumHeight(32)
        self._onebot_fetch_btn.clicked.connect(self._onebot_fetch)
        btn_row.addWidget(self._onebot_fetch_btn)
        self._onebot_cancel_btn = QPushButton("取消拉取")
        self._onebot_cancel_btn.setEnabled(False)
        self._onebot_cancel_btn.clicked.connect(self._onebot_cancel_fetch)
        btn_row.addWidget(self._onebot_cancel_btn)
        btn_row.addStretch(1)
        fv.addLayout(btn_row)

        self._onebot_status = QLabel("未连接")
        self._onebot_status.setStyleSheet("color:#9AA0A6;")
        self._onebot_status.setWordWrap(True)
        fv.addWidget(self._onebot_status)
        v.addWidget(form)
        v.addStretch(1)
        return page

    # -- 子页 3：本地文件夹 --
    def _build_folder_tab(self) -> QWidget:
        page = QWidget()
        fv = QVBoxLayout(page)
        fv.setContentsMargins(6, 6, 6, 6)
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
        fv.addStretch(1)
        return page

    # ------------------------------------------------------------------ #
    # 账号 / 子目录
    # ------------------------------------------------------------------ #
    def set_config(self, config: AppConfig) -> None:
        self._config = config
        self._populate_accounts()
        self._load_onebot_fields()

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
        self._rebuild_subdirs(self._account_combo.currentData())

    def _rebuild_subdirs(self, account) -> None:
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
        for combo, default in ((self._local_pack_combo, "local_folder"),
                               (self._onebot_pack_combo, "qq_cloud")):
            if combo is None:
                continue
            current = combo.currentText().strip()
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(names)
            combo.setCurrentText(current or default)
            combo.blockSignals(False)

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
        self._local_pack_combo.setCurrentText(Path(path).name or "local_folder")

    # ------------------------------------------------------------------ #
    # 阶段 1：本地缓存扫描
    # ------------------------------------------------------------------ #
    def _current_recent_minutes(self) -> Optional[int]:
        value = self._time_combo.currentData()
        if value == -1:
            minutes, ok = QInputDialog.getInt(
                self, "自定义时间范围", "只看最近多少分钟内落盘的文件：", 30, 1, 43200, 1)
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
        filter_system = self._filter_system_cb.isChecked()

        def _task():
            return scan_candidates(
                paths, recent_minutes=recent, compute_md5=True, strict=True,
                filter_system=filter_system,
            )

        self._scanning = True
        self._progress.setRange(0, 0)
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
        try:
            existing = self._store.md5_index()
        except Exception:  # noqa: BLE001
            existing = {}
        candidates = result.candidates
        new_candidates = [c for c in candidates if c.md5 not in existing]
        skipped_existing = len(candidates) - len(new_candidates)
        if not new_candidates:
            self._status.setText(
                f"没有新的可导入表情（已过滤 {result.filtered} 张、跳过库中已存在 {skipped_existing} 张）。"
                f"可尝试换用「最近 5 分钟」精准抓取。"
            )
            return
        from .import_preview_dialog import ImportPreviewDialog

        acc = self._scan_account
        default_pack = f"qq_{acc.qq_id}" if acc is not None else "qq_collection"
        dlg = ImportPreviewDialog(
            new_candidates, filtered=result.filtered, skipped_existing=skipped_existing,
            pack_names=[p.name for p in self._safe_packs()], default_pack=default_pack, parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            self._status.setText("已取消导入（未选中任何表情）")
            return
        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))
        title = f"QQ收藏 {acc.qq_id}" if acc is not None else dlg.result_pack
        self._run_import(importer, dlg.result_sources, dlg.result_pack, title, source="qq_cache")

    # ------------------------------------------------------------------ #
    # 阶段 2：通用导入执行
    # ------------------------------------------------------------------ #
    def _run_import(self, importer: StickerImporter, sources, pack_name: str, title: str,
                    *, source: str) -> None:
        if not sources:
            return

        def _task() -> ImportOutcome:
            return importer.import_sources(
                sources, pack_name, pack_title=title, source=source,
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
    # OneBot
    # ------------------------------------------------------------------ #
    def _load_onebot_fields(self) -> None:
        cfg = self._config
        if getattr(self, "_onebot_url_edit", None) is not None:
            self._onebot_url_edit.setText(cfg.onebot_http_url)
        if getattr(self, "_onebot_token_edit", None) is not None:
            self._onebot_token_edit.setText(cfg.onebot_access_token)
        if getattr(self, "_onebot_count_spin", None) is not None:
            self._onebot_count_spin.setValue(int(cfg.onebot_fetch_count))

    def _apply_onebot_config(self) -> OneBotClient:
        """把表单值写回配置并落盘，返回构造好的客户端。"""
        from .. import config as app_config

        self._config.onebot_http_url = self._onebot_url_edit.text().strip() or "http://127.0.0.1:3000"
        self._config.onebot_access_token = self._onebot_token_edit.text().strip()
        self._config.onebot_fetch_count = int(self._onebot_count_spin.value())
        self._config.validated()
        try:
            app_config.save_config(self._config)
        except Exception:  # noqa: BLE001
            pass
        return OneBotClient(self._config.onebot_http_url, self._config.onebot_access_token)

    def _onebot_test_connection(self) -> None:
        client = self._apply_onebot_config()
        self._onebot_status.setText("正在连接…")
        self._onebot_status.setStyleSheet("color:#B8BDC4;")

        def _task():
            return client.test_connection()

        worker = _Worker(self._signals, _task, "onebot_test")
        self._job_holder.append(worker)
        self._pool.start(worker)

    @Slot(object, str)
    def _on_onebot_test(self, conn, error: str) -> None:
        if error or conn is None:
            self._onebot_status.setText(error or "连接失败")
            self._onebot_status.setStyleSheet("color:#F28B82;")
            return
        if isinstance(conn, OneBotConn) and conn.ok:
            self._onebot_status.setText(conn.summary())
            self._onebot_status.setStyleSheet("color:#8FD3A8;")
        else:
            self._onebot_status.setText(getattr(conn, "error", "连接失败"))
            self._onebot_status.setStyleSheet("color:#F28B82;")

    def _onebot_cancel_fetch(self) -> None:
        if self._onebot_cancel is not None:
            self._onebot_cancel.set()
            self._onebot_status.setText("正在取消…")

    def _onebot_fetch(self) -> None:
        client = self._apply_onebot_config()
        count = int(self._onebot_count_spin.value())
        self._onebot_cancel = threading.Event()
        self._onebot_cancel_btn.setEnabled(True)
        self._progress.setRange(0, 0)
        self._onebot_status.setText("正在拉取并下载云端收藏…")
        self._onebot_status.setStyleSheet("color:#B8BDC4;")
        cancel_event = self._onebot_cancel

        def _task() -> OneBotFetchResult:
            return client.fetch_and_download(
                count,
                progress=lambda d, t, m: self._signals.progress.emit(d, t, m),
                cancel_event=cancel_event,
            )

        worker = _Worker(self._signals, _task, "onebot_fetch")
        self._job_holder.append(worker)
        self._pool.start(worker)

    @Slot(object, str)
    def _on_onebot_fetch(self, result: OneBotFetchResult, error: str) -> None:
        self._onebot_cancel_btn.setEnabled(False)
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setFormat("%p%")
        if error or result is None:
            self._onebot_status.setText(error or "拉取失败")
            self._onebot_status.setStyleSheet("color:#F28B82;")
            self._status.setText(error or "OneBot 拉取失败")
            return
        self._onebot_temp = result.temp_dir
        if not result.sources:
            self._onebot_status.setText(f"未获取到可导入的表情（{result.summary()}）")
            self._onebot_status.setStyleSheet("color:#F0C36D;")
            self._status.setText(f"OneBot 拉取完成：{result.summary()}")
            return
        # 库内已存在：默认不勾选并标注"已存在"
        try:
            existing = self._store.md5_index()
        except Exception:  # noqa: BLE001
            existing = {}
        existing_keys = {c.md5 for c in result.sources if c.md5 in existing}
        from .import_preview_dialog import ImportPreviewDialog

        default_pack = self._onebot_pack_combo.currentText().strip() or "qq_cloud"
        dlg = ImportPreviewDialog(
            result.sources,
            filtered=0,
            skipped_existing=len(existing_keys),
            existing_keys=existing_keys,
            pack_names=[p.name for p in self._safe_packs()],
            default_pack=default_pack,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            self._onebot_status.setText("已取消导入")
            self._cleanup_onebot_temp()
            return
        pack = dlg.result_pack
        title = "QQ 云端收藏" if pack == "qq_cloud" else pack
        self._pending_onebot_temp = self._onebot_temp
        self._onebot_status.setText(f"下载 {result.summary()}；正在入库…")
        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))
        self._run_import(importer, dlg.result_sources, pack, title, source="onebot")

    def _cleanup_onebot_temp(self) -> None:
        temp = self._onebot_temp or self._pending_onebot_temp
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)
        self._onebot_temp = None
        self._pending_onebot_temp = None

    # ------------------------------------------------------------------ #
    # 信号
    # ------------------------------------------------------------------ #
    def _safe_packs(self):
        try:
            return self._store.list_packs()
        except Exception:  # noqa: BLE001
            return []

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
        self._cleanup_onebot_temp()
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
        for btn in (self._scan_btn, self._folder_import_btn, self._refresh_btn, self._manual_btn,
                    self._folder_btn, self._sub_all_btn, self._sub_none_btn,
                    self._onebot_test_btn, self._onebot_fetch_btn):
            btn.setEnabled(not busy)

    # ------------------------------------------------------------------ #
    # 供外部调用（拖放/剪贴板复用）
    # ------------------------------------------------------------------ #
    def import_files_into(self, pack_name: str, files: list[str]) -> None:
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
