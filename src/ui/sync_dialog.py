"""「同步到手机」弹窗（PC 端）：导出 StickerVault + 启动局域网服务 + 二维码。

流程：打开即后台导出 vault（不卡界面）→ 启动只读 HTTP 服务 → 生成包含
``{url, token, version}`` 的二维码，手机扫码后按 md5 差集增量拉取。
"""

from __future__ import annotations

import io
import json
import traceback
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.sync_server import SyncServer
from ..core.vault import VaultExporter, default_vault_dir
from ..models import AppConfig
from ..storage.library import PackStore

__all__ = ["SyncDialog"]


class _Signals(QObject):
    done = Signal(object, str)   # ExportStats|None, error
    busy = Signal(bool)


class _ExportWorker(QRunnable):
    def __init__(self, signals: _Signals, exporter: VaultExporter) -> None:
        super().__init__()
        self.signals = signals
        self._exporter = exporter

    def emit_safe(self, name, *args):
        try:
            getattr(self.signals, name).emit(*args)
            return True
        except (RuntimeError, AttributeError):
            return False

    def run(self) -> None:  # noqa: D401
        self.emit_safe("busy", True)
        try:
            stats = self._exporter.export()
            self.emit_safe("done", stats, "")
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self.emit_safe("done", None, f"导出失败：{type(exc).__name__}: {exc}"[:300])
        finally:
            self.emit_safe("busy", False)


def _pil_to_qpixmap(pil_image) -> QPixmap:
    buffer = io.BytesIO()
    pil_image.save(buffer, format="PNG")
    pix = QPixmap()
    pix.loadFromData(buffer.getvalue())
    return pix


class SyncDialog(QDialog):
    """同步到手机弹窗。"""

    def __init__(self, config: AppConfig, store: Optional[PackStore] = None,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = config
        self._store = store if store is not None else PackStore()
        self._vault_dir = default_vault_dir()
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._signals = _Signals(self)
        self._signals.done.connect(self._on_export_done)
        self._signals.busy.connect(self._set_busy)
        self._job_holder: list[QRunnable] = []
        self._server: Optional[SyncServer] = None
        self._qr_payload = ""

        self.setWindowTitle("同步到手机 — StickerVault")
        self.resize(460, 640)
        self.setMinimumWidth(420)
        self._build_ui()
        # 打开即导出 + 启动
        self._start()

    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        v = QVBoxLayout(self)
        v.setContentsMargins(16, 16, 16, 16)
        v.setSpacing(10)

        title = QLabel("用手机扫码，增量同步本地表情库")
        title.setStyleSheet("font-size:15px;font-weight:600;")
        v.addWidget(title)

        hint = QLabel(
            "仅在本机局域网内通信，不上传任何数据。\n"
            "若手机连不上，请在 Windows 防火墙放行本程序（专用网络）。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#9AA0A6;")
        v.addWidget(hint)

        self._qr_label = QLabel("正在导出并生成二维码…")
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._qr_label.setMinimumHeight(300)
        self._qr_label.setStyleSheet("background:#0E0F12;border-radius:12px;color:#9AA0A6;")
        v.addWidget(self._qr_label, 1)

        self._addr_label = QLabel("地址：—")
        self._addr_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._addr_label.setWordWrap(True)
        v.addWidget(self._addr_label)

        self._token_label = QLabel("Token：—")
        self._token_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        v.addWidget(self._token_label)

        rows = QHBoxLayout()
        self._regen_btn = QPushButton("重新导出并刷新")
        self._regen_btn.clicked.connect(self._start)
        rows.addWidget(self._regen_btn)
        self._copy_btn = QPushButton("复制连接信息")
        self._copy_btn.clicked.connect(self._copy_info)
        rows.addWidget(self._copy_btn)
        rows.addStretch(1)
        stop_btn = QPushButton("停止服务")
        stop_btn.clicked.connect(self._stop_server)
        rows.addWidget(stop_btn)
        v.addLayout(rows)

        self._status = QLabel("准备中…")
        self._status.setStyleSheet("color:#B8BDC4;")
        self._status.setWordWrap(True)
        v.addWidget(self._status)

    # ------------------------------------------------------------------ #
    def _start(self) -> None:
        self._qr_label.setText("正在导出并生成二维码…")
        self._status.setText("正在导出 StickerVault 并回填 md5…")
        exporter = VaultExporter(self._store, self._vault_dir)
        worker = _ExportWorker(self._signals, exporter)
        self._job_holder.append(worker)
        self._pool.start(worker)

    @Slot(object, str)
    def _on_export_done(self, stats, error: str) -> None:
        if error or stats is None:
            self._status.setText(error or "导出失败")
            self._qr_label.setText("导出失败，请查看状态信息")
            return
        # 启动（或复用）服务
        if self._server is None or not self._server.running:
            self._server = SyncServer(self._vault_dir)
        url, token = self._server.start()
        payload = self._server.payload()
        self._qr_payload = json.dumps(payload, ensure_ascii=False)
        self._addr_label.setText(f"地址：<b>{url}</b>")
        self._token_label.setText(f"Token：<code>{token}</code>")
        self._render_qr(self._qr_payload)
        self._status.setText("导出完成：" + stats.summary())

    def _render_qr(self, text: str) -> None:
        try:
            import qrcode

            qr = qrcode.QRCode(border=2, box_size=8)
            qr.add_data(text)
            qr.make(fit=True)
            image = qr.make_image(fill_color="#0E0E10", back_color="#FFFFFF").convert("RGB")
            pix = _pil_to_qpixmap(image)
            self._qr_label.setPixmap(pix.scaledToWidth(300, Qt.TransformationMode.SmoothTransformation))
        except Exception as exc:  # noqa: BLE001
            self._qr_label.setText(f"二维码生成失败：{type(exc).__name__}\n（可直接用下方地址+Token 手动连接）")
            self._status.setText(f"二维码生成失败：{exc}")

    def _copy_info(self) -> None:
        if self._server is None:
            return
        text = json.dumps(self._server.payload(), ensure_ascii=False, indent=2)
        QApplication.clipboard().setText(text)
        self._status.setText("已复制连接信息到剪贴板")

    def _stop_server(self) -> None:
        if self._server is not None:
            self._server.stop()
            self._server = None
        self._qr_label.setText("服务已停止")
        self._addr_label.setText("地址：—")
        self._token_label.setText("Token：—")
        self._status.setText("已停止局域网服务")

    def stop_service(self) -> None:
        """供主程序退出时调用。"""
        self._stop_server()

    @Slot(bool)
    def _set_busy(self, busy: bool) -> None:
        self._regen_btn.setEnabled(not busy)

    def closeEvent(self, event) -> None:  # noqa: N802
        # 关闭窗口即停止服务（想继续同步就保持窗口开着）
        self._stop_server()
        super().closeEvent(event)
