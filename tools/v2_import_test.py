"""V2 阶段 1 CLI 自检：魔数识别 / 扫描过滤 / 归一化入库 / MD5 去重 / 分类批量操作。

不依赖 pytest，直接 ``python tools/v2_import_test.py`` 运行；用 Pillow 现场生成
PNG / GIF(动态) / JPG / 静态 WebP / 动态 WebP 五类夹具，覆盖全部归一化分支。
"""

from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw  # noqa: E402

from src.core import qq_importer as qi  # noqa: E402
from src.core.converter import ConversionSettings  # noqa: E402
from src.storage.library import PackStore  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [ок] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}  {detail}")


def _rgba(color, size=(64, 64)):
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, size[0] - 4, size[1] - 4], fill=color)
    return img


def _noisy_rgba(size=(160, 160)):
    """生成带随机噪声的 RGBA 图，保证编码后体积 > 1KB（避免被当成碎片过滤）。"""
    w, h = size
    raw = os.urandom(w * h * 4)
    return Image.frombytes("RGBA", (w, h), raw)


def make_fixtures(base: Path) -> dict[str, Path]:
    base.mkdir(parents=True, exist_ok=True)
    fx: dict[str, Path] = {}

    png = base / "a_png.png"
    _noisy_rgba().save(png)
    fx["png"] = png

    jpg = base / "b_jpg.jpg"
    _noisy_rgba().convert("RGB").save(jpg, quality=92)
    fx["jpg"] = jpg

    # 动态 GIF（3 帧，带噪声保证 >1KB）
    gif = base / "c_gif.gif"
    frames = [_noisy_rgba((96, 96)).convert("P", palette=Image.ADAPTIVE) for _ in range(3)]
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=120, loop=0)
    fx["gif"] = gif

    # 静态 WebP
    webp_s = base / "d_webp_static.webp"
    _noisy_rgba().save(webp_s, format="WEBP", quality=90)
    fx["webp_static"] = webp_s

    # 动态 WebP（3 帧，带噪声保证 >1KB）
    webp_a = base / "e_webp_anim.webp"
    anim_frames = [_noisy_rgba((96, 96)) for _ in range(3)]
    anim_frames[0].save(
        webp_a, save_all=True, append_images=anim_frames[1:], duration=120, loop=0, format="WEBP",
        quality=90,
    )
    fx["webp_anim"] = webp_a

    # 缩略图（应被过滤）
    thumb = base / "thumb_x.png"
    _noisy_rgba((64, 64)).save(thumb)
    fx["thumb"] = thumb

    # 无效碎片（<1KB）
    tiny = base / "tiny.bin"
    tiny.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20)
    fx["tiny"] = tiny

    # 小尺寸图（宽高 <32，但体积 >1KB 以测试"尺寸过滤"而非"体积过滤"）
    small = base / "small_img.png"
    _noisy_rgba((24, 24)).save(small)
    fx["small"] = small

    # 非图片
    junk = base / "readme.txt"
    junk.write_text("not an image", encoding="utf-8")
    fx["junk"] = junk

    return fx


