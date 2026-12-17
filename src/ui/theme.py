"""统一视觉层：设计令牌（颜色 / 字号 / 圆角 / 间距）+ 图标 + QSS + 动效工具。

为什么要有这个模块
------------------
V1/V2 的样式是「每个窗口各写一份 QSS」拼出来的：面板、管理窗口、账号页、预览弹窗
各自硬编码十六进制色值，于是同一个"灰色文字"在不同页面出现 3 种深浅，按钮圆角 8/10
混用，图标靠 emoji（⚙ ☑）导致字重与基线不齐。本模块把这些**收敛成唯一来源**：

* :data:`C` —— 颜色令牌。改一处，全应用跟着变；
* :data:`FS` —— 字号阶梯（11 / 12 / 13 / 15 / 19 px），避免 9pt/10pt/12px 乱混；
* :func:`icon` —— 用 ``Segoe Fluent Icons`` 绘制矢量风格图标，取代 emoji，
  可按状态着色（普通 / 激活 / 危险），且在 125%/150% 缩放下依然锐利；
* :func:`install` —— 应用级主题：Fusion 样式 + 暗色调色板 + 全局 QSS。
  这样连 ``QMessageBox`` / ``QInputDialog`` 这类系统弹窗也保持同一套配色
  （之前它们是刺眼的白底，和主界面完全割裂）；
* :func:`shadow` / :func:`repolish` —— 两个高频小工具。

约定：模块内不做任何 IO，除了 :func:`install` 往系统临时目录写几张小箭头 PNG
（QSS ``image:`` 只吃文件路径，而默认的 Qt 箭头在暗色下几乎看不见）。
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Final, Optional

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QImage,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)

__all__ = [
    "C", "FS", "R", "SP", "UI_FONT", "MONO_FONT", "ICONS",
    "icon", "install", "repolish", "set_prop", "shadow", "PANEL_QSS", "MANAGER_QSS",
]


# --------------------------------------------------------------------------- #
# 设计令牌
# --------------------------------------------------------------------------- #
class C:
    """颜色令牌（暗色）。命名遵循「用途」而不是「色相」，换主题时不必改调用点。"""

    BG: Final = "#101220"          # 窗口画布（最深）
    SURFACE: Final = "#171B2B"     # 卡片 / 面板主体
    SURFACE_2: Final = "#202539"   # 输入框 / 次级容器
    SURFACE_3: Final = "#2A3048"   # 悬停
    SURFACE_4: Final = "#353D59"   # 按下 / 选中底

    BORDER: Final = "#2D3248"      # 细分割线
    BORDER_2: Final = "#3B425D"    # 控件描边
    BORDER_3: Final = "#596583"    # 悬停描边

    TEXT: Final = "#F3F5FF"        # 主文本
    TEXT_2: Final = "#C1C9DF"      # 次级文本
    TEXT_3: Final = "#98A4C1"      # 占位 / 禁用

    ACCENT: Final = "#B3AAFF"      # 品牌青（沿用 V1，不改变识别度）
    ACCENT_HOVER: Final = "#CEC6FF"
    ACCENT_DARK: Final = "#857BE0"
    ACCENT_INK: Final = "#171533"  # 青底上的深色文字

    OK: Final = "#3DD68C"
    WARN: Final = "#F2B544"
    DANGER: Final = "#E5484D"
    DANGER_SOFT: Final = "#3A2226"


class FS:
    """字号阶梯（px）。中文在 12px 以下可读性骤降，所以最小只到 11px 且仅用于角标。"""

    CAPTION: Final = 12
    SMALL: Final = 13
    BODY: Final = 14
    TITLE: Final = 15
    HERO: Final = 19


class R:
    """圆角阶梯：控件 9、卡片 14、胶囊 999。"""

    SM: Final = 7
    MD: Final = 9
    LG: Final = 12
    XL: Final = 14
    PILL: Final = 999


class SP:
    """间距阶梯（4 的倍数）。"""

    XS: Final = 4
    SM: Final = 6
    MD: Final = 8
    LG: Final = 12
    XL: Final = 16
    XXL: Final = 22


UI_FONT: Final = '"Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif'
MONO_FONT: Final = '"Cascadia Mono", "Consolas", "Microsoft YaHei UI", monospace'

#: Segoe Fluent Icons 码位（Windows 10 1809+ / 11 自带）。比 emoji 的好处是
#: 单色、可着色、基线稳定，不会因为系统 emoji 字体版本不同而跳字重。
ICONS: Final[dict[str, str]] = {
    "settings": "\uE713",
    "search": "\uE721",
    "send": "\uE724",
    "paste": "\uE77F",
    "close": "\uE711",
    "down": "\uE70D",
    "up": "\uE70E",
    "left": "\uE76B",
    "right": "\uE76C",
    "check": "\uE73E",
    "add": "\uE710",
    "delete": "\uE74D",
    "refresh": "\uE72C",
    "folder": "\uE8B7",
    "folder_open": "\uE838",
    "download": "\uE896",
    "link": "\uE71B",
    "image": "\uEB9F",
    "grid": "\uE8A9",
    "user": "\uE77B",
    "cloud": "\uE753",
    "filter": "\uE71C",
    "pin": "\uE840",
    "play": "\uE768",
    "warning": "\uE7BA",
    "info": "\uE946",
    "tag": "\uE8EC",
    "copy": "\uE8C8",
    "more": "\uE712",
    "clock": "\uE823",
    "bolt": "\uE945",
    "shield": "\uEA18",
    "chat": "\uE8BD",
    "save": "\uE74E",
    "up_arrow": "\uE74A",
    "down_arrow": "\uE74B",
    "star": "\uE734",
    "zoom": "\uE71E",
}

_ICON_FAMILIES = ("Segoe Fluent Icons", "Segoe MDL2 Assets", "Segoe UI Symbol")


def _icon_family() -> str:
    """挑一个当前系统真正安装的图标字体（Fluent 优先，Win10 早期退回 MDL2）。"""
    try:
        available = set(QFontDatabase.families())
    except Exception:  # noqa: BLE001 - 极端环境下字体库不可用
        return "Segoe Fluent Icons"
    for family in _ICON_FAMILIES:
        if family in available:
            return family
    return "Segoe UI Symbol"


_ASSET_DIR: Optional[Path] = None
_ICON_CACHE: dict[tuple[str, str, int], QIcon] = {}


# --------------------------------------------------------------------------- #
# 图标
# --------------------------------------------------------------------------- #
def icon(name: str, color: str = C.TEXT_2, size: int = 16) -> QIcon:
    """按名称渲染单色图标。

    :param name: :data:`ICONS` 的键；未知键返回空图标（不抛异常，界面照常可用）。
    :param color: 十六进制颜色，用来区分「普通 / 激活 / 危险」三种语义。
    :param size: 逻辑边长（px）；内部按 2x 渲染，高分屏不发虚。
    """
    key = (name, color, size)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached

    glyph = ICONS.get(name)
    if glyph is None:
        return QIcon()

    ratio = 2
    pixmap = QPixmap(size * ratio, size * ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        font = QFont(_icon_family())
        # 图标字体按 em 宽度排版，0.92 倍字号最贴合 16px 视觉盒
        font.setPixelSize(int(size * ratio * 0.92))
        painter.setFont(font)
        painter.setPen(QPen(QColor(color)))
        painter.drawText(
            QRectF(0, 0, size * ratio, size * ratio),
            int(Qt.AlignmentFlag.AlignCenter),
            glyph,
        )
    finally:
        painter.end()
    pixmap.setDevicePixelRatio(ratio)
    result = QIcon(pixmap)
    _ICON_CACHE[key] = result
    return result


def _asset_dir() -> Path:
    """QSS 用的小图（箭头 / 勾）落到临时目录，进程内复用同一份。

    首次调用时清掉目录里的旧文件：这些图是按"当时能拿到的字体"渲染的，
    若上一次运行发生在字体库尚未就绪的时刻（例如无桌面环境的测试），
    缓存下来的就是一个个"豆腐块"，而且不会自动修复 —— 这正是下拉箭头
    变成小方框的原因。
    """
    global _ASSET_DIR
    if _ASSET_DIR is None:
        target = Path(tempfile.gettempdir()) / "tg2qq_ui_assets"
        target.mkdir(parents=True, exist_ok=True)
        for stale in target.glob("*.png"):
            try:
                stale.unlink()
            except OSError:
                pass
        _ASSET_DIR = target
    return _ASSET_DIR


def _write_glyph_asset(name: str, glyph: str, color: str, box: int = 12) -> str:
    """生成 QSS 用的小图（箭头 / 勾），返回正斜杠路径。

    这里刻意**全部用 QImage + 手绘路径**，不用 QPixmap、不用字体渲染：

    * QSS 字符串是在模块导入时构建的，那一刻 ``QApplication`` 可能还不存在，
      而 ``QPixmap`` 在没有 GUI 应用时构造会直接让进程静默退出（Qt qFatal，
      连 traceback 都没有）；
    * 字体渲染同样依赖字体库，导入期拿到的是空字形 —— 之前下拉箭头变成
      "豆腐块"就是这个原因。

    手绘路径既能在导入期安全执行，也不受系统图标字体版本影响。
    """
    path = _asset_dir() / f"{name}.png"
    if path.is_file():
        return str(path).replace("\\", "/")

    ratio = 2
    image = QImage(box * ratio, box * ratio, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(color), 1.5 * ratio)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)

        left, right = box * ratio * 0.24, box * ratio * 0.76
        mid = box * ratio / 2
        drop = box * ratio * 0.13

        if name.startswith("check"):
            painter.drawPolyline([
                QPointF(box * ratio * 0.20, mid),
                QPointF(box * ratio * 0.42, mid + drop * 1.6),
                QPointF(box * ratio * 0.80, mid - drop * 1.9),
            ])
        elif name.endswith("up"):
            painter.drawPolyline([
                QPointF(left, mid + drop),
                QPointF(box * ratio / 2, mid - drop),
                QPointF(right, mid + drop),
            ])
        else:
            painter.drawPolyline([
                QPointF(left, mid - drop),
                QPointF(box * ratio / 2, mid + drop),
                QPointF(right, mid - drop),
            ])
    finally:
        painter.end()

    image.save(str(path), "PNG")
    return str(path).replace("\\", "/")


def _write_check_asset(color: str) -> str:
    """勾选标记（QCheckBox 的 indicator 用）。同样用 QImage 手绘，理由见上。"""
    path = _asset_dir() / f"check_{color.strip('#')}.png"
    if path.is_file():
        return str(path).replace("\\", "/")

    size, ratio = 14, 2
    image = QImage(size * ratio, size * ratio, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(color), 2.2 * ratio)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline([
            QPointF(3.2 * ratio, 7.4 * ratio),
            QPointF(5.9 * ratio, 10.1 * ratio),
            QPointF(10.8 * ratio, 4.2 * ratio),
        ])
    finally:
        painter.end()
    image.save(str(path), "PNG")
    return str(path).replace("\\", "/")


# --------------------------------------------------------------------------- #
# 两个高频小工具
# --------------------------------------------------------------------------- #
def repolish(widget) -> None:
    """动态属性改完必须 unpolish + polish，否则 QSS 不会重算（Qt 老坑）。"""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()


def set_prop(widget, name: str, value) -> None:
    """设置动态属性并立即刷新样式（只在值真的变化时才重算，省一次全量布局）。"""
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    repolish(widget)


def shadow(widget, blur: int = 28, dy: int = 8, alpha: int = 170):
    """给卡片加一层柔和投影；返回 effect 以便调用方保存引用（Qt 不持有所有权）。"""
    from PySide6.QtWidgets import QGraphicsDropShadowEffect

    effect = QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(blur)
    effect.setOffset(0, dy)
    effect.setColor(QColor(0, 0, 0, alpha))
    widget.setGraphicsEffect(effect)
    return effect


# --------------------------------------------------------------------------- #
# QSS
# --------------------------------------------------------------------------- #
def _base_qss() -> str:
    """全应用共享的控件外观（Fusion 之上的"皮肤"）。"""
    chevron = _write_glyph_asset("chevron_down", ICONS["down"], C.TEXT_2, 10)
    chevron_up = _write_glyph_asset("chevron_up", ICONS["up"], C.TEXT_2, 10)
    chevron_small = _write_glyph_asset("chevron_small", ICONS["down"], C.TEXT_2, 9)
    check = _write_check_asset(C.ACCENT_INK)
    return f"""
