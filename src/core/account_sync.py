"""Telegram 账号同步（MTProto 用户登录）：枚举"本账号已安装"的贴纸包短名。

为什么存在：Bot API 的 ``getStickerSet`` 只能按短名查，**无法**枚举某个用户装了哪些包，
枚举用户订阅必须走 MTProto 用户登录。本模块只负责"登录 + 列出短名"；真正的贴纸下载
仍交给 :class:`~src.core.pipeline.ImportPipeline`（Bot API 下载，成本为零）。

三条硬约束（本模块的复杂度几乎全来自这里）
--------------------------------------------
1. **Telethon 延迟导入**：顶层只 import 标准库与 ``src.config``。没装 Telethon 时 App 的
   其它功能必须照常可用，此时任何账号同步调用都抛 :class:`AccountError`（中文提示）。
2. **Telethon 异步 / Qt 同步**：本模块内维护**一个后台事件循环线程 + 一个缓存客户端**
   （见 :func:`_ensure_loop` / :func:`_run_async`）。所有公开方法都是同步入口，可以在任意
   Qt 工作线程里调用。不能每次 ``asyncio.run()``：``send_code`` 与 ``sign_in`` 是两次独立
   调用，客户端/会话必须跨调用存活。所有公开方法经 ``_SHARED.lock`` 串行化 ——
   ``TelegramClient`` 非线程安全，SQLite 会话文件也不允许两个连接同时写。退出时调
   :func:`shutdown`。
3. **会话/凭据是机密**：``data/telethon.session``（含 auth key）与 ``data/account.json``
   （api_id/api_hash）任何一个泄露都等于账号被接管。所以绝不打印/记录其内容，
   :class:`ApiCredentials` 的 ``repr``/``str`` 已脱敏。Windows 上不做 icacls 收紧
   （家用单用户收益很小且易踩权限坑），以"只放在便携模式 data/ 下、不随程序外发"为界。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
import threading
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Callable, Coroutine, TypeVar

from .. import config as app_config

if TYPE_CHECKING:  # 仅类型标注：运行时不导入 pipeline，避免把 httpx/ffmpeg 拖进来
    from .pipeline import ImportPipeline

__all__ = [
    "AccountClient", "AccountError", "AccountFloodError", "AccountInfo",
    "AccountNotAuthorized", "AccountNotConfigured", "AccountPack", "ApiCredentials",
    "clear_credentials", "import_from_account", "load_credentials", "save_credentials",
    "session_path", "shutdown",
]

T = TypeVar("T")

#: 批量导入进度回调 ``(stage, done, total, message)``，与 :mod:`src.core.pipeline` 同签名
AccountProgress = Callable[[str, int, int, str], None]

_SESSION_NAME = "telethon.session"
_ACCOUNT_NAME = "account.json"
_LINK_PREFIX = "https://t.me/addstickers/"
_STAGE_ACCOUNT = "account"  # 枚举阶段；下载/转码阶段沿用 pipeline 的 download/convert/done
_CALL_TIMEOUT = 300.0  # 单次账号操作等待上限（秒），只防"永远卡住"
_ARCHIVED_LIMIT = 100  # 归档套图每页条数
_ARCHIVED_MAX_PAGES = 5  # 最多翻 5 页，极端账号也不会把会话刷爆

_API_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_PHONE_RE = re.compile(r"^\+\d{5,20}$")

_MSG_NO_TELETHON = "未安装 Telethon，无法使用账号同步功能（pip install telethon）"
_MSG_NO_CREDENTIALS = (
    "尚未配置 Telegram API 凭据（api_id / api_hash）：请到 my.telegram.org 申请后填入设置页"
)
_MSG_NOT_AUTHORIZED = "尚未登录 Telegram 账号：请先输入手机号并完成验证码登录"
_MSG_PASSWORD_REQUIRED = "该账号启用了两步验证，请输入密码"
_MSG_BAD_PHONE = "手机号格式不正确：请填写带国家代码的国际格式，例如 +8613800138000"


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #
class AccountError(Exception):
    """账号同步错误基类：``.message`` 是可直接展示的中文，``.kind`` 供界面分支处理。

    常用 ``kind``：``not_configured`` / ``not_authorized`` / ``password_required`` /
    ``password_invalid`` / ``code_invalid`` / ``code_expired`` / ``flood`` / ``revoked`` /
    ``network`` / ``timeout`` / ``telethon_missing`` / ``credentials_invalid``。
    """

    def __init__(self, message: str, *, kind: str = "error") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind

    def __str__(self) -> str:
        return self.message


class AccountNotConfigured(AccountError):
    """没有 api_id/api_hash（``data/account.json`` 缺失或损坏）。"""

    def __init__(self, message: str = _MSG_NO_CREDENTIALS) -> None:
        super().__init__(message, kind="not_configured")


class AccountNotAuthorized(AccountError):
    """会话文件存在但未登录，或登录已失效。"""

    def __init__(self, message: str = _MSG_NOT_AUTHORIZED) -> None:
        super().__init__(message, kind="not_authorized")


class AccountFloodError(AccountError):
    """Telegram 限流（``FloodWaitError``）：``.seconds`` 是官方要求等待的秒数。"""

    def __init__(self, message: str = "", *, seconds: int = 0) -> None:
        seconds = int(seconds or 0)
        super().__init__(message or f"Telegram 限流：请等待 {seconds} 秒后再试", kind="flood")
        self.seconds = seconds


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ApiCredentials:
    """``my.telegram.org`` 申请的 API 凭据。**repr/str 刻意脱敏**（api_hash 是机密）。"""

    api_id: int
    api_hash: str

    def masked(self) -> str:
        """给人看的脱敏串（不含 api_hash 任何片段）。"""
        return f"api_id={self.api_id}, api_hash=***"

    def __str__(self) -> str:
        return self.masked()

    def __repr__(self) -> str:
        return f"ApiCredentials({self.masked()})"


@dataclass(frozen=True)
class AccountPack:
    """账号里一个已安装套图（取自 MTProto ``StickerSet``，字段做防御式读取）。"""

    name: str
    title: str
    count: int
    is_archived: bool
    is_masks: bool
    installed_date: str

    @property
    def link(self) -> str:
        """可直接交给 Bot API 导入的链接。"""
        return f"{_LINK_PREFIX}{self.name}"


@dataclass
class AccountInfo:
    """当前登录的 Telegram 用户信息。"""

    user_id: int
    username: str
    first_name: str
    phone: str

    def display_name(self) -> str:
        """界面展示用名字：优先用户名，其次昵称，最后手机号。"""
        if self.username:
            return f"@{self.username}"
        return self.first_name or self.phone or f"id:{self.user_id}"


# --------------------------------------------------------------------------- #
# 路径与凭据文件
# --------------------------------------------------------------------------- #
def session_path() -> Path:
    """Telethon 会话文件路径（``data/telethon.session``，**敏感**，含登录 auth key）。"""
    return app_config.data_dir() / _SESSION_NAME


def _account_path() -> Path:
    """``data/account.json``（只放 api_id/api_hash，不含任何会话内容）。"""
    return app_config.data_dir() / _ACCOUNT_NAME


def load_credentials() -> ApiCredentials | None:
    """读取凭据；文件缺失/损坏/字段非法一律返回 ``None``（宽容，别让坏文件拖垮启动）。"""
    raw = app_config.read_json(_account_path(), default=None)
    if not isinstance(raw, dict):
        return None
    try:
        api_id = int(raw.get("api_id"))
    except (TypeError, ValueError):
        return None
    api_hash = str(raw.get("api_hash") or "").strip()
    if api_id <= 0 or not api_hash:
        return None
    return ApiCredentials(api_id=api_id, api_hash=api_hash)


def save_credentials(api_id: int, api_hash: str) -> Path:
    """校验并原子写入 ``data/account.json``，返回写入路径。

    :raises AccountError: api_id 不是正整数 / api_hash 不是 32 位十六进制（中文提示）。
    """
    try:
        api_id_int = int(api_id)
    except (TypeError, ValueError):
        raise AccountError("api_id 必须是数字：请从 my.telegram.org 复制 App api_id",
                           kind="credentials_invalid") from None
    if api_id_int <= 0:
        raise AccountError("api_id 必须是正整数：请从 my.telegram.org 复制 App api_id",
                           kind="credentials_invalid")
    api_hash_text = str(api_hash or "").strip()
    if not _API_HASH_RE.fullmatch(api_hash_text):
        raise AccountError("api_hash 应为 32 位十六进制字符串：请从 my.telegram.org 复制 App api_hash",
                           kind="credentials_invalid")
    app_config.ensure_data_dirs()
    target = _account_path()
    app_config.atomic_write_json(target, {"api_id": api_id_int, "api_hash": api_hash_text})
    # 凭据变了，缓存的客户端（绑定旧 api_id）必须丢弃；会话文件保留，用户可重新登录
    if _SHARED.client is not None and _SHARED.credentials != ApiCredentials(api_id_int, api_hash_text):
        _disconnect_quietly()
    return target


def clear_credentials() -> None:
    """清除登录信息：断开客户端并删除 account.json 与会话文件（幂等，不抛异常）。"""
    _disconnect_quietly()  # 先断开，否则 Windows 上 SQLite 句柄会锁住会话文件
    _delete_session_files()
    for path in (_account_path(),):
        try:
            Path(path).unlink()
        except OSError:
            pass
    _SHARED.phone = ""
    _SHARED.phone_code_hash = ""
    _SHARED.credentials = None


def _delete_session_files() -> None:
    """删除 telethon 会话文件及其 SQLite 边车文件（``-journal``/``-wal``/``-shm``）。"""
    target = session_path()
    for suffix in ("", "-journal", "-wal", "-shm"):
        candidate = target.with_name(target.name + suffix) if suffix else target
        try:
            candidate.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# Telethon 延迟导入与错误翻译
# --------------------------------------------------------------------------- #
def _telethon() -> ModuleType:
    """延迟导入 telethon；装不上就抛 :class:`AccountError`。

    **绝不在模块顶层 import** —— 没装 Telethon 时 App 的其它功能必须照常可用。
    """
    try:
        import telethon  # noqa: PLC0415 - 有意放在函数内（延迟导入是硬要求）
    except Exception:  # noqa: BLE001 - ImportError / 依赖损坏 / sys.modules 被置 None
        raise AccountError(_MSG_NO_TELETHON, kind="telethon_missing") from None
    return telethon


def _error_class(name: str) -> type[BaseException] | None:
    """按名字取 ``telethon.errors.XxxError``；取不到返回 ``None``。

    防御式原因：各 Telethon 版本/layer 的异常类有增删（测试里的假 Telethon 也只有几个），
    一律 getattr 后 isinstance，绝不 ``from telethon.errors import …`` 写死在顶层。
    """
    try:
        telethon = _telethon()
    except AccountError:
        return None
    errors = getattr(telethon, "errors", None)
    candidate = getattr(errors, name, None) if errors is not None else None
    return candidate if isinstance(candidate, type) else None


def _is_error(exc: BaseException, name: str) -> bool:
    """``exc`` 是否是 ``telethon.errors.<name>`` 的实例（类不存在时为 False）。"""
    cls = _error_class(name)
    return cls is not None and isinstance(exc, cls)


#: 错误翻译表 ``(异常类名, 中文提示, kind)``；``RPCError`` 是基类兜底，必须放最后
_ERROR_MAP: tuple[tuple[str, str, str], ...] = (
    ("PhoneCodeInvalidError", "验证码不正确，请重新输入", "code_invalid"),
    ("PhoneCodeEmptyError", "验证码不能为空，请输入 Telegram 发来的验证码", "code_invalid"),
    ("PhoneCodeExpiredError", "验证码已过期，请重新发送验证码", "code_expired"),
    ("PasswordHashInvalidError", "两步验证密码错误，请重新输入", "password_invalid"),
    ("PhoneNumberInvalidError", _MSG_BAD_PHONE, "phone_invalid"),
    ("PhoneNumberBannedError", "该手机号已被 Telegram 限制，无法登录", "phone_banned"),
    ("ApiIdInvalidError", "api_id / api_hash 无效：请到 my.telegram.org 核对后重新填写",
     "credentials_invalid"),
    ("AuthKeyUnregisteredError", "登录状态已失效，请重新登录", "revoked"),
    ("SessionRevokedError", "登录会话已被注销，请重新登录", "revoked"),
    ("AuthKeyDuplicatedError", "登录会话在别处被重复使用，为安全已失效，请重新登录", "revoked"),
    ("UserDeactivatedError", "该 Telegram 账号已注销", "revoked"),
    ("UserDeactivatedBanError", "该 Telegram 账号已被封禁", "revoked"),
    ("RPCError", "Telegram 接口返回错误", "api"),
)


def _as_account_error(exc: BaseException) -> AccountError:
    """把 Telethon / 网络 / 其它异常翻译成带中文提示的 :class:`AccountError`。"""
    if isinstance(exc, AccountError):
        return exc
    if _is_error(exc, "FloodWaitError"):
        return AccountFloodError(seconds=int(getattr(exc, "seconds", 0) or 0))
    for class_name, message, kind in _ERROR_MAP:
        if _is_error(exc, class_name):
            if kind == "api":  # 兜底类：带上原始描述方便排查
                return AccountError(f"{message}：{exc}", kind=kind)
            return AccountError(message, kind=kind)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return AccountError("等待 Telegram 响应超时，请检查网络或代理设置", kind="timeout")
    # Telethon 的连接失败用的是自己的 ConnectionError（**不是** OSError 子类），
    # 只判 OSError 会漏掉最常见的那种错误：直连被墙时抛的就是它。
    name = type(exc).__name__
    if "Connection" in name or "Timeout" in name:
        return AccountError(
            "无法连接 Telegram 服务器：请检查网络；国内网络请先在「基础设置」里配置代理"
            "（例如 http://127.0.0.1:7890，与下载用的是同一份代理设置）",
            kind="network",
        )
    if isinstance(exc, OSError):  # ConnectionError / DNS / 断网
        return AccountError("无法连接 Telegram 服务器：请检查网络，或在设置里配置代理",
                            kind="network")
    return AccountError(f"Telegram 操作失败：{exc}", kind="unknown")


# --------------------------------------------------------------------------- #
# 同步 / 异步桥：一个后台事件循环线程 + 一个缓存客户端
# --------------------------------------------------------------------------- #
_LOOP_GUARD = threading.Lock()
_LOOP: asyncio.AbstractEventLoop | None = None
_LOOP_THREAD: threading.Thread | None = None


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """取（必要时启动）模块级后台事件循环线程；全局只起一个，守护线程。

    Qt 没有 asyncio loop，而 ``asyncio.run()`` 会让客户端随调用结束销毁（登录要跨两次调用），
    所以用 ``run_forever`` 的常驻线程。循环被关掉/线程退出后会自动重建。
    """
    global _LOOP, _LOOP_THREAD
    with _LOOP_GUARD:
        loop = _LOOP
        if loop is not None and not loop.is_closed():
            return loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _serve() -> None:
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            try:
                loop.run_forever()
            finally:
                try:  # 收尾：跑完剩余异步生成器再关循环，避免 Task 被销毁的噪音
                    loop.run_until_complete(loop.shutdown_asyncgens())
                finally:
                    loop.close()

        thread = threading.Thread(target=_serve, name="tg-account-loop", daemon=True)
        thread.start()
        if not ready.wait(5.0):
            raise AccountError("无法启动账号同步后台事件循环", kind="internal")
        _LOOP, _LOOP_THREAD = loop, thread
        return loop


def _run_async(factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """在后台循环里跑协程并同步等结果（异常原样抛回调用线程）。

    :param factory: 返回协程的**工厂**（不是协程对象），超时放弃时不会留下未 await 的协程。
    """
    loop = _ensure_loop()
    if threading.current_thread() is _LOOP_THREAD:
        # 兜底：在 loop 线程里再同步等待会必然死锁，宁可报错
        raise AccountError("内部错误：不能在账号同步线程里再次同步等待", kind="internal")
    future = asyncio.run_coroutine_threadsafe(factory(), loop)
    try:
        return future.result(_CALL_TIMEOUT)
    except concurrent.futures.TimeoutError:
        future.cancel()
        raise AccountError(
            f"等待 Telegram 响应超时（{int(_CALL_TIMEOUT)} 秒），请检查网络或代理设置",
            kind="timeout") from None


class _SharedSession:
    """进程内共享的会话状态：缓存客户端 + 待完成登录的 phone_code_hash。

    放模块级而非实例级：UI 可能每次操作都 new 一个 ``AccountClient``，但"发验证码"与
    "输验证码"必须命中同一个已连接客户端。
    """

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.client: Any | None = None
        self.credentials: ApiCredentials | None = None
        self.phone: str = ""
        self.phone_code_hash: str = ""


_SHARED = _SharedSession()


def _disconnect_quietly() -> None:
    """best-effort 断开缓存客户端（失败吞掉；退出/清凭据路径专用）。"""
    if _SHARED.client is None:
        return
    try:
        with _SHARED.lock:
            if _SHARED.client is not None:
                _run_async(_disconnect_client)
    except Exception:  # noqa: BLE001 - 清理路径绝不能再抛
        _SHARED.client = None
        _SHARED.credentials = None


async def _maybe_await(value: Any) -> Any:
    """兼容"既可能同步、也可能返回协程"的 Telethon 方法。

    Telethon 1.46 的 ``disconnect()`` 就是这种条件协程（循环在跑返回协程，否则自己跑完返回
    None）；直接 await 在部分版本/路径上会炸 ``TypeError: object NoneType can't be used in
    'await' expression``。
    """
    if hasattr(value, "__await__"):
        return await value
    return value


def _telethon_proxy() -> Any:
    """把应用配置里的代理转换成 Telethon 的 ``proxy`` 参数（无代理时返回 ``None``）。

    **为什么必须支持代理**：Telegram 的 MTProto 服务器在部分网络环境下**直连不通**。
    在开发机上实测：直连 13 秒后 ``ConnectionError: Connection to Telegram failed``，
    而走本地 ``127.0.0.1:7890`` 的 socks5 / http 代理 3~4 秒即连接成功。
    也就是说，没有这段代理传递，用户即使填了完全正确的 api_id/api_hash 也永远登录不上，
    而错误信息只会是笼统的"无法连接"，极难自查。

    代理来源统一复用 ``tg_downloader.resolve_proxy``，保证「设置页里配的代理」对
    下载与登录两条链路都生效，不会出现"下载能通、登录不通"的割裂。

    Telethon 支持的代理形式（元组）::

        ("socks5", host, port)                       # 无认证
        ("socks5", host, port, True, user, password) # 带认证
        ("http",   host, port)
    """
    try:
        from urllib.parse import unquote, urlsplit

        from .tg_downloader import resolve_proxy

        resolved = resolve_proxy(app_config.load_config())
    except Exception:  # noqa: BLE001 - 读配置/解析失败就当没有代理，不阻断登录
        return None
    if resolved is None or not getattr(resolved, "url", None):
        return None

    try:
        parsed = urlsplit(str(resolved.url))
    except Exception:  # noqa: BLE001
        return None

    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return None

    proxy_type = {
        "socks5": "socks5", "socks5h": "socks5",
        "socks4": "socks4", "socks4a": "socks4",
        "http": "http", "https": "http",
    }.get(scheme)
    if proxy_type is None:
        return None

    # Telethon 走代理依赖 python-socks；缺了它 Telethon 会抛一个语焉不详的 ValueError，
    # 这里提前换成可执行的中文提示。
    try:
        import python_socks  # noqa: F401
    except ImportError:
        raise AccountError(
            "已配置代理，但缺少代理支持库：请执行 pip install \"python-socks[asyncio]\"",
            kind="proxy_unsupported",
        )

    if parsed.username:
        return (
            proxy_type, host, port, True,
            unquote(parsed.username), unquote(parsed.password or ""),
        )
    return (proxy_type, host, port)


async def _disconnect_client() -> None:
    """断开并丢弃缓存客户端（必须在事件循环线程里 await）。

    Windows 上只要 SQLite 会话文件还被连接持有，删文件就是 ``WinError 32``，
    所以任何"删会话文件"之前都必须先走这里。
    """
    client, _SHARED.client, _SHARED.credentials = _SHARED.client, None, None
    if client is None:
        return
    try:
        await _maybe_await(client.disconnect())
    except Exception:  # noqa: BLE001 - 断开失败不影响后续删文件
        pass


async def _connect_client(credentials: ApiCredentials) -> Any:
    """取缓存客户端；凭据不同或首次调用时新建并 ``connect()``。

    ``TelegramClient`` 必须在**正在运行的事件循环**里构造，这样它绑定的才是我们的后台
    loop 线程（而不是主线程的 loop）。
    """
    telethon = _telethon()
    if _SHARED.client is not None and _SHARED.credentials == credentials:
        return _SHARED.client
    if _SHARED.client is not None:
        await _disconnect_client()
    app_config.ensure_data_dirs()  # 会话文件要落在已存在的 data/ 下
    proxy = _telethon_proxy()
    try:
        client = telethon.TelegramClient(
            str(session_path()), credentials.api_id, credentials.api_hash,
            # key: 默认 60 秒内的 FloodWait 会"默默睡过去"，界面看着像卡死；设为 0 让它立刻
            # 抛 FloodWaitError，我们翻译成 AccountFloodError(seconds=…) 交给界面提示。
            flood_sleep_threshold=0,
            timeout=15, connection_retries=2, retry_delay=1,  # 连不上时别让工作线程等太久
            proxy=proxy,
        )
    except Exception as exc:  # noqa: BLE001 - 会话 SQLite 损坏 / 磁盘不可写
        raise AccountError("会话文件无法打开（可能已损坏）：请先清除登录信息后重新登录",
                           kind="session_corrupt") from exc
    try:
        await _maybe_await(client.connect())
    except Exception as exc:  # noqa: BLE001
        try:  # 连接失败也要关会话：Windows 上没关的 SQLite 句柄会挡住后续删除
            await _maybe_await(client.disconnect())
        except Exception:  # noqa: BLE001
            pass
        raise _as_account_error(exc) from exc
    _SHARED.client = client
    _SHARED.credentials = credentials
    return client


async def _client_is_authorized(client: Any) -> bool:
    """兼容不同 Telethon 版本：优先 ``is_user_authorized()``，其次 ``is_authorized()``。"""
    for attr in ("is_user_authorized", "is_authorized"):
        checker = getattr(client, attr, None)
        if callable(checker):
            return bool(await checker())
    return (await client.get_me()) is not None


async def _fetch_archived_sets(client: Any, functions: Any) -> list[Any]:
    """分页拉取归档套图（``GetArchivedStickersRequest``，最多 :data:`_ARCHIVED_MAX_PAGES` 页）。"""
    request_cls = getattr(functions.messages, "GetArchivedStickersRequest", None)
    if request_cls is None:  # 老 layer 没有这个请求：当作"没有归档套图"
        return []
    collected: list[Any] = []
    offset = 0
    for _ in range(_ARCHIVED_MAX_PAGES):
        page = await client(request_cls(offset_id=offset, limit=_ARCHIVED_LIMIT))
        page_sets = list(getattr(page, "sets", None) or [])
        if not page_sets:
            break
        collected.extend(page_sets)
        last_id = getattr(page_sets[-1], "id", None)
        if len(page_sets) < _ARCHIVED_LIMIT or not isinstance(last_id, int) or last_id == offset:
            break
        offset = last_id
    return collected


def _telethon_functions() -> Any:
    """取 ``telethon.tl.functions``（要求含 ``messages`` 子模块），缺了报版本不兼容。"""
    telethon = _telethon()
    tl = getattr(telethon, "tl", None)
    functions = getattr(tl, "functions", None) if tl is not None else None
    if functions is None or getattr(functions, "messages", None) is None:
        raise AccountError("当前 Telethon 版本缺少 tl.functions.messages，无法读取套图列表",
                           kind="telethon_incompatible")
    return functions


# --------------------------------------------------------------------------- #
# 字段转换工具
# --------------------------------------------------------------------------- #
def _normalize_phone(phone: str) -> str:
    """把用户输入统一成 ``+国家代码号码``（去掉空格/横线/括号）。

    :raises AccountError: 号码为空或位数不合理（中文提示）。
    """
    digits = re.sub(r"[^0-9]", "", str(phone or ""))
    normalized = f"+{digits}"
    if not _PHONE_RE.fullmatch(normalized):
        raise AccountError(_MSG_BAD_PHONE, kind="phone_invalid")
    return normalized


def _sent_code_type(sent: Any) -> str:
    """判断下一步要"验证码"还是"密码"（Telegram 正常在 sign_in 阶段才明确 2FA）。"""
    sent_type = getattr(sent, "type", None)
    type_name = type(sent_type).__name__.lower() if sent_type is not None else ""
    return "password" if "password" in type_name else "code"


def _iso_utc(value: Any) -> str:
    """把 ``installed_date`` 转成 ISO-8601 UTC 字符串；缺失/不认识返回 ``""``。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (AttributeError, ValueError, OSError):
        return ""