def main() -> int:
    print("=" * 70)
    print("V2 阶段 1 导入引擎自检")
    print("=" * 70)

    tmp = Path(tempfile.mkdtemp(prefix="v2_import_test_"))
    try:
        fixtures = make_fixtures(tmp / "src")
        pack_root = tmp / "packs"
        store = PackStore(pack_root)
        settings = ConversionSettings(gif_fps=20, max_sticker_size_px=256, max_gif_size_mb=5.0)
        importer = qi.StickerImporter(store, settings)

        # --- 1. 魔数识别 ---
        print("\n[1] 魔数识别")
        expect = {
            "png": "png",
            "jpg": "jpg",
            "gif": "gif",
            "webp_static": "webp_static",
            "webp_anim": "webp_anim",
            "junk": "unknown",
        }
        for key, want in expect.items():
            got = qi.sniff_magic(fixtures[key])
            check(f"sniff {key} -> {want}", got == want, f"got={got}")

        # --- 2. 扫描过滤 ---
        print("\n[2] 扫描过滤")
        sources = qi.scan_folder(tmp / "src", include_marketface=True)
        found = {s.path.name for s in sources}
        check("包含 png", "a_png.png" in found)
        check("包含 jpg", "b_jpg.jpg" in found)
        check("包含 gif", "c_gif.gif" in found)
        check("包含静态webp", "d_webp_static.webp" in found)
        check("包含动态webp", "e_webp_anim.webp" in found)
        check("过滤缩略图", "thumb_x.png" not in found, str(found))
        check("过滤小碎片(<1KB)", "tiny.bin" not in found, str(found))
        check("过滤非图片", "readme.txt" not in found, str(found))
        # small_img 通过扫描（>=1KB 且魔数 ok），但归一化时因 <32px 被拒
        # 小尺寸图（24x24）在新精准过滤下于扫描阶段即被剔除（任一边 <48px）
        check("小尺寸图扫描阶段被过滤", "small_img.png" not in found, str(found))

        # --- 3. 归一化入库 ---
        print("\n[3] 归一化入库")
        outcome = importer.import_sources(sources, "test_pack", pack_title="测试分组", source="local_folder")
        check("新增张数=5", outcome.added == 5, outcome.summary())
        check("扫描阶段已无无效项", outcome.skipped_invalid == 0, outcome.summary())
        pack = store.load_pack("test_pack")
        check("分组存在", pack is not None)
        check("贴纸数=5", pack is not None and len(pack.items) == 5, str(len(pack.items) if pack else None))
        check("分组可编辑", pack.is_editable is True)
        check("来源=local_folder", pack.source == "local_folder")
        # 逐项校验成品与缩略图存在
        all_ok = True
        anim_count = 0
        for item in pack.items:
            if store.media_path(pack, item) is None or store.thumb_path(pack, item) is None:
                all_ok = False
            if item.is_animated:
                anim_count += 1
            if not item.md5:
                all_ok = False
        check("成品+缩略图全部落地", all_ok)
        check("动图数=2(gif+动态webp)", anim_count == 2, f"anim={anim_count}")
        # 成品尺寸/格式检查
        for item in pack.items:
            mp = store.media_path(pack, item)
            with Image.open(mp) as im:
                ext = mp.suffix.lower()
            check(f"item{item.index} 扩展名匹配动/静 ({ext})", (ext in (".gif",)) == item.is_animated,
                  f"ext={ext} anim={item.is_animated}")

        # --- 4. MD5 去重 ---
        print("\n[4] MD5 全局去重")
        idx = store.md5_index()
        check("索引含 5 条", len(idx) == 5, f"len={len(idx)}")
        outcome2 = importer.import_sources(sources, "test_pack", source="local_folder")
        check("二次导入全部跳过", outcome2.added == 0 and outcome2.skipped_dup == 5, outcome2.summary())
        # 导入到另一个分组也应被全局去重（跨分类）
        outcome3 = importer.import_sources(sources, "another_pack", source="local_folder")
        check("跨分类也去重", outcome3.added == 0 and outcome3.skipped_dup == 5, outcome3.summary())

        # --- 5. 分类批量操作 ---
        print("\n[5] 分类批量操作")
        # 新建分组
        np = store.create_pack("cat_a", "分类A", source="custom")
        check("新建分组", np is not None and store.load_pack("cat_a") is not None)
        # 移动 2 张到 cat_a
        moved, created = store.move_items("test_pack", [1, 2], "cat_a")
        check("移动2张", moved == 2, f"moved={moved}")
        src_after = store.load_pack("test_pack")
        dst_after = store.load_pack("cat_a")
        check("源剩3张", len(src_after.items) == 3, str(len(src_after.items)))
        check("目标3->2张", len(dst_after.items) == 2, str(len(dst_after.items)))
        check("移动后源成品仍在", all(store.media_path(src_after, i) for i in src_after.items))
        check("移动后目标成品存在", all(store.media_path(dst_after, i) for i in dst_after.items))
        # 复制 1 张到 cat_b
        copied, _ = store.copy_items("test_pack", [1], "cat_b")
        check("复制1张", copied == 1, f"copied={copied}")
        check("cat_b 1张", len(store.load_pack("cat_b").items) == 1)
        check("复制后源不变", len(store.load_pack("test_pack").items) == 3)
        # 改标签
        ok = store.set_tags("cat_a", 1, ["猫", "开心", "得意"])
        check("设置标签", ok)
        check("标签读回", store.load_pack("cat_a").items[0].tags == ["猫", "开心", "得意"])
        # 重命名分组
        renamed = store.rename_pack("cat_b", "cat_b2", "分类B2")
        check("重命名分组", renamed is not None and store.load_pack("cat_b2") is not None)
        check("旧名已不存在", store.load_pack("cat_b") is None)
        # 删除贴纸
        cnt_before = len(store.load_pack("cat_a").items)
        deleted = store.delete_items("cat_a", [1])
        check("删除1张", deleted == 1, f"deleted={deleted}")
        check("删除后少1张", len(store.load_pack("cat_a").items) == cnt_before - 1)

        # --- 6. 搜索（tag/emoji/title 分词）---
        print("\n[6] 搜索升级")
        # 给一个"仍存活"的条目打中文标签再搜（前面 cat_a 的第1项已被删除用例删掉）
        _cat_a = store.load_pack("cat_a")
        store.set_tags("cat_a", _cat_a.items[0].index, ["猫", "开心"])
        hits = store.search("猫")
        check("标签搜索命中", len(hits) >= 1, str(len(hits)))
        hits2 = store.search("分类A")
        check("分组标题搜索命中", len(hits2) >= 1, str(len(hits2)))
        store.set_tags("test_pack", store.load_pack("test_pack").items[0].index, ["狗", "生气"])
        hits3 = store.search("狗 生气")
        check("多词AND搜索", len(hits3) == 1, str(len(hits3)))
        hits4 = store.search("狗 不存在词")
        check("多词AND无命中", len(hits4) == 0, str(len(hits4)))

        # --- 7. 位图回退入库 ---
        print("\n[7] 剪贴板位图回退")
        bmp = _rgba((10, 20, 30, 255), (80, 80))
        o_bmp = importer.import_pil_image(bmp, "inbox_test")
        check("位图入库1张", o_bmp.added == 1, o_bmp.summary())
        o_bmp2 = importer.import_pil_image(bmp, "inbox_test")
        check("同图二次跳过", o_bmp2.added == 0 and o_bmp2.skipped_dup == 1, o_bmp2.summary())

        # --- 8. 向后兼容：旧 meta.json 无新字段 ---
        print("\n[8] 向后兼容")
        old_dir = pack_root / "old_telegram"
        (old_dir / "media").mkdir(parents=True, exist_ok=True)
        (old_dir / "thumbs").mkdir(parents=True, exist_ok=True)
        _rgba((1, 2, 3, 255)).save(old_dir / "media" / "001.png")
        _rgba((1, 2, 3, 255)).save(old_dir / "thumbs" / "001.png")
        import json
        (old_dir / "meta.json").write_text(json.dumps({
            "name": "old_telegram", "title": "旧包", "sticker_type": "regular",
            "updated_at": "2024-01-01T00:00:00Z",
            "items": [{"index": 1, "file_unique_id": "abc", "emoji": "😀",
                        "source_format": "webp", "media_file": "media/001.png",
                        "thumb_file": "thumbs/001.png", "is_animated": False, "note": ""}],
        }, ensure_ascii=False), encoding="utf-8")
        old_pack = store.load_pack("old_telegram")
        check("旧包可加载", old_pack is not None)
        check("旧包 source 缺省=telegram", old_pack.source == "telegram")
        check("旧包 is_editable 缺省=False", old_pack.is_editable is False)
        check("旧items md5 缺省=空", old_pack.items[0].md5 == "")
        check("旧items tags 缺省=[]", old_pack.items[0].tags == [])

    except Exception:
        global FAIL
        FAIL += 1
        print("\n!! 未捕获异常：")
        traceback.print_exc()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