/* ---------- 基础排版 ---------- */
QWidget {{
    color: {C.TEXT};
    font-family: {UI_FONT};
    font-size: {FS.BODY}px;
    outline: none;
}}
QDialog, QMainWindow {{ background: {C.BG}; }}

QToolTip {{
    background: {C.SURFACE_3};
    color: {C.TEXT};
    border: 1px solid {C.BORDER_3};
    border-radius: {R.SM}px;
    padding: 6px 9px;
}}

/* ---------- 文本 ---------- */
QLabel {{ background: transparent; }}
QLabel[state="dim"] {{ color: {C.TEXT_2}; }}
QLabel[state="muted"] {{ color: {C.TEXT_3}; }}
QLabel[state="ok"] {{ color: {C.OK}; }}
QLabel[state="warn"] {{ color: {C.WARN}; }}
QLabel[state="danger"] {{ color: {C.DANGER}; }}
QLabel[role="h1"] {{ font-size: {FS.HERO}px; font-weight: 600; color: {C.TEXT}; }}
QLabel[role="h2"] {{ font-size: {FS.TITLE}px; font-weight: 600; color: {C.TEXT}; }}
QLabel[role="caption"] {{ font-size: {FS.SMALL}px; color: {C.TEXT_3}; }}
QLabel[role="section"] {{
    font-size: {FS.CAPTION}px;
    font-weight: 600;
    color: {C.TEXT_3};
    padding: 2px 0;
}}

