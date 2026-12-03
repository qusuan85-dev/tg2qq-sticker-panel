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
import re
import shutil
import time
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
    "EmojiSubdir",
    "ImportOutcome",
    "QqAccount",
    "ScanResult",
    "SourceFile",
    "StickerImporter",
    "build_sources_from_paths",
    "detect_qq_accounts",
    "is_blacklisted_path",
    "is_system_path",
    "is_thumbnail_path",
    "keeps_hash_name",
    "list_emoji_subdirs",
    "md5_of_file",
    "resolve_emoji_root",
    "scan_candidates",
    "scan_folder",
    "sniff_magic",
    "sniff_magic_bytes",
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

#: 杂图 / 小图标 / 缩略图路径黑名单（宽松档：剪贴板 / 本地文件夹用）
_PATH_BLACKLIST = ("thumb", "thumbnail", "cover", "icon", "aio_thumb")

#: QQ 默认/系统表情路径黑名单（严格档 NTQQ 缓存扫描用；命中相对路径任意层级即跳过）
_SYSTEM_BLACKLIST = (
    "sysface", "sys_face", "sys-face", "system", "default", "official", "qqface",
    "yellowface", "super_emoji", "superface", "lottie", "magic", "poke", "vas",
    "aio", "tab", "icon", "cover", "banner", "res", "global", "thumb",
)

#: 纯数字 ID（QQ 默认表情常见命名）
_PURE_NUMERIC_RE = re.compile(r"^[0-9]{1,6}$")
#: 系统表情命名前缀
_SYSTEM_PREFIX_RE = re.compile(
    r"^(face|sface|sys|emoji|icon|tab|cover|btn|bg|u1f)[_-]?", re.IGNORECASE
)
#: 个人收藏缓存文件主干应包含的连续十六进制哈希（16~64 位）
_HASH_RE = re.compile(r"[0-9a-fA-F]{16,64}")

#: 旧的缩略图标记（保留供兼容；新版统一走 _PATH_BLACKLIST）
_THUMB_MARKERS = _PATH_BLACKLIST

#: 严格扫描（默认用于 QQ 缓存盲扫）：体积 & 尺寸 & 长宽比阈值
_MIN_FILE_BYTES = 5120        # 5KB：非动图小于它视为界面装饰碎片 / 损坏文件
_ABS_MIN_BYTES = 1024         # 绝对下限：任何文件小于 1KB 直接跳过
_MIN_EDGE_PX = 48             # （兼容保留，严格档已改用 _MIN_BOTH_EDGE_PX）
_MIN_BOTH_EDGE_PX = 80        # 宽高同时 < 80px 视为小图标
_MAX_ASPECT_RATIO = 3.5       # 长宽比 > 3.5 判定为系统雪碧图 / 横幅条

#: 宽松策略（用户显式提供的文件：剪贴板 / 本地文件夹），避免误杀小表情
_LOOSE_MIN_FILE_BYTES = 1024
_LOOSE_MIN_EDGE_PX = 32
_LOOSE_MIN_BOTH_EDGE_PX = 0

#: NTQQ 表情目录下按小版本可能出现的子目录名（旧的 include_marketface 兼容）
_EMOJI_SUBDIRS = ("personal_emoji", "emoji-recv", "emoji", "marketface")

#: 同哈希多变体：剥掉末尾的尺寸/变体后缀（如 _0 / _198 / _720 / _ori / _thumb / _big）
_VARIANT_SUFFIX_RE = re.compile(
    r"_(?:0|100|198|200|240|360|480|540|720|960|1080|1440|ori|orig|origin|"
    r"thumb|thumbnail|big|small|mini|hd|sd|lq|hq)$",
    re.IGNORECASE,
)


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


def sniff_magic_bytes(head: bytes) -> str:
    """按前若干字节（建议 ≥64）判断归一化格式名；纯字节版，供下载流复用。"""
    if len(head) < 4:
        return "unknown"
    if head[:4] == b"\x89PNG":
        return "png"
    if head[:4] == b"GIF8":
        return "gif"
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:4] == b"RIFF" and len(head) >= 12 and head[8:12] == b"WEBP":
        return "webp_anim" if b"ANIM" in head[:64] else "webp_static"
    return "unknown"