def _packs_from_sets(raw_sets: Any, *, archived: bool) -> list[AccountPack]:
    """把 Telethon 的 ``StickerSet`` 列表映射成 :class:`AccountPack`。

    防御式取值：不同 layer 里 ``masks``/``archived``/``installed_date`` 存不存在、名字是否
    一致都不保证，一律 getattr + 默认值。``short_name`` 为空的（官方包/无短名 emoji 包）
    直接丢弃 —— 没有短名就没法用 Bot API 按名抓。
    """
    packs: list[AccountPack] = []
    for raw in list(raw_sets or []):
        name = str(getattr(raw, "short_name", "") or "").strip()
        if not name:
            continue
        try:
            count = max(0, int(getattr(raw, "count", 0) or 0))
        except (TypeError, ValueError):
            count = 0
        title = str(getattr(raw, "title", "") or "").strip()
        packs.append(AccountPack(
            name=name,
            title=title or name,
            count=count,
            is_archived=bool(archived or getattr(raw, "archived", False)),
            is_masks=bool(getattr(raw, "masks", False)),
            installed_date=_iso_utc(getattr(raw, "installed_date", None)),
        ))
    return packs


def _dedupe_packs(packs: list[AccountPack]) -> list[AccountPack]:
    """按短名去重（保留首次出现的位置）：常用与归档列表可能重叠。"""
    seen: set[str] = set()
    unique: list[AccountPack] = []
    for pack in packs:
        if pack.name and pack.name not in seen:
            seen.add(pack.name)
            unique.append(pack)
    return unique