/* ---------- 按钮 ---------- */
QPushButton {{
    background: {C.SURFACE_2};
    color: {C.TEXT};
    border: 1px solid {C.BORDER_2};
    border-radius: {R.MD}px;
    padding: 6px 14px;
    min-height: 20px;
    font-size: {FS.SMALL}px;
}}
QPushButton:hover {{ background: {C.SURFACE_3}; border-color: {C.BORDER_3}; }}
QPushButton:pressed {{ background: {C.SURFACE_4}; }}
QPushButton:focus {{ border-color: {C.ACCENT_DARK}; }}
QPushButton:disabled {{
    background: #191C2B; color: {C.TEXT_3}; border-color: #30354C;
}}
QPushButton:checked {{
    background: rgba(172, 161, 255, 0.16);
    border-color: {C.ACCENT_DARK};
    color: {C.ACCENT};
}}

QPushButton#primary {{
    background: {C.ACCENT};
    border: 1px solid {C.ACCENT};
    color: {C.ACCENT_INK};
    font-weight: 600;
}}
QPushButton#primary:hover {{ background: {C.ACCENT_HOVER}; border-color: {C.ACCENT_HOVER}; }}
QPushButton#primary:pressed {{ background: {C.ACCENT_DARK}; border-color: {C.ACCENT_DARK}; }}
QPushButton#primary:disabled {{
    background: #282944; border-color: #393C60; color: #52756F;
}}

