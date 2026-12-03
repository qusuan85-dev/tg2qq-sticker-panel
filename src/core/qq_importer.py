"""V2 导入引擎：NTQQ 本地缓存扫描 / 本地文件夹导入 / 剪贴板收图。

设计约束（对应 V2 规格书 §一）
------------------------------
* **零风控**：只读磁盘缓存目录 + 剪贴板，绝不注入 QQ 进程、绝不解密 ``nt_db``。
* **魔数识别**：NTQQ 缓存里大量图片没有扩展名（哈希命名），一律读**前 12 字节**
  按文件头判断真实格式，不信任后缀名。
* **零 UI 依赖**：本模块不 import Qt；进度通过 ``progress_cb(done, total, message)``
  回调上报，由 UI 层转成 Qt 信号，保证扫描/转码不阻塞界面线程。
* **复用现有转码管线**：静态 webp→PNG、动态 webp→GIF 全部走 :mod:`converter`，
  透明通道、体积降档、缩略图逻辑与 Telegram 贴纸完全一致。

对外主入口
----------
* :func:`detect_qq_accounts` / :func:`resolve_emoji_root`：路径探测。
* :func:`sniff_magic`：前 12 字节魔数识别。
* :class:`StickerImporter`：``import_sources`` / ``import_qq_cache`` /
  ``import_folder`` / ``import_pil_image``，统一做 MD5 去重 + 转码 + 入库。
"""

from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

from PIL import Image

from ..models import StickerItem, StickerPack
from ..storage.library import PackStore
from .converter import (
    ConversionError,
    ConversionSettings,
    convert_animated_webp_to_gif,
    convert_webp_to_png,
    make_thumbnail,
)

__all__ = [
    "MAGIC_EXT",
    "PROGRESS_CB",
    "ImportOutcome",
    "QqAccount",
    "SourceFile",
    "StickerImporter",
    "build_sources_from_paths",
    "detect_qq_accounts",
    "is_thumbnail_path",
    "md5_of_file",
    "resolve_emoji_root",
    "scan_folder",
    "sniff_magic",
]

#: 进度回调签名：``(done, total, message)``
PROGRESS_CB = Callable[[int, int, str], None]

#: 文件头魔数 → 归一化格式名
MAGIC_EXT: dict[str, str] = {
    "png": "png",
    "gif": "gif",
    "jpg": "jpg",
    "webp_static": "webp",
    "webp_anim": "webp",
}

#: 缩略图/无效碎片的文件名标记（不区分大小写）
_THUMB_MARKERS = ("thumb", "thumbnail", "_s.", "_m.", ".small", ".mini")

#: 文件过小视为无效碎片（字节）
_MIN_FILE_BYTES = 1024

#: 宽高均小于该值视为无效（像素）
_MIN_EDGE_PX = 32

#: NTQQ 表情目录下按小版本可能出现的子目录名
_EMOJI_SUBDIRS = ("personal_emoji", "emoji-recv", "emoji", "marketface")


# --------------------------------------------------------------------------- #
# 路径探测
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class QqAccount:
    """一个 NTQQ 账号的本地缓存信息。"""

    qq_id: str
    emoji_root: Path

    @property
    def label(self) -> str:
        return f"{self.qq_id}  ·  {self.emoji_root}"


def _documents_candidates() -> list[Path]:
    """列出可能的「文档」目录（中文 Windows 常被重定向到 OneDrive）。"""
    home = Path.home()
    cands = [
        home / "Documents",
        home / "OneDrive" / "Documents",
        home / "OneDrive" / "文档",
        home / "文档",
    ]
    # 去重且保持顺序
    seen: set[str] = set()
    result: list[Path] = []
    for cand in cands:
        key = str(cand).lower()
        if key not in seen:
            seen.add(key)
            result.append(cand)
    return result


def _tencent_roots() -> list[Path]:
    """所有可能的 ``Tencent Files`` 根目录（跨 Documents/OneDrive/D 盘等）。"""
    roots: list[Path] = []
    for docs in _documents_candidates():
        tf = docs / "Tencent Files"
        if tf.is_dir():
            roots.append(tf)
    # 用户自定义过数据目录时常见的盘符位置
    for drive in ("C:", "D:", "E:"):
        for sub in ("Tencent Files", "TencentFiles"):
            cand = Path(f"{drive}\\{sub}")
            if cand.is_dir():
                roots.append(cand)
    return roots


def _looks_like_qq(number: str) -> bool:
    """QQ 号通常 5–12 位纯数字。"""
    return number.isdigit() and 5 <= len(number) <= 12


