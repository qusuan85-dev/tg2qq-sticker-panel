"""V2.1 精准扫描自检：子目录发现 / 硬过滤 / 时间窗口 / 同哈希变体合并 / 全局去重。

纯后端测试，不依赖 Qt（直接 ``python tools/scanner_test.py``）。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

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


def noise_png(path: Path, size=(160, 160)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.frombytes("RGBA", size, os.urandom(size[0] * size[1] * 4)).save(path)


def noise_gif(path: Path, size=(96, 96), frames=3) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    imgs = [Image.frombytes("RGBA", size, os.urandom(size[0] * size[1] * 4)).convert("P", palette=Image.ADAPTIVE)
            for _ in range(frames)]
    imgs[0].save(path, save_all=True, append_images=imgs[1:], duration=100, loop=0)


def set_mtime(path: Path, seconds_ago: float) -> None:
    t = time.time() - seconds_ago
    os.utime(path, (t, t))


def main() -> int:
    print("=" * 70)
    print("V2.1 精准扫描自检")
    print("=" * 70)
    tmp = Path(tempfile.mkdtemp(prefix="scanner_test_"))
    try:
        # ---------- 1. 子目录发现 ----------
        print("\n[1] list_emoji_subdirs 子目录发现")
        emoji_root = tmp / "Emoji"
        (emoji_root / "personal_emoji").mkdir(parents=True)
        (emoji_root / "emoji-recv").mkdir()
        (emoji_root / "marketface").mkdir()
        (emoji_root / "Ori").mkdir()
        for i in range(3):
            noise_png(emoji_root / "personal_emoji" / f"p{i}.png")
        for i in range(5):
            noise_png(emoji_root / "emoji-recv" / f"r{i}.png")
        subdirs = qi.list_emoji_subdirs(emoji_root)
        by_name = {s.name: s for s in subdirs}
        check("发现 4 个子目录", len(subdirs) == 4, str([s.name for s in subdirs]))
        check("personal_emoji 默认勾选", by_name["personal_emoji"].suggested is True)
        check("personal_emoji 文件数=3", by_name["personal_emoji"].file_count == 3,
              str(by_name["personal_emoji"].file_count))
        check("emoji-recv 默认不勾选", by_name["emoji-recv"].suggested is False)
        check("emoji-recv 提示含'时间筛选'", "时间筛选" in by_name["emoji-recv"].note,
              by_name["emoji-recv"].note)
        check("marketface 默认不勾选", by_name["marketface"].suggested is False)
        check("勾选项排前面", subdirs[0].suggested is True)

        # ---------- 2. 硬性杂图/小图标过滤 ----------
        print("\n[2] 硬性与尺寸过滤")
        fdir = tmp / "filters"
        fdir.mkdir()
        noise_png(fdir / "good.png", (160, 160))
        noise_png(fdir / "thumb_a.png"); noise_png(fdir / "cover_b.png")
        noise_png(fdir / "icon_c.png"); noise_png(fdir / "aio_thumb_d.png")
        # 体积 <3KB（纯色大图压缩后很小）
        Image.new("RGBA", (400, 400), (10, 10, 10, 255)).save(fdir / "tiny_solid.png")
        noise_png(fdir / "narrow.png", (40, 200))     # 任一边<48
        noise_png(fdir / "mini_both.png", (60, 60))   # 双均<64
        (fdir / "junk.txt").write_text("x" * 5000, encoding="utf-8")
        res = qi.scan_candidates([fdir], compute_md5=True, strict=True)
        names = {c.path.name for c in res.candidates}
        check("仅 good.png 入选", names == {"good.png"}, str(names))
        check("过滤计数 >= 6", res.filtered >= 6, f"filtered={res.filtered}")

        # ---------- 3. 时间窗口 ----------
        print("\n[3] 修改时间窗口筛选")
        tdir = tmp / "timewin"
        tdir.mkdir()
        recent = tdir / "recent.png"; noise_png(recent, (160, 160)); set_mtime(recent, 30)
        older = tdir / "older.png"; noise_png(older, (160, 160)); set_mtime(older, 3600)
        # 说明：Windows 上 ctime 是"创建时间"，新造文件 ctime≈现在，故 max(mtime,ctime) 在窗口内
        # ——这正是规格要的"落盘时间"语义（QQ 重新加载收藏时会刷新落盘时间）。
        res5 = qi.scan_candidates([tdir], recent_minutes=5, compute_md5=False, strict=True)
        check("最近5分钟窗口内保留落盘文件", len(res5.candidates) == 2,
              str([c.path.name for c in res5.candidates]))
        # 用"未来 now"模拟时间已过 2 小时：cutoff 越过所有文件 → 全部排除，证明窗口逻辑生效
        future = time.time() + 2 * 3600
        res_future = qi.scan_candidates(
            [tdir], recent_minutes=5, compute_md5=False, strict=True, now=future
        )
        check("窗口之外的文件被排除", len(res_future.candidates) == 0,
              str(len(res_future.candidates)))
        res_all = qi.scan_candidates([tdir], recent_minutes=None, compute_md5=False, strict=True)
        check("全部时间含 2 张", len(res_all.candidates) == 2, str(len(res_all.candidates)))

        # 排序：时间从新到旧
        sdir = tmp / "sort"
        sdir.mkdir()
        for i, ago in enumerate([100, 10, 50]):
            p = sdir / f"s{i}.png"; noise_png(p, (160, 160)); set_mtime(p, ago)
        rs = qi.scan_candidates([sdir], compute_md5=False, strict=True)
        mt = [c.mtime for c in rs.candidates]
        check("结果按时间从新到旧排序", mt == sorted(mt, reverse=True), str(mt))

        # ---------- 4. 同哈希多尺寸变体合并 ----------
        print("\n[4] 同哈希变体合并")
        vdir = tmp / "variants"
        vdir.mkdir()
        noise_png(vdir / "abcdef123456_0.png", (96, 96))
        noise_png(vdir / "abcdef123456_198.png", (128, 128))
        noise_png(vdir / "abcdef123456_720.png", (192, 192))   # 最大 = 原图
        rv = qi.scan_candidates([vdir], compute_md5=True, strict=True)
        check("三变体合并为 1 张", len(rv.candidates) == 1, str(len(rv.candidates)))
        if rv.candidates:
            check("保留体积最大的（192x192）", rv.candidates[0].width == 192, str(rv.candidates[0].width))
        check("合并计数=2", rv.merged == 2, str(rv.merged))

        # 优先保留动图：同名 GIF vs 更大 PNG
        gdir = tmp / "gifpref"
        gdir.mkdir()
        noise_gif(gdir / "xyz789_0.gif", (96, 96), 3)          # 动图
        noise_png(gdir / "xyz789_720.png", (256, 256))         # 更大的静态
        rg = qi.scan_candidates([gdir], compute_md5=True, strict=True)
        check("动图优先（保留 GIF）", len(rg.candidates) == 1 and rg.candidates[0].magic == "gif",
              str([(c.path.name, c.magic) for c in rg.candidates]))

        # ---------- 5. MD5 内部去重 ----------
        print("\n[5] 内部 MD5 去重")
        ddir = tmp / "dupmd5"
        ddir.mkdir()
        payload = os.urandom(160 * 160 * 4)
        Image.frombytes("RGBA", (160, 160), payload).save(ddir / "alpha.png")
        Image.frombytes("RGBA", (160, 160), payload).save(ddir / "beta.png")  # 同内容，基名不同
        rd = qi.scan_candidates([ddir], compute_md5=True, strict=True)
        check("同内容不同名合并为 1", len(rd.candidates) == 1, str(len(rd.candidates)))

        # ---------- 6. 全局已入库去重（模拟 UI 拆分）----------
        print("\n[6] 与库全局 MD5 去重")
        store = PackStore(tmp / "packs")
        importer = qi.StickerImporter(store, ConversionSettings())
        one = qi.scan_candidates([fdir], compute_md5=True, strict=True)  # good.png
        importer.import_sources(one.candidates, "scan_inbox", source="qq_cache")
        res2 = qi.scan_candidates([fdir], compute_md5=True, strict=True)
        existing = store.md5_index()
        new_c = [c for c in res2.candidates if c.md5 not in existing]
        skipped = len(res2.candidates) - len(new_c)
        check("库中已存在被识别为跳过", skipped == 1, f"skipped={skipped}")
        check("无新候选", len(new_c) == 0, str(len(new_c)))

        # ---------- 7. 只扫勾选子目录 ----------
        print("\n[7] 仅扫描勾选子目录")
        # personal_emoji 3 张 + emoji-recv 5 张；只选 personal
        res_sub = qi.scan_candidates(
            [emoji_root / "personal_emoji"], compute_md5=True, strict=True
        )
        check("仅个人收藏目录=3 张", len(res_sub.candidates) == 3, str(len(res_sub.candidates)))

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