QPushButton#danger {{
    background: transparent; color: {C.DANGER}; border-color: #4A2A2E;
}}
QPushButton#danger:hover {{ background: {C.DANGER_SOFT}; border-color: #6B363C; }}
QPushButton#danger:pressed {{ background: #46262B; }}

QPushButton#ghost {{
    background: transparent; border-color: transparent; color: {C.TEXT_2};
}}
QPushButton#ghost:hover {{
    background: {C.SURFACE_3}; border-color: transparent; color: {C.TEXT};
}}

QPushButton#iconButton {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: {R.MD}px;
    padding: 0;
}}
QPushButton#iconButton:hover {{ background: {C.SURFACE_3}; border-color: {C.BORDER_2}; }}
QPushButton#iconButton:pressed {{ background: {C.SURFACE_4}; }}

QPushButton#linkButton {{
    background: transparent; border: none; color: {C.ACCENT};
    padding: 2px 4px; font-size: {FS.SMALL}px;
}}
QPushButton#linkButton:hover {{ color: {C.ACCENT_HOVER}; }}

QToolButton {{
    background: {C.SURFACE_2};
    border: 1px solid {C.BORDER_2};
    border-radius: {R.MD}px;
    color: {C.TEXT_2};
    padding: 4px 10px;
}}
QToolButton:hover {{ background: {C.SURFACE_3}; color: {C.TEXT}; border-color: {C.BORDER_3}; }}
QToolButton:pressed {{ background: {C.SURFACE_4}; }}
QToolButton::menu-indicator {{ image: none; width: 0; }}

/* ---------- 输入 ---------- */
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: {C.SURFACE_2};
    color: {C.TEXT};
    border: 1px solid {C.BORDER_2};
    border-radius: {R.MD}px;
    padding: 6px 10px;
    min-height: 20px;
    selection-background-color: {C.ACCENT_DARK};
    selection-color: #FFFFFF;
}}
QLineEdit:hover, QPlainTextEdit:hover, QComboBox:hover, QSpinBox:hover, QDoubleSpinBox:hover {{
    border-color: {C.BORDER_3};
}}
QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus,
QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {C.ACCENT};
    background: #1F2329;
}}
QLineEdit:disabled, QPlainTextEdit:disabled, QComboBox:disabled,
QSpinBox:disabled, QDoubleSpinBox:disabled {{
    color: {C.TEXT_3}; background: #191C2B; border-color: #30354C;
}}
QLineEdit[echoMode="2"] {{ lineedit-password-character: 9679; }}

QPlainTextEdit#logPane, QPlainTextEdit#monoPane {{
    background: #121417;
    border: 1px solid {C.BORDER};
    color: #C3C9D2;
    font-family: {MONO_FONT};
    font-size: {FS.SMALL}px;
    padding: 8px 10px;
}}

QComboBox::drop-down {{
    subcontrol-origin: padding; subcontrol-position: center right;
    width: 22px; border: none; background: transparent;
}}
QComboBox::down-arrow {{ image: url({chevron}); width: 10px; height: 10px; }}
QComboBox QAbstractItemView {{
    background: {C.SURFACE_3};
    color: {C.TEXT};
    border: 1px solid {C.BORDER_3};
    border-radius: {R.SM};
    padding: 4px;
    selection-background-color: {C.ACCENT_DARK};
    selection-color: #FFFFFF;
    outline: none;
}}
QComboBox QAbstractItemView::item {{ min-height: 26px; padding: 2px 8px; border-radius: 5px; }}

QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button {{
    width: 18px; border: none; background: transparent;
}}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
    image: url({chevron_up}); width: 9px; height: 9px;
}}
QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
    image: url({chevron_small}); width: 9px; height: 9px;
}}

