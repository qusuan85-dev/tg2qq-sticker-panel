"""Telegram Bot API 贴纸包下载器（规格书 §5.1）。

流程：解析链接 → ``getStickerSet`` → 并发 ``getFile`` + 文件下载 → 落盘
``{dest_dir}/raw/{position:03d}{ext}``；支持 HTTP/SOCKS5 代理、重试、增量跳过与取消。

必须知道的坑
------------
* **系统代理里混着垃圾键**：本机 ``getproxies()`` 返回 ``{'https':…, 'http':…,
  'node_use_env':'1', 'no':…}``，后两个不是代理，直接给 httpx 会抛
  ``UnsupportedProtocol``；:func:`resolve_proxy` 只认 ``http/https/all/socks5``，
  且值必须能解析出协议 + 主机。
* **客户端统一 ``trust_env=False``**：否则环境里的 ``HTTP_PROXY`` 会在"直连"模式下生效。
* **绝不留下半张贴纸**：先写 ``001.webp.part``，收完才 ``os.replace``（同卷原子）。
* **导入本模块不联网、不建目录、不需要 Token**：所有 I/O 都在方法调用里。
* **错误映射**（``.message`` 均为可直接展示的中文）：401/Unauthorized →
  :class:`InvalidTokenError`；链接非法 → :class:`InvalidPackLinkError`；
  ``STICKERSET_INVALID``/已删除 → :class:`PackNotFoundError`；代理不可达 → :class:`ProxyError`
  超时/网络/5xx → :class:`NetworkError`；其它 → :class:`ApiError`（保留原始 description）。
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Coroutine, TypeVar
from urllib.parse import quote, unquote, urlsplit
from urllib.request import getproxies

import httpx

from ..config import packs_dir
from ..models import (
    PROXY_MODES, AppConfig, ProxyMode, SourceFormat, StickerItem, StickerPack, utc_now_iso
)

__all__ = [
    "ApiError", "DownloadStats", "InvalidPackLinkError", "InvalidTokenError",
    "NetworkError", "PackInfo", "PackNotFoundError", "ProgressCallback", "ProxyConfig",
    "ProxyError", "StickerMeta", "TgDownloader", "TgError", "looks_like_pack_link",
    "parse_pack_name", "resolve_proxy",
]

#: 进度回调 ``(已完成张数, 总张数, 中文提示)``；在下载线程里调用，Qt 需自己切回 GUI 线程。
ProgressCallback = Callable[[int, int, str], None]

_DEFAULT_API_ROOT = "https://api.telegram.org"  # 测试时可指向 http://127.0.0.1:<port> mock
_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.5)  # 重试退避；总尝试次数 = 3
_TEST_TIMEOUT = 8.0  # "测试连接"用短超时，别让用户干等 30 秒
_CHUNK_SIZE = 64 * 1024  # 流式分块：小贴纸一两次读完，不把大文件塞进内存
_PART_SUFFIX = ".part"  # 半成品临时后缀，收完才原子改名
_PACK_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")  # Telegram 短名：ASCII，最长 64
_TG_HOSTS = frozenset({"t.me", "telegram.me", "telegram.dog"})  # www. 变体另行归一化
_PACK_SEGMENTS = frozenset({"addstickers", "addemoji"})  # 自定义表情包走同一套接口
_EMBEDDED_LINK_RE = re.compile(  # 用户常把"分享给你"之类的文字连带链接一起粘过来
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:addstickers|addemoji)/"
    r"([A-Za-z0-9_]{1,64})(?=$|[/?#\s])",
    re.IGNORECASE,
)
_SUFFIX_FORMATS: dict[str, SourceFormat] = {".webp": "webp", ".webm": "webm", ".tgs": "tgs"}
_PROXY_URL_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
_SYSTEM_PROXY_KEYS: tuple[str, ...] = ("https", "http", "all", "socks5")  # 忽略 node_use_env/no

_MSG_TIMEOUT = "网络连接超时，请检查网络或代理设置"
_MSG_NO_TOKEN = "尚未填写 Bot Token，请先在设置页填入 @BotFather 给你的 Token"
_MSG_BAD_TOKEN = "Bot Token 无效或已过期，请到 @BotFather 重新获取"


# ---- 异常 ---------------------------------------------------------------- #
class TgError(Exception):
    """所有下载错误的基类：``.message`` 是可直接展示的中文，另附可选 winerror/status。"""

    def __init__(self, message: str, *,
                 winerror: int | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.winerror = winerror
        self.status = status

    def __str__(self) -> str:
        return self.message


class InvalidTokenError(TgError):
    """Bot Token 缺失 / 错误 / 已吊销（HTTP 401 或 ``Unauthorized``）。"""


class InvalidPackLinkError(TgError):
    """链接本身不合法：域名不对、缺包名、包名含非法字符或超长。"""


class PackNotFoundError(TgError):
    """贴纸包不存在 / 已被删除 / 短名写错（``STICKERSET_INVALID``）。"""


class ProxyError(TgError):
    """代理不可达、SOCKS5 握手失败、代理侧 DNS 解析失败。"""


class NetworkError(TgError):
    """超时、TLS 失败、连接被重置、5xx 等网络层错误。"""


class ApiError(TgError):
    """其它 API 级错误；:attr:`description` 保留 Telegram 原始描述便于排查。"""

    def __init__(self, message: str, *, description: str = "",
                 winerror: int | None = None, status: int | None = None) -> None:
        super().__init__(message, winerror=winerror, status=status)
        self.description = description


# ---- 数据结构 ------------------------------------------------------------ #
@dataclass(frozen=True)
class ProxyConfig:
    """解析后的代理设置：``url=None`` 表示直连，``mode`` 供界面回显"代理来源"。"""
    url: str | None
    mode: ProxyMode


@dataclass
class StickerMeta:
    """``getStickerSet`` 返回的单张贴纸元数据（只是描述，不含文件内容）。"""
    position: int
    file_id: str
    file_unique_id: str
    emoji: str
    source_format: SourceFormat
    is_animated: bool
    is_video: bool


@dataclass
class PackInfo:
    """一个贴纸包的元信息 + 全部贴纸列表。"""
    name: str
    title: str
    sticker_type: str
    stickers: list[StickerMeta] = field(default_factory=list)


@dataclass
class DownloadStats:
    """一次 :meth:`TgDownloader.download_pack` 的结果统计。"""
    pack: PackInfo
    downloaded: int = 0  # 本次真正落盘的文件数
    skipped: int = 0  # 已转码而跳过、完全没走网络的张数
    failed: int = 0  # 重试后仍然失败的张数
    raw_dir: str = ""  # {dest_dir}/raw
    #: ``(file_unique_id, 中文失败原因)``，顺序与 ``pack.stickers`` 一致
    failures: list[tuple[str, str]] = field(default_factory=list)

    @property
    def total(self) -> int:
        """包里贴纸总数（含跳过与失败的）。"""
        return len(self.pack.stickers)

    def to_sticker_pack(self) -> StickerPack:
        """生成待转码的 :class:`StickerPack`（``is_ready`` 为 False，成品路径交给 converter）。"""
        return StickerPack(
            name=self.pack.name, title=self.pack.title, sticker_type=self.pack.sticker_type,
            updated_at=utc_now_iso(),
            items=[StickerItem(index=s.position, file_unique_id=s.file_unique_id,
                               emoji=s.emoji, source_format=s.source_format,
                               is_animated=s.is_animated) for s in self.pack.stickers],
        )


# ---- 链接解析 ------------------------------------------------------------ #
def _normalize_host(netloc: str) -> str:
    """从 URL 的 netloc 取主机名：去掉 userinfo、端口与 ``www.`` 前缀。"""
    host = netloc.rsplit("@", 1)[-1].split(":", 1)[0].lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _name_from_url(text: str) -> str | None:
    """按 URL 解析出包名；不是 Telegram 链接则返回 None。"""
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://", text):
        text = "https://" + text.lstrip("/")
    try:
        parts = urlsplit(text)
    except ValueError:  # 畸形 URL（如非法 IPv6 字面量）
        return None
    if _normalize_host(parts.netloc) not in _TG_HOSTS:
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    for index, segment in enumerate(segments[:-1]):
        if segment.lower() in _PACK_SEGMENTS:
            try:
                return unquote(segments[index + 1])
            except (UnicodeDecodeError, ValueError):  # 百分号编码坏了，交给正则判死
                return segments[index + 1]
    return None


def _name_from_bare(text: str) -> str | None:
    """把 ``@BareName`` / ``BareName`` / ``addstickers/BareName`` 直接当短名。"""
    candidate = text.strip()
    if candidate.startswith("@"):
        candidate = candidate[1:]
    for prefix in ("addstickers/", "addemoji/"):
        if candidate.lower().startswith(prefix):
            candidate = candidate[len(prefix):]
            break
    return candidate.strip().strip("/").strip() or None


def parse_pack_name(user_input: str) -> str:
    """从用户输入里解析 Telegram 贴纸包短名。

    接受 ``https://t.me/addstickers/{name}``、``https://telegram.me/...``、``http://``
    变体、带尾斜杠/查询串/锚点、前导 ``@``、裸短名，也容忍整段文字里夹着链接。

    :raises InvalidPackLinkError: 找不到合法短名（中文提示，可直接展示）。
    """
    text = (user_input or "").strip()
    if not text:
        raise InvalidPackLinkError("贴纸包链接是空的，请粘贴形如 https://t.me/addstickers/xxx 的链接")
    candidate = _name_from_url(text)
    if candidate is None:
        embedded = _EMBEDDED_LINK_RE.search(text)
        candidate = embedded.group(1) if embedded else _name_from_bare(text)
    if not candidate:
        raise InvalidPackLinkError("无法识别贴纸包名，请粘贴形如 https://t.me/addstickers/xxx 的链接")
    if not _PACK_NAME_RE.fullmatch(candidate):
        raise InvalidPackLinkError(
            f"贴纸包短名不合法：{candidate}（只能包含字母、数字、下划线，最长 64 个字符）")
    return candidate


def looks_like_pack_link(text: str) -> bool:
    """输入**能否解析出**合法短名（界面据此决定是否点亮"导入"按钮）。"""
    try:
        parse_pack_name(text)
    except InvalidPackLinkError:
        return False
    return True


# ---- 代理 ---------------------------------------------------------------- #
def _normalize_proxy_url(value: Any) -> str | None:
    """校验单个代理值：必须是 ``scheme://host[:port]``，否则返回 None。

    刻意**不做**"缺协议就补 http://"的容错 —— 设置页里的 ``garbage`` 必须被判无效，
    否则 httpx 会拿一个不存在的主机去连，报错更难懂。
    """
    if not isinstance(value, str) or "://" not in value:
        return None
    try:
        parts = urlsplit(value.strip())
        parts.port  # 非数字/越界端口会在这里抛 ValueError
    except ValueError:
        return None
    if parts.scheme.lower() not in _PROXY_URL_SCHEMES or not parts.hostname:
        return None
    return value.strip()


def _system_proxy_url() -> str | None:
    """读系统代理，优先 ``https`` 键；忽略 ``node_use_env`` 之类的噪声键。"""
    try:
        proxies = getproxies()
    except Exception:  # noqa: BLE001 - 注册表/环境变量读取失败时按"没有代理"处理
        return None
    if not isinstance(proxies, dict):
        return None
    for key in _SYSTEM_PROXY_KEYS:
        url = _normalize_proxy_url(proxies.get(key))
        if url:
            return url
    return None


def resolve_proxy(config: AppConfig) -> ProxyConfig:
    """把 :class:`AppConfig` 的代理设置解析成 :class:`ProxyConfig`。

    ``system`` 读系统代理（优先 ``https``，其次 ``http``/``all``/``socks5``），
    没有可用代理则 ``url=None``；``custom`` 用 ``config.proxy_url``（必须带协议）；
    ``none`` 直连。**永不抛异常** —— 配置被手工改坏时退化为直连，避免启动即崩。
    """
    try:
        mode = str(getattr(config, "proxy_mode", "none") or "none").strip().lower()
    except Exception:  # noqa: BLE001
        mode = "none"
    if mode not in PROXY_MODES:
        mode = "none"
    if mode == "none":
        return ProxyConfig(url=None, mode="none")
    if mode == "custom":
        return ProxyConfig(_normalize_proxy_url(getattr(config, "proxy_url", "")), "custom")
    return ProxyConfig(_system_proxy_url(), "system")


def _proxy_display(url: str) -> str:
    """``http://user:pass@127.0.0.1:7890`` → ``127.0.0.1:7890``（提示里不带凭据）。"""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return url
    return f"{host}:{port}" if port else host or url