def sniff_magic(path: Path) -> str:
    """读取文件前若干字节，返回归一化格式名。

    返回 ``"png"`` / ``"gif"`` / ``"jpg"`` / ``"webp_static"`` /
    ``"webp_anim"`` / ``"unknown"``。动态 WebP 通过查找 ``ANIM`` 块识别；
    若 ``ANIM`` 不在头部（极少见），回退用 Pillow ``is_animated`` 判定。
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(64)
    except OSError:
        return "unknown"

    kind = sniff_magic_bytes(head)
    if kind == "webp_static":
        # 二次确认：用 Pillow 看是否多帧
        try:
            with Image.open(path) as img:
                if int(getattr(img, "n_frames", 1) or 1) > 1:
                    return "webp_anim"
        except (OSError, ValueError):
            pass
    return kind


def is_system_path(rel_path: str) -> bool:
    """相对路径（小写）是否含 QQ 默认/系统表情黑名单关键词。"""
    lowered = rel_path.lower()
    return any(keyword in lowered for keyword in _SYSTEM_BLACKLIST)


def keeps_hash_name(path: Path) -> bool:
    """文件名主干是否像"用户个人收藏的哈希缓存"（供严格扫描的白名单校验）。

    规则：先剥掉尺寸后缀得到主干；纯数字 ID、系统前缀命名一律丢弃；
    其余仅当主干包含连续 16~64 位十六进制哈希时保留。
    """
    stem = _base_variant_key(path)
    if _PURE_NUMERIC_RE.match(stem):
        return False
    if _SYSTEM_PREFIX_RE.match(stem):
        return False
    return bool(_HASH_RE.search(stem))


def is_blacklisted_path(path: Path) -> bool:
    """路径任意层级或文件名是否含杂图/小图标/缩略图黑名单词（不区分大小写）。"""
    lowered = str(path).lower()
    return any(marker in lowered for marker in _PATH_BLACKLIST)


def is_thumbnail_path(path: Path) -> bool:
    """兼容旧名：等价于 :func:`is_blacklisted_path`。"""
    return is_blacklisted_path(path)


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
    """一个待导入的源文件（已通过魔数识别与精准过滤）。

    ``width`` / ``height`` / ``is_animated`` / ``mtime`` 供预览弹窗显示角标与排序，
    在扫描阶段用 Pillow **懒加载读头部**（不解码像素）即可拿到。
    """

    path: Path
    magic: str
    size: int
    md5: str = ""
    pack_hint: str = ""  # marketface 套图分组名等
    width: int = 0
    height: int = 0
    is_animated: bool = False
    mtime: float = 0.0
    #: 相对扫描根目录的路径（预览 Tooltip 用于快速定位漏网目录）；OneBot 时可为 URL
    rel_path: str = ""

    @property
    def is_valid(self) -> bool:
        return self.magic != "unknown"

    @property
    def format_label(self) -> str:
        """预览角标用：GIF / WEBP / PNG / JPG。"""
        if self.magic == "gif":
            return "GIF"
        if self.magic in ("webp_anim", "webp_static"):
            return "WEBP"
        if self.magic == "png":
            return "PNG"
        if self.magic == "jpg":
            return "JPG"
        return "?"

    @property
    def resolution_label(self) -> str:
        return f"{self.width}×{self.height}" if self.width and self.height else ""


@dataclass
class EmojiSubdir:
    """NTQQ ``Emoji`` 目录下的一个一级子目录（供 UI 勾选）。"""

    name: str
    path: Path
    file_count: int = 0
    suggested: bool = True
    note: str = ""


@dataclass
class ScanResult:
    """一次轻量扫描的结果（不转码、不写库）。"""

    candidates: list[SourceFile] = field(default_factory=list)
    scanned: int = 0        # 遍历到的文件总数
    filtered: int = 0       # 杂图/小图标/碎片/非图/尺寸过小
    merged: int = 0         # 同哈希多尺寸变体 + 内部 MD5 重复合并掉的数量

    def __len__(self) -> int:
        return len(self.candidates)


@dataclass(frozen=True)
class _FilterPolicy:
    """过滤阈值策略：QQ 缓存盲扫用严格档，用户显式提供的文件用宽松档。"""

    min_bytes: int
    min_edge: int
    min_both: int


_STRICT = _FilterPolicy(_MIN_FILE_BYTES, _MIN_EDGE_PX, _MIN_BOTH_EDGE_PX)
_LOOSE = _FilterPolicy(_LOOSE_MIN_FILE_BYTES, _LOOSE_MIN_EDGE_PX, _LOOSE_MIN_BOTH_EDGE_PX)


def _count_files(directory: Path) -> int:
    """递归统计目录下文件数量（只数不读，很快；用于子目录勾选列表的估算）。"""
    total = 0
    for _root, _dirs, files in os.walk(directory, followlinks=False):
        total += len(files)
    return total


def list_emoji_subdirs(qq_emoji_root: str | Path) -> list[EmojiSubdir]:
    """列出 ``Emoji`` 目录下的一级子目录及文件估算数量，供 UI 勾选。

    默认勾选策略（规格书 §二.1）：
    * ``personal_emoji`` / ``emoji`` 等个人收藏目录 → 默认勾选；
    * ``emoji-recv``（群聊接收缓存）→ 默认**不**勾选，提示配合时间筛选；
    * ``marketface``（商城表情混合缓存）→ 默认**不**勾选。
    """
    root = Path(qq_emoji_root)
    results: list[EmojiSubdir] = []
    if not root.is_dir():
        return results
    try:
        children = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return results
    for child in children:
        if not child.is_dir():
            continue
        lname = child.name.lower()
        if lname in ("personal_emoji", "personal", "emoji", "favorite", "fav"):
            suggested, note = True, "个人收藏（建议勾选）"
        elif "recv" in lname:
            suggested, note = False, "含大量群聊图片，建议配合时间筛选"
        elif "market" in lname:
            suggested, note = False, "商城表情混合缓存，建议不勾选"
        elif lname in ("ori", "orig", "origin"):
            suggested, note = True, "原图目录"
        else:
            suggested, note = False, ""
        results.append(
            EmojiSubdir(name=child.name, path=child, file_count=_count_files(child),
                        suggested=suggested, note=note)
        )
    results.sort(key=lambda e: (0 if e.suggested else 1, e.name.lower()))
    return results


def _probe_image(path: Path) -> tuple[int, int, int] | None:
    """懒加载读取图片尺寸与帧数；无需完整解码像素。失败返回 ``None``。"""
    try:
        with Image.open(path) as img:
            width, height = int(img.size[0]), int(img.size[1])
            frames = int(getattr(img, "n_frames", 1) or 1)
        return width, height, frames
    except (OSError, ValueError):
        return None


def _base_variant_key(path: Path) -> str:
    """提取"同哈希多变体"归并基名：去扩展名后反复剥掉末尾尺寸/变体后缀。"""
    stem = path.stem
    prev = None
    while stem != prev and stem:
        prev = stem
        stem = _VARIANT_SUFFIX_RE.sub("", stem)
    return stem.lower() or path.stem.lower()


def _iter_walk(root: Path, exclude_dirnames: set[str] | None) -> Iterable[Path]:
    """遍历 root 下所有文件，可按小写目录名裁剪子树。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if exclude_dirnames:
            dirnames[:] = [d for d in dirnames if d.lower() not in exclude_dirnames]
        current = Path(dirpath)
        for name in filenames:
            yield current / name