/* ---------- 勾选 ---------- */
QCheckBox, QRadioButton {{ spacing: 8px; color: {C.TEXT}; background: transparent; }}
QCheckBox::indicator, QRadioButton::indicator {{
    width: 16px; height: 16px;
    border: 1px solid {C.BORDER_3};
    border-radius: 5px;
    background: {C.SURFACE_2};
}}
QRadioButton::indicator {{ border-radius: 8px; }}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{ border-color: {C.ACCENT_DARK}; }}
QCheckBox::indicator:checked {{
    background: {C.ACCENT}; border-color: {C.ACCENT};
    image: url({check});
}}
QRadioButton::indicator:checked {{
    background: {C.ACCENT}; border: 4px solid {C.SURFACE_2};
    outline: 1px solid {C.ACCENT};
}}
QCheckBox:disabled, QRadioButton:disabled {{ color: {C.TEXT_3}; }}
QCheckBox::indicator:disabled {{ border-color: #2A2E35; background: #191C2B; }}

/* ---------- 容器 ---------- */
QGroupBox {{
    background: {C.SURFACE};
    border: 1px solid {C.BORDER};
    border-radius: {R.LG}px;
    /* 标题画在框**内部**（subcontrol-origin: padding），避免传统"标题压在边框上"
       那种把圆角切开一个缺口的观感 */
    margin-top: 0;
    padding: 38px 16px 14px 16px;
    font-size: {FS.SMALL}px;
}}
QGroupBox::title {{
    subcontrol-origin: padding;
    subcontrol-position: top left;
    left: 16px;
    top: 12px;
    padding: 0;
    color: {C.TEXT};
    font-weight: 600;
    background: transparent;
}}
QFrame#card {{
    background: {C.SURFACE};
    border: 1px solid {C.BORDER};
    border-radius: {R.XL}px;
}}
QFrame#divider {{ background: {C.BORDER}; max-height: 1px; border: none; }}
QFrame#vDivider {{ background: {C.BORDER}; max-width: 1px; border: none; }}

/* ---------- 进度 / 滑杆 ---------- */
QProgressBar {{
    background: #23272E;
    border: none;
    border-radius: 3px;
    min-height: 6px;
    max-height: 6px;
    text-align: center;
    color: transparent;
}}
QProgressBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                stop:0 {C.ACCENT_DARK}, stop:1 {C.ACCENT});
    border-radius: 3px;
}}
QProgressBar#convertBar::chunk {{
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                                stop:0 #3A6FB0, stop:1 #5B9BE0);
}}
QSlider::groove:horizontal {{ height: 4px; background: {C.SURFACE_4}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {C.ACCENT_DARK}; border-radius: 2px; }}
QSlider::handle:horizontal {{
    background: #FFFFFF; border: 3px solid {C.ACCENT};
    width: 12px; height: 12px; margin: -6px 0; border-radius: 9px;
}}
QSlider::handle:horizontal:hover {{ border-color: {C.ACCENT_HOVER}; }}

/* ---------- 表格 ---------- */
QTableWidget, QTableView {{
    background: {C.SURFACE};
    alternate-background-color: #191C21;
    color: {C.TEXT};
    border: 1px solid {C.BORDER};
    border-radius: {R.LG}px;
    gridline-color: {C.BORDER};
    selection-background-color: rgba(172, 161, 255, 0.18);
    selection-color: {C.TEXT};
    outline: none;
}}
QTableWidget::item, QTableView::item {{ padding: 4px 6px; border: none; }}
QTableWidget::item:hover, QTableView::item:hover {{ background: rgba(255, 255, 255, 0.04); }}
QHeaderView::section {{
    background: {C.SURFACE_2};
    color: {C.TEXT_3};
    border: none;
    border-bottom: 1px solid {C.BORDER_2};
    padding: 8px 8px;
    font-size: {FS.CAPTION}px;
    font-weight: 600;
}}
QHeaderView::section:first {{ border-top-left-radius: {R.LG}px; }}
QHeaderView::section:last {{ border-top-right-radius: {R.LG}px; }}
QTableCornerButton::section {{ background: {C.SURFACE_2}; border: none; }}

/* ---------- 列表 / 树 ---------- */
QListWidget, QListView, QTreeWidget {{
    background: {C.SURFACE};
    border: 1px solid {C.BORDER};
    border-radius: {R.LG}px;
    color: {C.TEXT};
    outline: none;
    padding: 4px;
}}
QListWidget::item, QListView::item {{ border-radius: {R.MD}px; padding: 6px 8px; }}
QListWidget::item:hover, QListView::item:hover {{ background: rgba(255, 255, 255, 0.05); }}
QListWidget::item:selected, QListView::item:selected {{
    background: rgba(172, 161, 255, 0.16);
    color: {C.TEXT};
}}

