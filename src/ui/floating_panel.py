"""无焦点悬浮表情面板。

交互模型（规格书 §5.4 + §5.3.1）
--------------------------------
面板是 ``Qt.Tool | Frameless | StaysOnTop | WindowDoesNotAcceptFocus`` 的无焦点窗口，
并额外打了 ``WS_EX_NOACTIVATE`` 扩展样式。因此：

* 按全局热键弹出面板时，**焦点始终留在 QQ 输入框**，点贴纸不会让对方窗口失焦闪烁；
* 弹出瞬间用 :func:`window_helper.remember_target_window` 缓存"当前聊天窗口"句柄，
  发送时把焦点还给它再注入 ``Ctrl+V``；
* 用户主动点搜索框时才临时摘掉 ``WS_EX_NOACTIVATE`` 让面板能接收打字，
  这是"带搜索框的混合模式"。

关闭时机：再次按热键 / Esc / 点贴纸后（若开启 auto_hide）/ 前台窗口被切换走。
最后一条用 250ms 的轻量定时器实现 —— 无焦点窗口收不到"点击外部"事件，
只能反过来观察前台窗口是否已经不是缓存的目标窗口。

线程模型
--------
发送（写剪贴板 + SendInput + 可能 sleep 220ms）**绝不能**在 UI 线程做，
否则面板会卡住一帧。这里用共享的 ``QThreadPool`` + ``QRunnable``，结果通过 Signal 回到 UI 线程。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QAction,
    QCursor,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .. import config as app_config
from ..models import AppConfig, StickerItem, StickerPack
from ..storage.library import PackStore, recent_items
from ..win32 import input_sim, window_helper
from . import theme
from .sticker_tile import TILE_SIZE, StickerTile, active_movie_count, stop_all_movies
from .theme import C, FS, R, SP, icon

__all__ = ["FloatingPanel", "PANEL_HEIGHT", "PANEL_WIDTH", "PANEL_STYLE"]

#: 面板尺寸。
# 五列贴纸和底部套图导航栏。
PANEL_WIDTH = 492
PANEL_HEIGHT = 642

#: 网格列数（规格书：5 列）
GRID_COLUMNS = 5

#: 格子间距（px）
_TILE_GAP = SP.SM

#: 观察"前台窗口是否被切走"的间隔（毫秒）
_FOREGROUND_POLL_MS = 250

#: 弹出/收起动画时长（毫秒）。120ms 是"能感知到顺滑、又不拖慢操作"的甜点：
#: 用户按热键后要立刻能点，动画再长就会觉得"卡了一下"。
_ANIM_MS = 120

#: 最近使用标签的固定名称
RECENT_TAB_NAME = "__recent__"

#: 面板 QSS 统一由 :mod:`src.ui.theme` 提供（唯一色彩来源）
PANEL_STYLE = theme.PANEL_QSS


# --------------------------------------------------------------------------- #
# 底部套图胶囊
# --------------------------------------------------------------------------- #


class _PackTab(QFrame):
    """一个套图切换胶囊（小缩略图 + 名称）。

    为什么不用 ``QPushButton.setIcon``：QSS 覆盖按钮样式后，不同 Fusion/QSS 组合下
    「图标占位」的计算不一致，实测会出现文字压在图标上的重叠。用 QFrame + 两个
    QLabel 自己排，尺寸、间距、省略号都完全可控。
    """

    clicked = Signal(str)
    menu_requested = Signal(str, QPoint)

    def __init__(self, name: str, label: str, thumb: Optional[QPixmap],
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._name = name
        self.setObjectName("PackTab")
        self.setProperty("tab_name", name)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(28)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(
            lambda pos: self.menu_requested.emit(self._name, self.mapToGlobal(pos))
        )

        row = QHBoxLayout(self)
        row.setContentsMargins(6, 0, 10, 0)
        row.setSpacing(6)

        if thumb is not None and not thumb.isNull():
            avatar = QLabel(self)
            avatar.setPixmap(_rounded_thumb(thumb, 18))
            avatar.setFixedSize(18, 18)
            row.addWidget(avatar, 0, Qt.AlignmentFlag.AlignVCenter)

        # 名称过长时截断，避免把整条栏撑爆
        short = label if len(label) <= 9 else label[:8] + "…"
        self._text = QLabel(short, self)
        self._text.setObjectName("PackTabText")
        self._text.setToolTip(label)
        self._text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self._text, 0, Qt.AlignmentFlag.AlignVCenter)
        self.setToolTip(label)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """在胶囊内松开左键才算点击（避免拖出后误触）。"""
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            self.clicked.emit(self._name)
        super().mouseReleaseEvent(event)


def _rounded_thumb(source: QPixmap, size: int) -> QPixmap:
    """把缩略图裁成圆角方形（18px 的方形头像比原图更整齐，也不会压住文字基线）。"""
    canvas = QPixmap(size, size)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        path = QPainterPath()
        path.addRoundedRect(0, 0, size, size, 6, 6)
        painter.setClipPath(path)
        scaled = source.scaled(
            size, size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        painter.drawPixmap(
            (size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled
        )
    finally:
        painter.end()
    return canvas


# --------------------------------------------------------------------------- #
# 后台发送任务
# --------------------------------------------------------------------------- #


class _SendSignals(QObject):
    """``QRunnable`` 不能带 Signal，用一个独立 QObject 承载信号。"""

    finished = Signal(object)      # SendOutcome
    failed = Signal(str)           # 中文错误信息


class _SendTask(QRunnable):
    """在线程池里执行"贴纸上屏/发送"。

    注意：``input_sim.send_sticker_file`` 内部会 ``time.sleep``（等 NTQQ 渲染 + 发送延迟），
    必须在工作线程执行，否则面板会卡顿。
    """

    def __init__(
        self,
        signals: _SendSignals,
        media_path: Path,
        *,
        action: str,
        config: AppConfig,
        target_hwnd: int,
        target_pid: int,
    ) -> None:
        super().__init__()
        self._signals = signals
        self._media_path = media_path
        self._action = action
        self._config = config
        self._target_hwnd = target_hwnd
        self._target_pid = target_pid

    def run(self) -> None:  # noqa: D401 - QRunnable 接口
        try:
            outcome = input_sim.send_sticker_file(
                self._media_path,
                action=self._action,
                send_shortcut=self._config.send_shortcut,
                paste_to_send_delay_ms=self._config.paste_to_send_delay_ms,
                target_hwnd=self._target_hwnd,
                target_pid=self._target_pid,
                restore_clipboard_text=self._config.restore_clipboard_text,
            )
        except Exception as exc:  # noqa: BLE001 - 任何失败都要回传给 UI
            message = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
            self._signals.failed.emit(str(message))
            return
        self._signals.finished.emit(outcome)


# --------------------------------------------------------------------------- #
# 悬浮面板
# --------------------------------------------------------------------------- #


from .panel_tools import PanelTools, STAR


class FloatingPanel(PanelTools, QWidget):
    """无焦点悬浮贴纸面板。

    信号：
      * :attr:`open_manager_requested` —— 用户点了"导入与设置"
      * :attr:`config_changed` —— 用户在面板里切换了单击动作（需要持久化）
      * :attr:`send_finished` —— 一次发送完成，携带 :class:`input_sim.SendOutcome`
      * :attr:`send_failed` —— 发送失败，携带中文原因
    """

    open_manager_requested = Signal()
    settings_requested = Signal()
    config_changed = Signal(object)
    send_finished = Signal(object)
    send_failed = Signal(str)

    def __init__(
        self,
        config: AppConfig,
        store: Optional[PackStore] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config = config.validated()
        self._store = store or PackStore()

        self._packs: list[StickerPack] = []
        self._current_pack_name: str = RECENT_TAB_NAME
        self._tiles: list[StickerTile] = []
        self._pack_buttons: dict[str, QPushButton] = {}

        self._target_hwnd: int = 0
        self._target_pid = 0
        self._baseline_foreground: int = 0
        self._search_has_focus = False
        self._sending = False
        self._pending_pack: Optional[StickerPack] = None
        self._pending_item: Optional[StickerItem] = None

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self._send_signals = _SendSignals()
        self._send_signals.finished.connect(self._on_send_finished)
        self._send_signals.failed.connect(self._on_send_failed)

        self._foreground_timer = QTimer(self)
        self._foreground_timer.setInterval(_FOREGROUND_POLL_MS)
        self._foreground_timer.timeout.connect(self._watch_foreground)

        self._columns = GRID_COLUMNS
        self._entries = []
        self._recent_dirty = False
        self._search_delay = QTimer(self)
        self._search_delay.setSingleShot(True)
        self._search_delay.timeout.connect(self._render_current)
        self._build_ui()
        self._scroll.verticalScrollBar().valueChanged.connect(self._load_more)
        self._apply_window_flags()
        self.refresh()

    # ------------------------------------------------------------------ #
    # 窗口属性
    # ------------------------------------------------------------------ #

    def _apply_window_flags(self) -> None:
        """设置无焦点窗口标志（Win32 扩展样式在 show 时再补，见 :meth:`_apply_no_activate`）。"""
        flags = (
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowTitle("TG2QQ 贴纸面板")
        self.resize(PANEL_WIDTH, PANEL_HEIGHT)

    def _apply_no_activate(self, enabled: bool = True) -> None:
        """在窗口句柄就绪后叠加/移除 ``WS_EX_NOACTIVATE``。"""
        hwnd = int(self.winId())
        if not hwnd:
            return
        try:
            window_helper.set_no_activate(hwnd, enabled)
        except Exception:  # noqa: BLE001 - 样式设置失败不应阻断使用
            pass

    # ------------------------------------------------------------------ #
    # UI 构建
    # ------------------------------------------------------------------ #

    def _build_ui(self) -> None:
        """搭建"卡片 + 顶部栏 + 网格 + 底部套图栏"四段式布局。

        尺寸全部来自 :mod:`src.ui.theme` 的间距阶梯（4/6/8/12/16），
        避免出现 5px、7px、9px 这种"看起来差不多但对不齐"的魔数。
        """
        self.setStyleSheet(PANEL_STYLE)

        outer = QVBoxLayout(self)
        # 留出投影绘制空间：卡片本身不透明，阴影画在外层透明区域的 14px 里
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(0)

        card = QFrame(self)
        card.setObjectName("Card")
        self._shadow = theme.shadow(card, blur=30, dy=8, alpha=180)
        outer.addWidget(card)

        self._card = card
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(SP.LG, SP.MD, SP.LG, SP.MD)
        card_layout.setSpacing(SP.MD)

        card_layout.addLayout(self._build_top_bar())
        card_layout.addWidget(self._build_grid_area(), 1)
        card_layout.addWidget(self._build_separator())
        card_layout.addWidget(self._build_pack_bar())
        self._style_panel()

        # 弹出动画：直接动窗口的 pos/opacity，比嵌套 QGraphicsOpacityEffect 便宜得多
        # （后者会让整个卡片走离屏渲染，贴纸动图一多就掉帧）
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(_ANIM_MS)
        self._fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        # 兜底：动画若被系统（远程桌面 / 关闭合成）中途打断，也要保证最终可见
        self._fade.finished.connect(lambda: self.setWindowOpacity(1.0))
        self._slide = QPropertyAnimation(self, b"pos", self)
        self._slide.setDuration(_ANIM_MS)
        self._slide.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _build_top_bar(self) -> QHBoxLayout:
        """顶部栏：搜索框（带前置图标）+ 单击动作切换 + 打开设置。"""
        row = QHBoxLayout()
        row.setSpacing(SP.SM)

        self._search = QLineEdit(self._card)
        self._search.setObjectName("SearchBox")
        self._search.setMinimumWidth(36)
        self._search.setAcceptDrops(False)
        self._search.setPlaceholderText("搜索 标签 / emoji / 套图名…")
        self._search.setMinimumHeight(32)
        # 图标用 QAction 放在输入框内部（而不是外挂 QLabel），
        # 这样点击图标区域依然聚焦输入框，且高 DPI 下不会错位。
        self._search.addAction(
            icon("search", C.TEXT_3, 14), QLineEdit.ActionPosition.LeadingPosition
        )
        self._clear_action = self._search.addAction(
            icon("close", C.TEXT_3, 12), QLineEdit.ActionPosition.TrailingPosition
        )
        self._clear_action.setVisible(False)
        self._clear_action.triggered.connect(self._search.clear)
        # 关键：搜索框平时不接受焦点，用户点击后才激活（混合模式）
        self._search.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._search.textChanged.connect(self._on_search_changed)
        self._search.installEventFilter(self)
        row.addWidget(self._search, 1)

        self._mode_button = QToolButton(self._card)
        self._mode_button.setObjectName("TopButton")
        self._mode_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mode_button.setMinimumHeight(32)
        self._mode_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._mode_button.setIconSize(QSize(14, 14))
        self._mode_button.clicked.connect(self._toggle_click_mode)
        self._mode_button.setToolTip("切换单击行为（发送 / 仅粘贴）")
        row.addWidget(self._mode_button)

        self._settings_button = self._make_icon_button(
            "settings", "基础设置", lambda checked=False: self.settings_requested.emit()
        )
        row.addWidget(self._settings_button)

        self._update_mode_button()
        return row

    def _make_icon_button(self, glyph: str, tip: str, slot) -> QToolButton:
        """32×32 的纯图标按钮：热区够大（方便鼠标扫），视觉上又不抢搜索框的宽度。"""
        button = QToolButton(self._card)
        button.setObjectName("TopButton")
        button.setIcon(icon(glyph, C.TEXT_2, 15))
        button.setIconSize(QSize(15, 15))
        button.setToolTip(tip)
        button.setAccessibleName(tip)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFixedSize(32, 32)
        button.clicked.connect(slot)
        return button

    def _build_separator(self) -> QWidget:
        """一条 1px 分割线：把"内容区"与"套图切换栏"从视觉上分开。"""
        line = QFrame(self._card)
        line.setObjectName("divider")
        line.setFixedHeight(1)
        return line

    def _build_grid_area(self) -> QWidget:
        """网格滚动区（只渲染当前套图的贴纸，避免一次创建上百个格子）。"""
        self._scroll = QScrollArea(self._card)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self._grid_host = QWidget()
        self._grid_host.setObjectName("GridHost")
        self._grid = QGridLayout(self._grid_host)
        # 左右各留 2px：格子悬停时会画 2px 描边，不留边会被滚动视口裁掉一半
        self._grid.setContentsMargins(2, 2, 2, 2)
        self._grid.setHorizontalSpacing(_TILE_GAP)
        self._grid.setVerticalSpacing(_TILE_GAP)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self._scroll.setWidget(self._grid_host)
        return self._scroll

    def _build_pack_bar(self) -> QWidget:
        """底部横向套图切换栏（首位固定"最近使用"）。

        高度 44px = 24px 胶囊按钮 + 8px 横滑条 + 上下留白；滑条常驻显示，
        因为"内容可以横向滚"这件事本身必须被看见（V1 的隐藏滑条没人发现）。
        """
        holder = QWidget(self._card)
        holder.setFixedHeight(48)
        holder_layout = QHBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(0)

        self._pack_scroll = QScrollArea(holder)
        self._pack_scroll.setWidgetResizable(True)
        self._pack_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._pack_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._pack_scroll.setFixedHeight(46)
        self._pack_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)

        self._pack_host = QWidget()
        self._pack_host.setObjectName("GridHost")
        self._pack_layout = QHBoxLayout(self._pack_host)
        self._pack_layout.setContentsMargins(2, 4, 2, 0)
        self._pack_layout.setSpacing(SP.SM)
        self._pack_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._pack_scroll.setWidget(self._pack_host)
        holder_layout.addWidget(self._pack_scroll)

        # 滚轮横向滚动：默认 QScrollArea 只有竖向滚条时才响应滚轮，
        # 横向栏滚轮是"没反应"的。这里把滚轮事件接过来直接换算成横向滚动。
        self._pack_scroll.viewport().installEventFilter(self)
        self._pack_host.installEventFilter(self)
        return holder

    def _handle_pack_wheel(self, event) -> bool:
        """把纵向滚轮换算成底部套图栏的横向滚动；消费掉事件返回 True。"""
        bar = self._pack_scroll.horizontalScrollBar()
        if bar.maximum() <= bar.minimum():
            return False  # 内容没有溢出，交给默认处理（避免"滚了却不动"的错觉）
        delta = event.angleDelta().y() or event.angleDelta().x()
        if delta == 0:
            return False
        step = self._recent_tab.width() + self._pack_layout.spacing()
        bar.setValue(bar.value() - (delta // 120) * step)
        event.accept()
        return True

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        """面板空白处滚轮：让底部套图栏一起横向滚动，避免用户以为"没反应"。"""
        if self._pack_scroll is not None and self._handle_pack_wheel(event):
            return
        super().wheelEvent(event)

    def _style_panel(self):
        lay = self._card.layout()
        self._search.setMinimumWidth(36)
        self._search.setAcceptDrops(False)
        self._search.setPlaceholderText('搜索全部表情')
        for btn in (self._search, self._mode_button, self._settings_button):
            btn.setFixedHeight(38)
        self._settings_button.setFixedWidth(38)
        self._mode_button.setFixedWidth(106)
        self._pack_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._pack_layout.setContentsMargins(1, 0, 1, 0)
        self._pack_layout.setSpacing(6)
        self._pack_scroll.setFixedHeight(46)
        host = self._pack_scroll.parentWidget()
        host.setFixedHeight(48)
        row = host.layout()
        row.setSpacing(5)
        bar = self._pack_scroll.horizontalScrollBar()
        bar.setSingleStep(16)

        def arrow(symbol, direction):
            button = QToolButton(host)
            button.setText(symbol)
            button.setObjectName('RailArrow')
            button.setFixedSize(21, 40)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAutoRepeat(True)
            def move_page():
                stride = self._recent_tab.width() + self._pack_layout.spacing()
                visible = max(1, self._pack_scroll.viewport().width() // stride)
                bar.setValue(bar.value() + direction * visible * stride)

            button.clicked.connect(move_page)
            return button
        prev = arrow('‹', -1)
        nxt = arrow('›', 1)
        row.insertWidget(0, prev)
        row.addWidget(nxt)

        def sync(*args):
            prev.setEnabled(bar.value() > 0)
            nxt.setEnabled(bar.value() < bar.maximum())
        bar.valueChanged.connect(sync)
        bar.rangeChanged.connect(sync)
        sync()
        title = QHBoxLayout()
        self._heading = QLabel()
        self._heading.setMinimumWidth(0)
        from PySide6.QtWidgets import QSizePolicy
        self._heading.setSizePolicy(QSizePolicy.Policy.Ignored,QSizePolicy.Policy.Preferred)
        self._heading.setObjectName('SectionName')
        self._count = QLabel()
        self._count.setObjectName('Count')
        title.addWidget(self._heading, 1)
        title.addWidget(self._count)
        self.init_tools(title)
        lay.insertLayout(1, title)
        lay.setSpacing(12)
        lay.setContentsMargins(15, 15, 15, 10)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(6)
        self._grid.setVerticalSpacing(6)
        self._flash = QTimer(self)
        self._flash.setSingleShot(True)
        self._flash.timeout.connect(self._update_heading)
        self.setStyleSheet(PANEL_STYLE + """
 #Card {background:qlineargradient(x1:0,y1:0,x2:0.4,y2:1,stop:0 #222339,stop:0.28 #161827,stop:1 #11131F);border:1px solid #41435D;border-radius:21px}
 QLabel#SectionName {font-size:16px;font-weight:600;color:#F5F4FF}
 QLabel#Count {font-size:13px;color:#B3BAD5}
 QLineEdit#SearchBox {border-radius:12px;background:#10121F;border:1px solid #38394F}
 QLineEdit#SearchBox:focus {border-color:#ACA1FF}
 QToolButton#TopButton {border-radius:12px}
 QToolButton#TopButton[mode="on"] {padding:0 4px;border-radius:12px}
 QFrame#PackTab {background:transparent;border:1px solid transparent;border-radius:13px}
 QFrame#PackTab:hover {background:#30334B;border:1px solid #545876}
 QFrame#PackTab[active="true"] {background:#403964;border:2px solid #B8AEFF;border-radius:13px}
 QToolButton#RailArrow {padding:0;border:none;background:transparent;font:24px "Segoe UI";color:#CAD0EA}
 QToolButton#RailArrow:hover {color:white;background:#2B2F47;border-radius:9px}
 QToolButton#RailArrow:disabled {color:#454A61}
 QScrollBar:vertical {width:6px;margin:0;background:transparent}
 QScrollBar::handle:vertical {background:#454A68;border-radius:3px;min-height:32px}
 QScrollBar::handle:vertical:hover {background:#A69AFF}
 """)

    def _update_heading(self):
        if not hasattr(self, '_heading'):
            return
        name = getattr(self, '_current_pack_name', None)
        title = '搜索结果' if self._search.text().strip() else next((p.title or p.name for p in getattr(self, '_packs', []) if p.name == name), '最近使用')
        self._star_button.setChecked(name == STAR and not self._search.text().strip())
        if self._star_button.isChecked():
            title = '我的收藏'
        self._heading.setToolTip(title)
        self._heading.setTextFormat(Qt.TextFormat.PlainText)
        self._heading.setText(self._heading.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, max(60, self.width() - 290)))
        self._count.setText(str(len(self._entries)) + ' 张')

    # ------------------------------------------------------------------ #
    # 数据刷新
    # ------------------------------------------------------------------ #

    def _library_stamp(self):
        """检测外部套图变更，避免每次呼出都解析整个库。"""
        try:
            return sorted((p.parent.name, p.stat().st_mtime_ns, p.stat().st_size)
                          for p in self._store.root.glob("*/meta.json"))
        except OSError:
            return None

    def refresh(self) -> None:
        """重新读取本地库并重建套图栏（导入/删除后调用）。"""
        self._stamp = self._library_stamp()
        self._packs = self._store.list_packs()
        if self._current_pack_name != STAR and not any(pack.name == self._current_pack_name for pack in self._packs):
            self._current_pack_name = RECENT_TAB_NAME
        self._rebuild_pack_bar()
        self._render_current()

    def set_config(self, config: AppConfig) -> None:
        """外部（设置窗口）改完配置后同步过来。"""
        self._config = config.validated()
        self._update_mode_button()
        self._render_current()

    # -- 套图栏 -------------------------------------------------------- #

    def _rebuild_pack_bar(self) -> None:
        """重建底部胶囊：最近使用 + 每个套图（首张缩略图作头像）。"""
        while self._pack_layout.count():
            item = self._pack_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                # 必须先 setParent(None)：deleteLater 要等下一轮事件循环才真正销毁，
                # 只调 deleteLater 的话新旧胶囊会同时显示一小会儿（肉眼可见的重影）。
                widget.setParent(None)
                widget.deleteLater()
        self._pack_buttons.clear()

        self._recent_tab = self._make_pack_button(RECENT_TAB_NAME, "最近使用", None)
        self._pack_layout.addWidget(self._recent_tab)

        for pack in self._packs:
            thumb = self._first_thumb(pack)
            tab = self._make_pack_button(pack.name, pack.title or pack.name, thumb)
            self._pack_layout.addWidget(tab)
            self._pack_buttons[pack.name] = tab

        self._pack_layout.addStretch(1)
        self._update_pack_button_states()

    def _first_thumb(self, pack: StickerPack) -> Optional[QPixmap]:
        """取套图第一张缩略图，用于胶囊头像。"""
        for item in pack.items:
            path = self._store.thumb_path(pack, item)
            if path is not None:
                pixmap = QPixmap(str(path))
                if not pixmap.isNull():
                    return pixmap
        return None

    def _make_pack_button(self, name, label, thumb):
        t = _PackTab(name, label, thumb, self._pack_host)
        t.clicked.connect(self._select_pack)
        t.menu_requested.connect(self._show_pack_menu)
        t.setFixedSize(42, 42)
        t.setToolTip(label)
        layout = t.layout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for child in t.findChildren(QLabel):
            if child is t._text:
                if thumb is not None and (not thumb.isNull()):
                    child.hide()
                else:
                    child.setText('◷' if name == RECENT_TAB_NAME else label[:1])
                    child.setStyleSheet('font: 23px "Segoe UI Symbol"; color:#d5d7fa')
            else:
                child.setFixedSize(32, 32)
                child.setPixmap(_rounded_thumb(thumb, 32))
        return t

    def _update_pack_button_states(self) -> None:
        """高亮当前选中的套图胶囊（动态属性 + QSS）。"""
        for name, tab in self._pack_buttons.items():
            theme.set_prop(tab, "active", name == self._current_pack_name)
        recent = getattr(self, "_recent_tab", None)
        if recent is not None:
            theme.set_prop(recent, "active", self._current_pack_name == RECENT_TAB_NAME)

    def _show_pack_menu(self, name: str, global_pos: QPoint) -> None:
        """套图胶囊右键菜单：置顶 / 删除（规格书 §5.4）。"""
        if name == RECENT_TAB_NAME:
            return
        menu = QMenu(self)
        pin_action = QAction(icon("pin", C.TEXT_2, 14), "置顶此套图", menu)
        delete_action = QAction(icon("delete", C.DANGER, 14), "删除此套图", menu)
        menu.addAction(pin_action)
        menu.addSeparator()
        menu.addAction(delete_action)

        chosen = menu.exec(global_pos)
        if chosen is pin_action:
            self._store.move_to_top(name)
            self.refresh()
            self._set_status(f"已置顶：{name}", "ok")
        elif chosen is delete_action:
            pack = self._store.load_pack(name)
            label = pack.title if pack and pack.title else name
            buttons = QMessageBox.StandardButton
            answer = QMessageBox.question(
                self, "删除套图", f"永久删除「{label}」及其本地文件？此操作无法撤销。",
                buttons.Yes | buttons.Cancel, buttons.Cancel,
            )
            if answer != buttons.Yes:
                return
            try:
                removed = self._store.delete_pack(name)
            except Exception as exc:
                self.refresh()
                self._set_status(f"删除失败：{exc}", "error")
                return
            self.refresh()
            if removed:
                self._set_status(f"已删除套图：{label}", "ok")
            else:
                self._set_status("删除失败，请检查目录和文件占用", "error")

    def _select_pack(self, name: str) -> None:
        """切换当前套图并重绘网格。"""
        if name == self._current_pack_name and not self._search.text() and not (name == RECENT_TAB_NAME and self._recent_dirty):
            self._update_heading()
            self._scroll.verticalScrollBar().setValue(0)
            return
        self._current_pack_name = name
        blocked = self._search.blockSignals(True)
        self._search.clear()
        self._search.blockSignals(blocked)
        self._clear_action.setVisible(False)
        self._update_pack_button_states()
        self._scroll_pack_into_view(name)
        self._render_current()

    def _scroll_pack_into_view(self, name):
        tab = self._pack_buttons.get(name) if name != RECENT_TAB_NAME else self._recent_tab
        if tab is None:
            return
        bar = self._pack_scroll.horizontalScrollBar()
        self._pack_layout.activate()
        left = tab.x()
        right = left + tab.width()
        width = self._pack_scroll.viewport().width()
        if left < bar.value():
            bar.setValue(left)
        elif right > bar.value() + width:
            bar.setValue(right - width)

    # -- 网格 ---------------------------------------------------------- #

    def _clear_grid(self) -> None:
        """清空网格（先停动画再销毁，避免 QMovie 残留后台解码）。"""
        self.dismiss()
        self._visible.clear()
        stop_all_movies()
        for tile in self._tiles:
            tile.stop_preview()
            tile.setParent(None)
            tile.deleteLater()
        self._tiles.clear()
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _render_current(self) -> None:
        self._search_delay.stop()
        self._scroll.setEnabled(True)
        self._entries = []
        self._populate_grid()
        self._scroll.verticalScrollBar().setValue(0)
        self._update_heading()

    def _populate_grid(self) -> None:
        """渲染当前套图（或搜索结果）到网格。"""
        query = self._search.text().strip() if hasattr(self, "_search") else ""
        if query:
            pairs = self._store.search(query, self._packs)
            entries = [(pack, item) for pack, item in pairs]
            empty_hint = f"没有匹配「{query}」的贴纸"
        elif self._current_pack_name == STAR:
            entries = self.favorites()
            empty_hint = '还没有收藏'
        elif self._current_pack_name == RECENT_TAB_NAME:
            self._recent_dirty = False
            entries = [(pack, item) for pack, item in recent_items(self._store)]
            empty_hint = "还没有发送记录 — 点任意贴纸开始使用"
        else:
            pack = next((p for p in self._packs if p.name == self._current_pack_name), None)
            entries = [(pack, item) for item in pack.items] if pack else []
            empty_hint = "这个套图还没有内容"

        self._clear_grid()

        if not entries:
            self._show_empty(empty_hint)
            return

        self._entries = entries
        self._grid_host.setFixedHeight(((len(entries)+self._columns-1)//self._columns)*(TILE_SIZE+6)-6)
        self._load_more(0)

    def _load_more(self, value):
        if not self._entries:
            return
        self.dismiss()
        pitch = TILE_SIZE + 6
        top = max(0, value // pitch - 1)
        bottom = (value + max(430,self._scroll.viewport().height())) // pitch + 2
        start = top * self._columns
        stop = min(bottom * self._columns, len(self._entries))
        for i in list(self._visible):
            if not start <= i < stop:
                tile = self._visible.pop(i)
                tile.stop_preview()
                tile.hide()
                tile.deleteLater()
        for position in range(start,stop):
            if position in self._visible:
                continue
            pack, item = self._entries[position]
            row, column = divmod(position, self._columns)
            tile = StickerTile(
                pack,
                item,
                self._store.thumb_path(pack, item),
                self._store.media_path(pack, item),
                self._grid_host,
            )
            tile.left_clicked.connect(self._on_tile_left)
            tile.right_clicked.connect(self._on_tile_right)
            self.decorate(tile)
            tile.move(column*pitch,row*pitch)
            self._visible[position] = tile
            tile.show()
        self._tiles = list(self._visible.values())

    def _show_empty(self, *args, **kwargs):
        self._grid_host.setFixedHeight(max(140,self.height()-240))
        box = QWidget(self._grid_host)
        box.setFixedSize(max(160, self.width() - 72), max(140, self.height() - 240))
        layout = QVBoxLayout(box)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(12)
        search = bool(self._search.text().strip())
        recent = self._current_pack_name == RECENT_TAB_NAME
        glyph = QLabel()
        glyph.setPixmap(icon('search' if search else 'image', C.ACCENT, 32).pixmap(32, 32))
        title = QLabel('没有找到表情' if search else '最近使用的表情会显示在这里' if recent else '套图里还没有表情')
        if not search and self._current_pack_name == STAR:
            title.setText('点贴纸上的 ⋯ 加入收藏')
        title.setObjectName('SectionName')
        hint = QLabel('试试其他关键词或 emoji' if search else '从下方选择套图，点击表情即可使用' if self._packs else '打开设置，导入第一套表情')
        hint.setObjectName('HintLabel')
        for widget in (glyph, title, hint):
            widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(widget)
        if not self._packs:
            from PySide6.QtWidgets import QPushButton
            button = QPushButton('导入表情')
            button.setObjectName('primary')
            button.clicked.connect(lambda: self.open_manager_requested.emit())
            layout.addWidget(button)
        self._grid.addWidget(box, 0, 0, 1, self._columns)
        self._tiles.clear()

    # ------------------------------------------------------------------ #
    # 搜索
    # ------------------------------------------------------------------ #

    def _on_search_changed(self, text: str) -> None:
        """输入即过滤（跨套图搜索）。"""
        if hasattr(self, "_clear_action"):
            self._clear_action.setVisible(bool(text))
        if text.strip():
            self._scroll.setEnabled(False)
            self._search_delay.start(160)
        else:
            self._render_current()

    def eventFilter(self, watched: QObject, event) -> bool:  # noqa: N802 - Qt 命名
        """两件事：搜索框焦点切换、底部套图栏的滚轮横向滚动。"""
        if isinstance(watched, StickerTile):
            self.hover(watched,event)
        if event.type() == event.Type.Wheel and self._pack_scroll is not None:
            if watched is self._pack_scroll.viewport() or watched is self._pack_host:
                try:
                    if self._handle_pack_wheel(event):
                        return True
                except Exception:  # noqa: BLE001 - 滚轮处理异常不该影响其它事件
                    pass
        if watched is self._search:
            if event.type() == event.Type.FocusIn:
                self._enter_search_mode()
            elif event.type() == event.Type.FocusOut:
                self._leave_search_mode()
        return super().eventFilter(watched, event)

    def _enter_search_mode(self) -> None:
        """用户主动点搜索框：临时允许面板接收键盘焦点（混合模式第 2 步）。"""
        if self._search_has_focus:
            return
        self._search_has_focus = True
        hwnd = int(self.winId())
        if hwnd:
            window_helper.set_no_activate(hwnd, False)
        # 允许激活，否则摘掉 NOACTIVATE 也拿不到键盘
        self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, False)
        self.show()
        self.activateWindow()
        self._search.setFocus(Qt.FocusReason.MouseFocusReason)
        self._foreground_timer.stop()  # 搜索期间前台就是自己，停止"前台被切走"检测

    def _leave_search_mode(self) -> None:
        """搜索框失焦：立刻恢复无焦点状态。"""
        if not self._search_has_focus:
            return
        self._search_has_focus = False
        # 改窗口标志会重建并隐藏窗口，保存变更前的可见性。
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, True)
        if visible:
            self.show()
            self._apply_no_activate(True)
            self._foreground_timer.start()

    # ------------------------------------------------------------------ #
    # 点击动作
    # ------------------------------------------------------------------ #

    def _mode_action(self) -> str:
        """面板里"单击"对应的动作（跟随配置的 left_click_action）。"""
        return self._config.left_click_action

    def _toggle_click_mode(self) -> None:
        """切换"直接发送"/"仅粘贴"两种单击模式并持久化。"""
        if self._config.send_shortcut.lower() == "none":
            self._set_status("请先在设置中启用发送快捷键", "warn")
            return
        self._config.left_click_action = (
            "paste_only" if self._config.left_click_action == "send" else "send"
        )
        self._update_mode_button()
        self._persist_config()
        self.config_changed.emit(self._config)
        label = "单击=直接发送" if self._config.left_click_action == "send" else "单击=仅粘贴"
        self._set_status(f"已切换：{label}", "ok")

    def _update_mode_button(self) -> None:
        """更新模式按钮的文案、图标与高亮。

        语义上不是在"切换一个设置"，而是在选择下一次点击的行为，所以直接写成
        「发送」「上屏」两个动词 + 变化图标（纸飞机 / 剪贴板），比原来的纯文字更易扫读。
        """
        sending = self._config.left_click_action == "send" and self._config.send_shortcut.lower() != "none"
        self._mode_button.setText("直接发送" if sending else "仅粘贴")
        self._mode_button.setIcon(
            icon("send" if sending else "paste", C.ACCENT_INK if sending else C.TEXT_2, 14)
        )
        self._mode_button.setToolTip(
            f"左键粘贴后按 {self._config.send_shortcut}，点击切换为仅粘贴" if sending
            else "左键仅粘贴，点击切换为直接发送"
        )
        theme.set_prop(self._mode_button, "mode", "on" if sending else "off")

    def _persist_config(self) -> None:
        """把面板内的改动写回 config.json（失败不影响使用）。"""
        try:
            app_config.save_config(self._config)
        except Exception:  # noqa: BLE001
            pass

    def _on_tile_left(self, pack: StickerPack, item: StickerItem) -> None:
        """左键：执行默认动作（默认直接发送）。"""
        self._dispatch_send(pack, item, self._config.left_click_action)

    def _on_tile_right(self, pack: StickerPack, item: StickerItem) -> None:
        """右键：执行备选动作（默认仅粘贴）。"""
        if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier:
            self.manage(pack,item)
            return
        self._dispatch_send(pack, item, self._config.right_click_action)

    def _dispatch_send(self, pack: StickerPack, item: StickerItem, action: str) -> None:
        """把发送任务丢进线程池。"""
        if self._search_delay.isActive():
            return
        if self._sending:
            self._set_status("上一张还在发送中…", "warn")
            return
        media = self._store.media_path(pack, item)
        if media is None:
            self._set_status("贴纸文件缺失，请重新导入该套图", "error")
            return

        self._sending = True
        # 记住本次点击的对象：发送完成回调里要用它写"最近使用"记录
        self._pending_pack = pack
        self._pending_item = item
        verb = "发送" if action == "send" else "上屏"
        self._set_status(f"正在{verb} #{item.index:03d}…", None)

        task = _SendTask(
            self._send_signals,
            media,
            action=action,
            config=self._config,
            target_hwnd=self._target_hwnd,
            target_pid=self._target_pid,
        )
        self._pool.start(task)

    def _on_send_finished(self, outcome) -> None:
        """发送成功：更新状态、写最近使用记录、按配置隐藏面板。"""
        self._sending = False
        pack = self._pending_pack
        item = self._pending_item
        if pack is not None and item is not None:
            try:
                from ..storage.library import push_recent_item

                push_recent_item(self._store, pack, item)
            except Exception:  # noqa: BLE001 - 最近使用写失败不影响主流程
                pass

        self._recent_dirty = True
        if not self._config.auto_hide_after_send and self._current_pack_name == RECENT_TAB_NAME:
            self._render_current()
        verb = "已按发送键" if outcome.sent else "已粘贴"
        self._set_status(f"{verb}（{getattr(outcome, 'elapsed_ms', 0):.0f}ms）", "ok")
        self.send_finished.emit(outcome)

        if self._config.auto_hide_after_send:
            QTimer.singleShot(120, self.hide_panel)

    def _on_send_failed(self, message: str) -> None:
        """发送失败：在状态行展示中文原因，面板保持可见。"""
        self._sending = False
        self._set_status(message, "error")
        self.send_failed.emit(message)

    def _set_status(self, text, level=''):
        if not hasattr(self, '_flash'):
            return
        self._heading.setTextFormat(Qt.TextFormat.PlainText)
        self._heading.setText(self._heading.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(60, self.width() - 290)))
        self._heading.setToolTip(text)
        self._flash.start(3200 if level == 'error' else 1400)

    # ------------------------------------------------------------------ #
    # 显示 / 隐藏
    # ------------------------------------------------------------------ #

    def show_at_cursor(self) -> None:
        """在鼠标位置附近弹出面板，并缓存目标聊天窗口。

        自动检测多显示器工作区（``QGuiApplication.screenAt``），保证面板不会溢出屏幕。
        """
        foreground = window_helper.get_foreground_window()
        self._baseline_foreground = foreground
        pid = window_helper.get_window_process_id(foreground) if foreground else 0
        if pid and pid != window_helper.own_process_id():
            self._target_hwnd, self._target_pid = foreground, pid
        elif foreground != int(self.winId()) or not self.isVisible():
            self._target_hwnd = self._target_pid = 0

        geometry = self._target_geometry()
        self.resize(geometry.size())
        columns = max(1, min(GRID_COLUMNS, (geometry.width() - 60) // (TILE_SIZE + 6)))
        changed = columns != self._columns
        self._columns = columns
        self._flash.stop()
        if self._stamp is None or self._library_stamp() != self._stamp:
            self.refresh()
        elif (changed or self._search_delay.isActive() or not self._entries
              or (self._recent_dirty and self._current_pack_name == RECENT_TAB_NAME)):
            self._render_current()
        else:
            self._update_heading()
        was_visible = self.isVisible()
        if not was_visible:
            # 先置全透明再 show：否则第一帧会以不透明度 1 闪一下再开始淡入
            self.setWindowOpacity(0.0)
        self.move(geometry.topLeft())
        self.show()
        # 必须在 show 之后补 Win32 扩展样式（winId 此时才有效）
        self._apply_no_activate(True)
        self.raise_()
        self._scroll_pack_into_view(self._current_pack_name)
        self._foreground_timer.start()
        if not was_visible:
            self._play_show_animation(geometry.topLeft())


    def _play_show_animation(self, target: QPoint) -> None:
        """弹出时做一次「淡入 + 上浮 6px」。

        只动 ``windowOpacity`` 与 ``pos`` 两个窗口级属性：
        不碰任何子控件、不引入 QGraphicsEffect，所以对贴纸动图的解码没有任何影响。
        若上一次动画还没跑完（用户连按热键），先停掉再重排，避免位置漂移。
        """
        try:
            self._fade.stop()
            self._slide.stop()
            self.setWindowOpacity(0.0)
            self._fade.setStartValue(0.0)
            self._fade.setEndValue(1.0)

            start = QPoint(target.x(), target.y() + 6)
            self.move(start)
            self._slide.setStartValue(start)
            self._slide.setEndValue(target)
            self._fade.start()
            self._slide.start()
        except Exception:  # noqa: BLE001 - 动画失败也要保证面板可见
            self.setWindowOpacity(1.0)

    def _target_geometry(self) -> QRect:
        """计算面板目标位置：鼠标附近，且完全落在当前屏幕可用区域内。"""
        cursor = _cursor_pos()
        screen = QGuiApplication.screenAt(QPoint(*cursor)) or QGuiApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else QRect(0, 0, 1920, 1080)

        width = min(PANEL_WIDTH, available.width())
        height = min(PANEL_HEIGHT, available.height())
        # 默认出现在光标右下；越界则翻转到上方/左侧
        left = cursor[0] + 8
        top = cursor[1] + 8
        if left + width > available.right():
            left = cursor[0] - width - 8
        if top + height > available.bottom():
            top = cursor[1] - height - 8
        left = max(available.left(), min(left, available.right() - width))
        top = max(available.top(), min(top, available.bottom() - height))
        return QRect(left, top, width, height)

    def toggle(self) -> None:
        """热键回调：可见则隐藏，不可见则弹出。"""
        if self.isVisible():
            self.hide_panel()
        else:
            self.show_at_cursor()

    @Slot()
    def request_show(self) -> None:
        """供**非 GUI 线程**安全唤起的槽（单实例的第二个进程触发时用）。

        跨线程不能直接调 ``show_at_cursor``，必须走 Qt 的排队调用；
        调用方用 ``QMetaObject.invokeMethod(panel, "request_show", QueuedConnection)``。
        """
        self.show_at_cursor()

    def hide_panel(self) -> None:
        """隐藏面板并彻底停掉所有动画（内存回收的关键）。"""
        self._foreground_timer.stop()
        try:
            self._fade.stop()
            self._slide.stop()
        except Exception:  # noqa: BLE001
            pass
        self.setWindowOpacity(1.0)  # 下次弹出从 0 重新淡入，这里复位避免"半透明残留"
        stop_all_movies()
        self.dismiss()
        self._dragging = False
        self._force_idle_state()
        self.hide()

    def _force_idle_state(self) -> None:
        """隐藏时复位到"无焦点"状态，避免下次弹出还需要点搜索框才能打字。"""
        if self._search_has_focus:
            self._search_has_focus = False
            self.setWindowFlag(Qt.WindowType.WindowDoesNotAcceptFocus, True)

    def _watch_foreground(self) -> None:
        """检测"用户点了别处"：前台已不是弹出时的那个窗口时自动收起。

        无焦点窗口收不到外部点击事件（那是 ``WS_EX_NOACTIVATE`` 的代价），只能反过来
        观察前台窗口。这是唯一可行的判断方式，代价是每 250ms 一次
        ``GetForegroundWindow``，可忽略。

        判据要同时排除三种"不该收起"的情况，否则面板会**一弹出就自己消失**：

        1. 前台就是面板自己；
        2. 前台属于**本进程**（例如刚关掉设置窗口、或点了托盘菜单）；
        3. 前台仍是弹出时记录的那个窗口（``_baseline_foreground``）。

        第 3 条是必要的兜底：``remember_target_window()`` 在"前台属于本进程"时会返回
        缓存里的**外部**窗口，首次使用可能返回 0；若只比对 ``_target_hwnd``，
        目标为 0 时任何前台都会被判成"切走了"，面板立即自我隐藏。
        """
        if (self._busy_menu or self._dragging or not self.isVisible() or self._search_has_focus
                or QApplication.mouseButtons() & Qt.MouseButton.LeftButton):
            return
        if self._collector._pool.activeThreadCount():
            return
        try:
            foreground = window_helper.get_foreground_window()
            if not foreground:
                return
            own = int(self.winId())
            if foreground == own:
                return
            if foreground in (self._target_hwnd, self._baseline_foreground):
                return
            # 前台是本进程的其它窗口（设置窗口、托盘菜单宿主等）→ 不算"点了别处"
            if window_helper.get_window_process_id(foreground) == window_helper.own_process_id():
                return
        except Exception:  # noqa: BLE001 - 任何探测失败都不该导致误关
            return
        # 前台确实换到了别的程序 → 用户在别处操作了，收起
        self.hide_panel()

    # ------------------------------------------------------------------ #
    # 键盘
    # ------------------------------------------------------------------ #

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt 命名
        """Esc 关闭面板（搜索模式下同样有效）。"""
        if event.key() == Qt.Key.Key_Escape:
            self.hide_panel()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt 命名
        """点击卡片空白处不关闭，但记录一下（保留扩展余地）。"""
        super().mousePressEvent(event)

    # ------------------------------------------------------------------ #
    # 诊断
    # ------------------------------------------------------------------ #

    def diagnostics(self) -> dict[str, object]:
        """汇总运行时状态，供自检脚本与问题排查打印。"""
        return {
            "visible": self.isVisible(),
            "pack_count": len(self._packs),
            "current_pack": self._current_pack_name,
            "tile_count": len(self._tiles),
            "active_movies": active_movie_count(),
            "target_hwnd": self._target_hwnd,
            "sending": self._sending,
            "search_focus": self._search_has_focus,
            "left_click_action": self._config.left_click_action,
            "right_click_action": self._config.right_click_action,
        }


def _cursor_pos() -> tuple[int, int]:
    """当前鼠标位置（抽成函数便于测试替换）。

    用 Qt 的 ``QCursor.pos()`` 而不是 Win32 ``GetCursorPos``：高 DPI 下 Qt 已经做过
    逻辑坐标换算，直接拿 Win32 的物理像素会和面板坐标系对不上（多屏缩放必踩的坑）。
    """
    point = QCursor.pos()
    return int(point.x()), int(point.y())