def scan_candidates(
    roots: Sequence[str | Path],
    *,
    recent_minutes: Optional[int] = None,
    compute_md5: bool = True,
    strict: bool = True,
    filter_system: bool = False,
    exclude_dirnames: Optional[set[str]] = None,
    now: Optional[float] = None,
) -> ScanResult:
    """**轻量扫描 + 精准过滤**：只读文件头/体积/尺寸/时间，不转码、不写库。

    过滤顺序：
    1. 路径黑名单（严格档：相对路径含 sysface/default/aio/icon/cover/banner/res… 等
       QQ 默认/系统表情关键词）；
    2. 绝对体积下限（<1KB）；
    3. ``filter_system`` 开启时的文件名白名单（丢弃纯数字 ID / 系统前缀命名，
       仅保留主干含 16~64 位十六进制哈希的文件）；
    4. 魔数识别（未知格式）；
    5. 修改时间窗口 ``recent_minutes``（对比 ``max(mtime, ctime)``）；
    6. 像素尺寸与雪碧图兜底（严格档：非动图 <5KB、宽高同时 <80px、
       长宽比 >3.5 一律跳过）；
    7. 同哈希多尺寸变体合并（优先动图，其次体积最大）；
    8. 内部 MD5 精确去重。

    :param filter_system: 仅对 NTQQ 缓存扫描有效；本地文件夹导入请勿开启。
    返回 :class:`ScanResult`，``candidates`` 已按修改时间**从新到旧**排序。
    """
    policy = _STRICT if strict else _LOOSE
    cutoff = None
    if recent_minutes is not None and recent_minutes > 0:
        base_now = time.time() if now is None else now
        cutoff = base_now - recent_minutes * 60.0

    scanned = 0
    filtered = 0
    raw: list[SourceFile] = []

    for root in roots:
        root_path = Path(root)
        if not root_path.is_dir():
            continue
        for path in _iter_walk(root_path, exclude_dirnames):
            try:
                rel_str = str(path.relative_to(root_path)).replace("\\", "/")
            except ValueError:
                rel_str = path.name
            # 1) 路径黑名单
            if strict:
                if is_system_path(rel_str):
                    filtered += 1
                    continue
            elif is_blacklisted_path(path):
                filtered += 1
                continue
            try:
                stat = path.stat()
            except OSError:
                filtered += 1
                continue
            scanned += 1
            # 3) 系统命名过滤（仅 NTQQ 缓存）
            if strict and filter_system and not keeps_hash_name(path):
                filtered += 1
                continue
            magic = sniff_magic(path)
            if magic == "unknown":
                filtered += 1
                continue
            # 4) 时间窗口
            eff_mtime = max(stat.st_mtime, stat.st_ctime)
            if cutoff is not None and eff_mtime < cutoff:
                filtered += 1
                continue
            # 5) 尺寸 / 长宽比
            probe = _probe_image(path)
            if probe is None:
                filtered += 1
                continue
            width, height, frames = probe
            is_animated = magic == "webp_anim" or (magic == "gif" and frames > 1)
            if strict:
                if stat.st_size < _MIN_FILE_BYTES and not is_animated:
                    filtered += 1
                    continue
                if width < _MIN_BOTH_EDGE_PX and height < _MIN_BOTH_EDGE_PX:
                    filtered += 1
                    continue
                shorter = min(width, height)
                if shorter > 0 and max(width, height) / shorter > _MAX_ASPECT_RATIO:
                    filtered += 1
                    continue
            else:
                if stat.st_size < policy.min_bytes:
                    filtered += 1
                    continue
                if width < policy.min_edge or height < policy.min_edge:
                    filtered += 1
                    continue
                if policy.min_both and width < policy.min_both and height < policy.min_both:
                    filtered += 1
                    continue
            pack_hint = ""
            parts = [p.lower() for p in path.parts]
            if "marketface" in parts:
                idx = parts.index("marketface")
                if idx + 1 < len(path.parts):
                    pack_hint = path.parts[idx + 1]
            raw.append(
                SourceFile(
                    path=path, magic=magic, size=stat.st_size, pack_hint=pack_hint,
                    width=width, height=height, is_animated=is_animated, mtime=eff_mtime,
                    rel_path=rel_str,
                )
            )

    # --- 同哈希多尺寸变体合并 ---
    groups: dict[str, list[SourceFile]] = {}
    for sf in raw:
        groups.setdefault(_base_variant_key(sf.path), []).append(sf)
    merged_count = 0
    merged: list[SourceFile] = []
    for files in groups.values():
        if len(files) == 1:
            merged.append(files[0])
            continue
        # 优先保留动图；同优先级下仅保留体积最大的（即原图）
        files_sorted = sorted(
            files, key=lambda f: (1 if f.is_animated else 0, f.size), reverse=True
        )
        merged.append(files_sorted[0])
        merged_count += len(files) - 1

    # --- 内部 MD5 精确去重（对合并后的候选才计算，省算力）---
    if compute_md5:
        seen: set[str] = set()
        deduped: list[SourceFile] = []
        for sf in merged:
            try:
                sf.md5 = md5_of_file(sf.path)
            except OSError:
                filtered += 1
                continue
            if sf.md5 in seen:
                merged_count += 1
                continue
            seen.add(sf.md5)
            deduped.append(sf)
        merged = deduped

    # 默认按修改时间从新到旧
    merged.sort(key=lambda f: f.mtime, reverse=True)
    return ScanResult(candidates=merged, scanned=scanned, filtered=filtered, merged=merged_count)