/* ---------- 滚动条 ---------- */
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{
    background: {C.BORDER_2}; border-radius: 5px; min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{ background: {C.BORDER_3}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{
    background: {C.BORDER_2}; border-radius: 5px; min-width: 28px;
}}
QScrollBar::handle:horizontal:hover {{ background: {C.BORDER_3}; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

/* ---------- 菜单 ---------- */
QMenu {{
    background: {C.SURFACE_3};
    color: {C.TEXT};
    border: 1px solid {C.BORDER_3};
    border-radius: {R.LG}px;
    padding: 6px;
}}
QMenu::item {{
    padding: 7px 26px 7px 12px;
    border-radius: {R.SM}px;
    font-size: {FS.SMALL}px;
}}
QMenu::item:selected {{ background: rgba(172, 161, 255, 0.18); color: {C.TEXT}; }}
QMenu::item:disabled {{ color: {C.TEXT_3}; }}
QMenu::separator {{ height: 1px; background: {C.BORDER_2}; margin: 5px 8px; }}
QMenu::icon {{ padding-left: 6px; }}

/* ---------- 分割器 / 滚动内容 ---------- */
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:horizontal {{ width: 8px; }}
QSplitter::handle:hover {{ background: rgba(172, 161, 255, 0.20); border-radius: 4px; }}

/* ---------- 弹窗 ---------- */
QMessageBox {{ background: {C.SURFACE}; }}
QMessageBox QLabel {{ color: {C.TEXT}; font-size: {FS.BODY}px; }}
QInputDialog {{ background: {C.SURFACE}; }}
QDialogButtonBox QPushButton {{ min-width: 72px; }}

QPushButton#primary:enabled {{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #BCAEFF,stop:1 #9FC4FF);color:#14152C;border:1px solid #BDB7FF;border-radius:8px}}
QPushButton#primary:hover:enabled {{background:#D1CAFF}}
QPushButton#primary:pressed:enabled {{background:#9B96EC}}
QLineEdit,QTextEdit,QPlainTextEdit,QComboBox,QSpinBox,QDoubleSpinBox {{selection-background-color:#6056AC;border-radius:7px}}
QLineEdit:focus,QTextEdit:focus,QPlainTextEdit:focus {{background:#141727;border-color:#A99BFF}}
QTableView {{alternate-background-color:#1B2033;selection-background-color:#393760;selection-color:#F1F0FF}}
QHeaderView::section {{background:#252B41;color:#D3D9EF}}
QMenu::item:selected {{background:#39365C;color:white}}
QPlainTextEdit#logPane,QPlainTextEdit#monoPane,QTextEdit#logPane,QTextEdit#monoPane {{background:#131625;border:1px solid #353D59;color:#D4DBF2}}
QProgressBar#convertBar {{background:#32384F}}
QToolTip {{background:#292F49;color:#F3F3FF;border:1px solid #555E81}}
"""


def _panel_qss() -> str:
    """悬浮面板专用（面板自身 setStyleSheet，优先级高于应用级 QSS）。"""
    return f"""
#Card {{
    background: {C.SURFACE};
    border: 1px solid {C.BORDER_2};
    border-radius: {R.XL}px;
}}
QWidget#GridHost {{ background: transparent; }}

/* 顶部搜索：无边框、只留底色，视觉上融进卡片 */
QLineEdit#SearchBox {{
    background: {C.SURFACE_2};
    border: 1px solid {C.BORDER};
    border-radius: {R.MD}px;
    color: {C.TEXT};
    padding: 0 24px 0 30px;
    font-size: {FS.SMALL}px;
    min-height: 30px;
}}
QLineEdit#SearchBox:hover {{ border-color: {C.BORDER_2}; background: #21252B; }}
QLineEdit#SearchBox:focus {{
    border-color: {C.ACCENT_DARK};
    background: #21252B;
}}

/* 模式切换：青底=直接发送，描边=仅上屏 */
QToolButton#TopButton[mode="on"] {{
    background: {C.ACCENT};
    border: 1px solid {C.ACCENT};
    color: {C.ACCENT_INK};
    font-weight: 600;
    padding: 0 10px;
}}
QToolButton#TopButton[mode="on"]:hover {{
    background: {C.ACCENT_HOVER}; border-color: {C.ACCENT_HOVER};
}}
QToolButton#TopButton[mode="off"] {{
    background: transparent;
    border: 1px solid {C.BORDER_2};
    color: {C.TEXT_2};
    padding: 0 10px;
}}
QToolButton#TopButton[mode="off"]:hover {{
    background: {C.SURFACE_3}; border-color: {C.BORDER_3}; color: {C.TEXT};
}}

QToolButton#TopButton {{
    background: transparent;
    border: 1px solid {C.BORDER};
    border-radius: {R.MD}px;
    padding: 0;
    min-width: 32px;
    min-height: 30px;
}}
QToolButton#TopButton:hover {{
    background: {C.SURFACE_3}; border-color: {C.BORDER_3};
}}
QToolButton#TopButton:pressed {{ background: {C.SURFACE_4}; }}

/* 套图胶囊：QFrame 自绘行（图标+文字由布局排，不受 QPushButton 图标制式影响） */
QFrame#PackTab {{
    background: transparent;
    border: 1px solid {C.BORDER};
    border-radius: {R.PILL}px;
}}
QFrame#PackTab:hover {{
    background: {C.SURFACE_3};
    border-color: {C.BORDER_2};
}}
QFrame#PackTab[active="true"] {{
    background: rgba(172, 161, 255, 0.15);
    border-color: {C.ACCENT_DARK};
}}
QLabel#PackTabText {{
    color: {C.TEXT_2};
    font-size: {FS.SMALL}px;
    background: transparent;
}}
QFrame#PackTab:hover QLabel#PackTabText {{ color: {C.TEXT}; }}
QFrame#PackTab[active="true"] QLabel#PackTabText {{
    color: {C.ACCENT};
    font-weight: 600;
}}