# ---- 杂项工具 ------------------------------------------------------------ #
T = TypeVar("T")


def _source_format(is_animated: bool, is_video: bool, file_path: str | None = None) -> SourceFormat:
    """判定源格式：有 ``file_path`` 时以后缀为准，否则按动画/视频标记推断。

    规格书 §5.1：``.tgs``（动画）/ ``.webm``（视频）/ ``.webp``（静态）。真实接口的
    ``getStickerSet`` 不给 ``file_path``，下载阶段才知道真实后缀，故两处都要调它。
    """
    if file_path:
        suffix = PurePosixPath(file_path).suffix.lower()
        if suffix in _SUFFIX_FORMATS:
            return _SUFFIX_FORMATS[suffix]
    if is_animated:
        return "tgs"
    return "webm" if is_video else "webp"


def _file_suffix(file_path: str, source_format: SourceFormat) -> str:
    """取落盘扩展名：优先 ``file_path`` 的真实后缀，否则回落到元数据里的格式。"""
    suffix = PurePosixPath(file_path).suffix.lower()
    return suffix if suffix in _SUFFIX_FORMATS else f".{source_format}"


def _remove_quietly(path: Path) -> None:
    """删除临时文件；失败（不存在/被占用）不打断主流程。"""
    try:
        path.unlink()
    except OSError:
        pass


