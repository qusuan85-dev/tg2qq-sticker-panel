"""「分类整理」页：本地分组管理 + 表情多选批量操作 + 中文标签编辑 + 拖放导入。

对应 V2 规格书 §三.模块4.1。左侧分组列表（新建 / 重命名 / 删除 / 上下移 / 拖拽排序），
右侧表情缩略图网格（Ctrl / Shift 多选、全选、批量移动 / 复制 / 删除 / 编辑标签），
并支持从资源管理器直接拖放图片 / GIF 到当前分组即时添加。

线程规则：批量移动 / 复制 / 删除会做磁盘文件搬运，全部在 ``QThreadPool`` 工作线程执行；
缩略图从已有的 128px PNG 读取（很小），网格刷新在 GUI 线程完成。
"""

from __future__ import annotations

import traceback
from typing import Callable, Optional

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..models import AppConfig, StickerItem, StickerPack
from ..storage.library import PackStore
from .theme import C, FS, SP, icon, set_prop

__all__ = ["CategoryTab"]

_ITEM_ROLE = int(Qt.ItemDataRole.UserRole)  # 存 item.index


def _btn(text: str, glyph: str = "", *, primary: bool = False, danger: bool = False,
         tip: str = "") -> QPushButton:
    """本页统一按钮：可选图标 + 语义色，避免每个按钮各写一遍 setObjectName。"""
    button = QPushButton(text)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    if primary:
        button.setObjectName("primary")
    elif danger:
        button.setObjectName("danger")
    if glyph:
        color = C.ACCENT_INK if primary else C.DANGER if danger else C.TEXT_2
        button.setIcon(icon(glyph, color, 14))
        button.setIconSize(QSize(14, 14))
    if tip:
        button.setToolTip(tip)
        button.setAccessibleName(tip)
    button.setMinimumHeight(30)
    return button


def _section(text: str) -> QLabel:
    """小节标题（与主题里的 ``role=section`` 对应）。"""
    label = QLabel(text)
    label.setProperty("role", "section")
    return label


# --------------------------------------------------------------------------- #
# 可接收外部文件拖放的网格
# --------------------------------------------------------------------------- #
class _DropListWidget(QListWidget):
    """支持从资源管理器拖放图片/GIF 的网格。"""

    files_dropped = Signal(list)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
            # 展开文件夹为其中的文件
            import os
            from pathlib import Path

            expanded: list[str] = []
            for p in paths:
                if os.path.isdir(p):
                    for root, _dirs, files in os.walk(p):
                        for name in files:
                            expanded.append(str(Path(root) / name))
                else:
                    expanded.append(p)
            if expanded:
                self.files_dropped.emit(expanded)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)


# --------------------------------------------------------------------------- #
# 工作线程
# --------------------------------------------------------------------------- #
class _BatchSignals(QObject):
    done = Signal(str)     # 成功提示（中文）
    error = Signal(str)    # 中文错误
    busy = Signal(bool)


class _BatchWorker(QRunnable):
    """在后台执行一次批量操作（返回提示字符串）。"""

    def __init__(self, signals: _BatchSignals, fn: Callable[[], str]) -> None:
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
        self.emit_safe("busy", True)
        try:
            message = self._fn()
            self.emit_safe("done", message or "完成")
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.emit_safe("error", f"操作失败：{type(exc).__name__}: {exc}"[:300])
        finally:
            self.emit_safe("busy", False)


