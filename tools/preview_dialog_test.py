"""V2.1 预览弹窗自检（offscreen）：统计 / 全选反选 / 仅动图 / 排序 / 分页 / 确认返回。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from src.core.qq_importer import SourceFile  # noqa: E402
from src.ui.import_preview_dialog import ImportPreviewDialog  # noqa: E402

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


def make_sf(path: Path, w, h, animated=False, size=None, mtime=None, magic=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.frombytes("RGBA", (w, h), os.urandom(w * h * 4)).save(path)
    st = path.stat()
    return SourceFile(
        path=path, magic=magic or ("gif" if animated else "png"), size=size or st.st_size,
        md5=os.urandom(8).hex(), width=w, height=h, is_animated=animated,
        mtime=mtime if mtime is not None else st.st_mtime,
    )


def main():
    print("=" * 70)
    print("V2.1 预览弹窗自检（offscreen）")
    print("=" * 70)
    app = QApplication.instance() or QApplication(sys.argv)
    tmp = Path(tempfile.mkdtemp(prefix="preview_test_"))
    try:
        sfs = [
            make_sf(tmp / "a.png", 128, 128, animated=False, mtime=100),
            make_sf(tmp / "b.gif", 96, 96, animated=True, mtime=300),
            make_sf(tmp / "c.png", 256, 256, animated=False, mtime=200),
            make_sf(tmp / "d.webp", 64, 64, animated=True, mtime=50),
            make_sf(tmp / "e.png", 160, 160, animated=False, mtime=400),
        ]
        dlg = ImportPreviewDialog(sfs, filtered=7, skipped_existing=3,
                                  pack_names=["a", "b"], default_pack="qq_123")
        print("\n[1] 统计与初始状态")
        check("统计含'共发现'", "共发现" in dlg._stats.text())
        check("统计含过滤 7", ">7<" in dlg._stats.text(), dlg._stats.text())
        check("统计含已存在 3", ">3<" in dlg._stats.text())
        check("默认全选(5)", len(dlg._selected_list()) == 5, str(len(dlg._selected_list())))
        check("确认按钮文案含 5", "5 张" in dlg._ok_btn.text(), dlg._ok_btn.text())
        check("默认排序=时间(新到旧)", [c.path.name for c in dlg._sorted_candidates()][0] == "e.png",
              str([c.path.name for c in dlg._sorted_candidates()]))

        print("\n[2] 全选 / 取消 / 反选 / 仅动图")
        dlg._set_all(False)
        check("取消全选=0", len(dlg._selected_list()) == 0)
        check("0 张时确认禁用", not dlg._ok_btn.isEnabled())
        dlg._invert()
        check("反选后=5", len(dlg._selected_list()) == 5)
        dlg._set_by_anim(True)
        anim_sel = dlg._selected_list()
        check("仅选动图=2", len(anim_sel) == 2 and all(c.is_animated for c in anim_sel),
              str([c.path.name for c in anim_sel]))
        dlg._set_by_anim(False)
        check("仅选静图=3", len(dlg._selected_list()) == 3)

        print("\n[3] 排序切换（体积大→小）")
        dlg._sort_combo.setCurrentIndex(1)
        order = [c.path.name for c in dlg._sorted_candidates()]
        check("体积排序首位=最大(256x256)", order[0] == "c.png", str(order))

        print("\n[4] 点击切换勾选 + Shift 连选")
        dlg._sort_combo.setCurrentIndex(0)
        dlg._render_page()
        dlg._set_all(True)
        # 模拟点击第一格（e.png）取消
        item0 = dlg._grid.item(0)
        dlg._on_item_clicked(item0)
        check("点击后该格取消勾选", len(dlg._selected_list()) == 4, str(len(dlg._selected_list())))

        print("\n[5] 确认返回")
        dlg._set_all(True)
        dlg._pack_combo.setCurrentText("my_new_pack")
        dlg._on_confirm()
        check("结果为 5 张", len(dlg.result_sources) == 5, str(len(dlg.result_sources)))
        check("目标分类=my_new_pack", dlg.result_pack == "my_new_pack", dlg.result_pack)

        print("\n[6] 分页（>120 候选）")
        many = [make_sf(tmp / f"m{i}.png", 64, 64, mtime=i) for i in range(130)]
        dlg2 = ImportPreviewDialog(many, default_pack="x")
        check("页数=2", dlg2._page_count() == 2, str(dlg2._page_count()))
        check("首页渲染 120 项", dlg2._grid.count() == 120, str(dlg2._grid.count()))
        dlg2._change_page(1)
        check("第二页 10 项", dlg2._grid.count() == 10, str(dlg2._grid.count()))
        check("下一页按钮在末页禁用", not dlg2._next_btn.isEnabled())

        print("\n[7] 库中已存在项：默认不勾选并标注")
        exist_key = sfs[0].md5
        dlg3 = ImportPreviewDialog(sfs, existing_keys={exist_key}, default_pack="x")
        state = dlg3._checked[exist_key]
        check("已存在项默认不勾选", state is False)
        texts = [dlg3._grid.item(i).text() for i in range(dlg3._grid.count())]
        check("网格中出现'已存在'标注", any("已存在" in t for t in texts), str(texts))
        check("其余项仍默认勾选", sum(1 for c in sfs[1:] if dlg3._checked[c.md5]) == len(sfs) - 1)
    except Exception:
        global FAIL
        FAIL += 1
        import traceback
        traceback.print_exc()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