def _emoji_root_for(qq_dir: Path) -> Path | None:
    """在某个 QQ 号目录下定位 ``nt_qq/nt_data/Emoji``。"""
    for rel in (
        ("nt_qq", "nt_data", "Emoji"),
        ("nt_qq", "nt_data", "Emoji", "emoji"),
    ):
        cand = qq_dir.joinpath(*rel)
        if cand.is_dir():
            return cand
    return None


def detect_qq_accounts(root_hint: str | Path | None = None) -> list[QqAccount]:
    """探测本机所有可用的 NTQQ 账号缓存目录。

    :param root_hint: 用户手动指定的根目录（``Tencent Files`` 或某个 QQ 号目录）
        为空时自动探测「文档 / OneDrive 文档 / 各盘符」下的 ``Tencent Files``。
    :returns: :class:`QqAccount` 列表（按 QQ 号排序，可能为空）。
    """
    search_roots: list[Path] = []
    if root_hint:
        hint = Path(root_hint).expanduser()
        if hint.is_dir():
            search_roots.append(hint)

    accounts: list[QqAccount] = []
    seen: set[str] = set()

    def _probe_qq_dir(qq_dir: Path) -> None:
        emoji_root = _emoji_root_for(qq_dir)
        if emoji_root is None:
            return
        qq_id = qq_dir.name
        key = f"{qq_id}|{emoji_root}".lower()
        if key in seen:
            return
        seen.add(key)
        accounts.append(QqAccount(qq_id=qq_id, emoji_root=emoji_root))

    # 1) 显式 hint：可能直接给到 QQ 号目录，也可能给到 Tencent Files
    for root in search_roots:
        _probe_qq_dir(root)  # 当作 QQ 号目录试一次
        try:
            for child in sorted(root.iterdir()):
                if child.is_dir():
                    _probe_qq_dir(child)
        except OSError:
            continue

    # 2) hint 没找到时自动探测
    if not accounts:
        for tf_root in _tencent_roots():
            try:
                for child in sorted(tf_root.iterdir()):
                    if child.is_dir() and _looks_like_qq(child.name):
                        _probe_qq_dir(child)
            except OSError:
                continue

    accounts.sort(key=lambda acc: acc.qq_id)
    return accounts


def resolve_emoji_root(qq_account: QqAccount) -> Path:
    """返回该账号的表情缓存根目录。"""
    return qq_account.emoji_root


# --------------------------------------------------------------------------- #
# 魔数识别
# --------------------------------------------------------------------------- #


def sniff_magic(path: Path) -> str:
    """读取文件前 12 字节，返回归一化格式名。

    返回 ``"png"`` / ``"gif"`` / ``"jpg"`` / ``"webp_static"`` /
    ``"webp_anim"`` / ``"unknown"``。动态 WebP 通过查找 ``ANIM`` 块识别；
    若 ``ANIM`` 不在前 12 字节（极少见），回退用 Pillow ``is_animated`` 判定。
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(12)
    except OSError:
        return "unknown"

    if len(head) < 4:
        return "unknown"
    if head[:4] == b"\x89PNG":
        return "png"
    if head[:4] == b"GIF8":
        return "gif"
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        # 需要看后续块判断是否动画：前 12 字节只有 "RIFF....WEBP"
        try:
            with open(path, "rb") as handle:
                chunk_head = handle.read(64)
            if b"ANIM" in chunk_head:
                return "webp_anim"
        except OSError:
            return "webp_static"
        # 二次确认：用 Pillow 看是否多帧
        try:
            with Image.open(path) as img:
                if int(getattr(img, "n_frames", 1) or 1) > 1:
                    return "webp_anim"
        except (OSError, ValueError):
            pass
        return "webp_static"
    return "unknown"


def is_thumbnail_path(path: Path) -> bool:
    """文件名/所在目录名是否带缩略图标记（不区分大小写）。"""
    lowered = f"{path.parent.name}/{path.name}".lower()
    return any(marker in lowered for marker in _THUMB_MARKERS)


def md5_of_file(path: Path, *, chunk: int = 1 << 20) -> str:
    """流式计算文件 MD5（十六进制小写），不把整文件读进内存。"""
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def md5_of_bytes(data: bytes) -> str:
    """计算字节串的 MD5。"""
    return hashlib.md5(data).hexdigest()


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #


@dataclass
class SourceFile:
    """一个待导入的源文件（已通过魔数识别与基础过滤）。"""

    path: Path
    magic: str
    size: int
    md5: str = ""
    pack_hint: str = ""  # marketface 套图分组名等

    @property
    def is_valid(self) -> bool:
        return self.magic != "unknown"


def _iter_candidate_files(root: Path, include_marketface: bool) -> Iterable[Path]:
    """递归遍历 ``root`` 下的候选文件，按需跳过 marketface 子树。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        if not include_marketface:
            # 就地裁剪遍历：跳过 marketface 子目录
            dirnames[:] = [d for d in dirnames if d.lower() != "marketface"]
        for name in filenames:
            yield current / name


