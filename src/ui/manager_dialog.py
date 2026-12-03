"""导入与设置窗口（规格书 §5.4）：三页 —— 导入贴纸 / 套图管理 / 基础设置。

线程模型（Qt 硬约束，改本文件前务必读完）
----------------------------------------
* 规格书 §2 禁止在主线程下载/转码/联网：批量导入、套图更新、Token 测试、ffmpeg 探测
  全部抛到 ``QThreadPool`` + ``QRunnable``，GUI 线程只收发信号。
* 工作线程**绝不碰 widget**（QWidget 只能在 GUI 线程操作，跨线程改控件会随机崩）。
  唯一通道是 :class:`_WorkerSignals`：由 **GUI 线程**创建、工作线程只 ``emit``；
  因"发射线程 != 接收对象所在线程"，Qt 的 AutoConnection 自动降级为 QueuedConnection，
  槽函数被投递回 GUI 事件循环执行。反例：在工作线程 ``new`` 一个 QObject 再连槽，
  那个对象属于工作线程，对端槽会在工作线程里被直接调用 → 跨线程改控件 → 崩溃。
* 进度回调 ``cb(stage, done, total, message)`` 由 pipeline 在**工作线程**调用，
  所以 ``_forward`` 只做 ``emit``，绝不 ``setValue``。
* 取消用 ``threading.Event`` 传给 ``import_pack(cancel_event=...)``；GUI 线程只 ``set()``，
  **绝不 join** 工作线程（join 会把界面冻住）。
* ``setAutoDelete(False)``：PySide6 中 autoDelete 的 QRunnable 在 ``run()`` 返回后会被
  线程池销毁，Python 包装随之失效（``Internal C++ object already deleted``），
  故自持引用到 ``finished`` 再释放（见 :meth:`ManagerDialog._track_job`）。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from functools import partial
from typing import Any, Optional

from PySide6.QtCore import QObject, QThreadPool, QUrl, Qt, QRunnable, Signal
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDoubleSpinBox, QFrame, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSlider, QSpinBox, QTableWidget, QTableWidgetItem, QTabWidget,
    QVBoxLayout, QWidget,
)

from ..config import describe_paths, resources_dir, save_config
from ..core.converter import FfmpegInfo, check_ffmpeg
from ..core.pipeline import STAGE_CONVERT, STAGE_DONE, STAGE_DOWNLOAD, ImportPipeline, ImportResult
from ..core.tg_downloader import InvalidPackLinkError, TgDownloader, TgError, parse_pack_name
from ..models import AppConfig, StickerPack
from ..storage.library import PackStore

try:  # 规格书写作 src/core/hotkey.py，实际 Win32 实现位于 src/win32/hotkey.py，两者都兼容
    from ..core.hotkey import parse_hotkey
except ImportError:  # pragma: no cover - 取决于该模块在项目里的落点
    from ..win32.hotkey import parse_hotkey

__all__ = ["MANAGER_STYLE", "ManagerDialog", "create_pipeline"]

_BOTFATHER_URL = "https://t.me/BotFather"                  # Token 提示与获取入口
_CANCELLED_TEXT = "已取消"                                  # 取消标记，不计入"失败重试"
_PROXY_SCHEMES = ("http://", "https://", "socks5://", "socks5h://")
_TAB_TITLES = ("导入贴纸", "QQ/本地导入", "分类整理", "套图管理", "基础设置", "账号同步")
_TABLE_HEADERS = ("套图名", "标题", "张数", "动图数", "占用", "更新时间")  # 规格书 §5.4
_PATHS_HINT = describe_paths()                              # 设置页底部数据目录
# ffmpeg 缺失时的补救提示
_FFMPEG_HINT = ("请把 ffmpeg.exe 放到程序目录的 resources\\bin\\ 下（安装包已内置），"
                "或下载 ffmpeg essentials 版后放入该目录。")

MANAGER_STYLE = """
QDialog { background:#1E1F22; color:#E6E7EA; font-family:"Microsoft YaHei UI","Microsoft YaHei","Noto Sans SC","Segoe UI"; font-size:10pt; }
QLabel { color:#E6E7EA; background:transparent; } QLabel[state="dim"] { color:#9AA0A6; } QLabel[state="ok"] { color:#2EC4B6; } QLabel[state="danger"] { color:#E5484D; }
QLabel#tokenWarn { color:#E5484D; background:#2A2226; border:1px solid #E5484D; border-radius:8px; padding:8px 12px; }
QLabel#ffmpegWarn { color:#FFB4B6; background:#362226; border:1px solid #E5484D; border-radius:10px; padding:10px 12px; }
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox { background:#2B2D31; color:#E6E7EA; border:1px solid #3F4147; border-radius:8px; padding:5px 8px; selection-background-color:#1480A8; selection-color:#FFFFFF; }
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus { border:1px solid #2EC4B6; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled { color:#6E7378; background:#26282C; border-color:#313338; }
QPlainTextEdit#logPane { background:#232427; font-family:"Consolas","Microsoft YaHei UI"; font-size:9pt; }
QComboBox::drop-down { border:none; width:18px; } QComboBox QAbstractItemView { background:#2B2D31; color:#E6E7EA; border:1px solid #3F4147; selection-background-color:#1480A8; outline:none; }
QSpinBox::up-button, QDoubleSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::down-button { width:16px; background:#35373C; border:none; }
QPushButton { background:#2B2D31; color:#E6E7EA; border:1px solid #3F4147; border-radius:8px; padding:6px 14px; } QPushButton:hover { background:#35373C; } QPushButton:pressed { background:#3F4147; } QPushButton:disabled { color:#6E7378; background:#26282C; border-color:#313338; }
QPushButton#primary { background:#1480A8; border:1px solid #1480A8; color:#FFFFFF; font-weight:600; } QPushButton#primary:hover { background:#2EC4B6; border-color:#2EC4B6; color:#102A32; } QPushButton#primary:disabled { background:#2A3B41; border-color:#2A3B41; color:#7C8A8E; }
QPushButton#danger { color:#E5484D; border-color:#5A3034; } QPushButton#danger:hover { background:#3A2426; border-color:#E5484D; }
QGroupBox { border:1px solid #3F4147; border-radius:10px; margin-top:14px; padding:12px 12px 10px 12px; background:#232427; } QGroupBox::title { subcontrol-origin:margin; subcontrol-position:top left; left:12px; padding:0 4px; color:#9AA0A6; }
QTabWidget::pane { border:1px solid #3F4147; border-radius:10px; top:-1px; background:#1E1F22; } QTabBar::tab { background:#2B2D31; color:#9AA0A6; padding:8px 20px; margin-right:3px; border:1px solid #3F4147; border-bottom:none; border-top-left-radius:8px; border-top-right-radius:8px; }
QTabBar::tab:selected { background:#35373C; color:#2EC4B6; } QTabBar::tab:hover { color:#E6E7EA; }
QProgressBar { background:#2B2D31; border:1px solid #3F4147; border-radius:6px; text-align:center; color:#E6E7EA; min-height:14px; max-height:14px; font-size:8pt; } QProgressBar::chunk { background:#2EC4B6; border-radius:5px; } QProgressBar#convertBar::chunk { background:#1480A8; }
QSlider::groove:horizontal { height:4px; background:#3F4147; border-radius:2px; } QSlider::sub-page:horizontal { background:#1480A8; border-radius:2px; } QSlider::handle:horizontal { background:#2EC4B6; width:14px; height:14px; margin:-6px 0; border-radius:7px; } QSlider::handle:horizontal:hover { background:#3BDFD0; }
QTableWidget { background:#2B2D31; alternate-background-color:#26282C; color:#E6E7EA; gridline-color:#3F4147; border:1px solid #3F4147; border-radius:10px; } QTableWidget::item:selected { background:#1480A8; color:#FFFFFF; } QHeaderView::section { background:#35373C; color:#9AA0A6; border:none; border-right:1px solid #3F4147; border-bottom:1px solid #3F4147; padding:7px 6px; } QTableCornerButton::section { background:#35373C; border:none; }
QScrollArea { border:none; background:transparent; } QScrollBar:vertical { background:transparent; width:10px; margin:2px; } QScrollBar::handle:vertical { background:#3F4147; border-radius:5px; min-height:24px; } QScrollBar::handle:vertical:hover { background:#4A4D54; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; } QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; } QScrollBar:horizontal { height:10px; background:transparent; margin:2px; } QScrollBar::handle:horizontal { background:#3F4147; border-radius:5px; min-width:24px; } QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; }
QMessageBox { background:#1E1F22; } QMessageBox QLabel { color:#E6E7EA; }
"""


# --------------------------------------------------------------------------- #
# 轻量构造器 / 纯函数
# --------------------------------------------------------------------------- #
def _set_state(label: QLabel, state: str) -> None:
    """按 QSS 的 ``QLabel[state=...]`` 切换配色。

    Qt 的坑：动态属性变化**不会**自动重算样式，必须 unpolish + polish 一次，
    否则颜色保持旧值（大量"样式不生效"的 bug 都源于此）。
    """
    if label.property("state") != state:
        label.setProperty("state", state)
        label.style().unpolish(label)
        label.style().polish(label)
        label.update()


def _button(text: str, slot: Any = None, *, primary: bool = False, danger: bool = False,
            checkable: bool = False) -> QPushButton:
    """构造暗色按钮，可选连槽（``checkable`` 时连 ``toggled``）。"""
    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    if primary:
        button.setObjectName("primary")
    elif danger:
        button.setObjectName("danger")
    if checkable:
        button.setCheckable(True)
    if slot is not None:
        (button.toggled if checkable else button.clicked).connect(slot)
    return button


def _dim(text: str = "") -> QLabel:
    """灰色说明文字（自动换行）。"""
    label = QLabel(text)
    label.setProperty("state", "dim")
    label.setWordWrap(True)
    return label


def _group(title: str) -> tuple[QGroupBox, QGridLayout]:
    """构造统一内边距的「标题 + 网格表单」分组框。"""
    box = QGroupBox(title)
    grid = QGridLayout(box)
    grid.setContentsMargins(14, 12, 14, 12)
    grid.setHorizontalSpacing(10)
    grid.setVerticalSpacing(8)
    return box, grid


def _field(grid: QGridLayout, row: int, text: str, widget: QWidget) -> None:
    """表单第 ``row`` 行放「标签 + 控件」，并让控件列可伸展。"""
    grid.addWidget(QLabel(text), row, 0)
    grid.addWidget(widget, row, 1)
    grid.setColumnStretch(1, 1)


def _row(*widgets: QWidget, spacing: int = 8) -> QWidget:
    """把若干控件横向排成一行并包成 QWidget（便于放进网格表单）。"""
    holder = QWidget()
    layout = QHBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(spacing)
    for widget in widgets:
        layout.addWidget(widget)
    return holder


def _combo(items: tuple[tuple[str, str], ...]) -> QComboBox:
    """由 ``(显示文本, 配置值)`` 列表构造下拉框。"""
    combo = QComboBox()
    for label, value in items:
        combo.addItem(label, value)
    return combo


def _spin(low: int, high: int, value: int, suffix: str, step: int = 1) -> QSpinBox:
    """构造限幅数字框（后缀如 ``" px"``）。"""
    spin = QSpinBox()
    spin.setRange(low, high)
    spin.setSingleStep(step)
    spin.setSuffix(suffix)
    spin.setValue(value)
    return spin


def _ask(parent: QWidget, title: str, text: str, *, yes: str = "确定", no: str = "取消") -> bool:
    """中文按钮的确认框；返回用户是否点了「是」。"""
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setText(text)
    box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
    box.setDefaultButton(QMessageBox.StandardButton.No)
    box.button(QMessageBox.StandardButton.Yes).setText(yes)
    box.button(QMessageBox.StandardButton.No).setText(no)
    return box.exec() == QMessageBox.StandardButton.Yes


def _format_bytes(size: int) -> str:
    """字节数 → ``12.3 MB``；异常输入返回 ``—``。"""
    try:
        value = float(max(0, int(size)))
    except (TypeError, ValueError):
        return "—"
    if value < 1024:
        return f"{int(value)} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.0f} KB"
    return f"{value / (1024 * 1024):.1f} MB"


def _format_time(iso_text: str) -> str:
    """UTC ISO-8601 → 本地时区 ``YYYY-MM-DD HH:MM``；解析不了就原样显示。"""
    raw = (iso_text or "").strip()
    if not raw:
        return "—"
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def _normalize_proxy_url(url: str) -> str:
    """校验自定义代理地址：合法返回空串，非法返回中文提示。"""
    text = (url or "").strip()
    if not text:
        return "代理地址不能为空，例如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080"
    if not text.lower().startswith(_PROXY_SCHEMES):
        return "代理地址必须以 http:// 或 socks5:// 开头，例如 http://127.0.0.1:7890"
    host = text.split("://", 1)[1].split("/", 1)[0]
    if not host or host.startswith(":"):
        return "代理地址缺少主机名，例如 http://127.0.0.1:7890"
    return ""


def _window_icon() -> QIcon:
    """窗口图标（``resources/icons/app.ico``）；缺失时返回空图标而不报错。"""
    path = resources_dir() / "icons" / "app.ico"
    return QIcon(str(path)) if path.is_file() else QIcon()


def create_pipeline(config: AppConfig, store: PackStore) -> ImportPipeline:
    """构造导入流水线。

    刻意做成**模块级工厂**：测试可 patch ``manager_dialog.create_pipeline`` 注入假流水线
    （在工作线程里发进度、返回构造好的 :class:`ImportResult`），从而离线验证"导入不阻塞
    UI"。生产路径就是直接 new 一个 :class:`ImportPipeline`。
    """
    return ImportPipeline(config, store=store)


# --------------------------------------------------------------------------- #
# 工作线程（QThreadPool + QRunnable；绝不触碰 widget）
# --------------------------------------------------------------------------- #
class _WorkerSignals(QObject):
    """工作线程 → GUI 线程的唯一通道（必须由 GUI 线程创建，原因见模块文档）。"""

    progress = Signal(str, int, int, str)   # stage, done, total, message
    link_started = Signal(str)              # 某个链接开始处理
    link_done = Signal(str, object, str)    # 链接, ImportResult|None, 中文错误（空=成功）
    token_result = Signal(bool, str, str)   # 成功?, @username, 中文错误
    ffmpeg_result = Signal(object, str)     # FfmpegInfo|None, 中文错误（空=可用）
    finished = Signal()                     # 任务结束（UI 恢复按钮）
    failed = Signal(str)                    # 任务级异常（如流水线构造失败）


class _SafeWorker(QRunnable):
    """带容错信号发射的 QRunnable 基类。

    为什么必须容错：工作线程可能在**对话框已经销毁之后**才跑完（用户导入中途关窗、
    或应用退出时 QThreadPool 仍在收尾）。此时 ``_WorkerSignals`` 这个 QObject 已被
    Python GC 回收，再 ``emit`` 会抛 ``RuntimeError: Signal source has been deleted``，
    表现为退出时控制台刷一堆异常；更糟的是它发生在工作线程里，会把后续清理逻辑截断。

    这类"接收方已消失"的场景本来就应该静默丢弃投递 —— 没人接收了，发也没意义。
    """

    signals: "_WorkerSignals"

    def emit_safe(self, name: str, *args: object) -> bool:
        """安全发射信号；信号对象已销毁时返回 False 而不是抛异常。"""
        try:
            getattr(self.signals, name).emit(*args)
            return True
        except (RuntimeError, AttributeError):
            return False


class _ImportWorker(_SafeWorker):
    """按顺序导入一批链接；所有结果只通过信号回传，绝不碰 widget。"""

    def __init__(self, config: AppConfig, store: PackStore, links: list[str],
                 cancel_event: threading.Event, signals: _WorkerSignals) -> None:
        super().__init__()
        self._config, self._store = config, store
        self._links, self._cancel_event = list(links), cancel_event
        self.signals = signals

    def run(self) -> None:  # noqa: D401 - QRunnable 协议方法
        """线程池入口：串行跑完所有链接，单个链接失败不影响后续链接。"""
        try:
            pipeline = create_pipeline(self._config, self._store)
        except Exception as exc:  # noqa: BLE001 - 构造失败通常是代理/配置问题
            self.emit_safe("failed", f"初始化导入器失败：{type(exc).__name__}: {exc}"[:300])
            self.emit_safe("finished", )
            return

        def _forward(stage: str, done: int, total: int, message: str) -> None:
            """pipeline 的进度回调（运行在工作线程）→ 只 emit。"""
            self.emit_safe("progress", stage, done, total, message)

        try:
            for link in self._links:
                if self._cancel_event.is_set():
                    self.emit_safe("link_done", link, None, _CANCELLED_TEXT)
                    continue
                self.emit_safe("link_started", link)
                try:
                    result: ImportResult = pipeline.import_pack(
                        link, progress=_forward, cancel_event=self._cancel_event)
                except TgError as exc:  # 所有子类（Token/代理/网络/包/链接）都带中文 .message
                    self.emit_safe("link_done", link, None, exc.message)
                except Exception as exc:  # noqa: BLE001 - 未预期异常只给短中文，不甩堆栈
                    self.emit_safe("link_done", 
                        link, None, f"导入失败（未预期错误）：{type(exc).__name__}: {exc}"[:300])
                else:
                    self.emit_safe("link_done", link, result, "")
        finally:
            # finished 必须无条件发，否则"导入/取消"按钮会永远卡在禁用态
            self.emit_safe("finished", )


class _TokenWorker(_SafeWorker):
    """后台调用 ``getMe`` 验证 Token / 代理。"""

    def __init__(self, config: AppConfig, signals: _WorkerSignals) -> None:
        super().__init__()
        self._config, self.signals = config, signals

    def run(self) -> None:
        """线程池入口：成功回调 @username，失败回调中文 ``.message``。"""
        try:
            info = TgDownloader(self._config).test_connection()
            self.emit_safe("token_result", True, str(info.get("username") or "").strip(), "")
        except TgError as exc:
            self.emit_safe("token_result", False, "", exc.message)
        except Exception as exc:  # noqa: BLE001 - 网络栈之外的问题也只报短中文
            self.emit_safe("token_result", False, "", f"测试连接失败：{type(exc).__name__}")
        finally:
            self.emit_safe("finished", )


class _FfmpegWorker(_SafeWorker):
    """后台探测 ffmpeg（``check_ffmpeg`` 会起子进程，属于阻塞操作）。"""

    def __init__(self, signals: _WorkerSignals) -> None:
        super().__init__()
        self.signals = signals

    def run(self) -> None:
        """线程池入口：回传 :class:`FfmpegInfo` 或中文错误。"""
        try:
            info: FfmpegInfo = check_ffmpeg()
        except Exception as exc:  # noqa: BLE001 - 缺文件/权限问题都只展示短中文
            self.emit_safe("ffmpeg_result", None, f"ffmpeg 检测失败：{type(exc).__name__}")
        else:
            self.emit_safe("ffmpeg_result", info, "" if info.ok else info.summary())
        finally:
            self.emit_safe("finished", )


# --------------------------------------------------------------------------- #
# 主对话框
# --------------------------------------------------------------------------- #
class ManagerDialog(QDialog):
    """「导入与设置」窗口：三页签（导入贴纸 / 套图管理 / 基础设置）。

    所有耗时操作都在工作线程执行（见模块文档），界面只做展示与状态切换。

    :param config: 当前应用配置（不会被就地修改；保存时构造新对象并 emit）。
    :param store: 贴纸库；``None`` 时用默认的 ``data/packs``。
    :param parent: 父窗口。
    """

    config_saved = Signal(object)   #: 保存设置成功后发出新的 AppConfig
    packs_changed = Signal()        #: 导入/更新/删除/置顶后发出，供悬浮面板刷新

    def __init__(self, config: AppConfig, store: Optional[PackStore] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = config
        self._store = store if store is not None else PackStore()
        self._packs: list[StickerPack] = []
        self._pool = QThreadPool(self)  # 自己的线程池：不和面板预加载抢线程
        self._pool.setMaxThreadCount(2)
        self._jobs: dict[int, tuple[_WorkerSignals, QRunnable]] = {}  # 自持引用防 GC
        self._account_tab = None  # 懒创建：账号同步页只在用户点开时才建（省启动时间）
        self._qq_import_tab = None  # V2：QQ/本地导入页（懒创建）
        self._category_tab = None   # V2：分类整理页（懒创建）
        self._cancel_event: Optional[threading.Event] = None
        self._import_running = False
        self._import_mode = "import"
        self._failed_links: list[str] = []
        self._success_count = 0
        self._last_progress_key: Optional[tuple[str, int, int]] = None
        self.setWindowTitle("导入与设置 — TG2QQ 贴纸面板")
        self.setWindowIcon(_window_icon())
        self.resize(760, 620)
        self.setMinimumSize(680, 560)
        self.setStyleSheet(MANAGER_STYLE)
        self._build_ui()
        self._apply_config_to_widgets()
        self.refresh()
        self._probe_ffmpeg()  # 起后台线程探测，不阻塞构造

    # ------------------------------------------------------------------ #
    # 公开 API
    # ------------------------------------------------------------------ #
    def set_config(self, config: AppConfig) -> None:
        """用新配置刷新设置页控件与 Token 提示（不落盘、不发信号）。"""
        self._config = config
        self._apply_config_to_widgets()
        for tab in (self._qq_import_tab, self._category_tab):
            setter = getattr(tab, "set_config", None)
            if setter is not None:
                setter(config)

    def refresh(self) -> None:
        """重新读取磁盘上的套图列表，刷新管理页表格与统计。"""
        try:
            self._packs = self._store.list_packs()
        except Exception as exc:  # noqa: BLE001 - 库损坏也不能让设置窗口打不开
            self._packs = []
            self._append_log("错误", f"读取套图列表失败：{type(exc).__name__}")
        self._populate_table()
        # V2：同步刷新两个新页
        if self._category_tab is not None:
            try:
                self._category_tab.refresh()
            except Exception:  # noqa: BLE001
                pass
        if self._qq_import_tab is not None:
            try:
                self._qq_import_tab._refresh_pack_combos()
            except Exception:  # noqa: BLE001
                pass

    def open_import_tab(self) -> None:
        """切到「导入贴纸」页并把焦点放到链接输入框。"""
        self._tabs.setCurrentIndex(0)
        self._links_edit.setFocus()

    def open_settings_tab(self) -> None:
        """切到「基础设置」页（Token 提示里的"去设置页填写"按钮会调用）。"""
        self._tabs.setCurrentIndex(4)

    def open_qq_import_tab(self) -> None:
        """切到「QQ/本地导入」页。"""
        self._tabs.setCurrentIndex(1)

    def open_category_tab(self) -> None:
        """切到「分类整理」页。"""
        self._tabs.setCurrentIndex(2)

    def closeEvent(self, event: Any) -> None:
        """关闭时若仍在导入，先确认并请求取消，避免任务写到一半。"""
        if self._import_running and self._cancel_event is not None:
            if not _ask(self, "正在导入", "贴纸还在导入/转码，关闭窗口会中断本次任务。\n"
                        "确定要中断并关闭吗？", yes="中断并关闭", no="继续导入"):
                event.ignore()
                return
            self._cancel_event.set()
        super().closeEvent(event)

    def showEvent(self, event: Any) -> None:
        """每次显示时重新读盘：面板/托盘在别处导入或删除过套图后，表格要跟着更新。"""
        super().showEvent(event)
        self.refresh()

    # ------------------------------------------------------------------ #
    # 界面搭建
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self); outer.setContentsMargins(12, 12, 12, 12); outer.setSpacing(8)
        self._tabs = QTabWidget()  # 非 documentMode：避免窗口级框线画到页签上方
        self._tabs.addTab(self._build_import_tab(), _TAB_TITLES[0])
        self._tabs.addTab(self._build_qq_import_tab(), _TAB_TITLES[1])
        self._tabs.addTab(self._build_category_tab(), _TAB_TITLES[2])
        self._tabs.addTab(self._build_manage_tab(), _TAB_TITLES[3])
        self._tabs.addTab(self._build_settings_tab(), _TAB_TITLES[4])
        self._tabs.addTab(self._build_account_tab(), _TAB_TITLES[5])
        outer.addWidget(self._tabs, 1)
        footer = _dim("数据目录：" + _PATHS_HINT["data_dir"])
        footer.setToolTip("便携模式：整个 data 目录可直接拷贝备份")
        outer.addWidget(footer)

    def _build_qq_import_tab(self) -> QWidget:
        """页 2：扫描 NTQQ 本地缓存 / 本地文件夹导入（V2）。"""
        from .qq_import_tab import QqImportTab

        if self._qq_import_tab is None:
            self._qq_import_tab = QqImportTab(self._config, self._store)
            self._qq_import_tab.packs_changed.connect(self._refresh_manage_tab)
            self._qq_import_tab.packs_changed.connect(self.packs_changed.emit)
        return self._qq_import_tab

    def _build_category_tab(self) -> QWidget:
        """页 3：分类整理 / 多选批量管理 / 标签（V2）。"""
        from .category_tab import CategoryTab

        if self._category_tab is None:
            self._category_tab = CategoryTab(self._config, self._store)
            self._category_tab.packs_changed.connect(self._refresh_manage_tab)
            self._category_tab.packs_changed.connect(self.packs_changed.emit)
        return self._category_tab

    def _build_account_tab(self) -> QWidget:
        """页 4：登录自己的 Telegram 账号，拉取账号里已安装的全部贴纸包。

        这是 Bot API 做不到的能力（只能按短名查），必须走 MTProto 用户登录，
        因此单独成页，并把"需要 api_id/api_hash"的前置条件写在页面顶部。
        导入动作仍复用 Bot API 下载，所以这一页只负责"拿到套图列表"。
        """
        from .account_tab import AccountTab

        if self._account_tab is None:
            self._account_tab = AccountTab()
            # 账号里导入成功的套图也要让面板刷新
            self._account_tab.packs_changed.connect(self.packs_changed.emit)
            self._account_tab.packs_changed.connect(self._refresh_manage_tab)
        return self._account_tab

    def _refresh_manage_tab(self) -> None:
        """账号页导入完成后刷新"套图管理"表格。"""
        try:
            self.refresh()
        except Exception:  # noqa: BLE001
            pass

    def _build_import_tab(self) -> QWidget:
        """页 1：粘贴链接 → 后台导入，双进度条 + 实时日志。"""
        page = QWidget(); layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14); layout.setSpacing(9)
        # Token 缺失提示行（有 Token 时整行隐藏）
        self._token_warn = QWidget(); warn_row = QHBoxLayout(self._token_warn)
        warn_row.setContentsMargins(0, 0, 0, 0); warn_row.setSpacing(8)
        self._token_warn_text = QLabel(
            '尚未填写 Bot Token，无法导入。请到 <a href="%s" style="color:#2EC4B6;">@BotFather</a> '
            "创建机器人并复制 Token（点链接会用默认浏览器打开）。" % _BOTFATHER_URL)
        self._token_warn_text.setObjectName("tokenWarn"); self._token_warn_text.setWordWrap(True)
        self._token_warn_text.setOpenExternalLinks(False)  # 自己接管，保证用默认浏览器打开
        self._token_warn_text.linkActivated.connect(
            lambda url: QDesktopServices.openUrl(QUrl(url)))
        warn_row.addWidget(self._token_warn_text, 1)
        warn_row.addWidget(_button("去设置页填写", self.open_settings_tab), 0,
                           Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self._token_warn)
        layout.addWidget(_dim("把贴纸包链接粘到下面，一行一个：https://t.me/addstickers/xxx"
                              "（也接受 @短名 / 纯短名；无法识别的行会被跳过并记录日志）。"))
        self._links_edit = QPlainTextEdit()
        self._links_edit.setPlaceholderText(
            "https://t.me/addstickers/AnimatedHeartOK\nhttps://t.me/addstickers/comics_stickers")
        self._links_edit.setMinimumHeight(96)
        layout.addWidget(self._links_edit, 1)
        self._import_btn = _button("开始导入", self._on_import_clicked, primary=True)
        self._cancel_btn = _button("取消", self._on_cancel_clicked); self._cancel_btn.setEnabled(False)
        self._retry_btn = _button("失败重试", self._on_retry_clicked)
        self._retry_btn.setVisible(False)
        buttons = QHBoxLayout(); buttons.setSpacing(8)
        for button in (self._import_btn, self._cancel_btn, self._retry_btn):
            buttons.addWidget(button)
        buttons.addStretch(1); layout.addLayout(buttons)
        # 规格书要求的"下载 / 转码 双进度条"
        progress_box = QGroupBox("进度"); grid = QGridLayout(progress_box)
        grid.setContentsMargins(12, 8, 12, 10)
        grid.setHorizontalSpacing(10); grid.setVerticalSpacing(6)
        grid.addWidget(QLabel("下载"), 0, 0)
        self._download_bar = QProgressBar(); self._download_bar.setRange(0, 100)
        grid.addWidget(self._download_bar, 0, 1)
        grid.addWidget(QLabel("转码"), 1, 0)
        self._convert_bar = QProgressBar(); self._convert_bar.setObjectName("convertBar")
        self._convert_bar.setRange(0, 100)
        grid.addWidget(self._convert_bar, 1, 1); grid.setColumnStretch(1, 1)
        layout.addWidget(progress_box)
        self._status_label = QLabel("就绪"); _set_state(self._status_label, "dim")
        self._status_label.setWordWrap(True); layout.addWidget(self._status_label)
        layout.addWidget(_dim("运行日志"))
        self._log = QPlainTextEdit(); self._log.setObjectName("logPane")
        self._log.setReadOnly(True); self._log.setMinimumHeight(120)
        self._log.setMaximumBlockCount(2000)  # 长时间运行也不会吃满内存
        layout.addWidget(self._log, 1)
        return page

    def _build_manage_tab(self) -> QWidget:
        """页 2：套图表格 + 打开目录/更新/删除/置顶。"""
        page = QWidget(); layout = QVBoxLayout(page)
        layout.setContentsMargins(14, 14, 14, 14); layout.setSpacing(9)
        self._packs_stats = QLabel(""); _set_state(self._packs_stats, "dim")
        self._open_dir_btn = _button("打开目录", self._on_open_dir)
        self._update_btn = _button("更新套图", self._on_update_pack)
        self._delete_btn = _button("删除套图", self._on_delete_pack, danger=True)
        self._top_btn = _button("置顶", self._on_move_to_top)
        header = QHBoxLayout(); header.setSpacing(8); header.addWidget(self._packs_stats, 1)
        for button in (self._open_dir_btn, self._update_btn, self._delete_btn, self._top_btn):
            header.addWidget(button)
        layout.addLayout(header)
        self._packs_table = QTableWidget(0, len(_TABLE_HEADERS))
        self._packs_table.setHorizontalHeaderLabels(list(_TABLE_HEADERS))
        self._packs_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._packs_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._packs_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._packs_table.setAlternatingRowColors(True); self._packs_table.setShowGrid(False)
        self._packs_table.verticalHeader().setVisible(False)
        self._packs_table.verticalHeader().setDefaultSectionSize(28)
        header_view = self._packs_table.horizontalHeader()
        header_view.setHighlightSections(False)
        for column in range(len(_TABLE_HEADERS)):
            header_view.setSectionResizeMode(
                column, QHeaderView.ResizeMode.Stretch if column == 1
                else QHeaderView.ResizeMode.ResizeToContents)
        header_view.setStretchLastSection(False)
        layout.addWidget(self._packs_table, 1)
        self._empty_label = QLabel("还没有导入任何套图。\n"
                                   "切换到「导入贴纸」页，把 t.me/addstickers/... 链接粘进去就能开始。")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setProperty("state", "dim"); self._empty_label.setWordWrap(True)
        layout.addWidget(self._empty_label, 1)
        return page

    def _build_settings_tab(self) -> QWidget:
        """页 3：Token / 代理 / 热键 / 发送键 / 延迟 / 转码参数。"""
        page = QWidget(); outer = QVBoxLayout(page); outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(); scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget(); layout = QVBoxLayout(inner)
        layout.setContentsMargins(14, 12, 14, 14); layout.setSpacing(10)
        scroll.setWidget(inner); outer.addWidget(scroll, 1)
        self._ffmpeg_warn = QLabel("")  # ffmpeg 缺失警告（后台探测结果驱动）
        self._ffmpeg_warn.setObjectName("ffmpegWarn")
        self._ffmpeg_warn.setWordWrap(True); self._ffmpeg_warn.setVisible(False)
        layout.addWidget(self._ffmpeg_warn)
        # Bot Token：密文输入 + 显示开关 + 后台测试连接
        token_box, token_grid = _group("Bot Token")
        self._token_edit = QLineEdit()
        self._token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._token_edit.setPlaceholderText("123456:ABC-DEF...（在 @BotFather 里获取）")
        self._token_show_btn = _button("显示", self._on_toggle_token_echo, checkable=True)
        self._token_test_btn = _button("测试连接", self._on_test_token)
        _field(token_grid, 0, "Token",
               _row(self._token_edit, self._token_show_btn, self._token_test_btn))
        self._token_status = QLabel(""); _set_state(self._token_status, "dim")
        self._token_status.setWordWrap(True)
        token_grid.addWidget(self._token_status, 1, 1)
        layout.addWidget(token_box)
        # 代理：自动跟随系统 / 自定义 / 直连
        proxy_box, proxy_grid = _group("代理")
        self._proxy_mode_combo = _combo((("自动跟随系统", "system"), ("自定义", "custom"),
                                         ("直连（不使用代理）", "none")))
        self._proxy_mode_combo.currentIndexChanged.connect(self._on_proxy_mode_changed)
        _field(proxy_grid, 0, "代理模式", self._proxy_mode_combo)
        self._proxy_url_edit = QLineEdit()
        self._proxy_url_edit.setPlaceholderText("http://127.0.0.1:7890 或 socks5://127.0.0.1:1080")
        _field(proxy_grid, 1, "代理地址", self._proxy_url_edit)
        self._proxy_hint = _dim(""); proxy_grid.addWidget(self._proxy_hint, 2, 1)
        layout.addWidget(proxy_box)
        # 全局呼出热键
        hotkey_box, hotkey_grid = _group("全局呼出")
        self._hotkey_edit = QLineEdit(); self._hotkey_edit.setPlaceholderText("Alt+E")
        _field(hotkey_grid, 0, "呼出快捷键", self._hotkey_edit)
        self._hotkey_hint = _dim(""); hotkey_grid.addWidget(self._hotkey_hint, 1, 1)
        layout.addWidget(hotkey_box)
        # V2：随手收图（剪贴板热键 + 收件箱分组）
        capture_box, capture_grid = _group("随手收图（剪贴板）")
        self._capture_hotkey_edit = QLineEdit()
        self._capture_hotkey_edit.setPlaceholderText("Alt+S")
        _field(capture_grid, 0, "收图快捷键", self._capture_hotkey_edit)
        self._capture_hotkey_hint = _dim(
            "复制图片 / 文件后按此键，一键收录到下面的收件箱分组；留空表示关闭")
        _set_state(self._capture_hotkey_hint, "dim")
        capture_grid.addWidget(self._capture_hotkey_hint, 1, 1)
        self._inbox_edit = QLineEdit()
        self._inbox_edit.setPlaceholderText("local_inbox")
        _field(capture_grid, 2, "收件箱分组", self._inbox_edit)
        layout.addWidget(capture_box)
        # 发送行为：发送键 + 粘贴→发送延迟
        send_box, send_grid = _group("发送行为")
        self._send_shortcut_combo = _combo((("Enter（回车发送）", "Enter"),
                                            ("Ctrl+Enter", "Ctrl+Enter"),
                                            ("不发，仅上屏", "none")))
        _field(send_grid, 0, "默认发送键", self._send_shortcut_combo)
        self._delay_slider = QSlider(Qt.Orientation.Horizontal)
        self._delay_slider.setRange(100, 600)
        self._delay_slider.setSingleStep(10); self._delay_slider.setPageStep(20)
        self._delay_value = QLabel("220 ms"); self._delay_value.setMinimumWidth(64)
        self._delay_slider.valueChanged.connect(
            lambda value: self._delay_value.setText(f"{value} ms"))
        _field(send_grid, 1, "粘贴→发送延迟", _row(self._delay_slider, self._delay_value))
        layout.addWidget(send_box)
        # 转码参数（只影响新转码）
        transcode_box, transcode_grid = _group("动图清晰度与体积")
        self._max_px_spin = _spin(64, 512, 256, " px", 8)
        _field(transcode_grid, 0, "动图最大边长", self._max_px_spin)
        self._fps_spin = _spin(5, 30, 20, " fps")
        _field(transcode_grid, 1, "动图帧率", self._fps_spin)
        self._gif_mb_spin = QDoubleSpinBox()
        self._gif_mb_spin.setRange(0.5, 20.0); self._gif_mb_spin.setSingleStep(0.5)
        self._gif_mb_spin.setDecimals(1); self._gif_mb_spin.setSuffix(" MB")
        self._gif_mb_spin.setValue(3.0)
        _field(transcode_grid, 2, "GIF 体积上限", self._gif_mb_spin)
        transcode_grid.addWidget(
            _dim("以上参数只影响之后新转码的贴纸，已有成品不会被重新处理。"), 3, 1)
        layout.addWidget(transcode_box)
        self._save_btn = _button("保存设置", self._on_save_clicked, primary=True)
        self._save_status = QLabel(""); _set_state(self._save_status, "dim")
        self._save_status.setWordWrap(True)
        save_row = QHBoxLayout(); save_row.setSpacing(10)
        save_row.addWidget(self._save_btn, 0); save_row.addWidget(self._save_status, 1)
        layout.addLayout(save_row); layout.addStretch(1)
        return page

    # ------------------------------------------------------------------ #
    # 配置 <-> 控件
    # ------------------------------------------------------------------ #
    def _apply_config_to_widgets(self) -> None:
        config = self._config
        self._token_edit.setText(config.bot_token)
        self._token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._token_show_btn.setChecked(False); self._token_show_btn.setText("显示")
        masked = config.masked_token()
        if masked:
            self._token_status.setText(f"已保存 Token：{masked}（点「测试连接」验证是否有效）")
            _set_state(self._token_status, "dim")
        else:
            self._token_status.setText("还没有填写 Token：请到 @BotFather 创建机器人后复制过来。")
            _set_state(self._token_status, "danger")
        index = self._proxy_mode_combo.findData(config.proxy_mode)
        self._proxy_mode_combo.setCurrentIndex(index if index >= 0 else 0)
        self._proxy_url_edit.setText(config.proxy_url)
        self._proxy_url_edit.setEnabled(config.proxy_mode == "custom")
        self._proxy_hint.setText(
            "自定义代理需以 http:// 或 socks5:// 开头" if config.proxy_mode == "custom" else "")
        _set_state(self._proxy_hint, "dim")
        self._hotkey_edit.setText(config.hotkey)
        self._hotkey_hint.setText("支持 Ctrl/Alt/Shift/Win + 字母/数字/F1-F24，例如 Alt+E、Ctrl+Shift+F2")
        _set_state(self._hotkey_hint, "dim")
        if getattr(self, "_capture_hotkey_edit", None) is not None:
            self._capture_hotkey_edit.setText(config.capture_hotkey)
        if getattr(self, "_inbox_edit", None) is not None:
            self._inbox_edit.setText(config.default_inbox_pack)
        shortcut_index = self._send_shortcut_combo.findData(config.send_shortcut)
        self._send_shortcut_combo.setCurrentIndex(shortcut_index if shortcut_index >= 0 else 0)
        self._delay_slider.setValue(int(config.paste_to_send_delay_ms))
        self._delay_value.setText(f"{self._delay_slider.value()} ms")
        self._max_px_spin.setValue(int(config.max_sticker_size_px))
        self._fps_spin.setValue(int(config.gif_fps))
        self._gif_mb_spin.setValue(float(config.max_gif_size_mb))
        self._token_warn.setVisible(not config.has_token)

    def _collect_config(self) -> AppConfig:
        """从控件读出配置并 ``validated()``（越界值被夹紧，不会抛异常）。"""
        return AppConfig(
            bot_token=self._token_edit.text().strip(),
            proxy_mode=self._proxy_mode_combo.currentData() or "system",
            proxy_url=self._proxy_url_edit.text().strip() or AppConfig().proxy_url,
            hotkey=self._hotkey_edit.text().strip() or self._config.hotkey,
            # 这两项本页不提供编辑入口，原样保留
            left_click_action=self._config.left_click_action,
            right_click_action=self._config.right_click_action,
            send_shortcut=self._send_shortcut_combo.currentData() or "Enter",
            paste_to_send_delay_ms=self._delay_slider.value(),
            max_sticker_size_px=self._max_px_spin.value(),
            gif_fps=self._fps_spin.value(),
            max_gif_size_mb=float(self._gif_mb_spin.value()),
            auto_hide_after_send=self._config.auto_hide_after_send,
            restore_clipboard_text=self._config.restore_clipboard_text,
            pack_order=list(self._config.pack_order),
            # V2 字段：本页不一定有全部编辑入口，未编辑项原样保留
            capture_hotkey=(self._capture_hotkey_edit.text().strip()
                            if getattr(self, "_capture_hotkey_edit", None) is not None
                            else self._config.capture_hotkey),
            qq_data_root=self._config.qq_data_root,
            default_inbox_pack=(self._inbox_edit.text().strip()
                                if getattr(self, "_inbox_edit", None) is not None
                                else self._config.default_inbox_pack),
            # V2.2 OneBot 在「QQ/本地导入」页编辑，设置页保存时原样保留
            onebot_http_url=self._config.onebot_http_url,
            onebot_access_token=self._config.onebot_access_token,
            onebot_fetch_count=self._config.onebot_fetch_count,
        ).validated()

    # ------------------------------------------------------------------ #
    # 设置页交互
    # ------------------------------------------------------------------ #
    def _on_toggle_token_echo(self, checked: bool) -> None:
        """「显示」开关：切换 Token 输入框的明文/密文显示。"""
        self._token_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        self._token_show_btn.setText("隐藏" if checked else "显示")

    def _on_proxy_mode_changed(self, _index: int) -> None:
        """代理模式变化时同步地址输入框可用性与提示。"""
        custom = self._proxy_mode_combo.currentData() == "custom"
        self._proxy_url_edit.setEnabled(custom)
        self._proxy_hint.setText("自定义代理需以 http:// 或 socks5:// 开头" if custom else "")
        _set_state(self._proxy_hint, "dim")

    def _on_test_token(self) -> None:
        """后台测试 Token（getMe）；整个过程不阻塞界面。"""
        if not self._token_edit.text().strip():
            self._token_status.setText("请先填写 Bot Token 再测试连接。")
            _set_state(self._token_status, "danger")
            return
        if not self._token_test_btn.isEnabled():
            return
        self._token_test_btn.setEnabled(False)
        self._token_status.setText("正在测试连接…"); _set_state(self._token_status, "dim")
        signals = _WorkerSignals()  # GUI 线程创建：保证结果排队回主线程
        signals.token_result.connect(self._on_token_result)
        worker = _TokenWorker(self._collect_config(), signals)
        worker.setAutoDelete(False)
        self._track_job(signals, worker)
        self._pool.start(worker)

    def _on_token_result(self, ok: bool, username: str, message: str) -> None:
        """Token 测试结果回填（GUI 线程）。"""
        self._token_test_btn.setEnabled(True)
        if ok:
            self._token_status.setText(
                f"连接成功：@{username}" if username else "连接成功（该机器人没有用户名）")
            _set_state(self._token_status, "ok")
        else:
            self._token_status.setText(message or "连接失败，请检查 Token 与代理设置。")
            _set_state(self._token_status, "danger")

    def _on_save_clicked(self) -> None:
        """校验 → 构造 AppConfig → 落盘 → emit config_saved（失败只做内联提示）。"""
        if self._proxy_mode_combo.currentData() == "custom":
            proxy_error = _normalize_proxy_url(self._proxy_url_edit.text())
            if proxy_error:
                self._proxy_hint.setText(proxy_error)
                _set_state(self._proxy_hint, "danger")
                self._save_status.setText("保存失败：代理地址不合法")
                _set_state(self._save_status, "danger")
                return
            self._proxy_hint.setText(""); _set_state(self._proxy_hint, "dim")
        # 热键必须在保存前解析：parse_hotkey 抛的中文 ValueError 直接内联展示
        try:
            spec = parse_hotkey(self._hotkey_edit.text().strip())
        except ValueError as exc:
            self._hotkey_hint.setText(str(exc)); _set_state(self._hotkey_hint, "danger")
            self._save_status.setText("保存失败：快捷键格式不正确")
            _set_state(self._save_status, "danger")
            return
        self._hotkey_hint.setText(f"已识别为 {spec.text}"); _set_state(self._hotkey_hint, "ok")
        self._hotkey_edit.setText(spec.text)
        # V2：收图热键（允许留空=关闭）；非空时解析校验
        if getattr(self, "_capture_hotkey_edit", None) is not None:
            cap_raw = self._capture_hotkey_edit.text().strip()
            if cap_raw and cap_raw.lower() != "none":
                try:
                    cap_spec = parse_hotkey(cap_raw)
                except ValueError as exc:
                    self._capture_hotkey_hint.setText(str(exc))
                    _set_state(self._capture_hotkey_hint, "danger")
                    self._save_status.setText("保存失败：收图快捷键格式不正确")
                    _set_state(self._save_status, "danger")
                    return
                self._capture_hotkey_edit.setText(cap_spec.text)
                _set_state(self._capture_hotkey_hint, "ok")
            else:
                _set_state(self._capture_hotkey_hint, "dim")
        config = self._collect_config()
        try:
            save_config(config)
        except OSError as exc:
            self._save_status.setText(f"保存失败：无法写入配置文件（{exc.strerror or exc}）")
            _set_state(self._save_status, "danger")
            self._append_log("错误", "配置写入失败，请检查 data 目录是否可写")
            return
        self._config = config
        self._token_warn.setVisible(not config.has_token)
        self._save_status.setText("设置已保存 ✓"); _set_state(self._save_status, "ok")
        self._append_log("设置", "配置已保存")
        self.config_saved.emit(config)

    # ------------------------------------------------------------------ #
    # 导入流程
    # ------------------------------------------------------------------ #
    def _on_import_clicked(self) -> None:
        """「开始导入」：解析文本 → 校验 Token → 起工作线程。"""
        if self._import_running:
            return
        links = self._parse_links(self._links_edit.toPlainText())
        if not links:
            self._status_label.setText("没有可导入的链接：请先粘贴至少一条 t.me/addstickers/... 链接。")
            _set_state(self._status_label, "danger")
            return
        if not self._config.has_token:
            # 需求 8：没 Token 时给清晰的界面内错误，而不是抛异常/弹堆栈
            self._token_warn.setVisible(True)
            self._status_label.setText("尚未填写 Bot Token，无法导入：请到「基础设置」页填写后再试。")
            _set_state(self._status_label, "danger")
            self._append_log("错误", "尚未填写 Bot Token，导入已中止")
            return
        self._start_import(links, mode="import")

    def _parse_links(self, text: str) -> list[str]:
        """逐行解析输入：跳过空行、去重、非法行只记日志不中断整批。"""
        links: list[str] = []
        seen: set[str] = set()
        for line_no, raw in enumerate(text.splitlines(), start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                name = parse_pack_name(line)
            except (InvalidPackLinkError, ValueError) as exc:
                detail = getattr(exc, "message", str(exc))
                self._append_log("跳过", f"第 {line_no} 行不是有效链接：{detail}")
                continue
            if name in seen:
                self._append_log("跳过", f"第 {line_no} 行重复（{name}），已忽略")
                continue
            seen.add(name); links.append(line)
        return links

    def _start_import(self, links: list[str], *, mode: str) -> None:
        """起后台导入线程（``mode``: ``import`` 批量导入 / ``update`` 单套图更新）。"""
        if self._import_running or not links:
            return
        self._import_running = True
        self._import_mode = mode
        self._failed_links = []; self._success_count = 0; self._last_progress_key = None
        self._cancel_event = threading.Event()
        self._retry_btn.setVisible(False)
        for bar in (self._download_bar, self._convert_bar):
            bar.setRange(0, 1); bar.setValue(0)
        self._set_import_running(True)
        self._status_label.setText("准备开始…"); _set_state(self._status_label, "dim")
        self._append_log("开始", f"共 {len(links)} 个{'更新' if mode == 'update' else '导入'}任务，"
                                 "已转入后台线程")
        signals = _WorkerSignals()  # GUI 线程创建，见模块文档
        signals.progress.connect(self._on_import_progress)
        signals.link_started.connect(self._on_link_started)
        signals.link_done.connect(self._on_link_done)
        signals.failed.connect(self._on_import_failed)
        signals.finished.connect(self._on_import_finished)
        worker = _ImportWorker(self._config, self._store, links, self._cancel_event, signals)
        worker.setAutoDelete(False)
        self._track_job(signals, worker)
        self._pool.start(worker)

    def _on_import_progress(self, stage: str, done: int, total: int, message: str) -> None:
        """进度回调（已在 GUI 线程）：只更新进度条/状态栏，日志做节流。"""
        bars = {STAGE_DOWNLOAD: self._download_bar, STAGE_CONVERT: self._convert_bar}
        if stage in bars:
            bar = bars[stage]
            if total > 0:
                if bar.maximum() != total:
                    bar.setRange(0, total)
                bar.setValue(min(done, total))
        elif stage == STAGE_DONE:
            for bar in (self._download_bar, self._convert_bar):
                if bar.value() != bar.maximum():
                    bar.setValue(bar.maximum())
            self._status_label.setText(message or "完成")
            _set_state(self._status_label, "ok")
            return
        if message:
            self._status_label.setText(message); _set_state(self._status_label, "dim")
        self._append_progress_log(stage, done, total, message)

    def _append_progress_log(self, stage: str, done: int, total: int, message: str) -> None:
        """进度日志节流：只记录阶段起点/终点，避免每张图刷一行拖慢界面。"""
        if total > 0 and 0 < done < total:
            return  # 中间进度只更新进度条
        key = (stage, done, total)
        if key == self._last_progress_key:
            return
        self._last_progress_key = key
        self._append_log({STAGE_DOWNLOAD: "下载", STAGE_CONVERT: "转码"}.get(stage, stage),
                         message or f"{done}/{total}")

    def _on_link_started(self, link: str) -> None:
        """某个链接开始（GUI 线程）：清空进度条并写日志。"""
        self._append_log("任务", f"开始处理 {link}")
        for bar in (self._download_bar, self._convert_bar):
            bar.setRange(0, 1); bar.setValue(0)

    def _on_link_done(self, link: str, result: object, error: str) -> None:
        """单个链接结束：写摘要日志、累计失败链接、成功后 emit packs_changed。"""
        if error == _CANCELLED_TEXT:
            self._append_log("取消", f"{link} 已取消，未导入")
            return
        if error:
            self._append_log("失败", f"{link}：{error}")
            self._failed_links.append(link)
            return
        if not isinstance(result, ImportResult):
            self._failed_links.append(link)
            self._append_log("失败", f"{link}：导入器返回了无法识别的结果")
            return
        summary = result.summary()
        if result.cancelled:
            self._append_log("取消", f"{link}：{summary}")
        else:
            self._success_count += 1
            self._append_log("完成", summary)
            # 需求 6：每成功导入一个套图恰好 emit 一次，悬浮面板据此刷新
            self.packs_changed.emit()
        if result.failed:
            self._append_log("提示", f"{summary}；其中 {len(result.failed)} 张未成功，"
                                     "可点「失败重试」重跑该套图")
            if link not in self._failed_links:
                self._failed_links.append(link)

    def _on_import_failed(self, message: str) -> None:
        """整批任务级别的异常（如流水线构造失败）。"""
        self._append_log("错误", message)
        self._status_label.setText(message); _set_state(self._status_label, "danger")

    def _on_import_finished(self) -> None:
        """整批结束（GUI 线程）：恢复按钮、刷新表格、准备"失败重试"。"""
        cancelled = bool(self._cancel_event and self._cancel_event.is_set())
        self._import_running = False
        self._cancel_event = None
        self._set_import_running(False)
        if self._failed_links:
            self._retry_btn.setText(f"失败重试（{len(self._failed_links)}）")
            self._retry_btn.setVisible(True)
            self._status_label.setText(
                f"结束：成功 {self._success_count} 个，失败 {len(self._failed_links)} 个"
                + ("（已取消）" if cancelled else ""))
            _set_state(self._status_label, "danger")
        elif cancelled:
            self._retry_btn.setVisible(False)
            self._status_label.setText("已取消导入"); _set_state(self._status_label, "dim")
        else:
            self._retry_btn.setVisible(False)
            self._status_label.setText(f"导入完成：成功 {self._success_count} 个")
            _set_state(self._status_label, "ok")
        self._append_log("结束", self._status_label.text())
        self.refresh()

    def _on_cancel_clicked(self) -> None:
        """请求取消：只 set 事件，绝不 join 工作线程（否则界面会冻住）。"""
        if self._cancel_event is None or self._cancel_event.is_set():
            return
        self._cancel_event.set()
        self._cancel_btn.setEnabled(False)
        self._status_label.setText("正在取消：等待当前下载/转码收尾…")
        _set_state(self._status_label, "dim")
        self._append_log("取消", "已请求取消，等待当前任务收尾")

    def _on_retry_clicked(self) -> None:
        """只重跑失败的链接（取消导致的跳过不算失败）。"""
        links = list(self._failed_links)
        if not links:
            self._retry_btn.setVisible(False)
            return
        self._tabs.setCurrentIndex(0)
        self._append_log("重试", f"重新尝试 {len(links)} 个失败任务")
        self._start_import(links, mode=self._import_mode)

    def _set_import_running(self, running: bool) -> None:
        """按导入状态切换按钮可用性（运行中只能取消）。"""
        self._import_btn.setEnabled(not running)
        self._cancel_btn.setEnabled(running)
        self._retry_btn.setEnabled(not running)
        self._update_btn.setEnabled(not running)
        self._delete_btn.setEnabled(not running)

    # ------------------------------------------------------------------ #
    # 套图管理页
    # ------------------------------------------------------------------ #
    def _populate_table(self) -> None:
        """把 ``self._packs`` 灌进表格；没有套图时显示友好空状态。"""
        try:
            self._packs_table.setRowCount(0)
            total_stickers = total_bytes = 0
            for pack in self._packs:
                used = self._store.disk_usage(pack.name)
                total_bytes += used; total_stickers += pack.sticker_count
                row = self._packs_table.rowCount(); self._packs_table.insertRow(row)
                values = (pack.name, pack.title or "—", str(pack.sticker_count),
                          str(pack.animated_count), _format_bytes(used),
                          _format_time(pack.updated_at))
                for column, text in enumerate(values):
                    item = QTableWidgetItem(text)
                    if column in (2, 3):
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                        item.setToolTip("张数 / 其中需要悬停播放的动图张数")
                    elif column == 0:  # 后续按钮都从这一列取套图名
                        item.setData(Qt.ItemDataRole.UserRole, pack.name)
                    elif column == 1:
                        item.setToolTip(f"{pack.title or pack.name}（{pack.sticker_type}）")
                    self._packs_table.setItem(row, column, item)
            has_packs = bool(self._packs)
            self._packs_table.setVisible(has_packs)
            self._empty_label.setVisible(not has_packs)
            self._packs_stats.setText(
                f"共 {len(self._packs)} 个套图 / {total_stickers} 张贴纸 / "
                f"占用 {_format_bytes(total_bytes)}" if has_packs else "还没有本地套图")
            _set_state(self._packs_stats, "dim")
        except Exception as exc:  # noqa: BLE001 - 表格刷新失败不该让窗口崩掉
            self._append_log("错误", f"刷新套图表失败：{type(exc).__name__}")
            self._packs_table.setVisible(False); self._empty_label.setVisible(True)

    def _selected_pack_name(self) -> str:
        """当前选中行的套图名；没有选中时返回空串。"""
        row = self._packs_table.currentRow()
        if row < 0 or row >= self._packs_table.rowCount():
            return ""
        item = self._packs_table.item(row, 0)
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""

    def _on_open_dir(self) -> None:
        """用资源管理器打开选中套图目录。"""
        name = self._selected_pack_name()
        if not name:
            self._warn("请先在表格里选中一个套图。"); return
        try:
            directory = self._store.pack_dir(name)
        except ValueError as exc:
            self._warn(f"套图目录名不合法：{exc}"); return
        if not directory.is_dir():
            self._warn(f"套图目录不存在（可能已被手工删除）：{directory}"); return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory)))

    def _on_update_pack(self) -> None:
        """后台重新拉取选中套图（增量更新，只下载新增贴纸）。"""
        name = self._selected_pack_name()
        if not name:
            self._warn("请先在表格里选中一个套图。")
        elif self._import_running:
            self._warn("已有导入任务在运行，请等它结束。")
        elif not self._config.has_token:
            self._warn("尚未填写 Bot Token，无法更新。请到「基础设置」页填写。")
        else:
            self._tabs.setCurrentIndex(0)  # 切到导入页，让用户看到进度条与日志
            self._start_import([name], mode="update")

    def _on_delete_pack(self) -> None:
        """确认后删除选中套图目录，并通知面板刷新。"""
        name = self._selected_pack_name()
        if not name:
            self._warn("请先在表格里选中一个套图。"); return
        if self._import_running:
            self._warn("导入任务正在进行，请等它结束再删除。"); return
        pack = next((entry for entry in self._packs if entry.name == name), None)
        title = (pack.title if pack else "") or name
        if not _ask(self, "删除套图", f"确定删除套图「{title}」吗？\n\n"
                    "该套图的本地文件（media / thumbs / meta.json）会被永久删除，无法撤销。",
                    yes="删除", no="取消"):
            return
        try:
            removed = self._store.delete_pack(name)
        except Exception as exc:  # noqa: BLE001 - 删除失败只提示，不崩
            self._warn(f"删除失败：{type(exc).__name__}"); return
        if removed:
            self._append_log("删除", f"已删除套图 {name}")
            self.packs_changed.emit()  # 需求 6：删除成功恰好一次
        else:
            self._warn("删除失败：目录可能被其它程序占用。")
        self.refresh()

    def _on_move_to_top(self) -> None:
        """把选中套图移到面板最前面（写 config.json 的 pack_order）。"""
        name = self._selected_pack_name()
        if not name:
            self._warn("请先在表格里选中一个套图。"); return
        try:
            self._store.move_to_top(name)
        except (ValueError, OSError) as exc:
            self._warn(f"置顶失败：{exc}"); return
        self._append_log("排序", f"已把 {name} 置顶")
        self.refresh()
        self.packs_changed.emit()  # 顺序变化同样需要面板重排

    def _warn(self, text: str) -> None:
        """轻量提示：写日志 + 状态栏，不打断操作。"""
        self._append_log("提示", text)
        self._status_label.setText(text); _set_state(self._status_label, "danger")

    # ------------------------------------------------------------------ #
    # 日志与线程管理
    # ------------------------------------------------------------------ #
    def _append_log(self, tag: str, text: str) -> None:
        """向日志面板追加 ``[时间] [标签] 内容``（只能在 GUI 线程调用）。"""
        self._log.appendPlainText(f"[{datetime.now().strftime('%H:%M:%S')}] [{tag}] {text}")
        bar = self._log.verticalScrollBar()
        bar.setValue(bar.maximum())  # 始终滚动到最新一行

    def _track_job(self, signals: _WorkerSignals, worker: QRunnable) -> None:
        """登记后台任务并接管生命周期。

        ``setAutoDelete(False)`` 的 QRunnable 必须由 Python 侧持有引用直到 ``finished``，
        否则包装对象被 GC 后 C++ 侧悬空；结束回调里释放引用并 ``deleteLater`` 信号对象
        （顺带断开全部连接，避免长时间运行后累积）。
        """
        self._jobs[id(signals)] = (signals, worker)
        signals.finished.connect(partial(self._release_job, signals))

    def _release_job(self, signals: _WorkerSignals) -> None:
        """释放一个已结束任务（GUI 线程，由 finished 信号触发）。"""
        entry = self._jobs.pop(id(signals), None)
        if entry is not None:
            entry[0].deleteLater()

    def _probe_ffmpeg(self) -> None:
        """后台探测 ffmpeg（check_ffmpeg 会起子进程，不能在 GUI 线程跑）。"""
        signals = _WorkerSignals()
        signals.ffmpeg_result.connect(self._on_ffmpeg_result)
        worker = _FfmpegWorker(signals)
        worker.setAutoDelete(False)
        self._track_job(signals, worker)
        self._pool.start(worker)

    def _on_ffmpeg_result(self, info: object, message: str) -> None:
        """ffmpeg 探测结果：可用则隐藏警告，缺失则显示醒目红色提示。"""
        if isinstance(info, FfmpegInfo) and info.ok:
            self._ffmpeg_warn.setVisible(False)
            return
        detail = message or "未找到可用的 ffmpeg"
        if isinstance(info, FfmpegInfo) and not info.ok:
            detail = f"{info.summary()}（路径：{info.path}）"
        self._ffmpeg_warn.setText("⚠ 转码组件不可用：" + detail + "\n" + _FFMPEG_HINT)
        self._ffmpeg_warn.setVisible(True)
        self._append_log("错误", "ffmpeg 不可用，视频贴纸将无法转码")
