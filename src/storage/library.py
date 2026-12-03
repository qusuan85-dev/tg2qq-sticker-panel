"""本地贴纸库：索引加载、增删改排序、最近使用记录（规格书 §3 / §4）。

本模块是 ``packs/`` 目录的**唯一读写入口**，供阶段 3 的悬浮面板 / 管理窗口调用：
索引（``list_packs`` / ``load_pack`` / ``exists``，单个半截 ``meta.json`` 只跳过自己）、
素材定位（``media_path`` / ``thumb_path``，缺失返回 ``None`` 而不抛异常）、写入
（``save_pack`` / ``delete_pack`` / ``touch_pack``，``meta.json`` 走
:func:`src.config.atomic_write_json`）、排序置顶（``reorder`` / ``move_to_top``，
顺序存 ``config.json`` 的 ``pack_order``，不额外维护索引文件）、搜索统计
（``search`` / ``disk_usage`` / ``stats``）、最近使用（``recent_items`` /
``push_recent_item``，存储仍是 ``recents.json``）。

安全：目录名只可能来自 :func:`sanitize_pack_name`（白名单 ``[A-Za-z0-9_-]``、
长度 ≤ 64），不可能是 ``.`` / ``..``、不含路径分隔符与盘符、不会撞上 Windows 保留
设备名（``CON`` 等会被加前缀 ``_`` 中和）；``meta.json`` 里的 ``media_file`` 按不可信
输入处理（拒绝绝对路径与 ``..``），防止读取路径穿越出 ``packs/``。

线程模型：不做内存缓存（每次读盘）；``meta.json`` 读写、``pack_order``、``recents.json``
的"读-改-写"分别由 :data:`_INDEX_LOCK` / :data:`_ORDER_LOCK` / :data:`_RECENTS_LOCK` 串行化。
"""

from __future__ import annotations

import os
import re
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path

from ..config import (
    atomic_write_json,
    load_config,
    load_recents,
    packs_dir,
    push_recent,
    read_json,
    save_config,
    save_recents,
)
from ..models import StickerItem, StickerPack

__all__ = [
    "MAX_SEARCH_RESULTS",
    "META_FILE",
    "PackStore",
    "build_md5_index",
    "push_recent_item",
    "recent_items",
    "sanitize_pack_name",
]

#: 每个套图目录下索引文件的固定名字（规格书 §4）
META_FILE = "meta.json"

#: 套图目录内的两个约定子目录（转码阶段写入，本模块只负责定位）
_MEDIA_DIR = "media"
_THUMB_DIR = "thumbs"

#: 单次搜索最多返回的命中数：面板一次最多几百格，再多也没意义，也避免卡住 UI
MAX_SEARCH_RESULTS = 500

#: 套图短名最大长度（Windows 单层目录名上限 255，64 足够且便于日志/调试）
_MAX_NAME_LEN = 64

#: 非法字符**连续段**统一替换成一个下划线（顺便完成"折叠重复"）
_ILLEGAL_CHARS = re.compile(r"[^A-Za-z0-9_-]+")

#: Windows 保留设备名：即使带上扩展名也不能作为文件/目录名（大小写不敏感）
_RESERVED_NAMES: frozenset[str] = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)

#: ``config.json`` 里 ``pack_order`` 的读-改-写锁（防止两次拖拽互相覆盖）
_ORDER_LOCK = threading.RLock()

#: ``recents.json`` 的读-改-写锁（UI 线程 push 与剪枝可能并发）
_RECENTS_LOCK = threading.RLock()

#: ``meta.json`` 读写互斥锁：Windows 上 ``os.replace`` 覆盖正被读取的文件会抛
#: ``PermissionError``（无 ``FILE_SHARE_DELETE``），故读/换索引必须串行；顺序 RECENTS → INDEX → ORDER。
_INDEX_LOCK = threading.RLock()


def build_md5_index(packs: list[StickerPack]) -> dict[str, tuple[str, int]]:
    """汇总所有分组里已存在的 ``md5`` → ``(套图名, item.index)`` 的全局去重索引。

    规格书 §2.3：只要某张图的 MD5 已存在于库中（**哪怕用户已把它移到别的自定义分类**），
    再次扫描/收图就必须跳过，避免重复导入回「待整理 / QQ 收藏」。

    同一 md5 出现在多个分组时保留首次遇到的那条（仅用于"存在性"判断，位置不重要）。
    """
    index: dict[str, tuple[str, int]] = {}
    for pack in packs:
        for item in pack.items:
            md5 = (item.md5 or "").strip().lower()
            if md5 and md5 not in index:
                index[md5] = (pack.name, item.index)
    return index


