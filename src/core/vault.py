"""StickerVault 数据协议（PC 端实现）：manifest.json 构建 + 镜像导出。

对应《PC + 安卓通用数据协议》第一部分。设计目标
------------------------------------------------
* **双端统一结构**：``StickerVault/manifest.json`` + ``packs/<pack_id>/{thumb,media}/<md5>.<ext>``
* **零二次转码**：直接把现有成品（已转好的透明 GIF/PNG）按 ``<md5>`` 命名镜像进 vault，
  缩略图复用现有 128px PNG。能用硬链接就用硬链接（不占额外空间），否则复制。
* **极简增量同步**：manifest 里每张图都带 ``md5``，安卓端按 md5 差集只拉缺失文件。
* **映射约定**（本次确认）：每个 PC 套图 = 一个分组；导出时对缺失的 ``item.md5`` 实算并
  回填 ``meta.json``。

本模块不做网络 IO，服务端见 :mod:`src.core.sync_server`。
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from PIL import Image

from .. import config as app_config
from ..models import StickerItem, StickerPack
from ..storage.library import PackStore
from .qq_importer import md5_of_file

__all__ = [
    "ExportStats",
    "ManifestGroup",
    "ManifestItem",
    "ManifestPack",
    "VaultExporter",
    "build_manifest",
    "default_vault_dir",
    "SCHEMA_VERSION",
]

SCHEMA_VERSION = 1

_PROGRESS = Callable[[int, int, str], None]

_BAD_DEVICE = re.compile(r"[^A-Za-z0-9_-]+")


# --------------------------------------------------------------------------- #
# 数据模型（写进 manifest.json 的结构）
# --------------------------------------------------------------------------- #
@dataclass
class ManifestItem:
    md5: str
    media_ext: str
    thumb_ext: str
    is_animated: bool
    width: int
    height: int
    size_bytes: int
    tags: list[str] = field(default_factory=list)
    created_at: int = 0

    def to_dict(self) -> dict:
        return {
            "md5": self.md5,
            "media_ext": self.media_ext,
            "thumb_ext": self.thumb_ext,
            "is_animated": self.is_animated,
            "width": self.width,
            "height": self.height,
            "size_bytes": self.size_bytes,
            "tags": list(self.tags),
            "created_at": self.created_at,
        }


@dataclass
class ManifestPack:
    id: str
    title: str
    source: str
    group_id: str
    updated_at: int
    items: list[ManifestItem] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "source": self.source,
            "group_id": self.group_id,
            "updated_at": self.updated_at,
            "items": [it.to_dict() for it in self.items],
        }


@dataclass
class ManifestGroup:
    id: str
    name: str
    sort_order: int
    updated_at: int

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "sort_order": self.sort_order,
                "updated_at": self.updated_at}


@dataclass
class ExportStats:
    packs: int = 0
    items: int = 0
    linked: int = 0
    copied: int = 0
    skipped: int = 0
    missing: int = 0
    backfilled: int = 0          # 本次回填 md5 的张数
    manifest_path: str = ""

    def summary(self) -> str:
        return (f"{self.packs} 个分组 / {self.items} 张（硬链 {self.linked}、复制 {self.copied}、"
                f"已存在 {self.skipped}、缺失 {self.missing}）；回填 md5 {self.backfilled} 张")


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def default_vault_dir() -> Path:
    """默认 vault 目录：``<data>/vault``（与现有 data/packs 并列，互不影响）。"""
    return app_config.data_dir() / "vault"


def _device_id() -> str:
    """稳定的设备标识（用于 manifest.device_id）。"""
    name = _BAD_DEVICE.sub("-", platform.node() or "").strip("-").lower()
    return f"win-{name}" if name else "win-desktop-01"


def _epoch_of(iso_text: str) -> int:
    """UTC ISO-8601 → epoch 秒；解析失败回落当前时间。"""
    from datetime import datetime, timezone

    try:
        moment = datetime.fromisoformat((iso_text or "").replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return int(moment.timestamp())
    except (ValueError, TypeError):
        return int(time.time())


def _ext_of(rel_path: str, default: str) -> str:
    suffix = Path(rel_path or "").suffix
    return suffix[1:].lower() if suffix else default


def _probe_dims(path: Path, cache: dict[str, tuple[int, int]]) -> tuple[int, int]:
    key = str(path)
    if key in cache:
        return cache[key]
    try:
        with Image.open(path) as img:
            dims = (int(img.size[0]), int(img.size[1]))
    except (OSError, ValueError):
        dims = (0, 0)
    cache[key] = dims
    return dims


# --------------------------------------------------------------------------- #
# 导出器
# --------------------------------------------------------------------------- #
class VaultExporter:
    """把一个 :class:`PackStore` 镜像导出为标准 StickerVault。"""

    def __init__(self, store: PackStore, vault_dir: Optional[Path] = None,
                 device_id: Optional[str] = None) -> None:
        self.store = store
        self.vault_dir = Path(vault_dir) if vault_dir is not None else default_vault_dir()
        self.device_id = device_id or _device_id()
        self._dims_cache: dict[str, tuple[int, int]] = {}

    # -- manifest -- #
    def build_manifest(self, packs: Optional[list[StickerPack]] = None,
                       backfill_md5: bool = True) -> dict:
        """构建 manifest 字典；``backfill_md5`` 时对缺失 md5 的条目实算并回填 meta.json。"""
        packs = packs if packs is not None else self.store.list_packs()
        groups: list[ManifestGroup] = []
        manifest_packs: list[ManifestPack] = []
        self._backfill_items = 0

        for order, pack in enumerate(packs):
            group_id = f"grp_{pack.name}"
            updated = _epoch_of(pack.updated_at)
            groups.append(ManifestGroup(group_id, pack.title or pack.name, order, updated))

            items: list[ManifestItem] = []
            dirty = False
            for item in pack.items:
                media = self.store.media_path(pack, item)
                if media is None:
                    continue
                md5 = (item.md5 or "").strip().lower()
                if not md5:
                    if not backfill_md5:
                        continue
                    try:
                        md5 = md5_of_file(media)
                    except OSError:
                        continue
                    item.md5 = md5
                    dirty = True
                    self._backfill_items += 1
                width, height = _probe_dims(media, self._dims_cache)
                thumb = self.store.thumb_path(pack, item)
                items.append(ManifestItem(
                    md5=md5,
                    media_ext=_ext_of(item.media_file, "gif"),
                    thumb_ext=_ext_of(item.thumb_file, "png") if thumb else "png",
                    is_animated=bool(item.is_animated),
                    width=width, height=height,
                    size_bytes=int(media.stat().st_size),
                    tags=list(item.tags),
                    created_at=updated,
                ))
            if dirty:
                try:
                    self.store.save_pack(pack)
                except OSError:
                    pass
            manifest_packs.append(ManifestPack(
                id=pack.name, title=pack.title or pack.name, source=pack.source,
                group_id=group_id, updated_at=updated, items=items,
            ))

        return {
            "schema_version": SCHEMA_VERSION,
            "updated_at": int(time.time()),
            "device_id": self.device_id,
            "groups": [g.to_dict() for g in groups],
            "packs": [p.to_dict() for p in manifest_packs],
        }

    # -- export -- #
    def export(self, progress: Optional[_PROGRESS] = None) -> ExportStats:
        """导出/刷新 vault 目录与 manifest。返回统计。"""
        packs = self.store.list_packs()
        manifest = self.build_manifest(packs, backfill_md5=True)
        stats = ExportStats(packs=len(manifest["packs"]))
        stats.backfilled = getattr(self, "_backfill_items", 0)
        manifest["updated_at"] = int(time.time())

        total = sum(len(p.items) for p in packs) or 1
        done = 0
        for mp in manifest["packs"]:
            pack = next((p for p in packs if p.name == mp["id"]), None)
            if pack is None:
                continue
            pack_dir = self.vault_dir / "packs" / mp["id"]
            thumb_dir = pack_dir / "thumb"
            media_dir = pack_dir / "media"
            thumb_dir.mkdir(parents=True, exist_ok=True)
            media_dir.mkdir(parents=True, exist_ok=True)
            expected: set[str] = set()

            items_by_md5 = {it.md5: it for it in pack.items}
            for mitem in mp["items"]:
                done += 1
                src_item = items_by_md5.get(mitem["md5"])
                if src_item is None:
                    stats.missing += 1
                    continue
                media_src = self.store.media_path(pack, src_item)
                thumb_src = self.store.thumb_path(pack, src_item)
                media_name = f"{mitem['md5']}.{mitem['media_ext']}"
                thumb_name = f"{mitem['md5']}.{mitem['thumb_ext']}"
                expected.add(f"media/{media_name}")
                expected.add(f"thumb/{thumb_name}")
                if media_src is not None:
                    self._place(media_src, media_dir / media_name, stats)
                else:
                    stats.missing += 1
                if thumb_src is not None:
                    self._place(thumb_src, thumb_dir / thumb_name, stats)
                stats.items += 1
                if progress:
                    progress(done, total, f"导出 {mp['id']} {mitem['md5'][:8]}")

            self._prune(pack_dir, expected)

        # 原子写 manifest
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = self.vault_dir / "manifest.json"
        tmp = manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, manifest_path)
        stats.manifest_path = str(manifest_path)
        if progress:
            progress(total, total, "导出完成：" + stats.summary())
        return stats

    def _place(self, src: Path, dest: Path, stats: ExportStats) -> None:
        """把 src 放到 dest：优先硬链接（同卷零开销），失败则复制；已存在同大小则跳过。"""
        try:
            if dest.exists() and dest.stat().st_size == src.stat().st_size:
                stats.skipped += 1
                return
        except OSError:
            pass
        if dest.exists():
            try:
                dest.unlink()
            except OSError:
                pass
        try:
            os.link(src, dest)
            stats.linked += 1
            return
        except (OSError, NotImplementedError):
            pass
        try:
            shutil.copy2(src, dest)
            stats.copied += 1
        except OSError:
            stats.missing += 1

    def _prune(self, pack_dir: Path, expected: set[str]) -> None:
        """删除该 pack 目录下不再被 manifest 引用的孤儿文件（保持增量对比干净）。"""
        for sub in ("media", "thumb"):
            d = pack_dir / sub
            if not d.is_dir():
                continue
            try:
                for f in d.iterdir():
                    rel = f"{sub}/{f.name}"
                    if f.is_file() and rel not in expected:
                        try:
                            f.unlink()
                        except OSError:
                            pass
            except OSError:
                continue


def build_manifest(store: PackStore, vault_dir: Optional[Path] = None) -> dict:
    """便捷函数：仅构建 manifest 字典（不落盘、不回填以外的 IO）。"""
    return VaultExporter(store, vault_dir).build_manifest()