def _build_source(path: Path, *, size: int, compute_md5: bool) -> SourceFile | None:
    """把一个路径包装成 :class:`SourceFile`；非图片/过小返回 ``None``。"""
    magic = sniff_magic(path)
    if magic == "unknown":
        return None
    if size < _MIN_FILE_BYTES:
        return None
    md5 = ""
    if compute_md5:
        try:
            md5 = md5_of_file(path)
        except OSError:
            return None
    pack_hint = ""
    parts = [p.lower() for p in path.parts]
    if "marketface" in parts:
        idx = parts.index("marketface")
        if idx + 1 < len(path.parts):
            pack_hint = path.parts[idx + 1]
    return SourceFile(path=path, magic=magic, size=size, md5=md5, pack_hint=pack_hint)


def build_sources_from_paths(
    paths: Iterable[str | Path], *, compute_md5: bool = True
) -> list[SourceFile]:
    """把一批显式路径（剪贴板 CF_HDROP / 拖放）转成待导入源文件列表。

    跳过缩略图、非图片、过小碎片；目录会递归展开其内的文件。
    """
    import os as _os

    results: list[SourceFile] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            for child in scan_folder(path, include_marketface=True, compute_md5=compute_md5):
                results.append(child)
            continue
        if not path.is_file():
            continue
        if is_thumbnail_path(path):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        src = _build_source(path, size=size, compute_md5=compute_md5)
        if src is not None:
            results.append(src)
    return results


def scan_folder(
    root: Path,
    *,
    include_marketface: bool = False,
    compute_md5: bool = True,
) -> list[SourceFile]:
    """扫描一个目录（QQ 表情缓存或任意本地文件夹），返回待导入文件列表。

    过滤规则（规格书 §三.模块1.2）：
    * 跳过缩略图（路径含 ``thumb``/``thumbnail`` 等标记）；
    * 跳过魔数无法识别（非图片）的文件；
    * 跳过小于 1KB 的碎片；
    * 跳过宽高均小于 32px 的图（在 :meth:`StickerImporter._normalize` 里二次过滤，
      因为读出尺寸需要解码）。
    """
    root = Path(root)
    results: list[SourceFile] = []
    if not root.is_dir():
        return results
    for path in _iter_candidate_files(root, include_marketface):
        if is_thumbnail_path(path):
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        src = _build_source(path, size=size, compute_md5=compute_md5)
        if src is not None:
            results.append(src)
    return results


# --------------------------------------------------------------------------- #
# 导入结果
# --------------------------------------------------------------------------- #


@dataclass
class ImportOutcome:
    """一次导入的统计结果。"""

    pack_name: str = ""
    added: int = 0
    skipped_dup: int = 0
    skipped_invalid: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def total_considered(self) -> int:
        return self.added + self.skipped_dup + self.skipped_invalid

    def summary(self) -> str:
        return (
            f"新增 {self.added} 张，跳过重复 {self.skipped_dup} 张"
            f"，忽略无效 {self.skipped_invalid} 张"
        )


# --------------------------------------------------------------------------- #
# 导入器
# --------------------------------------------------------------------------- #