def sanitize_pack_name(raw: str) -> str:
    """把不可信的套图名清洗成一个安全的目录名。

    规则（按顺序）：去首尾空白 → 不在 ``[A-Za-z0-9_-]`` 里的字符（含空格、``.``、
    ``/``、``\\``、控制字符）**连续段**替换成 ``_`` → 截断到 64 字符 → 空或全下划线
    抛 :class:`ValueError` → Windows 保留名（``CON`` / ``PRN`` / ``AUX`` / ``NUL`` /
    ``COM1-9`` / ``LPT1-9``）加前缀 ``_`` 中和（不抛异常，保证调用方拿到可用名）。

    :raises ValueError: 名字为空、全是非法字符，或不是字符串。
    """
    if not isinstance(raw, str):
        raise ValueError("套图名必须是字符串")
    name = raw.strip()
    if not name:
        raise ValueError("套图名不能为空")
    name = _ILLEGAL_CHARS.sub("_", name)
    if len(name) > _MAX_NAME_LEN:
        name = name[:_MAX_NAME_LEN]
    # 只剩 "_" 说明原名全是分隔符/符号（如 "."、".."、"///"），不可作为目录名
    if not name.strip("_"):
        raise ValueError(f"套图名不合法：{raw!r}")
    if name.upper() in _RESERVED_NAMES:
        name = "_" + name
    return name


def _try_sanitize(raw: str) -> str | None:
    """清洗失败时返回 ``None``：读路径（load/exists/media）宁可"查不到"也不抛异常。"""
    try:
        return sanitize_pack_name(raw)
    except (TypeError, ValueError):
        return None


def _safe_relative(rel: str) -> tuple[str, ...] | None:
    """把 ``meta.json`` 里的相对路径拆成安全分段；绝对路径 / 盘符 / ``..`` 一律拒绝。

    反斜杠也当分隔符（手工改过的 JSON 可能用 Windows 写法），``""``/``"."`` 直接丢弃。
    """
    if not isinstance(rel, str):
        return None
    text = rel.strip().replace("\\", "/")
    if not text or text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        return None
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    return tuple(parts) if parts else None


def _child_of(base: Path, rel: str, root: Path) -> Path | None:
    """安全地把 ``rel`` 拼到 ``base`` 下，并确认结果（解析符号链接后）仍在 ``root`` 里。"""
    parts = _safe_relative(rel)
    if parts is None:
        return None
    candidate = base.joinpath(*parts)
    try:
        # strict=False：文件不存在时也能 resolve；跨出 root（含 junction/符号链接）则拒绝
        candidate.resolve().relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate


class PackStore:
    """``packs/`` 目录的读写门面（一个实例对应一个库根目录）。

    :param root: 库根目录；``None`` 时用 :func:`src.config.packs_dir`（便携模式的
        ``data/packs``），测试可传临时目录隔离。``self.root`` 存**绝对路径**，
        保证返回给 UI 的素材路径可直接使用。
    """

    def __init__(self, root: Path | None = None) -> None:
        base = Path(root).expanduser() if root is not None else packs_dir()
        # 统一成绝对路径：UI 侧 QPixmap 直接吃绝对路径，不依赖进程当前工作目录
        self.root: Path = base.resolve()

    def _dir_for(self, name: str) -> Path | None:
        """校验名字后再拼目录；非法名字返回 ``None``（读路径不抛异常）。"""
        safe = _try_sanitize(name)
        return None if safe is None else self.root / safe

    def _iter_pack_dirs(self) -> Iterator[Path]:
        """遍历库里"名字本身合法"的直接子目录（不递归，跳过隐藏/损坏目录）。"""
        if not self.root.is_dir():
            return
        try:
            children = sorted(self.root.iterdir(), key=lambda path: path.name)
        except OSError:
            return
        for child in children:
            try:
                if child.is_dir() and sanitize_pack_name(child.name) == child.name:
                    yield child
            except (OSError, ValueError):
                continue

    def _load_from_dir(self, directory: Path) -> StickerPack | None:
        """读取一个套图目录的 ``meta.json``；缺失/损坏/结构异常一律返回 ``None``。"""
        with _INDEX_LOCK:
            raw = read_json(directory / META_FILE, default=None)
            if not isinstance(raw, dict):
                return None
            try:
                pack = StickerPack.from_dict(raw, fallback_name=directory.name)
            except (TypeError, ValueError):
                return None
            # meta.json 被篡改（name 与目录名不一致）时以目录名为准，
            # 否则后续 save/delete 会操作到另一个目录
            if _try_sanitize(pack.name) != directory.name:
                pack.name = directory.name
            return pack

    def list_packs(self) -> list[StickerPack]:
        """加载全部有效套图，按 ``config`` 的 ``pack_order`` 排序。

        未出现在 ``pack_order`` 里的套图（新下载的、手工放进去的）排在已排序的后面，
        彼此按标题（大小写不敏感）再按名字排序；``meta.json`` 损坏的目录直接跳过。
        """
        packs: list[StickerPack] = [
            pack for directory in self._iter_pack_dirs() if (pack := self._load_from_dir(directory)) is not None
        ]
        rank: dict[str, int] = {}
        with _ORDER_LOCK:  # 读 config 与写 config 共用锁，避免 Windows 上读写互斥失败
            order = load_config().pack_order
        for position, name in enumerate(order):
            rank.setdefault(name, position)  # 手工改坏的 config 可能重复，首次出现的位置优先

        def sort_key(pack: StickerPack) -> tuple[int, int, str, str]:
            """已排序的按序位，未知的按"标题 → 名字"排在后面。"""
            if pack.name in rank:
                return (0, rank[pack.name], "", "")
            return (1, 0, pack.title.casefold(), pack.name.casefold())

        packs.sort(key=sort_key)
        return packs

    def load_pack(self, name: str) -> StickerPack | None:
        """读取单个套图；目录不存在、``meta.json`` 损坏或名字非法时返回 ``None``。"""
        directory = self._dir_for(name)
        if directory is None or not directory.is_dir():
            return None
        return self._load_from_dir(directory)

    def pack_dir(self, name: str) -> Path:
        """返回套图目录的绝对路径（不保证存在）。

        :raises ValueError: ``name`` 无法清洗成安全目录名。
        """
        return self.root / sanitize_pack_name(name)

    def media_path(self, pack: StickerPack, item: StickerItem) -> Path | None:
        """返回贴纸成品文件的绝对路径；文件不存在或路径不可信时返回 ``None``。"""
        base = self._dir_for(pack.name)
        if base is None:
            return None
        candidate = _child_of(base, item.media_file, self.root)
        return candidate if candidate is not None and candidate.is_file() else None

    def thumb_path(self, pack: StickerPack, item: StickerItem) -> Path | None:
        """返回贴纸缩略图的绝对路径；文件不存在或路径不可信时返回 ``None``。"""
        base = self._dir_for(pack.name)
        if base is None:
            return None
        candidate = _child_of(base, item.thumb_file, self.root)
        return candidate if candidate is not None and candidate.is_file() else None

    def exists(self, name: str) -> bool:
        """套图是否存在（目录在且 ``meta.json`` 可解析成对象）。"""
        directory = self._dir_for(name)
        if directory is None or not directory.is_dir():
            return False
        with _INDEX_LOCK:
            return isinstance(read_json(directory / META_FILE, default=None), dict)

    def save_pack(self, pack: StickerPack) -> Path:
        """原子写入该套图的 ``meta.json``，并确保 ``media``/``thumbs`` 目录存在。

        名字先经 :func:`sanitize_pack_name` 归一；归一结果与 ``pack.name`` 不同时
        **就地改写** ``pack.name``（例如误带空格），保证"返回的路径"与"对象里的
        名字"永远一致。

        :raises ValueError: ``pack.name`` 无法清洗成本地目录名。
        """
        safe = sanitize_pack_name(pack.name)
        if safe != pack.name:
            pack.name = safe
        directory = self.root / safe
        (directory / _MEDIA_DIR).mkdir(parents=True, exist_ok=True)
        (directory / _THUMB_DIR).mkdir(parents=True, exist_ok=True)
        target = directory / META_FILE
        with _INDEX_LOCK:  # 可能与 list_packs 的读取撞车，见 _INDEX_LOCK 注释
            atomic_write_json(target, pack.to_dict())
        return target

    def delete_pack(self, name: str) -> bool:
        """删除整个套图目录（含 media/thumbs）；目录本来就不存在时返回 ``False``。

        删不掉（被占用）时返回 ``False`` 而不抛异常，并把名字从 ``pack_order`` 摘掉。
        """
        directory = self._dir_for(name)
        if directory is None or not directory.is_dir():
            return False
        try:
            resolved = directory.resolve()
        except OSError:
            return False
        # 双保险：只允许删 packs/ 的直接子目录，符号链接指到外面的一律拒绝
        if resolved.parent != self.root:
            return False
        with _INDEX_LOCK:  # rmtree 会删掉 meta.json，避免与并发读取互斥失败
            try:
                shutil.rmtree(directory)
            except OSError:
                return False
        self._forget_from_order(resolved.name)
        return True

    def touch_pack(self, pack: StickerPack) -> None:
        """刷新 ``updated_at`` 并立即落盘（增量更新成功后调用）。"""
        pack.touch()
        self.save_pack(pack)

    def reorder(self, names: list[str]) -> None:
        """把 ``names`` 作为新的套图顺序持久化到 ``config.json`` 的 ``pack_order``。

        不合法/重复名字静默丢弃；其它 config 字段原样保留；未列出的套图仍按标题排在末尾。
        """
        cleaned: list[str] = []
        seen: set[str] = set()
        for name in names or []:
            safe = _try_sanitize(name)
            if safe is None or safe in seen:
                continue
            seen.add(safe)
            cleaned.append(safe)
        with _ORDER_LOCK:
            config = load_config()
            config.pack_order = cleaned
            save_config(config)

    def move_to_top(self, name: str) -> None:
        """把某个套图置顶（重排 ``pack_order``：先摘掉旧位置再插到最前）。

        :raises ValueError: ``name`` 无法清洗成安全目录名。
        """
        safe = sanitize_pack_name(name)
        with _ORDER_LOCK:
            config = load_config()
            config.pack_order = [safe, *[entry for entry in config.pack_order if entry != safe]]
            save_config(config)

    def _forget_from_order(self, name: str) -> None:
        """套图删除后把它的名字从 ``pack_order`` 里摘掉（config 写失败则放弃）。"""
        with _ORDER_LOCK:
            try:
                config = load_config()
                if name not in config.pack_order:
                    return
                config.pack_order = [entry for entry in config.pack_order if entry != name]
                save_config(config)
            except OSError:
                return

    def search(
        self, query: str, packs: list[StickerPack] | None = None
    ) -> list[tuple[StickerPack, StickerItem]]:
        """在单张表情的 ``tags``（中文关键词）/ ``emoji`` / ``note``，以及所属套图的
        ``title`` / ``name`` 里做 **不区分大小写、空格分词模糊** 搜索（V2）。

        规则：
        * 空查询返回全部贴纸，顺序与 :meth:`list_packs` 一致；
        * 查询按空白拆成多个关键词，**每个关键词都必须命中**（AND），任意关键词命中
          单张表情或整包（标题/名字）即算该关键词命中；
        * 命中套图标题/名字时该套图的所有贴纸都算命中；
        * 最多返回 :data:`MAX_SEARCH_RESULTS` 条。

        :param packs: 可复用的已加载套图列表（调用方缓存时传入），``None`` 则现读。
        """
        tokens = [tok for tok in (query or "").strip().casefold().split() if tok]
        hits: list[tuple[StickerPack, StickerItem]] = []
        for pack in packs if packs is not None else self.list_packs():
            pack_haystack = f"{pack.title} {pack.name}".casefold()
            pack_hit_tokens = {tok for tok in tokens if tok in pack_haystack}
            for item in pack.items:
                if not tokens:
                    hits.append((pack, item))
                else:
                    item_haystack = f"{' '.join(item.tags)} {item.emoji} {item.note}".casefold()
                    # 每个 token 都必须命中（整包命中 或 单张命中）
                    if all(tok in pack_hit_tokens or tok in item_haystack for tok in tokens):
                        hits.append((pack, item))
                if len(hits) >= MAX_SEARCH_RESULTS:
                    return hits
        return hits

    # -- V2：全局去重索引 --------------------------------------------- #
    def md5_index(self, packs: list[StickerPack] | None = None) -> dict[str, tuple[str, int]]:
        """返回库内全局 MD5 去重索引（见 :func:`build_md5_index`）。"""
        return build_md5_index(packs if packs is not None else self.list_packs())

    def has_md5(self, md5: str, packs: list[StickerPack] | None = None) -> bool:
        """某个 md5 是否已在库中（大小写不敏感）。"""
        needle = (md5 or "").strip().lower()
        if not needle:
            return False
        return needle in self.md5_index(packs)

    # -- V2：分类与批量管理 ------------------------------------------- #
    def create_pack(
        self,
        name: str,
        title: str = "",
        *,
        source: str = "custom",
        is_editable: bool = True,
    ) -> StickerPack:
        """新建一个空套图（自定义分组）并落盘，返回对象。

        已存在同名套图时直接返回既有对象（不覆盖其内容）。
        """
        from ..models import PACK_SOURCES

        safe = sanitize_pack_name(name)
        existing = self.load_pack(safe)
        if existing is not None:
            return existing
        src = source if source in PACK_SOURCES else "custom"
        pack = StickerPack(name=safe, title=title or safe, source=src, is_editable=is_editable)
        self.save_pack(pack)
        return pack

    def ensure_pack(
        self, name: str, title: str = "", *, source: str = "custom"
    ) -> StickerPack:
        """确保某个分组存在（不存在则创建），返回其对象。用于收件箱自动创建。"""
        existing = self.load_pack(name)
        if existing is not None:
            return existing
        return self.create_pack(name, title, source=source, is_editable=True)

    def add_items(self, pack_name: str, items: list[StickerItem]) -> int:
        """向指定分组追加贴纸（自动重排 index 连续），返回新增张数。"""
        pack = self.load_pack(pack_name)
        if pack is None:
            return 0
        start = len(pack.items)
        for offset, item in enumerate(items, start=start + 1):
            item.index = offset
            pack.items.append(item)
        pack.resort()
        pack.touch()
        self.save_pack(pack)
        return len(items)

    def rename_pack(self, old_name: str, new_name: str, new_title: str | None = None) -> StickerPack | None:
        """重命名分组：目录迁移 + ``meta.json`` 更新 + ``pack_order`` 替换。

        :raises ValueError: 新名字非法或与现有分组冲突。
        """
        src = self._dir_for(old_name)
        if src is None or not src.is_dir():
            return None
        pack = self.load_pack(old_name)
        if pack is None:
            return None
        safe_new = sanitize_pack_name(new_name)
        if safe_new != old_name and (self.root / safe_new).exists():
            raise ValueError(f"分组名已存在：{safe_new}")
        dest = self.root / safe_new
        with _INDEX_LOCK:
            if safe_new != old_name:
                try:
                    src.rename(dest)
                except OSError as exc:
                    raise ValueError(f"重命名分组失败：{exc}") from exc
        pack.name = safe_new
        if new_title is not None:
            pack.title = new_title
        pack.touch()
        self.save_pack(pack)
        # 在 pack_order 里把旧名替换成新名（保持位置）
        with _ORDER_LOCK:
            try:
                config = load_config()
                if old_name in config.pack_order:
                    config.pack_order = [safe_new if n == old_name else n for n in config.pack_order]
                    save_config(config)
            except OSError:
                pass
        return pack

    def set_pack_title(self, name: str, title: str) -> bool:
        """只改分组的显示标题（不动目录名）。"""
        pack = self.load_pack(name)
        if pack is None:
            return False
        pack.title = title
        pack.touch()
        self.save_pack(pack)
        return True

    def set_tags(self, pack_name: str, item_index: int, tags: list[str]) -> bool:
        """设置单张贴纸的中文关键词标签。"""
        pack = self.load_pack(pack_name)
        if pack is None:
            return False
        for item in pack.items:
            if item.index == item_index:
                item.tags = [str(t).strip() for t in tags if str(t).strip()]
                pack.touch()
                self.save_pack(pack)
                return True
        return False

    def _remove_items(self, pack: StickerPack, indexes: set[int]) -> int:
        """从内存对象里移除指定 index 的贴纸并重排；返回移除数（不落盘）。"""
        before = len(pack.items)
        pack.items = [item for item in pack.items if item.index not in indexes]
        pack.resort()
        return before - len(pack.items)

    def delete_items(self, pack_name: str, indexes: list[int]) -> int:
        """从分组里批量删除若干贴纸（含磁盘素材与缩略图文件），返回删除张数。"""
        pack = self.load_pack(pack_name)
        if pack is None:
            return 0
        want = set(int(i) for i in indexes)
        targets = [item for item in pack.items if item.index in want]
        if not targets:
            return 0
        base = self._dir_for(pack_name)
        for item in targets:
            for rel in (item.media_file, item.thumb_file):
                target = _child_of(base, rel, self.root) if base else None
                if target is not None and target.is_file():
                    try:
                        target.unlink()
                    except OSError:
                        pass
        removed = self._remove_items(pack, want)
        pack.touch()
        self.save_pack(pack)
        return removed

    def move_items(
        self, src_pack: str, indexes: list[int], dest_pack: str
    ) -> tuple[int, bool]:
        """把若干贴纸从 ``src_pack`` 移动到 ``dest_pack``（物理搬运文件）。

        返回 ``(移动张数, dest_是否被自动创建)``。
        """
        if src_pack == dest_pack:
            return 0, False
        src = self.load_pack(src_pack)
        if src is None:
            return 0, False
        created = self.load_pack(dest_pack) is None
        dest = self.ensure_pack(dest_pack, dest_pack, source="custom")
        want = set(int(i) for i in indexes)
        selected = [item for item in src.items if item.index in want]
        if not selected:
            return 0, created
        src_base = self._dir_for(src_pack)
        dest_base = self.root / dest.name
        (dest_base / _MEDIA_DIR).mkdir(parents=True, exist_ok=True)
        (dest_base / _THUMB_DIR).mkdir(parents=True, exist_ok=True)
        moved: list[StickerItem] = []
        next_index = len(dest.items) + 1
        for item in selected:
            new_item = StickerItem(
                index=next_index,
                file_unique_id=item.file_unique_id,
                emoji=item.emoji,
                source_format=item.source_format,
                is_animated=item.is_animated,
                note=item.note,
                md5=item.md5,
                tags=list(item.tags),
            )
            new_media = f"{_MEDIA_DIR}/{next_index:03d}{Path(item.media_file).suffix or '.bin'}"
            new_thumb = f"{_THUMB_DIR}/{next_index:03d}.png"
            for old_rel, new_rel in ((item.media_file, new_media), (item.thumb_file, new_thumb)):
                s = _child_of(src_base, old_rel, self.root) if src_base else None
                if s is not None and s.is_file():
                    d = dest_base.joinpath(*new_rel.split("/"))
                    d.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.move(str(s), str(d))
                    except OSError:
                        # 搬运失败就尝试复制，至少不丢图
                        try:
                            shutil.copy2(str(s), str(d))
                        except OSError:
                            continue
            new_item.media_file = new_media
            new_item.thumb_file = new_thumb
            moved.append(new_item)
            next_index += 1
        # 从源移除已搬走的
        self._remove_items(src, want)
        src.touch()
        dest.items.extend(moved)
        dest.resort()
        dest.touch()
        # 先存 dest 再存 src（meta.json 落盘互斥）
        self.save_pack(dest)
        self.save_pack(src)
        return len(moved), created

    def copy_items(self, src_pack: str, indexes: list[int], dest_pack: str) -> tuple[int, bool]:
        """把若干贴纸从 ``src_pack`` 复制到 ``dest_pack``（物理复制文件，源保留）。"""
        src = self.load_pack(src_pack)
        if src is None:
            return 0, False
        created = self.load_pack(dest_pack) is None
        dest = self.ensure_pack(dest_pack, dest_pack, source="custom")
        want = set(int(i) for i in indexes)
        selected = [item for item in src.items if item.index in want]
        if not selected:
            return 0, created
        src_base = self._dir_for(src_pack)
        dest_base = self.root / dest.name
        (dest_base / _MEDIA_DIR).mkdir(parents=True, exist_ok=True)
        (dest_base / _THUMB_DIR).mkdir(parents=True, exist_ok=True)
        copied: list[StickerItem] = []
        next_index = len(dest.items) + 1
        for item in selected:
            new_item = StickerItem(
                index=next_index,
                file_unique_id=item.file_unique_id,
                emoji=item.emoji,
                source_format=item.source_format,
                is_animated=item.is_animated,
                note=item.note,
                md5=item.md5,
                tags=list(item.tags),
            )
            new_media = f"{_MEDIA_DIR}/{next_index:03d}{Path(item.media_file).suffix or '.bin'}"
            new_thumb = f"{_THUMB_DIR}/{next_index:03d}.png"
            for old_rel, new_rel in ((item.media_file, new_media), (item.thumb_file, new_thumb)):
                s = _child_of(src_base, old_rel, self.root) if src_base else None
                if s is not None and s.is_file():
                    d = dest_base.joinpath(*new_rel.split("/"))
                    d.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.copy2(str(s), str(d))
                    except OSError:
                        continue
            new_item.media_file = new_media
            new_item.thumb_file = new_thumb
            copied.append(new_item)
            next_index += 1
        dest.items.extend(copied)
        dest.resort()
        dest.touch()
        self.save_pack(dest)
        return len(copied), created


    def disk_usage(self, name: str) -> int:
        """该套图目录占用的字节数；目录不存在或不可读时返回 ``0``。

        用 ``os.walk(followlinks=False)``（不跟随符号链接，避免成环递归），而非 ``rglob``。
        """
        directory = self._dir_for(name)
        if directory is None or not directory.is_dir():
            return 0
        total = 0
        for current, _dirnames, filenames in os.walk(directory, followlinks=False):
            for filename in filenames:
                try:
                    total += (Path(current) / filename).stat().st_size
                except OSError:
                    continue
        return total

    def total_usage(self) -> int:
        """整个 ``packs/`` 目录占用的字节数（含 ``meta.json`` 已损坏但文件还在的目录）。"""
        return sum(self.disk_usage(directory.name) for directory in self._iter_pack_dirs())

    def stats(self) -> dict:
        """汇总统计：``{"packs": 套图数, "stickers": 贴纸数, "bytes": 磁盘占用}``。"""
        packs = self.list_packs()
        return {
            "packs": len(packs),
            "stickers": sum(pack.sticker_count for pack in packs),
            "bytes": self.total_usage(),
        }


