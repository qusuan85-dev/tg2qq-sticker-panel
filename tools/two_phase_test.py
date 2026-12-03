"""V2.1 两阶段流程编排自检（offscreen）：扫描 → 预览(自动确认) → 转码入库 → 刷新信号。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from src.core.qq_importer import QqAccount, list_emoji_subdirs  # noqa: E402
from src.models import AppConfig  # noqa: E402
from src.storage.library import PackStore  # noqa: E402
from src.ui import import_preview_dialog as ipd  # noqa: E402
from src.ui.qq_import_tab import QqImportTab  # noqa: E402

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


def pump_until(app, pred, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def main():
    print("=" * 70)
    print("V2.1 两阶段流程编排自检（offscreen）")
    print("=" * 70)
    app = QApplication.instance() or QApplication(sys.argv)
    tmp = Path(tempfile.mkdtemp(prefix="twophase_test_"))
    orig_exec = ipd.ImportPreviewDialog.exec
    try:
        store = PackStore(tmp / "packs")
        config = AppConfig.default()
        # 造 Emoji：personal_emoji 3 张有效 + emoji-recv 2 张
        emoji = tmp / "Emoji"
        for i in range(3):
            noise_png(emoji / "personal_emoji" / f"p{i}.png")
        for i in range(2):
            noise_png(emoji / "emoji-recv" / f"r{i}.png")
        acc = QqAccount("123456", emoji)

        tab = QqImportTab(config, store)
        tab._account_combo.clear()
        tab._account_combo.addItem("fake", userData=acc)
        tab._filter_system_cb.setChecked(False)  # 夹具用非哈希名，关闭哈希白名单
        tab._rebuild_subdirs(acc)
        # 默认只有 personal_emoji 勾选
        selected = tab._selected_subdir_paths()
        check("默认仅勾选个人收藏(1 个目录)", len(selected) == 1 and "personal_emoji" in selected[0],
              str(selected))

        # 自动确认预览：接受全部候选，目标分类 qq_test
        def fake_exec(self):
            self.result_sources = self._selected_list()
            self.result_pack = "qq_test"
            return 1  # QDialog.Accepted

        ipd.ImportPreviewDialog.exec = fake_exec

        changed = {"flag": False}

        def _on_change():
            changed["flag"] = True

        tab.packs_changed.connect(_on_change)  # 具名函数，避免 lambda 被回收

        tab._start_scan()

        def done():
            p = store.load_pack("qq_test")
            return p is not None and len(p.items) == 3

        ok = pump_until(app, done, timeout=60)
        pump_until(app, lambda: changed["flag"], timeout=5)  # 等 import_done 里的 packs_changed 落地
        check("两阶段完成，qq_test 入库 3 张", ok,
              str(len(store.load_pack("qq_test").items) if store.load_pack("qq_test") else 0))
        p = store.load_pack("qq_test")
        if p:
            all_ready = all(store.media_path(p, it) and store.thumb_path(p, it) for it in p.items)
            check("成品+缩略图全部落地", all_ready)
            check("来源=qq_cache", p.source == "qq_cache", p.source)
        check("packs_changed 已发出", changed["flag"])

        # 二次扫描：全部已在库 → 不应新增（扫描后无新候选，不弹窗）
        tab._start_scan()
        time.sleep(0.3)
        app.processEvents()
        p2 = store.load_pack("qq_test")
        check("二次扫描不重复入库", p2 is not None and len(p2.items) == 3,
              str(len(p2.items) if p2 else None))
    except Exception:
        global FAIL
        FAIL += 1
        import traceback
        traceback.print_exc()
    finally:
        ipd.ImportPreviewDialog.exec = orig_exec
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