def _build_source_loose(path: Path, *, compute_md5: bool) -> SourceFile | None:
    """宽松策略包装单个显式文件（剪贴板/拖放）；明显无效时返回 ``None``。"""
    if is_blacklisted_path(path):
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    if stat.st_size < _LOOSE.min_bytes:
        return None
    magic = sniff_magic(path)
    if magic == "unknown":
        return None
    probe = _probe_image(path)
    if probe is None:
        return None
    width, height, frames = probe
    if width < _LOOSE.min_edge or height < _LOOSE.min_edge:
        return None
    md5 = ""
    if compute_md5:
        try:
            md5 = md5_of_file(path)
        except OSError:
            return None
    is_animated = magic == "webp_anim" or (magic == "gif" and frames > 1)
    return SourceFile(
        path=path, magic=magic, size=stat.st_size, md5=md5,
        width=width, height=height, is_animated=is_animated,
        mtime=max(stat.st_mtime, stat.st_ctime),
    )


def build_sources_from_paths(
    paths: Iterable[str | Path], *, compute_md5: bool = True
) -> list[SourceFile]:
    """把一批显式路径（剪贴板 CF_HDROP / 拖放）转成待导入源文件列表。

    与盲扫不同，这里是**用户显式指定**的文件，采用宽松阈值（1KB / 32px），
    避免误杀小表情；目录会递归展开（同时做变体合并与内部去重）。
    """
    results: list[SourceFile] = []
    dir_roots: list[str] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            dir_roots.append(str(path))
            continue
        if not path.is_file():
            continue
        src = _build_source_loose(path, compute_md5=compute_md5)
        if src is not None:
            results.append(src)
    if dir_roots:
        result = scan_candidates(dir_roots, compute_md5=compute_md5, strict=False)
        results.extend(result.candidates)
    return results


