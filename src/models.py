"""数据模型：贴纸套图 / 单张贴纸 / 应用配置。

对应规格书 §4 的 ``config.json`` 与 ``packs/{short_name}/meta.json`` 结构。

设计要点
--------
* 全部用 ``dataclass``，并提供 ``to_dict()`` / ``from_dict()`` 与 JSON 往返，
  保证磁盘格式与内存对象一一对应、字段缺失时能安全降级（老版本数据可读）。
* 这些对象会跨线程传递（下载线程 → 转码线程 → UI 线程），因此只读使用、
  不持有 ``Path`` 之外的资源句柄；路径以**相对 packs 目录的字符串**保存，
  这样整个 ``data/`` 目录可以直接拷贝到别的机器仍然可用（便携模式的核心）。
* ``updated_at`` 统一用 UTC ISO-8601（带 ``Z``），避免跨时区比较出错。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

__all__ = [
    "AppConfig",
    "ClickAction",
    "PACK_SOURCES",
    "PROXY_MODES",
    "ProxyMode",
    "SendShortcut",
    "StickerItem",
    "StickerPack",
    "SourceFormat",
    "utc_now_iso",
]

#: Telegram 贴纸的三种源格式（静态 webp / 视频 webm / 矢量 tgs）
SourceFormat = Literal["webp", "webm", "tgs"]

#: V2：套图来源分类（旧数据缺省视为 telegram；V2.2 增加 onebot）
PACK_SOURCES: tuple[str, ...] = ("telegram", "qq_cache", "custom", "local_folder", "onebot")

#: 代理模式：跟随系统 / 自定义 / 直连
ProxyMode = Literal["system", "custom", "none"]
PROXY_MODES: tuple[str, ...] = ("system", "custom", "none")

#: 单击动作：直接发送 / 仅上屏
ClickAction = Literal["send", "paste_only"]

#: 发送快捷键
SendShortcut = Literal["Enter", "Ctrl+Enter", "none"]


def utc_now_iso() -> str:
    """当前 UTC 时间的 ISO-8601 字符串（``2026-12-01T12:00:00Z``）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_int(value: Any, default: int) -> int:
    """宽松转 int：磁盘上的配置可能被用户手工改坏，任何异常都回落默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    """宽松转 float（同上）。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_str(value: Any, default: str) -> str:
    """宽松转 str（同上）；``None`` 也视为缺失。"""
    return default if value is None else str(value)


def _as_bool(value: Any, default: bool) -> bool:
    """宽松转 bool：兼容 ``true/1/"true"/"on"`` 等手工写法。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on", "是"):
            return True
        if lowered in ("0", "false", "no", "off", "否", ""):
            return False
    return default


# --------------------------------------------------------------------------- #
# 单张贴纸
# --------------------------------------------------------------------------- #


@dataclass
class StickerItem:
    """套图里的一张表情，对应 ``meta.json`` 的 ``items[]`` 元素。

    :param index: 从 1 开始的序号，同时决定文件名（``001.png`` / ``001.gif``）。
    :param file_unique_id: Telegram 的稳定唯一 ID，**增量更新靠它判断是否已转换**。
    :param emoji: 关联 emoji，用于搜索过滤。
    :param source_format: 源格式 ``webp`` / ``webm`` / ``tgs``。
    :param media_file: 相对套图目录的成品路径，如 ``media/001.gif``。
    :param thumb_file: 相对套图目录的缩略图路径，如 ``thumbs/001.png``。
    :param is_animated: 是否需要悬停播放动图（webp 静态图为 False）。
    """

    index: int
    file_unique_id: str
    emoji: str = ""
    source_format: SourceFormat = "webp"
    media_file: str = ""
    thumb_file: str = ""
    is_animated: bool = False
    #: 用户在阶段 3 可能给单张表情加备注，便于搜索
    note: str = ""
    #: V2：原文件 MD5，用于全局去重（旧数据为空字符串，视为"未登记去重"）
    md5: str = ""
    #: V2：用户自定义的中文检索关键词（旧数据为空列表）
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可直接写进 ``meta.json`` 的字典（V2 新字段一并写出）。"""
        return {
            "index": self.index,
            "file_unique_id": self.file_unique_id,
            "emoji": self.emoji,
            "source_format": self.source_format,
            "media_file": self.media_file,
            "thumb_file": self.thumb_file,
            "is_animated": self.is_animated,
            "note": self.note,
            "md5": self.md5,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_index: int = 1) -> "StickerItem":
        """从 ``meta.json`` 字典还原；缺失/非法字段用默认值兜底（兼容 V1 旧数据）。"""
        index = _as_int(data.get("index"), default_index)
        source = _as_str(data.get("source_format"), "webp")
        if source not in ("webp", "webm", "tgs"):
            source = "webp"
        raw_tags = data.get("tags")
        tags: list[str] = []
        if isinstance(raw_tags, list):
            tags = [str(tag).strip() for tag in raw_tags if str(tag).strip()]
        return cls(
            index=index,
            file_unique_id=_as_str(data.get("file_unique_id"), ""),
            emoji=_as_str(data.get("emoji"), ""),
            source_format=source,  # type: ignore[arg-type]
            media_file=_as_str(data.get("media_file"), ""),
            thumb_file=_as_str(data.get("thumb_file"), ""),
            is_animated=_as_bool(data.get("is_animated"), False),
            note=_as_str(data.get("note"), ""),
            md5=_as_str(data.get("md5"), "").strip().lower(),
            tags=tags,
        )

    @property
    def is_ready(self) -> bool:
        """是否已完成转码（成品文件字段齐全），增量更新据此跳过。"""
        return bool(self.media_file and self.thumb_file)


