"""单个贴纸格子：静态缩略图 + 悬停按需播放动图。

为什么必须"悬停才播放"
----------------------
一个真实贴纸包动辄 30~100 张，而且我们实测过单张 GIF 就有 1MB / 200 帧。
如果给网格里每张都挂一个 :class:`QMovie` 同时解码播放：
``200 帧 × 256×256 × 4 字节 ≈ 50MB`` **一张**，几十张直接把进程撑到 GB 级，
CPU 也会被几十路解帧打满。规格书因此强制要求「默认静态首帧，仅在鼠标悬停时播放」。

本模块把这条约束落成了三层保护：

1. **延迟 80ms 才加载**：鼠标快速划过网格时不会产生任何解码开销；
2. **离开立即停播并释放**：``leaveEvent`` 里 stop + ``deleteLater`` + 丢引用，
   ``QMovie`` 的缓存模式设为 ``CacheNone``（默认），不把整段动图读进内存；
3. **全局并发上限**：即使事件顺序异常（比如面板被热键瞬间隐藏），
   :func:`stop_all_movies` 和模块级计数器也能兜底，保证同一时刻只跑极少数动画。

交互约定（规格书 §5.4）
------------------------
* 左键：默认动作（默认"直接发送"）
* 右键：备选动作（默认"仅加入聊天框"，规避 Shift 冲突）
"""

from __future__ import annotations

import weakref
from pathlib import Path
from typing import Optional

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QRect,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QMovie,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QWidget

from ..models import StickerItem, StickerPack

__all__ = [
    "HOVER_DELAY_MS",
    "StickerTile",
    "TILE_SIZE",
    "active_movie_count",
    "stop_all_movies",
]

#: 格子边长（规格书建议 80×80）
TILE_SIZE = 80

#: 悬停多久后才开始播放动图（规格书要求 80ms）
HOVER_DELAY_MS = 80

#: 悬停高亮的渐变时长（毫秒）。太短会"闪"，太长会跟不上鼠标扫过的速度。
HOVER_ANIM_MS = 110

#: 同时最多允许几路动画在跑。正常只会是 1 路；留 2 是为了容忍
#: "鼠标快速从 A 划到 B" 时 A 的离开事件晚于 B 的进入事件这种竞态。
MAX_CONCURRENT_MOVIES = 2

#: 视觉参数（与 floating_panel 的主题保持一致；颜色取自 theme.C，避免两处色值漂移）
_RADIUS = 12
_BG_HOVER = QColor(255, 255, 255, 20)       # 8% 白：暗底上"微微亮起"
_BG_PRESSED = QColor(255, 255, 255, 34)
_BORDER_IDLE = QColor(255, 255, 255, 0)       # 常态不描边：让贴纸本身"浮"在卡片上
_BORDER_HOVER = QColor(172, 161, 255)         # #ACA1FF accent
_BORDER_PRESSED = QColor(20, 128, 168)       # #1480A8 accent-dark
_TEXT_DIM = QColor(115, 123, 134)            # #737B86


def _mix(base: QColor, target: QColor, t: float) -> QColor:
    """线性插值两个颜色（含 alpha）。用于悬停渐变，避免直接跳色。"""
    t = max(0.0, min(1.0, t))
    return QColor(
        int(base.red() + (target.red() - base.red()) * t),
        int(base.green() + (target.green() - base.green()) * t),
        int(base.blue() + (target.blue() - base.blue()) * t),
        int(base.alpha() + (target.alpha() - base.alpha()) * t),
    )

#: 全局计数器：当前有多少个 QMovie 处于运行状态（诊断/测试用）
_active_movies: "weakref.WeakSet[StickerTile]" = weakref.WeakSet()


def active_movie_count() -> int:
    """当前正在播放动图的格子数量（用于验证内存约束是否生效）。"""
    return sum(1 for tile in list(_active_movies) if tile.is_playing())


def stop_all_movies() -> int:
    """立刻停止所有格子的动画，返回被停止的数量。

    面板隐藏、切换套图、窗口失焦时调用，确保没有任何后台解码残留。
    """
    stopped = 0
    for tile in list(_active_movies):
        if tile.is_playing():
            tile.stop_preview()
            stopped += 1
    return stopped