class StickerImporter:
    """把源文件/位图归一化后写入某个分组（MD5 全局去重 + 转码 + 缩略图）。

    :param store: 贴纸库。
    :param settings: 转码参数（由 ``AppConfig`` 派生）。
    """

    def __init__(self, store: PackStore, settings: ConversionSettings) -> None:
        self.store = store
        self.settings = settings

    # -- 单张归一化 ---------------------------------------------------- #
    def _normalize(
        self,
        source: SourceFile,
        base_dir: Path,
        index: int,
    ) -> StickerItem | None:
        """把单个源文件归一化写入 ``base_dir`` 的 media/ + thumbs/，返回贴纸对象。

        无法处理（损坏/尺寸过小/未知格式）时返回 ``None``。
        """
        media_dir = base_dir / "media"
        thumb_dir = base_dir / "thumbs"
        media_dir.mkdir(parents=True, exist_ok=True)
        thumb_dir.mkdir(parents=True, exist_ok=True)

        magic = source.magic
        path = source.path

        item = StickerItem(
            index=index,
            file_unique_id=f"local_{source.md5}" if source.md5 else "",
            source_format="webp",
            is_animated=False,
            md5=source.md5,
        )

        try:
            if magic == "png":
                # 直接拷贝，但用 Pillow 过一遍以确认尺寸并生成缩略图
                with Image.open(path) as img:
                    if min(img.size) < _MIN_EDGE_PX:
                        return None
                    frame0 = img.convert("RGBA")
                media_dest = media_dir / f"{index:03d}.png"
                shutil.copyfile(path, media_dest)
                make_thumbnail(frame0, thumb_dir / f"{index:03d}.png")
                frame0.close()
                item.media_file = f"media/{index:03d}.png"
                item.thumb_file = f"thumbs/{index:03d}.png"

            elif magic == "jpg":
                with Image.open(path) as img:
                    if min(img.size) < _MIN_EDGE_PX:
                        return None
                    frame0 = img.convert("RGBA")
                media_dest = media_dir / f"{index:03d}.jpg"
                shutil.copyfile(path, media_dest)
                make_thumbnail(frame0, thumb_dir / f"{index:03d}.png")
                frame0.close()
                item.media_file = f"media/{index:03d}.jpg"
                item.thumb_file = f"thumbs/{index:03d}.png"

            elif magic == "gif":
                with Image.open(path) as img:
                    if min(img.size) < _MIN_EDGE_PX:
                        return None
                    frames = int(getattr(img, "n_frames", 1) or 1)
                    img.seek(0)
                    frame0 = img.convert("RGBA")
                media_dest = media_dir / f"{index:03d}.gif"
                shutil.copyfile(path, media_dest)
                make_thumbnail(frame0, thumb_dir / f"{index:03d}.png")
                frame0.close()
                item.media_file = f"media/{index:03d}.gif"
                item.thumb_file = f"thumbs/{index:03d}.png"
                item.is_animated = frames > 1

            elif magic == "webp_static":
                # 静态 webp → 透明 PNG
                media_dest = media_dir / f"{index:03d}.png"
                result = convert_webp_to_png(
                    path, media_dest, thumb_dir / f"{index:03d}.png", self.settings
                )
                if min(result.width, result.height) < _MIN_EDGE_PX:
                    media_dest.unlink(missing_ok=True)
                    return None
                item.media_file = f"media/{index:03d}.png"
                item.thumb_file = f"thumbs/{index:03d}.png"
                item.is_animated = False

            elif magic == "webp_anim":
                # 动态 webp → 透明 GIF
                media_dest = media_dir / f"{index:03d}.gif"
                result = convert_animated_webp_to_gif(
                    path, media_dest, thumb_dir / f"{index:03d}.png", self.settings
                )
                if min(result.width, result.height) < _MIN_EDGE_PX:
                    media_dest.unlink(missing_ok=True)
                    (thumb_dir / f"{index:03d}.png").unlink(missing_ok=True)
                    return None
                item.media_file = f"media/{index:03d}.gif"
                item.thumb_file = f"thumbs/{index:03d}.png"
                item.is_animated = True

            else:
                return None
        except (ConversionError, OSError, ValueError):
            return None

        return item

    # -- 批量导入 ------------------------------------------------------ #
    def import_sources(
        self,
        sources: Sequence[SourceFile],
        pack_name: str,
        *,
        pack_title: str = "",
        source: str = "qq_cache",
        progress_cb: PROGRESS_CB | None = None,
        existing_md5: dict[str, tuple[str, int]] | None = None,
    ) -> ImportOutcome:
        """把一批源文件导入指定分组（自动 MD5 去重、自动创建分组）。

        :param existing_md5: 预计算的全局 MD5 索引（省一次全库扫描）；``None`` 则现算。
        """
        outcome = ImportOutcome(pack_name=pack_name)
        pack = self.store.ensure_pack(pack_name, pack_title or pack_name, source=source)
        outcome.pack_name = pack.name

        # 全局去重索引：汇总所有分组已存在的 md5（跨分类，规格书 §2.3）
        seen_md5 = dict(existing_md5) if existing_md5 is not None else self.store.md5_index()
        base_dir = self.store.root / pack.name

        total = len(sources)
        next_index = len(pack.items) + 1
        new_items: list[StickerItem] = []

        for done, src in enumerate(sources, start=1):
            # 1) 去重
            if src.md5 and src.md5 in seen_md5:
                outcome.skipped_dup += 1
                if progress_cb:
                    progress_cb(done, total, f"跳过重复：{src.path.name}")
                continue
            # 2) 归一化
            item = self._normalize(src, base_dir, next_index)
            if item is None:
                outcome.skipped_invalid += 1
                if progress_cb:
                    progress_cb(done, total, f"忽略无效：{src.path.name}")
                continue
            # 3) 入库
            new_items.append(item)
            if src.md5:
                seen_md5[src.md5] = (pack.name, next_index)
            next_index += 1
            outcome.added += 1
            if progress_cb:
                progress_cb(done, total, f"已导入：{src.path.name}")

        if new_items:
            pack.items.extend(new_items)
            pack.resort()
            pack.touch()
            self.store.save_pack(pack)
        return outcome

    # -- QQ 缓存导入 --------------------------------------------------- #
    def import_qq_cache(
        self,
        account: QqAccount,
        pack_name: str,
        *,
        pack_title: str = "",
        include_marketface: bool = False,
        progress_cb: PROGRESS_CB | None = None,
        existing_md5: dict[str, tuple[str, int]] | None = None,
    ) -> ImportOutcome:
        """扫描某个 QQ 账号的表情缓存并导入。

        ``include_marketface=False`` 时只扫个人收藏（personal_emoji / emoji-recv 等）。
        """
        if progress_cb:
            progress_cb(0, 0, "正在扫描 QQ 表情缓存…")
        sources = scan_folder(
            resolve_emoji_root(account), include_marketface=include_marketface
        )
        if progress_cb:
            progress_cb(0, len(sources), f"扫描完成，共 {len(sources)} 个候选文件")
        return self.import_sources(
            sources,
            pack_name,
            pack_title=pack_title or f"QQ收藏 {account.qq_id}",
            source="qq_cache",
            progress_cb=progress_cb,
            existing_md5=existing_md5,
        )

    # -- 本地文件夹导入 ------------------------------------------------ #
    def import_folder(
        self,
        folder: Path,
        pack_name: str,
        *,
        pack_title: str = "",
        progress_cb: PROGRESS_CB | None = None,
        existing_md5: dict[str, tuple[str, int]] | None = None,
    ) -> ImportOutcome:
        """扫描任意本地文件夹并批量导入。"""
        if progress_cb:
            progress_cb(0, 0, "正在扫描目录…")
        sources = scan_folder(Path(folder), include_marketface=True)
        if progress_cb:
            progress_cb(0, len(sources), f"扫描完成，共 {len(sources)} 个候选文件")
        return self.import_sources(
            sources,
            pack_name,
            pack_title=pack_title or pack_name,
            source="local_folder",
            progress_cb=progress_cb,
            existing_md5=existing_md5,
        )

    # -- 剪贴板位图回退 ------------------------------------------------ #
    def import_pil_image(
        self,
        image: Image.Image,
        pack_name: str,
        *,
        pack_title: str = "",
        progress_cb: PROGRESS_CB | None = None,
    ) -> ImportOutcome:
        """把剪贴板位图（截图 / 网页复制图）保存为透明 PNG 后入库。

        先去重：位图先编码成 PNG 字节算 MD5，若已存在则直接跳过。
        """
        import io

        outcome = ImportOutcome(pack_name=pack_name)
        pack = self.store.ensure_pack(pack_name, pack_title or pack_name, source="custom")
        outcome.pack_name = pack.name

        rgba = image.convert("RGBA")
        buffer = io.BytesIO()
        rgba.save(buffer, format="PNG", optimize=True)
        data = buffer.getvalue()
        md5 = md5_of_bytes(data)

        seen_md5 = self.store.md5_index()
        if md5 in seen_md5:
            outcome.skipped_dup = 1
            if progress_cb:
                progress_cb(1, 1, "表情已存在，已跳过")
            return outcome

        base_dir = self.store.root / pack.name
        media_dir = base_dir / "media"
        thumb_dir = base_dir / "thumbs"
        media_dir.mkdir(parents=True, exist_ok=True)
        thumb_dir.mkdir(parents=True, exist_ok=True)
        index = len(pack.items) + 1
        media_dest = media_dir / f"{index:03d}.png"
        media_dest.write_bytes(data)
        make_thumbnail(rgba, thumb_dir / f"{index:03d}.png")

        item = StickerItem(
            index=index,
            file_unique_id=f"local_{md5}",
            source_format="webp",
            media_file=f"media/{index:03d}.png",
            thumb_file=f"thumbs/{index:03d}.png",
            is_animated=False,
            md5=md5,
        )
        pack.items.append(item)
        pack.resort()
        pack.touch()
        self.store.save_pack(pack)
        outcome.added = 1
        if progress_cb:
            progress_cb(1, 1, "已收录")
        return outcome