def _winerror_of(exc: BaseException) -> int | None:
    """从 httpx 异常链里挖出原生 socket 的 ``winerror`` / ``errno``（供"错误详情"）。

    httpx 的 ``ConnectError`` 后面还套着 httpcore → ``OSError`` →
    ``ConnectionRefusedError``（winerror=1225），所以要顺着链往下找几层。
    """
    current: BaseException | None = exc
    for _ in range(6):
        if current is None:
            return None
        if isinstance(current, OSError):
            if current.winerror:  # Windows 上才有意义；0/None 表示没有
                return current.winerror
            if current.errno:
                return current.errno
        current = current.__cause__ or current.__context__
    return None


# ---- 客户端 -------------------------------------------------------------- #
class TgDownloader:
    """Telegram Bot API 下载客户端（同步 + 异步入口）。

    **构造不联网、不建目录、不校验 Token**：界面可以先建对象，用户填完 Token 再点
    "测试连接"。``max_concurrency`` 是同时在飞的下载数（规格书 §5.1 默认 6）。
    """

    def __init__(
        self, config: AppConfig, *, api_root: str = _DEFAULT_API_ROOT,
        max_concurrency: int = 6, timeout: float = 30.0,
    ) -> None:
        """记住配置与代理；``timeout`` 是单次 HTTP 请求超时（秒）。"""
        self.config = config
        self.proxy: ProxyConfig = resolve_proxy(config)
        self.max_concurrency = max(1, int(max_concurrency))
        self.timeout = float(timeout)
        self._api_root = api_root.rstrip("/")

    def test_connection(self) -> dict[str, Any]:
        """调 ``getMe`` 验证 Token 与代理，返回 ``{"ok": True, "username": ..., "id": ...}``。

        :raises TgError: Token 无效 / 代理不通 / 网络超时（中文提示可直接展示）。
        """

        async def _probe() -> dict[str, Any]:
            async with self._make_client(timeout=_TEST_TIMEOUT) as client:
                result = await self._api_call(client, "getMe")
            return {"ok": True, "username": str(result.get("username") or ""),
                    "id": result.get("id")}

        return _run_sync(_probe)

    def get_sticker_set(self, name: str) -> PackInfo:
        """同步获取贴纸包信息（``getStickerSet``）；``name`` 也可以是整条链接。

        :raises InvalidPackLinkError: 链接/短名不合法。
        :raises PackNotFoundError: 包不存在或已被删除。
        """
        pack_name = parse_pack_name(name)

        async def _load() -> PackInfo:
            async with self._make_client() as client:
                return await self._fetch_pack_info(client, pack_name)

        return _run_sync(_load)

    async def _fetch_pack_info(self, client: httpx.AsyncClient, name: str) -> PackInfo:
        """调 ``getStickerSet`` 并把结果转成 :class:`PackInfo`。"""
        result = await self._api_call(client, "getStickerSet", {"name": name}, pack_name=name)
        raw_stickers = result.get("stickers")
        if not isinstance(raw_stickers, list):
            raise ApiError(f"getStickerSet 返回的数据缺少 stickers 字段（{name}），接口可能已变更")
        # 老版本 Bot API 只在包级别给 is_animated / is_video，这里做向下兼容
        set_animated, set_video = bool(result.get("is_animated")), bool(result.get("is_video"))
        stickers: list[StickerMeta] = []
        for raw in raw_stickers:
            if not isinstance(raw, dict) or not raw.get("file_id"):
                continue  # 单条脏数据不值得让整包失败
            file_id = str(raw["file_id"])
            is_animated = bool(raw.get("is_animated", set_animated))
            is_video = bool(raw.get("is_video", set_video))
            stickers.append(StickerMeta(
                position=len(stickers) + 1,  # 跳过脏数据后仍保持 1..N 连续
                file_id=file_id,
                file_unique_id=str(raw.get("file_unique_id") or file_id),
                emoji=str(raw.get("emoji") or ""),
                source_format=_source_format(is_animated, is_video),
                is_animated=is_animated,
                is_video=is_video,
            ))
        return PackInfo(
            name=str(result.get("name") or name),
            title=str(result.get("title") or name),
            sticker_type=str(result.get("sticker_type") or "regular"),
            stickers=stickers,
        )

    async def download_pack(
        self, name: str, *, dest_dir: str | Path | None = None,
        existing: StickerPack | None = None, progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DownloadStats:
        """下载整个贴纸包的源文件到 ``{dest_dir}/raw/``。

        :param name: 短名或整条链接。
        :param dest_dir: 套图目录；``None`` 时用 ``data/packs/{name}``。
        :param existing: 已有套图元数据；其中 ``is_ready`` 的条目**跳过且不联网**
            （增量更新用，绝不删除已有文件）。
        :param progress: ``callback(done, total, message)``，在下载线程里调用。
        :param cancel_event: 置位后不再发起新的下载，返回部分统计。
        :returns: :class:`DownloadStats`（含失败明细）。
        """
        pack_name = parse_pack_name(name)
        raw_dir = self._raw_dir_for(pack_name, dest_dir)
        ready_ids = ({uid for uid, item in existing.by_unique_id().items() if item.is_ready}
                     if existing is not None else set())
        async with self._make_client() as client:
            self._report(progress, 0, 0, f"正在获取贴纸包信息：{pack_name}")
            pack = await self._fetch_pack_info(client, pack_name)
            stats = DownloadStats(pack=pack, raw_dir=str(raw_dir))
            stats.skipped = sum(1 for s in pack.stickers if s.file_unique_id in ready_ids)
            pending = [s for s in pack.stickers if s.file_unique_id not in ready_ids]
            total, done = stats.total, stats.skipped
            self._report(progress, done, total,
                         f"{pack.title or pack.name}：共 {total} 张，需下载 {len(pending)} 张")
            if not pending:
                return stats
            # 先判取消再建目录：用户点了取消就不该在磁盘上留下空壳
            if cancel_event is not None and cancel_event.is_set():
                self._report(progress, done, total, "已取消下载（未开始任何文件）")
                return stats
            raw_dir.mkdir(parents=True, exist_ok=True)

            # 信号量包住「getFile + 文件下载」这一对调用，同时在飞的不超过 max_concurrency
            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def _one(sticker: StickerMeta) -> tuple[str, StickerMeta, str]:
                """下载单张；返回 ``(ok|failed|cancelled, 贴纸, 中文原因)``。"""
                async with semaphore:
                    # 取消只在"两张之间"生效：已开始的那张要完整落盘，避免留下半张
                    if cancel_event is not None and cancel_event.is_set():
                        return "cancelled", sticker, ""
                    try:
                        file_path = await self._get_file_path(client, sticker.file_id, pack_name)
                        suffix = _file_suffix(file_path, sticker.source_format)
                        await self._download_file(
                            client, file_path, raw_dir / f"{sticker.position:03d}{suffix}")
                    except (InvalidTokenError, PackNotFoundError):
                        raise  # 致命错误：Token 失效/包被删，整批已无意义
                    except TgError as exc:
                        return "failed", sticker, exc.message
                    except OSError as exc:
                        return "failed", sticker, (
                            f"保存文件失败：{exc.strerror or exc}（请检查磁盘空间与目录权限）")
                    return "ok", sticker, ""

            results = await asyncio.gather(
                *[asyncio.create_task(_one(s)) for s in pending], return_exceptions=True)
            cancelled, fatal = 0, None
            for outcome in results:
                if isinstance(outcome, BaseException):
                    fatal = fatal or outcome  # 致命错误先记下，等统计跑完再抛
                    continue
                status, sticker, reason = outcome
                if status == "ok":
                    stats.downloaded += 1
                    done += 1
                    self._report(progress, done, total,
                                 f"已下载 {sticker.position:03d} 张（{done}/{total}）")
                elif status == "failed":
                    stats.failed += 1
                    done += 1
                    stats.failures.append((sticker.file_unique_id, reason))
                    self._report(progress, done, total,
                                 f"第 {sticker.position:03d} 张失败：{reason}")
                else:
                    cancelled += 1
            if fatal is not None:
                raise fatal
            if cancelled:
                self._report(progress, done, total,
                             f"已取消：剩余 {cancelled} 张未下载（已完成部分已保留）")
                return stats
            self._report(progress, total, total,
                         f"{pack.title or pack.name}：下载 {stats.downloaded} 张，"
                         f"跳过 {stats.skipped} 张，失败 {stats.failed} 张")
            return stats

    def download_pack_sync(
        self, name: str, *, dest_dir: str | Path | None = None,
        existing: StickerPack | None = None, progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DownloadStats:
        """:meth:`download_pack` 的同步包装（供 Qt 工作线程直接调用）。"""
        return _run_sync(lambda: self.download_pack(
            name, dest_dir=dest_dir, existing=existing, progress=progress,
            cancel_event=cancel_event))

    async def _get_file_path(self, client: httpx.AsyncClient, file_id: str, pack_name: str) -> str:
        """``getFile`` 取服务器侧相对路径（如 ``stickers/file_1.webp``）。"""
        result = await self._api_call(client, "getFile", {"file_id": file_id}, pack_name=pack_name)
        file_path = result.get("file_path")
        if not isinstance(file_path, str) or not file_path.strip():
            raise ApiError(f"getFile 未返回 file_path（file_id={file_id}），贴纸可能已被删除")
        return file_path.strip()

    async def _download_file(self, client: httpx.AsyncClient, file_path: str, target: Path) -> None:
        """把文件流式写到 ``target``：先写 ``.part``，收完再原子改名。"""
        url = self._file_url(file_path)
        part = target.with_name(target.name + _PART_SUFFIX)
        attempts = len(_RETRY_DELAYS) + 1
        for attempt in range(attempts):
            try:
                await self._stream_to_file(client, url, part)
            except httpx.HTTPError as exc:
                error, cause = self._translate_request_error(exc), exc
            except TgError as exc:
                error, cause = exc, exc
            except BaseException:
                _remove_quietly(part)
                raise
            else:
                os.replace(part, target)  # 同卷原子替换：中断不会留下截断文件
                return
            _remove_quietly(part)
            # 只重试"可能自愈"的错误：超时/断线/5xx 值得再来一次；代理配置错了、
            # 4xx、Token 失效重试多少次都一样，直接报错才能让用户立刻看到该修什么
            if not isinstance(error, NetworkError) or attempt + 1 >= attempts:
                raise error from cause
            await asyncio.sleep(_RETRY_DELAYS[attempt])

    async def _stream_to_file(self, client: httpx.AsyncClient, url: str, part: Path) -> None:
        """单次流式下载；HTTP 状态码不对时抛对应中文异常。"""
        async with client.stream("GET", url) as response:
            status = response.status_code
            if status in (401, 403):
                raise InvalidTokenError(_MSG_BAD_TOKEN, status=status)
            if status >= 500:
                raise NetworkError(f"贴纸文件下载失败：Telegram 返回 HTTP {status}，请稍后重试",
                                   status=status)
            if status != 200:
                raise ApiError(f"贴纸文件下载失败（HTTP {status}），该文件可能已过期，请重新导入",
                               status=status)
            with part.open("wb") as handle:
                async for chunk in response.aiter_bytes(_CHUNK_SIZE):
                    handle.write(chunk)

    def _make_client(self, *, timeout: float | None = None) -> httpx.AsyncClient:
        """建一个本次操作用的异步客户端（每次新建，不复用连接池/事件循环）。"""
        return httpx.AsyncClient(
            proxy=self.proxy.url,
            timeout=httpx.Timeout(timeout if timeout is not None else self.timeout),
            follow_redirects=True,
            # 关键坑：关掉环境变量代理，否则 HTTP(S)_PROXY 会在"直连"模式下偷偷生效
            trust_env=False,
            headers={"User-Agent": "TG2QQ-StickerPanel/1.0"},
        )

    def _token(self) -> str:
        """取 Bot Token；缺失时抛 :class:`InvalidTokenError`。"""
        token = (getattr(self.config, "bot_token", "") or "").strip()
        if not token:
            raise InvalidTokenError(_MSG_NO_TOKEN)
        return token

    def _file_url(self, file_path: str) -> str:
        """拼文件下载地址 ``{api_root}/file/bot{token}/{file_path}``。"""
        return f"{self._api_root}/file/bot{self._token()}/{quote(file_path.lstrip('/'), safe='/')}"

    async def _api_call(
        self, client: httpx.AsyncClient, method: str, params: dict[str, Any] | None = None,
        *, pack_name: str = "",
    ) -> dict[str, Any]:
        """调用一个 Bot API 方法并返回 ``result``。

        超时 / 网络错误 / 5xx 重试（共 3 次，退避 0.5s、1.5s）；4xx 与代理配置错误
        一律不重试 —— 重试也只会拿到同样的 400/401，或让用户白等。
        """
        url = f"{self._api_root}/bot{self._token()}/{method}"
        attempt = 0
        while True:
            try:
                response = await client.get(url, params=params)
            except httpx.HTTPError as exc:
                error = self._translate_request_error(exc)
                if not isinstance(error, NetworkError) or attempt >= len(_RETRY_DELAYS):
                    raise error from exc
                await asyncio.sleep(_RETRY_DELAYS[attempt])
                attempt += 1
                continue
            if response.status_code >= 500:
                if attempt >= len(_RETRY_DELAYS):
                    raise NetworkError(
                        f"Telegram 服务器暂时不可用（HTTP {response.status_code}），请稍后重试",
                        status=response.status_code)
                await asyncio.sleep(_RETRY_DELAYS[attempt])
                attempt += 1
                continue
            payload = _load_payload(response)
            if response.status_code == 200 and payload.get("ok") is True:
                result = payload.get("result")
                return result if isinstance(result, dict) else {}
            raise self._api_error(
                str(payload.get("description") or ""), response.status_code, method, pack_name)

    def _translate_request_error(self, exc: httpx.HTTPError) -> TgError:
        """把 httpx 传输层异常翻译成带中文提示的 :class:`TgError`。"""
        winerror = _winerror_of(exc)
        if isinstance(exc, httpx.TimeoutException):
            return NetworkError(_MSG_TIMEOUT, winerror=winerror)
        # 配了代理时连不上，基本都是代理没开 / SOCKS 握手失败，提示要能直接指路
        if self.proxy.url and isinstance(
            exc, (httpx.ProxyError, httpx.ConnectError, httpx.ProtocolError)
        ):
            return ProxyError(
                f"代理连接失败（{_proxy_display(self.proxy.url)}），请检查代理是否在运行",
                winerror=winerror)
        if isinstance(exc, httpx.ConnectError):
            return NetworkError(
                "无法连接到 Telegram 服务器：网络被拦截或服务器不可达，请检查网络或配置代理",
                winerror=winerror)
        if isinstance(exc, httpx.TransportError):
            return NetworkError("网络连接中断，请检查网络或代理设置后重试", winerror=winerror)
        return NetworkError(f"网络请求失败：{exc}", winerror=winerror)

    def _api_error(self, description: str, status: int, method: str, pack_name: str) -> TgError:
        """按 ``description`` + HTTP 状态码生成具体异常（中文提示 + 原始描述）。"""
        text = (description or "").strip()
        lowered = text.lower()
        if status == 401 or "unauthorized" in lowered:
            return InvalidTokenError(_MSG_BAD_TOKEN, status=status)
        if "stickerset_invalid" in lowered or "pack was deleted" in lowered:
            suffix = f"：{pack_name}" if pack_name else ""
            return PackNotFoundError(f"贴纸包不存在或已被删除{suffix}", status=status)
        if status == 429 or "too many requests" in lowered:
            return ApiError("请求过于频繁（Telegram 限流），请稍等片刻再试",
                            description=text, status=status)
        return ApiError(f"Telegram 接口返回错误（{method}）：{text or f'HTTP {status}'}",
                        description=text, status=status)

    @staticmethod
    def _raw_dir_for(name: str, dest_dir: str | Path | None) -> Path:
        """``{dest_dir}/raw``；``dest_dir`` 缺省时用 ``data/packs/{name}``。"""
        return (Path(dest_dir) if dest_dir is not None else packs_dir() / name) / "raw"

    @staticmethod
    def _report(progress: ProgressCallback | None, done: int, total: int, message: str) -> None:
        """安全调用进度回调：界面已销毁/回调抛错都不能连累下载线程。"""
        if progress is None:
            return
        try:
            progress(done, total, message)
        except Exception:  # noqa: BLE001 - 进度只是通知，失败不该中断下载
            pass


# ---- 同步/异步桥 ---------------------------------------------------------- #
def _load_payload(response: httpx.Response) -> dict[str, Any]:
    """宽容解析响应 JSON：代理/网关返回 HTML 时不能直接崩。"""
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _run_sync(make_coro: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """在同步上下文里跑一个协程。

    Qt 主线程里已有事件循环，此时 ``asyncio.run()`` 会抛 "cannot be called from a
    running event loop"，所以放到独立线程里跑，结果（或异常）再搬回来。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make_coro())
    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["value"] = asyncio.run(make_coro())
        except BaseException as exc:  # noqa: BLE001 - 原样搬给调用线程
            box["error"] = exc

    thread = threading.Thread(target=_runner, name="tg-downloader-async", daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box["value"]  # type: ignore[return-value]