class StickerTile(QWidget):
    """一个 80×80 的贴纸格子。

    :param pack: 所属套图（用于 tooltip 与信号回传）。
    :param item: 贴纸元数据（决定是否可动、以及文件路径）。
    :param thumb_path: 静态缩略图（``thumbs/NNN.png``）；缺失时退化到成品首帧。
    :param media_path: 成品文件（``media/NNN.gif`` 或 ``.png``），仅悬停时使用。

    信号：
      * :attr:`left_clicked` / :attr:`right_clicked` 携带 ``(pack, item)``。
    """

    left_clicked = Signal(object, object)
    right_clicked = Signal(object, object)

    def __init__(
        self,
        pack: StickerPack,
        item: StickerItem,
        thumb_path: Optional[Path],
        media_path: Optional[Path],
        parent: Optional[QWidget] = None,
        *,
        size: int = TILE_SIZE,
    ) -> None:
        super().__init__(parent)
        self._pack = pack
        self._item = item
        self._thumb_path = Path(thumb_path) if thumb_path else None
        self._media_path = Path(media_path) if media_path else None
        self._tile_size = int(size)

        self._static: Optional[QPixmap] = None
        self._movie: Optional[QMovie] = None
        self._movie_frame: Optional[QPixmap] = None

        self._hovered = False
        self._pressed_button: Optional[Qt.MouseButton] = None
        self._pending_play = False
        self._hover_t = 0.0

        # 悬停渐变：只驱动自绘的两个颜色值，不触发任何布局/子控件重排
        self._hover_anim = QVariantAnimation(self)
        self._hover_anim.setDuration(HOVER_ANIM_MS)
        self._hover_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._hover_anim.valueChanged.connect(self._on_hover_anim)

        # 80ms 延迟定时器：鼠标划过不加载，真正停留才播放
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.setInterval(HOVER_DELAY_MS)
        self._hover_timer.timeout.connect(self._start_preview)

        self.setFixedSize(self._tile_size, self._tile_size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setToolTip(self._build_tooltip())

        _active_movies.add(self)
        self._load_static()

    # ------------------------------------------------------------------ #
    # 数据访问
    # ------------------------------------------------------------------ #

    @property
    def pack(self) -> StickerPack:
        """所属套图。"""
        return self._pack

    @property
    def item(self) -> StickerItem:
        """贴纸元数据。"""
        return self._item

    def is_playing(self) -> bool:
        """当前是否正在播放动图。"""
        return self._movie is not None and self._movie.state() == QMovie.MovieState.Running

    # ------------------------------------------------------------------ #
    # 静态图加载
    # ------------------------------------------------------------------ #

    def _load_static(self) -> None:
        """加载静态缩略图。

        优先 ``thumbs/NNN.png``；缩略图缺失时退回成品首帧（GIF 用 ``QPixmap`` 只能拿到
        第一帧，正好满足"静止展示"的需求，且不会引入 QMovie）。
        """
        for candidate in (self._thumb_path, self._media_path):
            if candidate is None or not candidate.is_file():
                continue
            pixmap = QPixmap(str(candidate))
            if not pixmap.isNull():
                self._static = pixmap
                return
        self._static = None  # 两者都缺失 → 画占位符

    def _scaled_static(self) -> Optional[QPixmap]:
        """把静态图等比缩放到格子内部（留 4px 内边距）。"""
        if self._static is None:
            return None
        inner = self._tile_size - 8
        return self._static.scaled(
            inner, inner,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

    # ------------------------------------------------------------------ #
    # 悬停播放
    # ------------------------------------------------------------------ #

    def enterEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt 命名
        """鼠标移入：点亮底色并安排延迟播放。"""
        self._hovered = True
        self._animate_hover(1.0)
        if self._is_animated() and self._movie is None:
            self._pending_play = True
            self._hover_timer.start()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt 命名
        """鼠标移出：立刻取消待播、停止播放并释放 QMovie（内存关键点）。"""
        self._hovered = False
        self._pending_play = False
        self._hover_timer.stop()
        self._animate_hover(0.0)
        self.stop_preview()
        super().leaveEvent(event)

    def _animate_hover(self, target: float) -> None:
        """把悬停进度渐变到 ``target``（0=常态，1=高亮）。"""
        try:
            self._hover_anim.stop()
            self._hover_anim.setStartValue(float(self._hover_t))
            self._hover_anim.setEndValue(float(target))
            self._hover_anim.start()
        except Exception:  # noqa: BLE001 - 动画不可用时直接跳变，功能不受影响
            self._hover_t = target
            self.update()

    def _on_hover_anim(self, value) -> None:
        """动画帧回调：只更新进度并请求重绘。"""
        try:
            self._hover_t = float(value)
        except (TypeError, ValueError):
            self._hover_t = 1.0
        self.update()

    def _is_animated(self) -> bool:
        """是否需要/能够播放动图。

        既看元数据 ``is_animated``，也要求成品确实是 ``.gif`` —— 元数据可能被手工
        改坏（比如把静态 png 标成动图），这里做一次物理校验避免 QMovie 空转。
        """
        if not self._item.is_animated:
            return False
        if self._media_path is None or not self._media_path.is_file():
            return False
        return self._media_path.suffix.lower() == ".gif"

    def _start_preview(self) -> None:
        """延迟定时器到期：真正开始播放（受全局并发上限约束）。"""
        if not self._hovered or not self._pending_play or self._movie is not None:
            return
        if not self._is_animated():
            return
        if active_movie_count() >= MAX_CONCURRENT_MOVIES:
            # 竞态兜底：先停掉"已不在悬停"的动画，给当前格子腾位置
            for tile in list(_active_movies):
                if tile is not self and not tile._hovered and tile.is_playing():  # noqa: SLF001
                    tile.stop_preview()
            if active_movie_count() >= MAX_CONCURRENT_MOVIES:
                return

        movie = QMovie(str(self._media_path))
        if not movie.isValid():
            movie.deleteLater()
            return
        # CacheNone：不把整段动图缓存进内存，这是控制内存的关键开关
        movie.setCacheMode(QMovie.CacheMode.CacheNone)
        movie.setScaledSize(self._movie_scaled_size())
        movie.frameChanged.connect(self._on_movie_frame)
        movie.finished.connect(self._on_movie_finished)
        self._movie = movie
        self._pending_play = False
        movie.start()

    def _movie_scaled_size(self) -> QSize:
        """按格子内区域等比缩放动图尺寸（避免每帧再缩放，省 CPU）。"""
        inner = max(8, self._tile_size - 8)
        if self._movie is not None and not self._movie.currentPixmap().isNull():
            source = self._movie.currentPixmap().size()
        else:
            source = self._static.size() if self._static is not None else QSize(inner, inner)
        if source.width() <= 0 or source.height() <= 0:
            return QSize(inner, inner)
        scaled = QSize(source).scaled(inner, inner, Qt.AspectRatioMode.KeepAspectRatio)
        return scaled

    def _on_movie_frame(self, _frame: int) -> None:
        """QMovie 出新帧：缓存成 QPixmap 并触发重绘。"""
        if self._movie is None:
            return
        pixmap = self._movie.currentPixmap()
        if not pixmap.isNull():
            self._movie_frame = pixmap
            self.update()

    def _on_movie_finished(self) -> None:
        """一次播放结束：若仍悬停则从头循环，否则释放。"""
        if self._hovered and self._movie is not None:
            self._movie.start()
        else:
            self.stop_preview()

    def stop_preview(self) -> None:
        """停止并彻底释放 QMovie（幂等）。

        ``deleteLater`` 必须调 —— 只把引用置 None 的话，QMovie 对象与它已解码的帧
        仍挂在父对象树上，内存不会真正回收（这正是"挂几十张 GIF 后内存只涨不降"的成因）。
        """
        movie = self._movie
        self._movie = None
        self._movie_frame = None
        self._pending_play = False
        if movie is not None:
            try:
                movie.frameChanged.disconnect(self._on_movie_frame)
                movie.finished.disconnect(self._on_movie_finished)
            except (RuntimeError, TypeError):
                pass  # 已断开或对象已销毁，忽略
            movie.stop()
            movie.deleteLater()
        self.update()

    # ------------------------------------------------------------------ #
    # 绘制
    # ------------------------------------------------------------------ #

    def paintEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt 命名
        """自绘圆角底 + 居中图像 + 渐变悬停描边。

        用自绘而不是 ``QLabel``：可以精确控制圆角裁剪、悬停高亮与"动图/静图"
        两种来源的绘制路径，避免嵌套控件带来的额外布局开销。

        悬停的高亮不是"一刀切"地换颜色，而是按 ``_hover_t`` 插值：底色透明度
        与描边色都随动画推进，所以鼠标扫过时是一串连续的亮起，而不是硬切。
        """
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRect(0, 0, self._tile_size, self._tile_size)
        path = QPainterPath()
        path.addRoundedRect(rect.adjusted(1, 1, -1, -1), _RADIUS, _RADIUS)

        pressed = self._pressed_button is not None
        progress = 1.0 if pressed else self._hover_t

        # 背景：常态完全透明，悬停时按进度淡淡亮起
        painter.fillPath(path, QColor(192, 205, 255, 14))
        if pressed:
            painter.fillPath(path, _BG_PRESSED)
        elif progress > 0.001:
            painter.fillPath(path, _mix(QColor(255, 255, 255, 0), _BG_HOVER, progress))

        # 图像：有动图帧就画动图，否则画静态缩略图；按下时轻微缩小，制造"被按下去"的手感
        pixmap = self._movie_frame if self._movie_frame is not None else self._scaled_static()
        if pixmap is not None and not pixmap.isNull():
            painter.save()
            painter.setClipPath(path)
            target = QRect(0, 0, pixmap.width(), pixmap.height())
            target.moveCenter(rect.center())
            if pressed:
                shrink = 2
                target.adjust(shrink, shrink, -shrink, -shrink)
            painter.drawPixmap(target, pixmap)
            painter.restore()
        else:
            self._paint_placeholder(painter, rect)

        # 描边：常态极淡（只用于在深色底上界定格子），悬停渐变到 accent
        if pressed:
            pen = QPen(_BORDER_PRESSED, 1.8)
        elif progress > 0.001:
            pen = QPen(_mix(_BORDER_IDLE, _BORDER_HOVER, progress), 1.6)
        else:
            pen = QPen(_BORDER_IDLE, 1.0)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.end()

    def _paint_placeholder(self, painter: QPainter, rect: QRect) -> None:
        """缩略图缺失时画一个占位（emoji 或序号），避免出现空白格子。"""
        label = self._item.emoji or f"#{self._item.index:03d}"
        font = QFont(self.font())
        font.setPointSizeF(max(9.0, self._tile_size / 5.0))
        painter.setFont(font)
        painter.setPen(_TEXT_DIM)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)

    # ------------------------------------------------------------------ #
    # 交互
    # ------------------------------------------------------------------ #

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt 命名
        """记录按下的键，用于绘制按下态（真正的动作在 release 里派发）。"""
        self._pressed_button = event.button()
        self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt 命名
        """在格子内抬起才触发，避免"按下后移出再松开"的误操作。"""
        pressed = self._pressed_button
        self._pressed_button = None
        self.update()
        if pressed is None or event.button() != pressed:
            super().mouseReleaseEvent(event)
            return
        if not self.rect().contains(event.position().toPoint()):
            super().mouseReleaseEvent(event)
            return

        if event.button() == Qt.MouseButton.LeftButton:
            self.left_clicked.emit(self._pack, self._item)
        elif event.button() == Qt.MouseButton.RightButton:
            self.right_clicked.emit(self._pack, self._item)
        super().mouseReleaseEvent(event)

    def _build_tooltip(self) -> str:
        """tooltip：序号 + emoji + 类型，方便用户快速辨认。"""
        kind = "动图" if self._item.is_animated else "静态"
        parts = [f"#{self._item.index:03d}", kind]
        if self._item.emoji:
            parts.insert(0, self._item.emoji)
        if self._item.note:
            parts.append(self._item.note)
        return "  ".join(parts)