def recent_items(store: PackStore) -> list[tuple[StickerPack, StickerItem]]:
    """把 ``recents.json`` 里的记录解析成仍然有效的 ``(套图, 贴纸)`` 列表。

    顺序即磁盘顺序（最新在最前）。**存活性校验**：套图目录/``meta.json``/贴纸条目/
    成品文件任一缺失即丢弃（删套图不该让面板报错），并把剪枝列表写回 ``recents.json``。
    """
    with _RECENTS_LOCK:
        entries = load_recents()
        resolved: list[tuple[StickerPack, StickerItem]] = []
        live: list[dict[str, str]] = []
        pack_cache: dict[str, StickerPack | None] = {}
        for entry in entries:
            pack_name = entry["pack"]
            if pack_name not in pack_cache:
                pack_cache[pack_name] = store.load_pack(pack_name)
            pack = pack_cache[pack_name]
            if pack is None:
                continue
            item = pack.by_unique_id().get(entry["file"])
            if item is None or not item.is_ready:
                continue
            if store.media_path(pack, item) is None:
                continue
            resolved.append((pack, item))
            live.append({"pack": pack.name, "file": entry["file"]})
        if len(live) != len(entries):
            # 剪枝落盘失败不影响本次展示（下次再剪一次而已）
            try:
                save_recents(live)
            except OSError:
                pass
        return resolved


def push_recent_item(store: PackStore, pack: StickerPack, item: StickerItem) -> None:
    """把刚发送的一张贴纸推到最近使用最前面（同项去重，最多保留 40 条）。

    只记录"套图此刻确实在磁盘上"的贴纸，避免 ``recents.json`` 里留下永远解析不出的记录。
    """
    if not item.file_unique_id:
        return
    if not store.exists(pack.name):
        return
    with _RECENTS_LOCK:
        # 去重 + 截断到 MAX_RECENT_ITEMS 由 config.push_recent 负责，这里不重复实现
        push_recent(pack.name, item.file_unique_id)