# --------------------------------------------------------------------------- #
# 贴纸套图
# --------------------------------------------------------------------------- #


@dataclass
class StickerPack:
    """一个 Telegram 贴纸包，对应 ``packs/{short_name}/`` 整个目录。

    :param name: Telegram 短名（ASCII，同时是目录名）。
    :param title: 显示标题，可能含中文/emoji，**只存在 meta.json 里**。
    :param sticker_type: ``regular`` / ``mask`` / ``custom_emoji``。
    :param updated_at: 最近一次同步时间（UTC ISO-8601）。
    :param items: 贴纸列表，``index`` 从 1 单调递增。
    """

    name: str
    title: str = ""
    sticker_type: str = "regular"
    updated_at: str = field(default_factory=utc_now_iso)
    items: list[StickerItem] = field(default_factory=list)
    #: V2：来源 telelgram/qq_cache/custom/local_folder（旧数据缺省视为 telegram）
    source: str = "telegram"
    #: V2：是否允许增删移动改名（非 Telegram 来源默认 True；旧数据缺省 False 按来源推断）
    is_editable: bool = False

    def to_dict(self) -> dict[str, Any]:
        """序列化为 ``meta.json`` 字典（严格按规格书 §4 的字段顺序）。"""
        return {
            "name": self.name,
            "title": self.title,
            "sticker_type": self.sticker_type,
            "updated_at": self.updated_at,
            "source": self.source,
            "is_editable": self.is_editable,
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], fallback_name: str = "") -> "StickerPack":
        """从 ``meta.json`` 字典还原；``items`` 缺失时得到空列表而不是崩溃。"""
        raw_items = data.get("items") or []
        items: list[StickerItem] = []
        for position, raw in enumerate(raw_items, start=1):
            if isinstance(raw, dict):
                items.append(StickerItem.from_dict(raw, default_index=position))
        source = _as_str(data.get("source"), "telegram").strip().lower()
        if source not in PACK_SOURCES:
            source = "telegram"
        # is_editable 缺省时按来源推断：Telegram 来源不可编辑，其余可编辑
        default_editable = source != "telegram"
        return cls(
            name=_as_str(data.get("name"), fallback_name),
            title=_as_str(data.get("title"), ""),
            sticker_type=_as_str(data.get("sticker_type"), "regular"),
            updated_at=_as_str(data.get("updated_at"), utc_now_iso()),
            items=items,
            source=source,
            is_editable=_as_bool(data.get("is_editable"), default_editable),
        )

    # -- 查询辅助 ------------------------------------------------------ #
    def by_unique_id(self) -> dict[str, StickerItem]:
        """``file_unique_id`` → 贴纸，增量更新时用来判断"这张已经转好了"。"""
        return {item.file_unique_id: item for item in self.items if item.file_unique_id}

    @property
    def sticker_count(self) -> int:
        """贴纸张数。"""
        return len(self.items)

    @property
    def animated_count(self) -> int:
        """其中需要悬停播放的张数。"""
        return sum(1 for item in self.items if item.is_animated)

    def resort(self) -> None:
        """按 ``index`` 重新排序，并保证 index 从 1 连续（删过条目后调用）。"""
        self.items.sort(key=lambda item: item.index)
        for position, item in enumerate(self.items, start=1):
            item.index = position

    def touch(self) -> None:
        """刷新 ``updated_at`` 为当前时间。"""
        self.updated_at = utc_now_iso()


# --------------------------------------------------------------------------- #
# 应用配置
# --------------------------------------------------------------------------- #

