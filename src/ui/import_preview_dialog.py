"""扫描结果预览与勾选确认弹窗（V2.1，规格书 §三.2）。

流程：QQ 缓存「轻量扫描」得到候选 :class:`SourceFile` 列表后，先弹本窗口让用户预览、
勾选、排序、选择目标分类，确认后才真正转码入库 —— 避免"盲扫直接入库"不可控。

要点
----
* **不卡界面**：缩略图按页生成（每页 ≤120 张），超过则分页，避免一次创建上千控件。
* 每格显示：静态首帧缩略图、勾选状态、格式角标（GIF/PNG/WEBP）、分辨率。
* 点击切换勾选，``Shift`` 连选；顶部快捷选择：全选 / 取消全选 / 反选 / 仅选动图 / 仅选静图。
* 排序：按时间从新到旧 / 按体积从大到小。
* 底部选择目标分类（现有或新建），主按钮显示"导入已选中的 N 张表情"。
"""

from __future__ import annotations

import io
from pathlib import Path
from typing import Optional

from PIL import Image
from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.qq_importer import SourceFile

__all__ = ["ImportPreviewDialog"]

_PAGE_SIZE = 120
_ROLE = int(Qt.ItemDataRole.UserRole)  # 全局索引


def _make_thumb(path: Path, size: int = 64) -> QPixmap:
    """生成静态首帧缩略图 QPixmap（失败返回空）。"""
    try:
        with Image.open(path) as img:
            img.seek(0)
            frame = img.convert("RGBA")
            frame.thumbnail((size, size), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            frame.save(buffer, format="PNG", optimize=True)
        pix = QPixmap()
        pix.loadFromData(buffer.getvalue())
        return pix
    except (OSError, ValueError):
        return QPixmap()


class ImportPreviewDialog(QDialog):
    """扫描结果预览 / 勾选确认对话框。

    :param candidates: 候选源文件（已做杂图过滤、变体合并、库内去重后的"新"条目）。
    :param filtered: 被过滤掉的杂图/碎片数量（仅用于统计展示）。
    :param skipped_existing: 本地库中已存在而跳过的数量（仅用于统计展示）。
    :param pack_names: 现有分类名列表（供下拉选择）。
    :param default_pack: 目标分类默认值。
    """

    def __init__(
        self,
        candidates: list[SourceFile],
        *,
        filtered: int = 0,
        skipped_existing: int = 0,
        existing_keys: Optional[set[str]] = None,
        pack_names: Optional[list[str]] = None,
        default_pack: str = "qq_collection",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("扫描结果预览 — 勾选要导入的表情")
        self.resize(880, 640)
        self.setMinimumSize(720, 520)

        self._all: list[SourceFile] = list(candidates)
        self._filtered = filtered
        self._skipped_existing = skipped_existing
        self._existing_keys = existing_keys or set()
        self._pack_names = pack_names or []
        self._default_pack = default_pack

        self._thumb_cache: dict[str, QPixmap] = {}
        self._checked: dict[str, bool] = {}   # key → 勾选态
        self._last_key: Optional[str] = None
        self._last_state: bool = True
        self._page = 0
        self._sort_mode = "time"               # time | size

        # 结果（exec() 返回 Accepted 后由调用方读取）
        self.result_sources: list[SourceFile] = []
        self.result_pack: str = default_pack

        for sf in self._all:
            # 库中已存在的默认不勾选（仅"已存在"提示，用户仍可手动勾选重下）
            self._checked[self._key(sf)] = self._key(sf) not in self._existing_keys

        self._build_ui()
        self._render_page()

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    @staticmethod
    def _key(sf: SourceFile) -> str:
        return sf.md5 or str(sf.path)

    def _sorted_candidates(self) -> list[SourceFile]:
        if self._sort_mode == "size":
            return sorted(self._all, key=lambda c: c.size, reverse=True)
        return sorted(self._all, key=lambda c: c.mtime, reverse=True)

    def _selected_list(self) -> list[SourceFile]:
        return [c for c in self._all if self._checked.get(self._key(c))]

    # ------------------------------------------------------------------ #
    # 界面
    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(8)

        # 统计
        total = len(self._all)
        self._stats = QLabel(
            f"共发现 <b>{total}</b> 张新表情"
            f"（已过滤杂图 <b>{self._filtered}</b> 张、跳过库中已存在 <b>{self._skipped_existing}</b> 张）"
        )
        self._stats.setTextFormat(Qt.TextFormat.RichText)
        outer.addWidget(self._stats)

        # 工具栏
        bar = QHBoxLayout()
        for text, slot in (
            ("全选", lambda: self._set_all(True)),
            ("取消全选", lambda: self._set_all(False)),
            ("反选", self._invert),
            ("仅选动图", lambda: self._set_by_anim(True)),
            ("仅选静图", lambda: self._set_by_anim(False)),
        ):
            b = QPushButton(text)
            b.clicked.connect(slot)
            bar.addWidget(b)
        bar.addStretch(1)
        bar.addWidget(QLabel("排序："))
        self._sort_combo = QComboBox()
        self._sort_combo.addItem("按时间从新到旧", "time")
        self._sort_combo.addItem("按体积从大到小", "size")
        self._sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        bar.addWidget(self._sort_combo)
        outer.addLayout(bar)

        # 预览网格
        self._grid = QListWidget()
        self._grid.setViewMode(QListWidget.ViewMode.IconMode)
        self._grid.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._grid.setMovement(QListWidget.Movement.Static)
        self._grid.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self._grid.setIconSize(QSize(64, 64))
        self._grid.setGridSize(QSize(96, 108))
        self._grid.setSpacing(4)
        self._grid.itemClicked.connect(self._on_item_clicked)
        outer.addWidget(self._grid, 1)

        # 分页
        page_bar = QHBoxLayout()
        self._prev_btn = QPushButton("上一页")
        self._prev_btn.clicked.connect(lambda: self._change_page(-1))
        self._page_label = QLabel("")
        self._next_btn = QPushButton("下一页")
        self._next_btn.clicked.connect(lambda: self._change_page(1))
        page_bar.addStretch(1)
        page_bar.addWidget(self._prev_btn)
        page_bar.addWidget(self._page_label)
        page_bar.addWidget(self._next_btn)
        page_bar.addStretch(1)
        outer.addLayout(page_bar)

        # 底部确认
        confirm = QHBoxLayout()
        confirm.addWidget(QLabel("导入到分类："))
        self._pack_combo = QComboBox()
        self._pack_combo.setEditable(True)
        self._pack_combo.setMinimumWidth(240)
        self._pack_combo.addItems(self._pack_names)
        self._pack_combo.setCurrentText(self._default_pack)
        confirm.addWidget(self._pack_combo, 1)
        self._ok_btn = QPushButton("导入已选中的 0 张表情")
        self._ok_btn.setMinimumHeight(34)
        self._ok_btn.setEnabled(False)
        self._ok_btn.clicked.connect(self._on_confirm)
        confirm.addWidget(self._ok_btn)
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        confirm.addWidget(cancel_btn)
        outer.addLayout(confirm)

    # ------------------------------------------------------------------ #
    # 渲染
    # ------------------------------------------------------------------ #
    def _page_count(self) -> int:
        total = len(self._sorted_candidates())
        return max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)

    def _render_page(self) -> None:
        from PySide6.QtWidgets import QApplication

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self._grid.clear()
            ordered = self._sorted_candidates()
            total = len(ordered)
            pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
            self._page = max(0, min(self._page, pages - 1))
            start = self._page * _PAGE_SIZE
            end = min(start + _PAGE_SIZE, total)
            for global_index in range(start, end):
                sf = ordered[global_index]
                item = QListWidgetItem()
                item.setIcon(QIcon(self._thumb(sf)))
                item.setData(_ROLE, global_index)
                item.setSizeHint(QSize(92, 104))
                rel = sf.rel_path or sf.path.name
                kb = sf.size / 1024.0
                item.setToolTip(
                    f"相对路径：{rel}\n"
                    f"文件名：{sf.path.name}\n"
                    f"分辨率：{sf.resolution_label or '未知'}（{sf.format_label}）\n"
                    f"体积：{kb:.1f} KB"
                )
                self._apply_item_visual(item, sf)
                self._grid.addItem(item)
            self._page_label.setText(f"第 {self._page + 1} / {pages} 页（共 {total} 张）")
            self._prev_btn.setEnabled(self._page > 0)
            self._next_btn.setEnabled(self._page < pages - 1)
        finally:
            QApplication.restoreOverrideCursor()
        self._update_ok()

    def _thumb(self, sf: SourceFile) -> QPixmap:
        key = self._key(sf)
        cached = self._thumb_cache.get(key)
        if cached is None:
            cached = _make_thumb(sf.path)
            self._thumb_cache[key] = cached
        return cached

    def _apply_item_visual(self, item: QListWidgetItem, sf: SourceFile) -> None:
        key = self._key(sf)
        checked = self._checked.get(key, False)
        mark = "☑" if checked else "☐"
        suffix = " ·已存在" if key in self._existing_keys else ""
        item.setText(f"{mark} {sf.format_label} {sf.resolution_label}{suffix}")
        item.setForeground(
            Qt.GlobalColor.white if checked else Qt.GlobalColor.gray
        )

    def _refresh_visuals(self) -> None:
        ordered = self._sorted_candidates()
        for i in range(self._grid.count()):
            item = self._grid.item(i)
            gi = item.data(_ROLE)
            if gi is not None and 0 <= gi < len(ordered):
                self._apply_item_visual(item, ordered[gi])
        self._update_ok()

    # ------------------------------------------------------------------ #
    # 交互
    # ------------------------------------------------------------------ #
    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        ordered = self._sorted_candidates()
        gi = item.data(_ROLE)
        if gi is None or not (0 <= gi < len(ordered)):
            return
        sf = ordered[gi]
        key = self._key(sf)
        new_state = not self._checked.get(key, False)

        # Shift 连选：把上次点击到当前之间的项统一设成上次的状态
        from PySide6.QtWidgets import QApplication

        shift = bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier)
        if shift and self._last_key is not None:
            last_index = None
            for idx, c in enumerate(ordered):
                if self._key(c) == self._last_key:
                    last_index = idx
                    break
            if last_index is not None:
                lo, hi = sorted((last_index, gi))
                for idx in range(lo, hi + 1):
                    self._checked[self._key(ordered[idx])] = self._last_state
                self._last_key = key
                self._refresh_visuals()
                return

        self._checked[key] = new_state
        self._last_key = key
        self._last_state = new_state
        self._apply_item_visual(item, sf)
        self._update_ok()

    def _set_all(self, state: bool) -> None:
        for sf in self._all:
            self._checked[self._key(sf)] = state
        self._refresh_visuals()

    def _invert(self) -> None:
        for sf in self._all:
            k = self._key(sf)
            self._checked[k] = not self._checked.get(k, False)
        self._refresh_visuals()

    def _set_by_anim(self, animated: bool) -> None:
        for sf in self._all:
            self._checked[self._key(sf)] = (sf.is_animated == animated)
        self._refresh_visuals()

    def _on_sort_changed(self, _index: int) -> None:
        self._sort_mode = self._sort_combo.currentData() or "time"
        self._page = 0
        self._render_page()

    def _change_page(self, delta: int) -> None:
        self._page += delta
        self._render_page()

    def _update_ok(self) -> None:
        count = len(self._selected_list())
        self._ok_btn.setText(f"导入已选中的 {count} 张表情")
        self._ok_btn.setEnabled(count > 0)

    def _on_confirm(self) -> None:
        selected = self._selected_list()
        if not selected:
            return
        self.result_sources = selected
        self.result_pack = (self._pack_combo.currentText() or self._default_pack).strip() or self._default_pack
        self.accept()
