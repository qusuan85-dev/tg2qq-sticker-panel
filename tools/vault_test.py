"""V3 自检：StickerVault 镜像导出（manifest 结构 / md5 回填 / 布局 / 剪枝）。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from src.core.converter import ConversionSettings  # noqa: E402
from src.core.qq_importer import StickerImporter  # noqa: E402
from src.core.vault import VaultExporter  # noqa: E402
from src.models import StickerItem  # noqa: E402
from src.storage.library import PackStore  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [ок] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def noise_png(path: Path, size=(160, 160)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.frombytes("RGBA", size, os.urandom(size[0] * size[1] * 4)).save(path)


def anim_gif(path: Path, size=(160, 160)):
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = [Image.frombytes("RGBA", size, os.urandom(size[0] * size[1] * 4)).convert("P", palette=Image.ADAPTIVE)
              for _ in range(3)]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=100, loop=0)


def main():
    print("=" * 70)
    print("V3 StickerVault 导出自检")
    print("=" * 70)
    tmp = Path(tempfile.mkdtemp(prefix="vault_test_"))
    try:
        store = PackStore(tmp / "packs")
        src = tmp / "src"
        noise_png(src / "a.png"); anim_gif(src / "b.gif")
        from src.core.qq_importer import build_sources_from_paths
        sources = build_sources_from_paths([str(src / "a.png"), str(src / "b.gif")])
        importer = StickerImporter(store, ConversionSettings())
        importer.import_sources(sources, "pack_a", pack_title="分组A", source="local_folder")

        # pack_b：手动建，md5 留空 → 测试导出时回填
        store.create_pack("pack_b", "分组B", source="custom")
        b_dir = store.root / "pack_b" / "media"
        b_thumb = store.root / "pack_b" / "thumbs"
        b_dir.mkdir(parents=True, exist_ok=True); b_thumb.mkdir(parents=True, exist_ok=True)
        noise_png(b_dir / "001.png", (200, 200))
        noise_png(b_thumb / "001.png", (128, 128))
        store.add_items("pack_b", [StickerItem(index=1, file_unique_id="b1", media_file="media/001.png",
                                                thumb_file="thumbs/001.png", is_animated=False, md5="")])

        vault = tmp / "vault"
        exporter = VaultExporter(store, vault, device_id="win-test-01")
        stats = exporter.export()
        print("\n[1] 导出统计")
        check("2 个分组", stats.packs == 2, str(stats.packs))
        check("3 张成品", stats.items == 3, str(stats.items))
        check("回填至少 1 个包", stats.backfilled >= 1, str(stats.backfilled))

        print("\n[2] manifest 结构")
        mpath = vault / "manifest.json"
        check("manifest 存在", mpath.is_file())
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        check("schema_version=1", manifest["schema_version"] == 1)
        check("device_id 正确", manifest["device_id"] == "win-test-01", manifest["device_id"])
        check("groups 2", len(manifest["groups"]) == 2, str(len(manifest["groups"])))
        check("packs 2", len(manifest["packs"]) == 2, str(len(manifest["packs"])))
        # group 与 pack 一对一
        g_ids = {g["id"] for g in manifest["groups"]}
        p_gids = {p["group_id"] for p in manifest["packs"]}
        check("pack.group_id 均在 groups", p_gids <= g_ids, str(p_gids))
        # 每张 items 均有 md5/宽高/体积
        all_ok = True
        for p in manifest["packs"]:
            for it in p["items"]:
                if not it["md5"] or it["width"] <= 0 or it["height"] <= 0 or it["size_bytes"] <= 0:
                    all_ok = False
        check("所有 item 字段完整", all_ok)

        print("\n[3] 文件布局 <md5>.<ext>")
        layout_ok = True
        for p in manifest["packs"]:
            for it in p["items"]:
                media = vault / "packs" / p["id"] / "media" / f"{it['md5']}.{it['media_ext']}"
                thumb = vault / "packs" / p["id"] / "thumb" / f"{it['md5']}.{it['thumb_ext']}"
                if not media.is_file() or not thumb.is_file():
                    layout_ok = False
                    print("   missing", media, thumb)
        check("media+thumb 全部就位", layout_ok)

        print("\n[4] md5 回填 meta.json")
        pb = store.load_pack("pack_b")
        check("pack_b 的 item.md5 已回填", pb.items[0].md5 != "", str(pb.items[0].md5))

        print("\n[5] 二次导出 + 剪枝孤儿")
        orphan = vault / "packs" / "pack_a" / "media" / "deadbeef.gif"
        orphan.write_bytes(b"junk")
        stats2 = exporter.export()
        check("二次导出的孤儿被剪掉", not orphan.exists())
        check("二次导出的已存在计数>0", stats2.skipped >= 1, str(stats2.skipped))

    except Exception:
        global FAIL
        FAIL += 1
        traceback.print_exc()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