# --------------------------------------------------------------------------- #
# 标签编辑对话框
# --------------------------------------------------------------------------- #
class _TagDialog(QDialog):
    """编辑单张/多张表情的中文关键词标签（逗号或空格分隔）。"""

    def __init__(self, current: list[str], multi: bool, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("编辑中文关键词标签")
        self.setMinimumWidth(360)
        layout = QVBoxLayout(self)
        tip = "多张表情将统一设置为同一组标签。" if multi else "用逗号 / 空格分隔多个关键词，例如：猫 开心 得意"
        layout.addWidget(QLabel(tip))
        self._edit = QLineEdit(" ".join(current))
        self._edit.setPlaceholderText("猫 开心 得意")
        layout.addWidget(self._edit)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def tags(self) -> list[str]:
        raw = self._edit.text().replace("，", " ").replace(",", " ")
        seen: set[str] = set()
        result: list[str] = []
        for tok in raw.split():
            tok = tok.strip()
            if tok and tok not in seen:
                seen.add(tok)
                result.append(tok)
        return result


# --------------------------------------------------------------------------- #
# 页签
# --------------------------------------------------------------------------- #
class CategoryTab(QWidget):
    """分类整理页。"""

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
        self._signals = _BatchSignals(self)
        self._signals.done.connect(self._on_batch_done)
        self._signals.error.connect(self._on_batch_error)
        self._signals.busy.connect(self._set_busy)
        self._job_holder: list[QRunnable] = []
        self._packs: list[StickerPack] = []
        self._current: Optional[StickerPack] = None
        self._build_ui()

    # ------------------------------------------------------------------ #
    # 界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 4)
        outer.setSpacing(0)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(10)

        # ---- 左侧：分组列表 ----
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(SP.MD)
        lv.addWidget(_section("分组"))
        self._group_list = QListWidget()
        self._group_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self._group_list.setUniformItemSizes(True)
        # 套图名可能很长：右端省略号比"直接截断到半个字"更易读
        self._group_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._group_list.setWordWrap(False)
        # 横向滚动条在这里没有意义（只会让列表底部多一条"多余的线"）
        self._group_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._group_list.currentRowChanged.connect(self._on_group_selected)
        self._group_list.model().rowsMoved.connect(self._persist_group_order)
        lv.addWidget(self._group_list, 1)

        grp_btns = QHBoxLayout()
        grp_btns.setSpacing(SP.SM)
        self._new_btn = _btn("新建", "add", primary=True)
        self._new_btn.clicked.connect(self._create_group)
        self._rename_btn = _btn("重命名", "tag")
        self._rename_btn.clicked.connect(self._rename_group)
        self._del_group_btn = _btn("删除", "delete", danger=True)
        self._del_group_btn.clicked.connect(self._delete_group)
        for button in (self._new_btn, self._rename_btn, self._del_group_btn):
            grp_btns.addWidget(button)
        lv.addLayout(grp_btns)

        order_btns = QHBoxLayout()
        order_btns.setSpacing(SP.SM)
        self._up_btn = _btn("", "up_arrow", tip="上移")
        self._up_btn.clicked.connect(lambda: self._move_group(-1))
        self._down_btn = _btn("", "down_arrow", tip="下移")
        self._down_btn.clicked.connect(lambda: self._move_group(1))
        for button in (self._up_btn, self._down_btn):
            button.setFixedWidth(38)
            order_btns.addWidget(button)
        order_btns.addStretch(1)
        order_note = QLabel("拖拽可排序", left)
        order_note.setProperty("role", "caption")
        order_btns.addWidget(order_note)
        lv.addLayout(order_btns)
        splitter.addWidget(left)

        # ---- 右侧：表情网格 ----
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(SP.LG, 0, 0, 0)
        rv.setSpacing(SP.MD)

        title_row = QHBoxLayout()
        title_row.setSpacing(SP.MD)
        self._title_label = QLabel("请选择左侧分组", right)
        self._title_label.setProperty("role", "h2")
        title_row.addWidget(self._title_label)
        self._count_pill = QLabel("", right)
        self._count_pill.setObjectName("pill")
        self._count_pill.setVisible(False)
        title_row.addWidget(self._count_pill)
        title_row.addStretch(1)
        rv.addLayout(title_row)

        self._grid = _DropListWidget()
        self._grid.setViewMode(QListWidget.ViewMode.IconMode)
        self._grid.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._grid.setMovement(QListWidget.Movement.Static)
        self._grid.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._grid.setIconSize(QSize(64, 64))
        self._grid.setGridSize(QSize(88, 104))
        self._grid.setSpacing(2)
        self._grid.files_dropped.connect(self._on_files_dropped)
        rv.addWidget(self._grid, 1)

        ops = QHBoxLayout()
        ops.setSpacing(SP.SM)
        self._select_all_btn = _btn("全选", "check")
        self._select_all_btn.clicked.connect(self._grid.selectAll)
        self._move_btn = _btn("移动到…", "right")
        self._move_btn.clicked.connect(self._batch_move)
        self._copy_btn = _btn("复制到…", "copy")
        self._copy_btn.clicked.connect(self._batch_copy)
        self._tag_btn = _btn("编辑标签", "tag")
        self._tag_btn.clicked.connect(self._batch_tag)
        self._del_items_btn = _btn("批量删除", "delete", danger=True)
        self._del_items_btn.clicked.connect(self._batch_delete)
        for button in (self._select_all_btn, self._move_btn, self._copy_btn,
                       self._tag_btn, self._del_items_btn):
            ops.addWidget(button)
        ops.addStretch(1)
        rv.addLayout(ops)

        self._status = QLabel("提示：可把图片 / GIF 直接拖到此处导入当前分组", right)
        self._status.setProperty("role", "caption")
        self._status.setWordWrap(True)
        rv.addWidget(self._status)
        splitter.addWidget(right)

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([216, 620])
        outer.addWidget(splitter)

    # ------------------------------------------------------------------ #
    # 刷新
    # ------------------------------------------------------------------ #
    def set_config(self, config: AppConfig) -> None:
        """配置变更（转码参数可能变了，拖放导入会用到）。"""
        self._config = config

    def refresh(self) -> None:
        """重新读取分组列表并尽量保持当前选中项。"""
        keep = self._current.name if self._current else None
        try:
            self._packs = self._store.list_packs()
        except Exception:  # noqa: BLE001
            self._packs = []
        self._group_list.blockSignals(True)
        self._group_list.clear()
        for pack in self._packs:
            title = pack.title or pack.name
            # 手动截断而不是只依赖 elide：Qt 在"图标模式 + 无 sizeHint"时偶尔
            # 会把文字直接裁掉（连省略号都没有），先截好更稳
            label = f"{title}  ({pack.sticker_count})"
            if len(label) > 24:
                label = label[:23] + "…"
            if pack.source != "telegram":
                label = "★ " + label
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, pack.name)
            item.setToolTip(f"来源：{pack.source}  ·  可编辑：{'是' if pack.is_editable else '否'}")
            self._group_list.addItem(item)
        self._group_list.blockSignals(False)
        # 恢复选中
        target_row = 0
        for row in range(self._group_list.count()):
            if self._group_list.item(row).data(Qt.ItemDataRole.UserRole) == keep:
                target_row = row
                break
        if self._group_list.count():
            self._group_list.setCurrentRow(target_row)
        else:
            self._current = None
            self._grid.clear()
            self._title_label.setText("还没有分组")
            self._count_pill.setVisible(False)
            self._status.setText("点左侧「新建」创建第一个分组，之后就能把表情拖进来整理。")

    @Slot(int)
    def _on_group_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._packs):
            self._current = None
            return
        # 用当前行对应的 pack（与下拉顺序一致）
        name = self._group_list.item(row).data(Qt.ItemDataRole.UserRole)
        pack = next((p for p in self._packs if p.name == name), None)
        self._current = pack
        self._load_items()

    def _load_items(self) -> None:
        self._grid.clear()
        pack = self._current
        if pack is None:
            self._title_label.setText("请选择左侧分组")
            self._count_pill.setVisible(False)
            return
        editable_hint = "" if pack.is_editable else "（Telegram 来源，改名/删除受限）"
        self._title_label.setText(pack.title or pack.name)
        self._title_label.setToolTip(f"{pack.name}  {editable_hint}".strip())
        self._count_pill.setText(f"{len(pack.items)} 张")
        self._count_pill.setVisible(True)
        self._rename_btn.setEnabled(True)
        self._del_group_btn.setEnabled(pack.is_editable)
        for item in pack.items:
            qitem = QListWidgetItem()
            thumb = self._store.thumb_path(pack, item)
            if thumb is not None:
                qitem.setIcon(QIcon(str(thumb)))
            # 只在真的有标签时显示文字：默认 emoji 全是 😀，一格一个笑脸反而是噪音
            qitem.setText(item.tags[0] if item.tags else "")
            qitem.setData(_ITEM_ROLE, item.index)
            tips = [f"#{item.index:03d}"]
            if item.emoji:
                tips.append(item.emoji)
            if item.tags:
                tips.append("标签：" + "、".join(item.tags))
            qitem.setToolTip("  ".join(tips))
            qitem.setSizeHint(QSize(84, 92))
            self._grid.addItem(qitem)

    # ------------------------------------------------------------------ #
    # 分组操作
    # ------------------------------------------------------------------ #
    @Slot()
    def _create_group(self) -> None:
        name, ok = QInputDialog.getText(self, "新建分类", "分组名（英文/数字/下划线）：")
        if not ok or not name.strip():
            return
        title, ok2 = QInputDialog.getText(self, "新建分类", "显示标题（可留空）：")
        try:
            self._store.create_pack(name.strip(), (title or name).strip(), source="custom")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "新建失败", f"{exc}")
            return
        self.refresh()
        self.packs_changed.emit()

    @Slot()
    def _rename_group(self) -> None:
        pack = self._current
        if pack is None:
            return
        new_name, ok = QInputDialog.getText(self, "重命名分组", "新分组名：", text=pack.name)
        if not ok or not new_name.strip() or new_name.strip() == pack.name:
            return
        new_title, ok2 = QInputDialog.getText(self, "重命名分组", "显示标题：", text=pack.title)
        try:
            self._store.rename_pack(pack.name, new_name.strip(), new_title if ok2 else None)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "重命名失败", f"{exc}")
            return
        self.refresh()
        self.packs_changed.emit()

    @Slot()
    def _delete_group(self) -> None:
        pack = self._current
        if pack is None:
            return
        if QMessageBox.question(
            self, "删除分组",
            f"确定删除分组【{pack.title or pack.name}】及其全部 {len(pack.items)} 张表情吗？\n此操作不可撤销。",
        ) != QMessageBox.StandardButton.Yes:
            return
        if not self._store.delete_pack(pack.name):
            QMessageBox.warning(self, "删除失败", "分组删除失败（可能被占用）")
            return
        self._current = None
        self.refresh()
        self.packs_changed.emit()

    def _move_group(self, delta: int) -> None:
        row = self._group_list.currentRow()
        if row < 0:
            return
        new_row = row + delta
        if not (0 <= new_row < self._group_list.count()):
            return
        item = self._group_list.takeItem(row)
        self._group_list.insertItem(new_row, item)
        self._group_list.setCurrentRow(new_row)
        self._persist_group_order()

    @Slot()
    def _persist_group_order(self) -> None:
        names = [self._group_list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self._group_list.count())]
        try:
            self._store.reorder(names)
        except Exception:  # noqa: BLE001
            return
        self.packs_changed.emit()

    # ------------------------------------------------------------------ #
    # 批量操作
    # ------------------------------------------------------------------ #
    def _selected_indexes(self) -> list[int]:
        return [self._grid.item(i).data(_ITEM_ROLE) for i in range(self._grid.count())
                if self._grid.item(i).isSelected()]

    def _ask_target(self, title: str) -> Optional[str]:
        names = [p.name for p in self._packs]
        text, ok = QInputDialog.getItem(
            self, title, "目标分组（可直接输入新名字）：", names, 0, True
        )
        if not ok:
            return None
        return (text or "").strip() or None

    @Slot()
    def _batch_move(self) -> None:
        pack = self._current
        indexes = self._selected_indexes()
        if pack is None or not indexes:
            self._status.setText("请先选择要移动的表情")
            return
        target = self._ask_target("移动到分组")
        if not target or target == pack.name:
            return
        src = pack.name
        self._run_batch(lambda: self._do_move(src, indexes, target))

    def _do_move(self, src: str, indexes: list[int], target: str) -> str:
        moved, _created = self._store.move_items(src, indexes, target)
        return f"已移动 {moved} 张到【{target}】"

    @Slot()
    def _batch_copy(self) -> None:
        pack = self._current
        indexes = self._selected_indexes()
        if pack is None or not indexes:
            self._status.setText("请先选择要复制的表情")
            return
        target = self._ask_target("复制到分组")
        if not target:
            return
        src = pack.name
        self._run_batch(lambda: self._do_copy(src, indexes, target))

    def _do_copy(self, src: str, indexes: list[int], target: str) -> str:
        copied, _created = self._store.copy_items(src, indexes, target)
        return f"已复制 {copied} 张到【{target}】"

    @Slot()
    def _batch_delete(self) -> None:
        pack = self._current
        indexes = self._selected_indexes()
        if pack is None or not indexes:
            self._status.setText("请先选择要删除的表情")
            return
        if QMessageBox.question(
            self, "批量删除", f"确定删除选中的 {len(indexes)} 张表情吗？此操作不可撤销。"
        ) != QMessageBox.StandardButton.Yes:
            return
        src = pack.name
        self._run_batch(lambda: self._do_delete(src, indexes))

    def _do_delete(self, src: str, indexes: list[int]) -> str:
        removed = self._store.delete_items(src, indexes)
        return f"已删除 {removed} 张"

    @Slot()
    def _batch_tag(self) -> None:
        pack = self._current
        indexes = self._selected_indexes()
        if pack is None or not indexes:
            self._status.setText("请先选择要编辑标签的表情")
            return
        current: list[str] = []
        if len(indexes) == 1:
            for it in pack.items:
                if it.index == indexes[0]:
                    current = list(it.tags)
                    break
        dlg = _TagDialog(current, multi=len(indexes) > 1, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        tags = dlg.tags()
        src = pack.name
        self._run_batch(lambda: self._do_tag(src, indexes, tags))

    def _do_tag(self, src: str, indexes: list[int], tags: list[str]) -> str:
        count = 0
        for idx in indexes:
            if self._store.set_tags(src, idx, tags):
                count += 1
        return f"已为 {count} 张表情设置标签：{'、'.join(tags) if tags else '（已清空）'}"

    @Slot(list)
    def _on_files_dropped(self, files: list[str]) -> None:
        pack = self._current
        if pack is None:
            self._status.setText("请先选择一个分组，再拖入图片")
            return
        pack_name = pack.name
        self._status.setText(f"正在导入 {len(files)} 个文件到【{pack_name}】…")
        self._run_batch(lambda: self._do_import_files(pack_name, files), refresh_only=True)

    def _do_import_files(self, pack_name: str, files: list[str]) -> str:
        from ..core.converter import ConversionSettings
        from ..core.qq_importer import StickerImporter, build_sources_from_paths

        sources = build_sources_from_paths(files)
        importer = StickerImporter(self._store, ConversionSettings.from_config(self._config))
        outcome = importer.import_sources(sources, pack_name)
        return f"拖放导入：{outcome.summary()}"

    # ------------------------------------------------------------------ #
    # 批量线程
    # ------------------------------------------------------------------ #
    def _run_batch(self, fn: Callable[[], str], refresh_only: bool = False) -> None:
        worker = _BatchWorker(self._signals, fn)
        self._job_holder.append(worker)
        self._pool.start(worker)

    @Slot(str)
    def _on_batch_done(self, message: str) -> None:
        self._status.setText(message)
        self.refresh()
        self.packs_changed.emit()

    @Slot(str)
    def _on_batch_error(self, message: str) -> None:
        self._status.setText(message)

    @Slot(bool)
    def _set_busy(self, busy: bool) -> None:
        for btn in (self._new_btn, self._rename_btn, self._del_group_btn, self._up_btn, self._down_btn,
                    self._select_all_btn, self._move_btn, self._copy_btn, self._tag_btn, self._del_items_btn):
            btn.setEnabled(not busy)
