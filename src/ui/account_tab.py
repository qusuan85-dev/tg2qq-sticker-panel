"""「账号同步」页：登录自己的 Telegram 账号，一键拉取账号里已安装的贴纸包。

为什么需要单独一页
------------------
Bot API 只能按短名查询贴纸包，**无法枚举"这个用户安装了哪些贴纸包"**。要做到
"登录账号 → 看到我所有的表情包 → 批量导入"，必须走 MTProto 用户登录
（``src/core/account_sync.py``），代价是要求用户提供 ``api_id`` / ``api_hash``
（在 https://my.telegram.org 免费申请）并完成一次手机验证码登录。

本页承担的交互：
  1. 填写 api_id / api_hash 并保存；
  2. 输入手机号 → 发送验证码 → 输入验证码（可选两步验证密码）→ 登录；
  3. 列出账号里的套图（含数量/归档标记），勾选后批量导入本地库；
  4. 注销账号（删除本地 session）。

线程规则与本项目其它页一致：**网络与登录全部在工作线程**，结果通过 Qt 信号回主线程，
绝不在 GUI 线程阻塞等待 Telegram。
"""

from __future__ import annotations

import threading
import traceback
from typing import Optional

from PySide6.QtCore import QObject, QSize, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core import account_sync
from .theme import C, FS, SP, icon, set_prop

__all__ = ["AccountTab"]


def _tint(label: QLabel, state: str) -> None:
    """按语义切换文字颜色（dim / ok / warn / danger / normal），统一走主题令牌。"""
    set_prop(label, "state", "" if state == "normal" else state)


def _step_card(parent: QWidget, step: str, title: str, desc: str = "") -> tuple[QFrame, QVBoxLayout]:
    """一张带编号的步骤卡片：把"三步走"的流程在视觉上切成三段。

    原来是三个灰边框 QGroupBox 挨着排，用户很难一眼看出这是"先做 1 才能用 2"的顺序；
    编号胶囊 + 独立卡片让先后关系变得明确。
    """
    card = QFrame(parent)
    card.setObjectName("StepCard")
    layout = QVBoxLayout(card)
    layout.setContentsMargins(SP.XL, SP.LG, SP.XL, SP.XL)
    layout.setSpacing(SP.MD)

    head = QHBoxLayout()
    head.setSpacing(SP.MD)
    badge = QLabel(step, card)
    badge.setObjectName("pill")
    badge.setStyleSheet(
        f"background: rgba(46, 196, 182, 0.14); color: {C.ACCENT};"
        f"border: 1px solid rgba(46, 196, 182, 0.28); border-radius: 9px;"
        f"padding: 1px 8px; font-size: {FS.CAPTION}px; font-weight: 600;"
    )
    head.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
    heading = QLabel(title, card)
    heading.setProperty("role", "h2")
    head.addWidget(heading, 1)
    layout.addLayout(head)

    if desc:
        caption = QLabel(desc, card)
        caption.setProperty("role", "caption")
        caption.setWordWrap(True)
        layout.addWidget(caption)
    return card, layout


# --------------------------------------------------------------------------- #
# 工作线程
# --------------------------------------------------------------------------- #


class _Signals(QObject):
    """工作线程 → GUI 线程的唯一通道。"""

    code_sent = Signal(str, str)        # phone_code_hash, 提示信息（可为空）
    logged_in = Signal(str)             # "user_id|username|first_name"
    packs_loaded = Signal(object)       # list[AccountPack]
    import_progress = Signal(str, int, int, str)
    import_done = Signal(object)        # list[tuple[name, ok, msg]]
    error = Signal(str, str)            # 中文错误, kind
    busy = Signal(bool)                 # True=开始忙, False=空闲
    auth_state = Signal(bool)           # 登录态探测结果


class _SafeRunnable(QRunnable):
    """带容错发射的 QRunnable（窗口销毁后工作线程仍在跑时不炸）。"""

    signals: _Signals

    def emit_safe(self, name: str, *args: object) -> bool:
        """安全发射；信号对象已销毁时返回 False。"""
        try:
            getattr(self.signals, name).emit(*args)
            return True
        except (RuntimeError, AttributeError):
            return False


