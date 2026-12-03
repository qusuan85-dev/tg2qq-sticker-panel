"""V2.2 第一部分自检：QQ 默认/系统表情过滤（黑名单 / 哈希白名单 / 雪碧图兜底）。"""

from __future__ import annotations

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

from src.core import qq_importer as qi  # noqa: E402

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


def solid_png(path: Path, size=(100, 100)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, (10, 20, 30, 255)).save(path)


def anim_gif(path: Path, size=(200, 200)):
    path.parent.mkdir(parents=True, exist_ok=True)
    from PIL import ImageDraw

    a = Image.new("P", size, 0)
    ImageDraw.Draw(a).ellipse([10, 10, size[0] - 10, size[1] - 10], fill=1)
    b = Image.new("P", size, 0)
    ImageDraw.Draw(b).rectangle([40, 40, size[0] - 40, size[1] - 40], fill=2)
    a.save(path, save_all=True, append_images=[b], duration=100, loop=0)


H32 = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"


def main():
    print("=" * 70)
    print("V2.2 默认表情过滤自检")
    print("=" * 70)
    tmp = Path(tempfile.mkdtemp(prefix="sysfilter_"))
    try:
        print("\n[1] 单元：is_system_path / keeps_hash_name / sniff_magic_bytes")
        check("sysface 命中", qi.is_system_path("sysface/x.png"))
        check("default 目录命中", qi.is_system_path("default/a.png"))
        check("banner 命中", qi.is_system_path("banner.png"))
        check("global 命中", qi.is_system_path("dir/global/y.png"))
        check("普通 personal_emoji 不命中", not qi.is_system_path("personal_emoji/abc.png"))
        check("纯数字名拒绝", not qi.keeps_hash_name(Path("123456.png")))
        check("系统前缀 face_ 拒绝", not qi.keeps_hash_name(Path("face_001.png")))
        check("系统前缀 u1f_ 拒绝", not qi.keeps_hash_name(Path("u1f_abc.png")))
        check("短哈希(<16)拒绝", not qi.keeps_hash_name(Path("abc123.png")))
        check("32位哈希通过", qi.keeps_hash_name(Path(f"{H32}.png")))
        check("带尺寸后缀哈希通过", qi.keeps_hash_name(Path(f"{H32}_720.png")))
        check("魔数 PNG", qi.sniff_magic_bytes(b"\x89PNG\r\n\x1a\nxxxx") == "png")
        check("魔数 GIF", qi.sniff_magic_bytes(b"GIF89a") == "gif")
        check("魔数 JPG", qi.sniff_magic_bytes(b"\xff\xd8\xff\xe0") == "jpg")
        check("魔数 未知", qi.sniff_magic_bytes(b"hello world") == "unknown")

        print("\n[2] 严格扫描 + filter_system（仅保留哈希缓存）")
        root = tmp / "scan"
        noise_png(root / f"{H32}.png")                 # 保留
        anim_gif(root / f"{'f'*32}.gif")               # 保留（动图豁免体积）
        noise_png(root / "123456.png")                 # 纯数字 → 丢
        noise_png(root / "face_001.png")               # 系统前缀 → 丢
        noise_png(root / "u1f_a1b2c3d4e5f6a7b8.png")   # 系统前缀 → 丢
        noise_png(root / "abc123.png")                 # 短哈希 → 丢
        noise_png(root / "photo.png")                  # 无哈希 → 丢
        noise_png(root / f"{'d'*32}.png", (400, 80))   # 长宽比 5 → 丢
        solid_png(root / "cafebabecafebabecafebabecafebabe.png", (100, 100))  # <5KB 非动图 → 丢
        # 黑名单目录
        noise_png(root / "system" / f"{H32}.png")
        noise_png(root / "default" / f"{H32}.png")
        noise_png(root / "banner" / f"{H32}.png")
        noise_png(root / "super_emoji" / f"{H32}.png")

        res = qi.scan_candidates([root], compute_md5=False, strict=True, filter_system=True)
        names = sorted(c.path.name for c in res.candidates)
        expected = sorted([f"{H32}.png", f"{'f'*32}.gif"])
        check("仅保留 2 个哈希缓存", names == expected, str(names))

        print("\n[3] filter_system=False（不限制哈希名，但黑名单/雪碧图仍生效）")
        res2 = qi.scan_candidates([root], compute_md5=False, strict=True, filter_system=False)
        names2 = {c.path.name for c in res2.candidates}
        check("普通 photo.png 被保留", "photo.png" in names2, str(names2))
        check("纯数字 123456.png 被保留", "123456.png" in names2)
        check("长宽比超限仍被丢", f"{'d'*32}.png" not in names2)
        check("小体积非动图仍被丢", "cafebabecafebabecafebabecafebabe.png" not in names2)
        check("system 目录仍被丢", not any("system/" in str(c.path).lower() or "system\\" in str(c.path).lower() for c in res2.candidates))

        print("\n[4] rel_path 供预览 Tooltip 定位")
        res3 = qi.scan_candidates([root], compute_md5=False, strict=True, filter_system=True)
        rel = [c.rel_path for c in res3.candidates]
        check("rel_path 已填充", all(rel) and all(r == c.path.name for r, c in zip(rel, res3.candidates)), str(rel))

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
