"""V2 阶段 2 离屏 UI 冒烟测试：管理窗口 6 页签构建 / 切换 + 分类页加载 / 交互桩。

使用 ``QT_QPA_PLATFORM=offscreen``，不需要真实桌面。仅验证"能构建、能切换、
不抛异常、关键控件存在"，不依赖真实 NTQQ/网络。
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from src.models import AppConfig, StickerItem  # noqa: E402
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


def main() -> int:
    print("=" * 70)
    print("V2 阶段 2 UI 冒烟测试（offscreen）")
    print("=" * 70)

    app = QApplication.instance() or QApplication(sys.argv)
    tmp = Path(tempfile.mkdtemp(prefix="v2_ui_test_"))
    try:
        store = PackStore(tmp / "packs")
        # 造两个分组
        p1 = store.create_pack("cat_demo", "演示分类", source="custom")
        p2 = store.create_pack("cat_empty", "空分类", source="custom")
        items = [
            StickerItem(index=i, file_unique_id=f"u{i}", emoji="😀",
                        media_file="", thumb_file="", md5=f"m{i}", tags=["猫"] if i == 1 else [])
            for i in range(1, 4)
        ]
        store.add_items("cat_demo", items)

        config = AppConfig.default()
        # 用隔离的组合设置避免真实 config 影响
        config.qq_data_root = ""

        from src.ui.manager_dialog import ManagerDialog

        dlg = ManagerDialog(config, store=store)
        print("\n[1] 管理窗口构建")
        check("窗口构建成功", dlg is not None)
        tab_count = dlg._tabs.count()
        check("页签数量=6", tab_count == 6, f"got={tab_count}")
        titles = [dlg._tabs.tabText(i) for i in range(tab_count)]
        print("   页签：", titles)
        check("含 QQ/本地导入", "QQ/本地导入" in titles)
        check("含 分类整理", "分类整理" in titles)

        print("\n[2] 逐页切换（构建 + 显示）")
        for i in range(tab_count):
            dlg._tabs.setCurrentIndex(i)
            app.processEvents()
            check(f"切换到第 {i} 页 [{titles[i]}]", True)

        print("\n[3] 分类整理页")
        cat = dlg._category_tab
        check("分类页存在", cat is not None)
        cat.refresh()
        check("分组列表 2 项", cat._group_list.count() == 2, f"got={cat._group_list.count()}")
        # 选中 cat_demo（★ 前缀的自定义分组，按 list_packs 顺序，title 排序）
        for row in range(cat._group_list.count()):
            name = cat._group_list.item(row).data(0x0100)  # UserRole
            if name == "cat_demo":
                cat._group_list.setCurrentRow(row)
                break
        app.processEvents()
        check("已选中 cat_demo", cat._current is not None and cat._current.name == "cat_demo")
        check("网格 3 张", cat._grid.count() == 3, f"got={cat._grid.count()}")
        # 全选
        cat._grid.selectAll()
        app.processEvents()
        check("全选后选中 3", len(cat._selected_indexes()) == 3, str(len(cat._selected_indexes())))

        print("\n[4] QQ/本地导入页")
        qq = dlg._qq_import_tab
        check("导入页存在", qq is not None)
        check("账号下拉存在", qq._account_combo.count() >= 1)
        check("三个子标签(扫描/OneBot/本地)", qq._modes.count() == 3, str(qq._modes.count()))
        check("默认过滤系统表情勾选", qq._filter_system_cb.isChecked())
        check("OneBot 地址默认值", qq._onebot_url_edit.text() == config.onebot_http_url, qq._onebot_url_edit.text())
        check("OneBot 拉取数量默认 500", qq._onebot_count_spin.value() == 500, str(qq._onebot_count_spin.value()))
        # 无账号时应禁用扫描按钮
        if qq._account_combo.currentData() is None:
            check("无账号时扫描按钮禁用", not qq._scan_btn.isEnabled())
        else:
            check("有账号时扫描按钮可用", qq._scan_btn.isEnabled())

        print("\n[5] 设置页新增字段")
        check("收图热键输入框存在", getattr(dlg, "_capture_hotkey_edit", None) is not None)
        check("收件箱分组输入框存在", getattr(dlg, "_inbox_edit", None) is not None)
        check("收图热键默认=Alt+S", dlg._capture_hotkey_edit.text() == "Alt+S", dlg._capture_hotkey_edit.text())
        check("收件箱默认=local_inbox", dlg._inbox_edit.text() == "local_inbox", dlg._inbox_edit.text())

        print("\n[6] 悬浮面板搜索框提示")
        from src.ui.floating_panel import FloatingPanel

        panel = FloatingPanel(config, store=store)
        check("面板构建成功", panel is not None)
        ph = panel._search.placeholderText()
        check("搜索提示含'标签'", "标签" in ph, ph)
        # 搜索升级：搜"猫"应命中 cat_demo 的第1张
        hits = store.search("猫")
        check("面板底层搜索命中标签", len(hits) == 1, str(len(hits)))

        dlg.close()
        panel.close()
    except Exception:
        global FAIL
        FAIL += 1
        print("\n!! 未捕获异常：")
        traceback.print_exc()
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