#: 规格书 §4 的默认配置（字段名与顺序保持一致，便于人工核对）
CONFIG_DEFAULTS: dict[str, Any] = {
    "bot_token": "",
    "proxy_mode": "system",
    "proxy_url": "http://127.0.0.1:7890",
    "hotkey": "Alt+E",
    "left_click_action": "send",
    "right_click_action": "paste_only",
    "send_shortcut": "Enter",
    "paste_to_send_delay_ms": 220,
    "max_sticker_size_px": 256,
    "gif_fps": 20,
    "max_gif_size_mb": 3.0,
    "auto_hide_after_send": True,
    "restore_clipboard_text": False,
    "pack_order": [],
    # -- V2 新增配置项 --
    "capture_hotkey": "Alt+S",
    "qq_data_root": "",
    "default_inbox_pack": "local_inbox",
    # -- V2.2 OneBot 11 云端收藏拉取 --
    "onebot_http_url": "http://127.0.0.1:3000",
    "onebot_access_token": "",
    "onebot_fetch_count": 500,
}


@dataclass
class AppConfig:
    """``config.json`` 的内存表示。

    字段取值有严格的下限/上限约束（见 :meth:`validated`），因为用户能在设置页
    拖滑块、也可能手工改 JSON —— 一个 ``gif_fps=0`` 会让 ffmpeg 直接报错。
    """

    bot_token: str = ""
    proxy_mode: ProxyMode = "system"
    proxy_url: str = "http://127.0.0.1:7890"
    hotkey: str = "Alt+E"
    left_click_action: ClickAction = "send"
    right_click_action: ClickAction = "paste_only"
    send_shortcut: SendShortcut = "Enter"
    paste_to_send_delay_ms: int = 220
    max_sticker_size_px: int = 256
    gif_fps: int = 20
    max_gif_size_mb: float = 3.0
    auto_hide_after_send: bool = True
    restore_clipboard_text: bool = False
    pack_order: list[str] = field(default_factory=list)
    #: V2：全局"随手收图"热键（空字符串或 "none" 视为关闭）
    capture_hotkey: str = "Alt+S"
    #: V2：用户手动指定的 NTQQ 数据根目录（空表示自动探测当前用户文档目录）
    qq_data_root: str = ""
    #: V2：剪贴板收图的默认收件箱分组名
    default_inbox_pack: str = "local_inbox"
    #: V2.2：OneBot 11 HTTP 接口地址（NapCat / LLOneBot / SnowLuma）
    onebot_http_url: str = "http://127.0.0.1:3000"
    #: V2.2：OneBot Access Token（可空）
    onebot_access_token: str = ""
    #: V2.2：拉取云端收藏数量上限
    onebot_fetch_count: int = 500

    # -- 校验 ---------------------------------------------------------- #
    def validated(self) -> "AppConfig":
        """就地修正越界字段并返回自身（链式调用）。

        范围依据：规格书 §5.4 要求延迟滑块 100–600ms、尺寸默认 256px、
        GIF 上限默认 3MB。取整/夹紧而不是抛异常，避免一个坏字段让整个配置加载失败。
        """
        if self.proxy_mode not in PROXY_MODES:
            self.proxy_mode = "system"
        if self.left_click_action not in ("send", "paste_only"):
            self.left_click_action = "send"
        if self.right_click_action not in ("send", "paste_only"):
            self.right_click_action = "paste_only"
        if self.send_shortcut not in ("Enter", "Ctrl+Enter", "none"):
            self.send_shortcut = "Enter"
        if not isinstance(self.pack_order, list):
            self.pack_order = []
        self.pack_order = [str(name) for name in self.pack_order if name]

        self.paste_to_send_delay_ms = min(max(int(self.paste_to_send_delay_ms), 100), 600)
        self.max_sticker_size_px = min(max(int(self.max_sticker_size_px), 64), 512)
        self.gif_fps = min(max(int(self.gif_fps), 5), 30)
        # GIF 体积上限至少 0.5MB，否则连一张 256px 贴纸都装不下
        self.max_gif_size_mb = min(max(float(self.max_gif_size_mb), 0.5), 20.0)
        if not self.hotkey or not self.hotkey.strip():
            self.hotkey = "Alt+E"
        # V2：capture_hotkey 允许为空/关闭，非空时保持原样（不强制等于默认值）
        if self.capture_hotkey is None:
            self.capture_hotkey = "Alt+S"
        self.capture_hotkey = str(self.capture_hotkey).strip()
        self.qq_data_root = str(self.qq_data_root or "").strip()
        inbox = str(self.default_inbox_pack or "").strip()
        self.default_inbox_pack = inbox or "local_inbox"
        # V2.2 OneBot
        self.onebot_http_url = str(self.onebot_http_url or "").strip() or "http://127.0.0.1:3000"
        self.onebot_access_token = str(self.onebot_access_token or "").strip()
        self.onebot_fetch_count = min(max(int(self.onebot_fetch_count or 500), 1), 2000)
        return self

    # -- 序列化 -------------------------------------------------------- #
    def to_dict(self) -> dict[str, Any]:
        """序列化为 ``config.json`` 字典（字段顺序与规格书一致）。"""
        return {
            "bot_token": self.bot_token,
            "proxy_mode": self.proxy_mode,
            "proxy_url": self.proxy_url,
            "hotkey": self.hotkey,
            "left_click_action": self.left_click_action,
            "right_click_action": self.right_click_action,
            "send_shortcut": self.send_shortcut,
            "paste_to_send_delay_ms": self.paste_to_send_delay_ms,
            "max_sticker_size_px": self.max_sticker_size_px,
            "gif_fps": self.gif_fps,
            "max_gif_size_mb": self.max_gif_size_mb,
            "auto_hide_after_send": self.auto_hide_after_send,
            "restore_clipboard_text": self.restore_clipboard_text,
            "pack_order": list(self.pack_order),
            "capture_hotkey": self.capture_hotkey,
            "qq_data_root": self.qq_data_root,
            "default_inbox_pack": self.default_inbox_pack,
            "onebot_http_url": self.onebot_http_url,
            "onebot_access_token": self.onebot_access_token,
            "onebot_fetch_count": self.onebot_fetch_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        """从 ``config.json`` 字典还原并校验；任何缺失字段回落默认值。"""
        defaults = CONFIG_DEFAULTS
        raw = data if isinstance(data, dict) else {}
        config = cls(
            bot_token=_as_str(raw.get("bot_token"), defaults["bot_token"]).strip(),
            proxy_mode=_as_str(raw.get("proxy_mode"), defaults["proxy_mode"]),  # type: ignore[arg-type]
            proxy_url=_as_str(raw.get("proxy_url"), defaults["proxy_url"]),
            hotkey=_as_str(raw.get("hotkey"), defaults["hotkey"]),
            left_click_action=_as_str(raw.get("left_click_action"), defaults["left_click_action"]),  # type: ignore[arg-type]
            right_click_action=_as_str(raw.get("right_click_action"), defaults["right_click_action"]),  # type: ignore[arg-type]
            send_shortcut=_as_str(raw.get("send_shortcut"), defaults["send_shortcut"]),  # type: ignore[arg-type]
            paste_to_send_delay_ms=_as_int(raw.get("paste_to_send_delay_ms"), defaults["paste_to_send_delay_ms"]),
            max_sticker_size_px=_as_int(raw.get("max_sticker_size_px"), defaults["max_sticker_size_px"]),
            gif_fps=_as_int(raw.get("gif_fps"), defaults["gif_fps"]),
            max_gif_size_mb=_as_float(raw.get("max_gif_size_mb"), defaults["max_gif_size_mb"]),
            auto_hide_after_send=_as_bool(raw.get("auto_hide_after_send"), defaults["auto_hide_after_send"]),
            restore_clipboard_text=_as_bool(raw.get("restore_clipboard_text"), defaults["restore_clipboard_text"]),
            pack_order=list(raw.get("pack_order") or []),
            capture_hotkey=_as_str(raw.get("capture_hotkey"), defaults["capture_hotkey"]),
            qq_data_root=_as_str(raw.get("qq_data_root"), defaults["qq_data_root"]),
            default_inbox_pack=_as_str(raw.get("default_inbox_pack"), defaults["default_inbox_pack"]),
            onebot_http_url=_as_str(raw.get("onebot_http_url"), defaults["onebot_http_url"]),
            onebot_access_token=_as_str(raw.get("onebot_access_token"), defaults["onebot_access_token"]),
            onebot_fetch_count=_as_int(raw.get("onebot_fetch_count"), defaults["onebot_fetch_count"]),
        )
        return config.validated()

    @classmethod
    def default(cls) -> "AppConfig":
        """返回一份校验过的默认配置。"""
        return cls.from_dict({})

    # -- 便捷 ---------------------------------------------------------- #
    @property
    def has_token(self) -> bool:
        """是否已填写 Bot Token。"""
        return bool(self.bot_token.strip())

    def masked_token(self) -> str:
        """用于日志/界面展示的脱敏 Token（``123456:AAH***xyz``）。"""
        token = self.bot_token.strip()
        if not token:
            return ""
        head, _, tail = token.partition(":")
        if not tail:
            return token[:4] + "***"
        return f"{head}:***{tail[-3:]}" if len(tail) > 6 else f"{head}:***"