def _account_info(user: Any, fallback_phone: str = "") -> AccountInfo:
    """由 Telethon 的 ``User`` 构造 :class:`AccountInfo`（字段缺失不崩）。"""
    try:
        user_id = int(getattr(user, "id", 0) or 0)
    except (TypeError, ValueError):
        user_id = 0
    return AccountInfo(
        user_id=user_id,
        username=str(getattr(user, "username", "") or ""),
        first_name=str(getattr(user, "first_name", "") or ""),
        phone=str(getattr(user, "phone", "") or fallback_phone or ""),
    )


def _cancelled(cancel_event: object | None) -> bool:
    """``cancel_event`` 是否已置位（只要求有 ``is_set()``，兼容 ``threading.Event``）。"""
    if cancel_event is None:
        return False
    marker = getattr(cancel_event, "is_set", None)
    if not callable(marker):
        return False
    try:
        return bool(marker())
    except Exception:  # noqa: BLE001 - 取消标记只是提示，读失败当"没取消"
        return False


def _emit(progress: AccountProgress | None, stage: str, done: int, total: int, message: str) -> None:
    """安全调用进度回调：回调（Qt 转发）里的异常不能打断批量导入。"""
    if progress is None:
        return
    try:
        progress(stage, done, total, message)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class AccountClient:
    """Telegram 用户账号操作入口（**同步** API，内部跑在专用后台事件循环上）。

    可以在任何 Qt 工作线程里调用；不要在 GUI 主线程调用（网络操作会阻塞）。

    :param credentials: 显式凭据；``None`` 时每次操作从 ``data/account.json`` 读，
        用户改完 api_id/api_hash 立刻生效。
    """

    def __init__(self, credentials: ApiCredentials | None = None) -> None:
        self._credentials = credentials

    def _resolve_credentials(self) -> ApiCredentials:
        """取凭据：显式优先，否则读盘；都没有抛 :class:`AccountNotConfigured`。"""
        credentials = self._credentials if self._credentials is not None else load_credentials()
        if credentials is None:
            raise AccountNotConfigured()
        return credentials

    def _run(self, factory: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """所有公开方法的统一入口：串行化 + 在后台事件循环上执行。"""
        with _SHARED.lock:
            return _run_async(factory)

    # ---- 登录三步 ------------------------------------------------------ #
    def send_code(self, phone: str) -> dict[str, str]:
        """第一步：请求 Telegram 给该手机号发登录验证码。

        :returns: ``{"phone_code_hash": str, "type": "code"|"password"}``；
            ``phone_code_hash`` 必须原样传给 :meth:`sign_in`。
        :raises AccountError: 手机号非法 / 网络问题 / 限流（``kind="flood"``）/ 未装 Telethon。
        """
        _telethon()  # 先查依赖：没装时优先报"未安装 Telethon"
        normalized = _normalize_phone(phone)
        credentials = self._resolve_credentials()

        async def _send() -> dict[str, str]:
            client = await _connect_client(credentials)
            try:
                sent = await client.send_code_request(normalized)
            except Exception as exc:  # noqa: BLE001 - 统一翻译成中文 AccountError
                raise _as_account_error(exc) from exc
            code_hash = str(getattr(sent, "phone_code_hash", "") or "").strip()
            if not code_hash:
                raise AccountError("Telegram 未返回 phone_code_hash，无法继续登录，请重试",
                                   kind="internal")
            # 登录状态跨调用保存：sign_in 可能在另一个线程/另一个 AccountClient 实例里调用
            _SHARED.phone = normalized
            _SHARED.phone_code_hash = code_hash
            return {"phone_code_hash": code_hash, "type": _sent_code_type(sent)}

        return self._run(_send)

    def sign_in(
        self, phone: str, code: str, phone_code_hash: str, *, password: str = "",
    ) -> AccountInfo:
        """第二步：用验证码（可选两步验证密码）完成登录。

        * 普通账号：``sign_in(phone, code, phone_code_hash)`` 返回 :class:`AccountInfo`；
        * 开了两步验证：第一次抛 ``AccountError(kind="password_required")``，界面弹出密码框后
          **再调一次** ``sign_in(..., password="…")``（此时 Telethon 走 ``sign_in(password=…)``）。

        :raises AccountError: 验证码错误/过期、需要密码、密码错误、限流、网络问题。
        """
        _telethon()
        normalized = _normalize_phone(phone)
        credentials = self._resolve_credentials()
        code_text = str(code or "").strip()
        password_text = str(password or "").strip()
        code_hash = str(phone_code_hash or "").strip() or _SHARED.phone_code_hash
        if not code_hash:
            raise AccountError("缺少 phone_code_hash：请先点“发送验证码”，再输入收到的验证码",
                               kind="hash_missing")
        if not code_text and not password_text:
            raise AccountError("请输入 Telegram 发来的登录验证码", kind="code_required")

        async def _sign() -> AccountInfo:
            client = await _connect_client(credentials)
            try:
                # 两步验证的第二步：Telethon 的 sign_in(phone=…, code=…) 会优先走验证码分支，
                # 所以有密码时必须单独调 sign_in(password=…)，不能把两者混在一次调用里。
                if password_text:
                    await client.sign_in(password=password_text)
                else:
                    await client.sign_in(phone=normalized, code=code_text,
                                         phone_code_hash=code_hash)
            except AccountError:
                raise
            except Exception as exc:  # noqa: BLE001
                if _is_error(exc, "SessionPasswordNeededError"):
                    _SHARED.phone = normalized
                    _SHARED.phone_code_hash = code_hash
                    raise AccountError(_MSG_PASSWORD_REQUIRED, kind="password_required") from exc
                raise _as_account_error(exc) from exc
            try:
                user = await client.get_me()
            except Exception as exc:  # noqa: BLE001 - 刚登录成功却拿不到自己，按网络问题报
                raise _as_account_error(exc) from exc
            if user is None:
                raise AccountError("登录失败：Telegram 没有返回账号信息", kind="internal")
            _SHARED.phone = normalized
            _SHARED.phone_code_hash = ""
            return _account_info(user, fallback_phone=normalized)

        return self._run(_sign)

    def is_authorized(self) -> bool:
        """是否已登录（有可用会话）。

        没有会话文件时**直接返回 False 且不建文件、不联网**（避免"点一下检查"就凭空生成
        空 session 把后续流程搞乱）。会话被吊销/文件坏了也返回 False，只报真正的配置/网络错。

        :raises AccountError: 未安装 Telethon / 没有 api_id、api_hash。
        """
        _telethon()
        credentials = self._resolve_credentials()
        if not session_path().is_file():
            return False

        async def _check() -> bool:
            client = await _connect_client(credentials)
            try:
                return await _client_is_authorized(client)
            except Exception as exc:  # noqa: BLE001
                error = _as_account_error(exc)
                if error.kind in ("revoked", "session_corrupt"):
                    return False
                raise error from exc

        return self._run(_check)

    def get_me(self) -> AccountInfo:
        """取当前登录用户信息（界面显示"已登录：@xxx"）。

        :raises AccountNotAuthorized: 尚未登录。
        """
        _telethon()
        credentials = self._resolve_credentials()

        async def _me() -> AccountInfo:
            client = await _connect_client(credentials)
            try:
                if not await _client_is_authorized(client):
                    raise AccountNotAuthorized()
                user = await client.get_me()
            except AccountError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise _as_account_error(exc) from exc
            if user is None:
                raise AccountNotAuthorized()
            return _account_info(user, fallback_phone=_SHARED.phone)

        return self._run(_me)

    def log_out(self) -> None:
        """注销并删除本地会话文件（Telegram 侧"已登录设备"也会一并失效）。

        网络失败/没装 Telethon 也必须把本地会话删掉，否则用户点了"注销"看起来没反应。
        """
        with _SHARED.lock:
            credentials = (self._credentials if self._credentials is not None
                           else load_credentials())
            try:
                _telethon()
            except AccountError:
                _delete_session_files()  # 没装 Telethon 也让它"控制得住"：删文件即可
                _SHARED.phone = ""
                _SHARED.phone_code_hash = ""
                raise
            if credentials is not None:
                async def _logout() -> None:
                    client = await _connect_client(credentials)
                    try:
                        await _maybe_await(client.log_out())  # 服务端吊销会话（尽力而为）
                    except Exception:  # noqa: BLE001 - 网络问题也要继续清本地
                        pass
                    finally:
                        await _disconnect_client()

                try:
                    _run_async(_logout)
                except AccountError:
                    pass
            _delete_session_files()
            _SHARED.phone = ""
            _SHARED.phone_code_hash = ""
            _SHARED.credentials = None

    def close(self) -> None:
        """断开缓存的客户端（**不**注销会话，下次调用自动重连）。可重复调用。"""
        with _SHARED.lock:
            if _SHARED.client is None:
                return
            try:
                _run_async(_disconnect_client)
            except AccountError:
                _SHARED.client = None
                _SHARED.credentials = None

    # ---- 枚举 ---------------------------------------------------------- #
    def list_installed_packs(self, *, include_archived: bool = False) -> list[AccountPack]:
        """列出本账号已安装的贴纸包（``GetAllStickers`` + 可选 ``GetArchivedStickers``）。

        :param include_archived: 是否带上归档套图（要额外发分页请求）。
        :returns: :class:`AccountPack` 列表，按 Telegram 返回顺序（常用在前）；
            ``short_name`` 为空的套图已被过滤（无法按名用 Bot API 抓取）。
        :raises AccountNotAuthorized: 没有登录。
        :raises AccountFloodError: 被限流（``.seconds``）。
        """
        _telethon()
        credentials = self._resolve_credentials()
        functions = _telethon_functions()

        async def _list() -> list[AccountPack]:
            client = await _connect_client(credentials)
            try:
                if not await _client_is_authorized(client):
                    raise AccountNotAuthorized()
                regular = await client(functions.messages.GetAllStickersRequest(hash=0))
                packs = _packs_from_sets(getattr(regular, "sets", None), archived=False)
                if include_archived:
                    archived_sets = await _fetch_archived_sets(client, functions)
                    packs.extend(_packs_from_sets(archived_sets, archived=True))
            except AccountError:
                raise
            except Exception as exc:  # noqa: BLE001 - 含 FloodWait
                raise _as_account_error(exc) from exc
            return _dedupe_packs(packs)

        return self._run(_list)

    def export_links(self, packs: list[AccountPack] | None = None) -> list[str]:
        """导出 ``https://t.me/addstickers/<name>`` 链接列表（去重、保序）。

        :param packs: 已枚举好的套图；``None`` 时现场调用 :meth:`list_installed_packs`
            （默认**不含**归档套图，要归档请显式传入）。
        """
        source = packs if packs is not None else self.list_installed_packs()
        links: list[str] = []
        seen: set[str] = set()
        for pack in source or []:
            name = str(getattr(pack, "name", "") or "").strip()
            if name and name not in seen:
                seen.add(name)
                links.append(f"{_LINK_PREFIX}{name}")
        return links


# --------------------------------------------------------------------------- #
# 便捷批量导入
# --------------------------------------------------------------------------- #
def import_from_account(
    pipeline: ImportPipeline,
    *,
    include_archived: bool = False,
    only_names: list[str] | None = None,
    progress: AccountProgress | None = None,
    cancel_event: object | None = None,
) -> list[tuple[str, bool, str]]:
    """把"账号里装了的套图"批量导入本地库（**复用 Bot API 下载**，不重复实现下载）。

    逐个把短名拼成 ``https://t.me/addstickers/<name>`` 交给 ``pipeline.import_pack(...)``，
    代理/重试/增量更新/转码全部走既有流水线。

    :param pipeline: 现成的 :class:`~src.core.pipeline.ImportPipeline`（含 Bot Token）。
    :param include_archived: 枚举时是否包含归档套图。
    :param only_names: 只导这些短名（给了就**跳过**账号枚举，连 Telethon 都不需要）。
    :param progress: ``(stage, done, total, message)``；枚举阶段 ``stage="account"``，
        下载/转码阶段沿用流水线自己的 ``download``/``convert``/``done``。
    :param cancel_event: 有 ``is_set()`` 的对象（如 ``threading.Event``）；置位后不再开始
        新的套图，剩余项记"已取消导入"。
    :returns: ``[(套图短名, 是否成功, 中文信息), ...]``；单个套图失败不会中断整批。
    :raises AccountError: 账号没配置/没登录/枚举被限流（此时一个短名都拿不到，只能整体失败）。
    """
    from .tg_downloader import TgError  # noqa: PLC0415 - 延迟导入，保持顶层零依赖

    names: list[str] = []
    seen: set[str] = set()

    def _add(raw_name: Any) -> None:
        candidate = str(raw_name or "").strip()
        if candidate and candidate not in seen:
            seen.add(candidate)
            names.append(candidate)

    if only_names is not None:
        for raw_name in only_names:
            _add(raw_name)
        _emit(progress, _STAGE_ACCOUNT, 0, len(names), f"按指定清单导入 {len(names)} 个套图")
    else:
        _emit(progress, _STAGE_ACCOUNT, 0, 0, "正在读取 Telegram 账号里已安装的套图…")
        for pack in AccountClient().list_installed_packs(include_archived=include_archived):
            _add(pack.name)
        _emit(progress, _STAGE_ACCOUNT, 0, len(names), f"账号里共有 {len(names)} 个可导入的套图")

    total = len(names)
    results: list[tuple[str, bool, str]] = []
    for index, name in enumerate(names, start=1):
        if _cancelled(cancel_event):
            for pending in names[index - 1:]:
                results.append((pending, False, "已取消导入"))
            _emit(progress, _STAGE_ACCOUNT, index - 1, total,
                  f"已取消：还剩 {total - index + 1} 个未导入")
            break
        _emit(progress, _STAGE_ACCOUNT, index - 1, total, f"开始导入第 {index}/{total} 个：{name}")
        try:
            outcome = pipeline.import_pack(
                f"{_LINK_PREFIX}{name}", progress=progress, cancel_event=cancel_event)
        except TgError as exc:
            # 预期内的单包失败（包被删/Token 失效/网络抖动）：记账后继续下一个
            message = getattr(exc, "message", "") or str(exc)
            results.append((name, False, message))
            _emit(progress, _STAGE_ACCOUNT, index, total, f"{name} 导入失败：{message}")
            continue
        except Exception as exc:  # noqa: BLE001 - 一个坏包不能拖垮整批
            message = f"导入失败：{exc}"
            results.append((name, False, message))
            _emit(progress, _STAGE_ACCOUNT, index, total, f"{name} {message}")
            continue
        summary_fn = getattr(outcome, "summary", None)
        summary = ""
        if callable(summary_fn):
            try:
                summary = str(summary_fn() or "")
            except Exception:  # noqa: BLE001 - summary 只是展示，失败不影响结论
                summary = ""
        ok = bool(getattr(outcome, "ok", True))
        message = summary or ("导入成功" if ok else "导入完成，但没有可用的贴纸")
        results.append((name, ok, message))
        _emit(progress, _STAGE_ACCOUNT, index, total, f"{name}：{message}")
    return results


# --------------------------------------------------------------------------- #
# 退出收尾
# --------------------------------------------------------------------------- #
def shutdown() -> None:
    """进程退出前调用：断开客户端并停掉后台事件循环线程（幂等）。

    Qt 的 ``aboutToQuit`` 里调一次即可。**不删**会话文件 —— 下次启动还要用它免登录。
    """
    global _LOOP, _LOOP_THREAD
    try:
        with _SHARED.lock:
            if _SHARED.client is not None:
                try:
                    _run_async(_disconnect_client)
                except AccountError:
                    _SHARED.client = None
                    _SHARED.credentials = None
    finally:
        with _LOOP_GUARD:
            loop, thread = _LOOP, _LOOP_THREAD
            _LOOP, _LOOP_THREAD = None, None
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None and thread.is_alive():
                thread.join(timeout=5.0)