def _friendly(exc: BaseException) -> tuple[str, str]:
    """把异常翻译成 (中文信息, kind)。"""
    message = getattr(exc, "message", None)
    kind = getattr(exc, "kind", "") or ""
    if message:
        return str(message), str(kind)
    if isinstance(exc, account_sync.AccountError):
        return str(exc), kind
    return f"{type(exc).__name__}: {exc}", kind


class _Worker(_SafeRunnable):
    """执行一个账号操作（动作名 + 参数）。"""

    def __init__(self, signals: _Signals, action: str, **kwargs: object) -> None:
        super().__init__()
        self.signals = signals
        self._action = action
        self._kwargs = kwargs

    def run(self) -> None:  # noqa: D401 - QRunnable 协议
        self.emit_safe("busy", True)
        try:
            if self._action == "send_code":
                self._send_code()
            elif self._action == "sign_in":
                self._sign_in()
            elif self._action == "list":
                self._list()
            elif self._action == "import":
                self._import()
            elif self._action == "logout":
                account_sync.AccountClient().log_out()
                self.emit_safe("code_sent", "", "已注销，本地会话已删除")
            elif self._action == "save_credentials":
                account_sync.save_credentials(int(self._kwargs["api_id"]), str(self._kwargs["api_hash"]))
                self.emit_safe("code_sent", "", "api_id / api_hash 已保存")
            elif self._action == "check_auth":
                # 注意：有 session 时这一步会联网（最长 15 秒），所以必须在线程池里跑
                self.emit_safe("auth_state", account_sync.AccountClient().is_authorized())
        except BaseException as exc:  # noqa: BLE001 - 全部转成中文提示
            message, kind = _friendly(exc)
            if kind != "password_required":
                traceback.print_exc()
            self.emit_safe("error", message, kind)
        finally:
            self.emit_safe("busy", False)

    # -- 各动作 ------------------------------------------------------- #
    def _send_code(self) -> None:
        result = account_sync.AccountClient().send_code(str(self._kwargs["phone"]))
        self.emit_safe("code_sent", str(result.get("phone_code_hash", "")),
                       "验证码已发送，请查收 Telegram 内消息" if result.get("type") != "password" else "请输入两步验证密码")

    def _sign_in(self) -> None:
        info = account_sync.AccountClient().sign_in(
            str(self._kwargs["phone"]),
            str(self._kwargs["code"]),
            str(self._kwargs["phone_code_hash"]),
            password=str(self._kwargs.get("password", "")),
        )
        self.emit_safe("logged_in", f"{info.user_id}|{info.username}|{info.first_name}")

    def _list(self) -> None:
        packs = account_sync.AccountClient().list_installed_packs(
            include_archived=bool(self._kwargs.get("include_archived", False))
        )
        self.emit_safe("packs_loaded", packs)

    def _import(self) -> None:
        names = list(self._kwargs.get("names") or [])   # type: ignore[arg-type]
        # 这里复用阶段 2 的导入流水线：账号同步只负责"知道名字"，下载仍走 Bot API
        from ..core.pipeline import ImportPipeline
        from ..models import AppConfig
        from ..storage.library import PackStore

        config = AppConfig.default()
        try:
            from ..config import load_config

            config = load_config()
        except Exception:  # noqa: BLE001
            pass
        if not config.has_token:
            raise account_sync.AccountError(
                "导入贴纸需要 Bot Token：账号登录只用于获取套图列表，实际下载走 Bot API。"
                "请先到「基础设置」填写 Token。"
            )

        pipeline = ImportPipeline(config, store=PackStore())

        def _progress(stage: str, done: int, total: int, message: str) -> None:
            self.emit_safe("import_progress", stage, done, total, message)

        results = account_sync.import_from_account(
            pipeline,
            only_names=names,
            progress=_progress,
            cancel_event=self._kwargs.get("cancel_event"),
        )
        self.emit_safe("import_done", results)


# --------------------------------------------------------------------------- #
# 页面
# --------------------------------------------------------------------------- #