QLabel#HintLabel {{ color: {C.TEXT_3}; font-size: {FS.SMALL}px; }}
QLabel#StatusLabel {{ color: {C.TEXT_3}; font-size: {FS.CAPTION}px; }}
QLabel#StatusLabel[level="ok"] {{ color: {C.OK}; }}
QLabel#StatusLabel[level="warn"] {{ color: {C.WARN}; }}
QLabel#StatusLabel[level="error"] {{ color: {C.DANGER}; }}

QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{
    background: #363C46; border-radius: 4px; min-height: 24px;
}}
QScrollBar::handle:vertical:hover {{ background: #4A515C; }}

/* 底部套图栏横滑条：保持"看得见、点得到"，但更细更克制 */
QScrollBar:horizontal {{
    background: {C.SURFACE_2};
    height: 8px;
    margin: 2px 2px 0 2px;
    border: none;
    border-radius: 4px;
}}
QScrollBar::handle:horizontal {{
    background: #4E5561; border-radius: 4px; min-width: 44px; margin: 1px;
}}
QScrollBar::handle:horizontal:hover {{ background: {C.ACCENT_DARK}; }}
QScrollBar::handle:horizontal:pressed {{ background: {C.ACCENT}; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0; border: none; background: none;
}}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

#Card {{background:qlineargradient(x1:0,y1:0,x2:0.75,y2:1,stop:0 #23283F,stop:0.32 #161A29,stop:1 #141724);border:1px solid #454C69;border-radius:18px}}
QLineEdit#SearchBox {{background:#101321;border:1px solid #393F59;border-radius:10px;font-size:14px;padding:0 18px 0 8px}}
QLineEdit#SearchBox:hover {{background:#181C2D;border-color:#656F93}}
QLineEdit#SearchBox:focus {{background:#101321;border-color:#ACA3FF}}
QToolButton#TopButton {{border-radius:10px;background:#30364E;border:1px solid #444A64}}
QToolButton#TopButton:hover {{background:#414967}}
QToolButton#TopButton[mode="on"] {{background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #C9B8FF,stop:1 #97BDFF);color:#151531;border:none}}
QToolButton#TopButton[mode="on"]:hover {{background:#D5CDFF}}
QToolButton#TopButton[mode="off"] {{background:#252942;color:#DDD9FF;border:1px solid #8984CA}}
QFrame#PackTab {{background:#22273A;border:1px solid #34394F;border-radius:10px}}
QFrame#PackTab:hover {{background:#343B57;border-color:#626C90}}
QFrame#PackTab[active="true"] {{background:#38345E;border:1px solid #9B92FA}}
QFrame#PackTab[active="true"] QLabel#PackTabText {{color:#ECE8FF}}
QScrollBar::handle:horizontal,QScrollBar::handle:vertical {{background:#505979;border-radius:3px}}
QScrollBar::handle:horizontal:hover,QScrollBar::handle:vertical:hover {{background:#A69AFF}}
"""


def _manager_qss() -> str:
    """管理窗口专用：侧边导航 + 页面容器 + 参数行。"""
    return f"""
QDialog#ManagerDialog {{ background: {C.BG}; }}

/* 顶部应用条 */
QFrame#AppBar {{
    background: {C.SURFACE};
    border: none;
    border-bottom: 1px solid {C.BORDER};
}}
QLabel#AppTitle {{ font-size: {FS.TITLE}px; font-weight: 600; color: {C.TEXT}; }}
QLabel#AppSubtitle {{ font-size: {FS.CAPTION}px; color: {C.TEXT_3}; }}

/* 左侧导航 */
QFrame#NavRail {{
    background: {C.SURFACE};
    border: none;
    border-right: 1px solid {C.BORDER};
}}
QPushButton#NavItem {{
    background: transparent;
    border: none;
    border-radius: {R.MD}px;
    color: {C.TEXT_2};
    padding: 9px 12px;
    text-align: left;
    font-size: {FS.SMALL}px;
    min-height: 22px;
}}
QPushButton#NavItem:hover {{ background: {C.SURFACE_3}; color: {C.TEXT}; }}
QPushButton#NavItem[active="true"] {{
    background: rgba(172, 161, 255, 0.14);
    color: {C.ACCENT};
    font-weight: 600;
}}
QPushButton#NavItem[active="true"]:hover {{
    background: rgba(172, 161, 255, 0.20);
}}
QLabel#NavSection {{
    font-size: 10px; font-weight: 600; color: {C.TEXT_3};
    padding: 6px 12px 2px 12px;
}}

/* 页面容器 */
QScrollArea#PageScroll {{ border: none; background: transparent; }}
QWidget#PageBody {{ background: transparent; }}

/* 提示条（替代原来的内联 styleSheet 拼色） */
QLabel#noteInfo, QLabel#noteWarn, QLabel#noteDanger {{
    border-radius: {R.MD}px;
    padding: 10px 12px;
    font-size: {FS.SMALL}px;
}}
QLabel#noteInfo {{
    background: rgba(172, 161, 255, 0.08);
    border: 1px solid rgba(172, 161, 255, 0.24);
    color: #A8E6E0;
}}
QLabel#noteWarn {{
    background: rgba(242, 181, 68, 0.08);
    border: 1px solid rgba(242, 181, 68, 0.26);
    color: #F0CE8A;
}}
QLabel#noteDanger {{
    background: rgba(229, 72, 77, 0.09);
    border: 1px solid rgba(229, 72, 77, 0.30);
    color: #F3B0B2;
}}