def scan_folder(
    root: str | Path,
    *,
    subdirs: Optional[Sequence[str | Path]] = None,
    recent_minutes: Optional[int] = None,
    include_marketface: bool = False,
    compute_md5: bool = True,
    strict: bool = True,
    filter_system: bool = False,
) -> list[SourceFile]:
    """扫描目录并返回待导入文件列表（:func:`scan_candidates` 的薄封装）。

    * 指定 ``subdirs`` 时只遍历这些子目录（新 UI 勾选流程）；
    * 否则遍历 ``root`` 整个目录；``include_marketface=False`` 时跳过 marketface 子树（兼容旧调用）。
    """
    roots = [Path(s) for s in subdirs] if subdirs else [Path(root)]
    exclude = None
    if subdirs is None and not include_marketface:
        exclude = {"marketface"}
    return scan_candidates(
        roots, recent_minutes=recent_minutes, compute_md5=compute_md5,
        strict=strict, filter_system=filter_system, exclude_dirnames=exclude,
    ).candidates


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
                    if min(img.size) <= 0:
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
                    if min(img.size) <= 0:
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
                    if min(img.size) <= 0:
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
                if min(result.width, result.height) <= 0:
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
                if min(result.width, result.height) <= 0:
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
        subdirs: Sequence[str | Path] | None = None,
        recent_minutes: Optional[int] = None,
        filter_system: bool = True,
        progress_cb: PROGRESS_CB | None = None,
        existing_md5: dict[str, tuple[str, int]] | None = None,
    ) -> ImportOutcome:
        """扫描某个 QQ 账号的表情缓存并导入（旧一键流程；新 UI 走"扫描→预览"两步）。

        :param subdirs: 只扫这些子目录（UI 勾选结果）；``None`` 时按 ``include_marketface`` 决定。
        :param recent_minutes: 只看最近 N 分钟内落盘的文件。
        :param filter_system: 过滤 QQ 默认/系统表情（仅保留哈希缓存）。
        """
        if progress_cb:
            progress_cb(0, 0, "正在扫描 QQ 表情缓存…")
        sources = scan_folder(
            resolve_emoji_root(account),
            subdirs=subdirs,
            recent_minutes=recent_minutes,
            include_marketface=include_marketface,
            filter_system=filter_system,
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
        """扫描任意本地文件夹并批量导入（用户显式选择 → 宽松阈值）。"""
        if progress_cb:
            progress_cb(0, 0, "正在扫描目录…")
        sources = scan_folder(Path(folder), include_marketface=True, strict=False)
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