class AccountTab(QWidget):
    """账号同步页。"""

    packs_changed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._signals = _Signals()
        self._packs: list = []
        self._phone = ""
        self._phone_code_hash = ""
        self._importing = False
        self._cancel = threading.Event()
        # 登录态缓存：None=未探测。绝不能每次刷新都去联网探测（会卡住界面）
        self._authorized: Optional[bool] = None
        self._auth_probe_running = False

        self._wire_signals()
        self._build_ui()
        self._refresh_state()

    # ------------------------------------------------------------------ #
    # UI
    # ------------------------------------------------------------------ #

    def _wire_signals(self) -> None:
        """把工作线程信号接到界面更新。"""
        self._signals.error.connect(self._on_error)
        self._signals.busy.connect(self._on_busy)
        self._signals.code_sent.connect(self._on_code_sent)
        self._signals.logged_in.connect(self._on_logged_in)
        self._signals.packs_loaded.connect(self._on_packs_loaded)
        self._signals.import_progress.connect(self._on_import_progress)
        self._signals.import_done.connect(self._on_import_done)
        self._signals.auth_state.connect(self._on_auth_state)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 4)
        outer.setSpacing(SP.LG)

        # 滚动容器：三个步骤卡片加起来比窗口高，小屏 / 150% 缩放时不滚动就看不到第 3 步
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(0, 0, 4, 4)
        layout.setSpacing(SP.LG)
        scroll.setWidget(holder)
        outer.addWidget(scroll, 1)

        intro = QLabel(
            "只想导入某个贴纸包？直接用「导入贴纸」页粘贴链接即可，无需登录。\n"
            "这一页用于一次性列出你账号里已安装的全部贴纸包（Bot API 做不到）。"
        )
        intro.setObjectName("noteInfo")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # -- 第 1 步：API 凭据 ---------------------------------------- #
        cred_box, cred_layout = _step_card(
            holder, "第 1 步", "API 凭据",
            "到 my.telegram.org → API development tools 免费创建应用，拿到 api_id 与 api_hash。"
        )
        hint = QLabel(
            "凭据只保存在本机 data/account.json。\n"
            "若页面提示「尝试次数过多，请稍后再试」，那是 Telegram 的频率限制（不是填错）："
            "连续提交或同一代理出口 IP 上建应用的人太多都会触发，等几十分钟到一天再试。\n"
            "创建时注意：标题至少 5 个字符且不能含 “Telegram”；"
            "简称需「字母+数字混合、5–32 个字符」（例如 biaoqingbao1）。"
        )
        hint.setWordWrap(True)
        hint.setProperty("state", "dim")
        cred_layout.addWidget(hint)

        open_row = QHBoxLayout()
        open_row.setSpacing(SP.MD)
        self._open_my_tg_btn = QPushButton("打开申请页面")
        self._open_my_tg_btn.setIcon(icon("link", C.TEXT_2, 14))
        self._open_my_tg_btn.setIconSize(QSize(14, 14))
        self._open_my_tg_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_my_tg_btn.clicked.connect(self._on_open_my_telegram)
        open_row.addWidget(self._open_my_tg_btn)
        open_row.addStretch(1)
        cred_layout.addLayout(open_row)

        id_row = QHBoxLayout()
        id_row.setSpacing(SP.MD)
        id_label = QLabel("api_id")
        id_label.setProperty("state", "dim")
        id_label.setFixedWidth(64)
        id_row.addWidget(id_label)
        self._api_id_edit = QLineEdit()
        self._api_id_edit.setPlaceholderText("如 1234567")
        id_row.addWidget(self._api_id_edit, 1)
        cred_layout.addLayout(id_row)

        hash_row = QHBoxLayout()
        hash_row.setSpacing(SP.MD)
        hash_label = QLabel("api_hash")
        hash_label.setProperty("state", "dim")
        hash_label.setFixedWidth(64)
        hash_row.addWidget(hash_label)
        self._api_hash_edit = QLineEdit()
        self._api_hash_edit.setPlaceholderText("32 位十六进制字符串")
        self._api_hash_edit.setEchoMode(QLineEdit.EchoMode.Password)
        hash_row.addWidget(self._api_hash_edit, 1)
        self._save_cred_btn = QPushButton("保存凭据")
        self._save_cred_btn.setIcon(icon("save", C.TEXT_2, 14))
        self._save_cred_btn.setIconSize(QSize(14, 14))
        self._save_cred_btn.clicked.connect(self._on_save_credentials)
        hash_row.addWidget(self._save_cred_btn)
        cred_layout.addLayout(hash_row)

        self._cred_state = QLabel("")
        self._cred_state.setWordWrap(True)
        _tint(self._cred_state, "warn")
        cred_layout.addWidget(self._cred_state)
        layout.addWidget(cred_box)

        # -- 第 2 步：登录 -------------------------------------------- #
        login_box, login_layout = _step_card(
            holder, "第 2 步", "登录（一次性）",
            "验证码会发到 Telegram 客户端内的官方服务消息，不是短信。"
        )

        phone_row = QHBoxLayout()
        phone_row.setSpacing(SP.MD)
        phone_label = QLabel("手机号")
        phone_label.setProperty("state", "dim")
        phone_label.setFixedWidth(64)
        phone_row.addWidget(phone_label)
        self._phone_edit = QLineEdit()
        self._phone_edit.setPlaceholderText("带国家码，如 +8613800138000")
        phone_row.addWidget(self._phone_edit, 1)
        self._send_code_btn = QPushButton("发送验证码")
        self._send_code_btn.setIcon(icon("send", C.TEXT_2, 14))
        self._send_code_btn.setIconSize(QSize(14, 14))
        self._send_code_btn.clicked.connect(self._on_send_code)
        phone_row.addWidget(self._send_code_btn)
        login_layout.addLayout(phone_row)

        code_row = QHBoxLayout()
        code_row.setSpacing(SP.MD)
        code_label = QLabel("验证码")
        code_label.setProperty("state", "dim")
        code_label.setFixedWidth(64)
        code_row.addWidget(code_label)
        self._code_edit = QLineEdit()
        self._code_edit.setPlaceholderText("Telegram 里收到的 5 位数字")
        code_row.addWidget(self._code_edit, 1)
        pwd_label = QLabel("两步验证")
        pwd_label.setProperty("state", "dim")
        code_row.addWidget(pwd_label)
        self._password_edit = QLineEdit()
        self._password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_edit.setPlaceholderText("未启用可留空")
        code_row.addWidget(self._password_edit, 1)
        self._login_btn = QPushButton("登录")
        self._login_btn.setObjectName("primary")
        self._login_btn.setIcon(icon("user", C.ACCENT_INK, 14))
        self._login_btn.setIconSize(QSize(14, 14))
        self._login_btn.clicked.connect(self._on_sign_in)
        code_row.addWidget(self._login_btn)
        login_layout.addLayout(code_row)

        status_row = QHBoxLayout()
        status_row.setSpacing(SP.MD)
        self._status = QLabel("状态：未登录")
        self._status.setWordWrap(True)
        status_row.addWidget(self._status, 1)
        self._logout_btn = QPushButton("注销账号")
        self._logout_btn.setObjectName("danger")
        self._logout_btn.clicked.connect(self._on_logout)
        status_row.addWidget(self._logout_btn)
        login_layout.addLayout(status_row)
        layout.addWidget(login_box)

        # -- 第 3 步：套图列表 ---------------------------------------- #
        packs_box, packs_layout = _step_card(
            holder, "第 3 步", "账号里的贴纸包",
            "勾选要导入的套图；实际下载仍走 Bot API，所以第 1 步的 Token 也要填。"
        )

        tool_row = QHBoxLayout()
        tool_row.setSpacing(SP.MD)
        self._reload_btn = QPushButton("刷新列表")
        self._reload_btn.setIcon(icon("refresh", C.TEXT_2, 14))
        self._reload_btn.setIconSize(QSize(14, 14))
        self._reload_btn.clicked.connect(self._on_reload_packs)
        tool_row.addWidget(self._reload_btn)
        self._include_archived = QCheckBox("包含归档的贴纸包")
        tool_row.addWidget(self._include_archived)
        tool_row.addStretch(1)
        self._import_btn = QPushButton("导入勾选的贴纸包")
        self._import_btn.setObjectName("primary")
        self._import_btn.setIcon(icon("download", C.ACCENT_INK, 14))
        self._import_btn.setIconSize(QSize(14, 14))
        self._import_btn.clicked.connect(self._on_import_selected)
        tool_row.addWidget(self._import_btn)
        packs_layout.addLayout(tool_row)

        self._table = QTableWidget(0, 3, self)
        self._table.setHorizontalHeaderLabels(["贴纸包", "标题", "张数"])
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(False)
        self._table.setFrameShape(QFrame.Shape.NoFrame)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.verticalHeader().setDefaultSectionSize(32)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setFixedHeight(32)
        self._table.setColumnWidth(0, 220)
        self._table.setMinimumHeight(180)
        packs_layout.addWidget(self._table, 1)

        self._log = QPlainTextEdit()
        self._log.setObjectName("logPane")
        self._log.setReadOnly(True)
        self._log.setMaximumBlockCount(500)
        self._log.setFixedHeight(96)
        packs_layout.addWidget(self._log)
        layout.addWidget(packs_box, 1)

        self._busy_hint = QLabel("")
        self._busy_hint.setProperty("role", "caption")
        self._busy_hint.setWordWrap(True)
        outer.addWidget(self._busy_hint)

    # ------------------------------------------------------------------ #
    # 状态
    # ------------------------------------------------------------------ #

    def _refresh_state(self) -> None:
        """根据"是否已配置凭据 / 是否已登录"更新控件可用性。

        **登录相关按钮永远可点**：如果因为缺凭据就把它禁成灰色，用户点了没反应、
        也没任何提示，只会以为程序坏了（这正是第一版踩过的坑）。
        现在改成"可点 + 点击后给出可执行的下一步"。
        """
        try:
            credentials = account_sync.load_credentials()
        except Exception:  # noqa: BLE001
            credentials = None
        if credentials is not None:
            self._api_id_edit.setText(str(credentials.api_id))
        authorized = bool(self._authorized)
        has_cred = credentials is not None
        # 尚无登录态缓存且有会话文件时，丢后台探测一次（真正联网的判定不放在 GUI 线程）
        if has_cred and self._authorized is None and not self._auth_probe_running:
            try:
                if account_sync.session_path().is_file():
                    # 只有真的排进线程池才置标记，否则会出现"永远不再探测"
                    self._auth_probe_running = self._submit("check_auth")
            except Exception:  # noqa: BLE001
                pass
        # 发送验证码/登录始终可点（缺凭据时点击会给出指引，而不是"毫无反应"）
        self._send_code_btn.setEnabled(True)
        self._login_btn.setEnabled(True)
        self._save_cred_btn.setEnabled(True)
        self._reload_btn.setEnabled(authorized)
        self._import_btn.setEnabled(authorized)
        self._logout_btn.setEnabled(authorized)

        if has_cred:
            self._cred_state.setText("")
            self._cred_state.setVisible(False)
        else:
            self._cred_state.setText(
                "⚠ 还没保存 api_id / api_hash —— 没有它们 Telegram 不允许任何客户端登录，"
                "所以「发送验证码」暂时发不出去。请先完成第 1 步。"
            )
            self._cred_state.setVisible(True)

        self._status.setText("状态：已登录" if authorized else "状态：未登录")
        _tint(self._status, "ok" if authorized else "dim")
        self._log_proxy_setting()

    def _log_proxy_setting(self) -> None:
        """把当前将用于登录的代理显示出来（国内网络下这是能不能登录的关键）。"""
        try:
            from ..core.tg_downloader import resolve_proxy
            from ..config import load_config

            resolved = resolve_proxy(load_config())
            url = getattr(resolved, "url", None)
        except Exception:  # noqa: BLE001
            url = None
        if url:
            self._busy_hint.setText(f"登录将经由代理 {url}（与下载共用同一份代理设置）")
            _tint(self._busy_hint, "dim")
        else:
            self._busy_hint.setText(
                "未配置代理：Telegram 在部分网络下直连不通，若登录报“无法连接”，"
                "请先在「基础设置」里配置代理"
            )
            _tint(self._busy_hint, "warn")

    def _on_open_my_telegram(self) -> None:
        """打开 my.telegram.org 申请页（很多用户不知道这个地址怎么用）。"""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl("https://my.telegram.org/apps"))

    def _append_log(self, text: str) -> None:
        self._log.appendPlainText(text)

    # ------------------------------------------------------------------ #
    # 动作
    # ------------------------------------------------------------------ #

    def _submit(self, action: str, **kwargs: object) -> bool:
        """把动作丢进线程池；线程池忙时返回 False（调用方据此回滚状态）。"""
        if self._pool.activeThreadCount() >= 1:
            self._append_log("上一个操作还在进行中，请稍候…")
            return False
        worker = _Worker(self._signals, action, **kwargs)
        worker.setAutoDelete(False)
        self._pool.start(worker)
        return True

    def _on_save_credentials(self) -> None:
        raw_id = self._api_id_edit.text().strip()
        raw_hash = self._api_hash_edit.text().strip()
        if not raw_id.isdigit():
            QMessageBox.warning(self, "api_id 无效", "api_id 必须是纯数字（可在 my.telegram.org 查看）。")
            return
        if len(raw_hash) < 16:
            QMessageBox.warning(self, "api_hash 无效", "api_hash 看起来太短，请检查是否复制完整。")
            return
        self._submit("save_credentials", api_id=int(raw_id), api_hash=raw_hash)

    def _on_send_code(self) -> None:
        # 先卡住"没凭据"这个最常见的前置错误，并给出可直接执行的指引
        try:
            credentials = account_sync.load_credentials()
        except Exception as exc:  # noqa: BLE001
            credentials = None
            self._append_log(f"读取凭据失败：{exc}")
        if credentials is None:
            answer = QMessageBox.warning(
                self,
                "还缺 api_id / api_hash",
                "发送验证码前必须先填写第 1 步的 api_id 与 api_hash —— "
                "这是 Telegram 的硬性要求，任何第三方客户端都必须提供，没有它们无法建立登录连接。\n\n"
                "获取方法：打开 my.telegram.org → 用手机号登录 → API development tools → "
                "创建应用（App title / Short name 随便填）→ 页面会显示 api_id 与 api_hash。\n\n"
                "要现在打开申请页面吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self._on_open_my_telegram()
            self._append_log("未填写 api_id / api_hash，已阻止发送验证码")
            return

        phone = self._phone_edit.text().strip()
        if not phone.startswith("+") or len(phone) < 8:
            QMessageBox.warning(self, "手机号格式", "请填写带国家码的手机号，例如 +8613800138000。")
            return
        self._phone = phone
        self._append_log(f"正在向 {phone} 发送验证码…")
        self._submit("send_code", phone=phone)

    def _on_sign_in(self) -> None:
        code = self._code_edit.text().strip()
        if not code:
            QMessageBox.warning(self, "缺少验证码", "请先填写 Telegram 里收到的验证码。")
            return
        self._submit(
            "sign_in",
            phone=self._phone or self._phone_edit.text().strip(),
            code=code,
            phone_code_hash=self._phone_code_hash,
            password=self._password_edit.text(),
        )

    def _on_logout(self) -> None:
        answer = QMessageBox.question(
            self, "注销账号", "注销会删除本机的登录会话，下次需要重新收验证码。确定继续？"
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._table.setRowCount(0)
        self._packs = []
        self._submit("logout")

    def _on_reload_packs(self) -> None:
        self._append_log("正在获取账号里的贴纸包列表…")
        self._submit("list", include_archived=self._include_archived.isChecked())

    def _on_import_selected(self) -> None:
        if self._importing:
            self._cancel.set()
            self._append_log("已请求取消…")
            return
        names = self._selected_names()
        if not names:
            QMessageBox.information(self, "未选择", "请先在表格里勾选要导入的贴纸包。")
            return
        self._cancel.clear()
        self._importing = True
        self._import_btn.setText("取消导入")
        self._append_log(f"开始导入 {len(names)} 个贴纸包…")
        self._submit("import", names=names, cancel_event=self._cancel)

    def _selected_names(self) -> list[str]:
        """收集被勾选（或未勾选时用选中行）的套图短名。"""
        names: list[str] = []
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item is None:
                continue
            checked = item.checkState() == Qt.CheckState.Checked
            if checked:
                names.append(item.data(Qt.ItemDataRole.UserRole) or item.text())
        if names:
            return names
        # 没有勾选就退回"当前选中行"，避免用户以为没反应
        for index in self._table.selectionModel().selectedRows():
            item = self._table.item(index.row(), 0)
            if item is not None:
                names.append(item.data(Qt.ItemDataRole.UserRole) or item.text())
        return names

    # ------------------------------------------------------------------ #
    # 信号处理（GUI 线程）
    # ------------------------------------------------------------------ #

    @Slot(bool)
    def _on_busy(self, busy: bool) -> None:
        self._save_cred_btn.setEnabled(not busy)
        if busy:
            self._busy_hint.setText("正在与 Telegram 通信…")
            _tint(self._busy_hint, "warn")
            return
        if not self._importing:
            self._refresh_state()   # 里面会恢复代理提示文案

    @Slot(str, str)
    def _on_code_sent(self, phone_code_hash: str, message: str) -> None:
        if phone_code_hash:
            self._phone_code_hash = phone_code_hash
        self._append_log(message or "操作完成")
        if phone_code_hash:
            self._code_edit.setFocus()

    @Slot(str)
    def _on_logged_in(self, payload: str) -> None:
        parts = payload.split("|")
        username = parts[1] if len(parts) > 1 else ""
        first_name = parts[2] if len(parts) > 2 else ""
        label = f"@{username}" if username else (first_name or "该账号")
        self._authorized = True
        self._append_log(f"登录成功：{label}")
        self._refresh_state()
        self._on_reload_packs()

    @Slot(bool)
    def _on_auth_state(self, authorized: bool) -> None:
        """后台探测到的登录态（真正联网的结果）。"""
        self._auth_probe_running = False
        self._authorized = bool(authorized)
        self._refresh_state()

    @Slot(object)
    def _on_packs_loaded(self, packs: object) -> None:
        self._packs = list(packs) if packs else []  # type: ignore[arg-type]
        self._table.setRowCount(0)
        for pack in self._packs:
            row = self._table.rowCount()
            self._table.insertRow(row)
            name_item = QTableWidgetItem(pack.name)
            name_item.setFlags(name_item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            name_item.setCheckState(Qt.CheckState.Unchecked)
            name_item.setData(Qt.ItemDataRole.UserRole, pack.name)
            title = pack.title + ("（归档）" if getattr(pack, "is_archived", False) else "")
            self._table.setItem(row, 0, name_item)
            self._table.setItem(row, 1, QTableWidgetItem(title))
            self._table.setItem(row, 2, QTableWidgetItem(str(pack.count)))
        self._append_log(f"共找到 {len(self._packs)} 个贴纸包")

    @Slot(str, int, int, str)
    def _on_import_progress(self, stage: str, done: int, total: int, message: str) -> None:
        if stage == "done" or done == total:
            self._append_log(f"[{stage}] {done}/{total} {message}")

    @Slot(object)
    def _on_import_done(self, results: object) -> None:
        self._importing = False
        self._import_btn.setText("导入勾选的贴纸包")
        rows = list(results) if results else []  # type: ignore[arg-type]
        ok = sum(1 for _n, success, _m in rows if success)
        self._append_log(f"导入完成：成功 {ok} / {len(rows)}")
        for name, success, message in rows:
            if not success:
                self._append_log(f"  失败 {name}：{message}")
        if ok:
            self.packs_changed.emit()

    @Slot(str, str)
    def _on_error(self, message: str, kind: str) -> None:
        self._importing = False
        self._import_btn.setText("导入勾选的贴纸包")
        self._append_log(f"错误：{message}")
        if kind == "password_required":
            self._status.setText("状态：需要两步验证密码")
            _tint(self._status, "warn")
            self._password_edit.setFocus()
            return
        QMessageBox.warning(self, "账号操作失败", message)