/* 统计 / 元信息小药丸 */
QLabel#pill {{
    background: {C.SURFACE_2};
    border: 1px solid {C.BORDER};
    border-radius: {R.PILL}px;
    padding: 3px 10px;
    color: {C.TEXT_2};
    font-size: {FS.CAPTION}px;
}}

/* 空状态 */
QLabel#emptyTitle {{ font-size: {FS.TITLE}px; font-weight: 600; color: {C.TEXT_2}; }}
QLabel#emptyHint {{ font-size: {FS.SMALL}px; color: {C.TEXT_3}; }}

/* 内嵌子页签（QQ 导入页的三种方式）走下划线导航 */
QTabWidget#SubTabs::pane {{
    border: none;
    border-top: 1px solid {C.BORDER};
    background: transparent;
    top: -1px;
}}
QTabWidget#SubTabs > QTabBar {{ background: transparent; }}
QTabWidget#SubTabs QTabBar::tab {{
    background: transparent;
    border: none;
    border-bottom: 2px solid transparent;
    color: {C.TEXT_3};
    padding: 8px 14px;
    margin-right: 2px;
    font-size: {FS.SMALL}px;
}}
QTabWidget#SubTabs QTabBar::tab:hover {{ color: {C.TEXT}; }}
QTabWidget#SubTabs QTabBar::tab:selected {{
    color: {C.ACCENT};
    border-bottom: 2px solid {C.ACCENT};
}}

QFrame#StepCard {{
    background: {C.SURFACE};
    border: 1px solid {C.BORDER};
    border-radius: {R.LG}px;
}}

#AppBar {{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #282948,stop:1 #171B2C);border-bottom:1px solid #353951}}
#NavRail {{background:#151827;border-right:1px solid #30364A}}
QPushButton#NavItem {{border-radius:9px;color:#C1C8DE}}
QPushButton#NavItem:hover {{background:#262D44;color:white}}
QPushButton#NavItem[active="true"] {{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #423C74,stop:1 #292C49);color:#F2EFFF}}
QPushButton#NavItem[active="true"]:hover {{background:#474377}}
QLabel#noteInfo {{background:#232644;border:1px solid #40446D;color:#CFD4FF}}
QTabWidget#SubTabs QTabBar::tab:selected {{color:#C5BCFF;border-bottom:2px solid #B1A4FF}}
"""


#: 应用级 QSS（Fusion 皮肤 + 通用控件 + 管理窗口）
MANAGER_QSS: Final[str] = _base_qss() + _manager_qss()
#: 悬浮面板 QSS（覆盖自身子树）
PANEL_QSS: Final[str] = _base_qss() + _panel_qss()


def install(app) -> None:
    """应用级主题安装：Fusion 样式 → 暗色调色板 → 全局 QSS → 默认字体。

    顺序很重要：
    1. ``setStyle("Fusion")`` 必须在 QSS 之前，QSS 才能稳定覆盖各平台原生绘制；
    2. 调色板要在 QSS 之前设好，供未被子选择器覆盖的部件（滚动区底色、禁用文字）兜底；
    3. 字体用 ``QApplication.setFont`` 而不是只靠 QSS，这样 QMessageBox 之类的
       内部对话框也能拿到同一套字体（它们不接受祖先的 QSS 字体继承）。
    """
    from PySide6.QtWidgets import QApplication

    app.setStyle("Fusion")
    app.setPalette(_dark_palette())
    app.setStyleSheet(MANAGER_QSS)

    font = QFont("Microsoft YaHei UI")
    font.setPixelSize(FS.BODY)
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    app.setFont(font)
    if isinstance(app, QApplication):
        app.setEffectEnabled(Qt.UIEffect.UI_AnimateMenu, True)


def _dark_palette() -> QPalette:
    """暗色调色板：QSS 没覆盖到的角落（原生控件内部、禁用态）保持同一色系。"""
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(C.BG))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(C.TEXT))
    palette.setColor(QPalette.ColorRole.Base, QColor(C.SURFACE_2))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(C.SURFACE))
    palette.setColor(QPalette.ColorRole.Text, QColor(C.TEXT))
    palette.setColor(QPalette.ColorRole.Button, QColor(C.SURFACE_2))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(C.TEXT))
    palette.setColor(QPalette.ColorRole.BrightText, QColor(C.DANGER))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(C.ACCENT))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(C.ACCENT_INK))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(C.SURFACE_3))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(C.TEXT))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(C.TEXT_3))
    palette.setColor(QPalette.ColorRole.Link, QColor(C.ACCENT))
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(C.TEXT_3))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, QColor("#191C2B"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, QColor("#191C2B"))
    return palette
