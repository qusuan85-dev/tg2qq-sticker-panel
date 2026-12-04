"""V3 自检：同步弹窗（离屏）——导出→启动服务→生成二维码→关闭停止。"""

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

from src.core.converter import ConversionSettings  # noqa: E402
from src.core.qq_importer import StickerImporter, build_sources_from_paths  # noqa: E402
from src.models import AppConfig  # noqa: E402
from src.storage.library import PackStore  # noqa: E402
from src.ui import sync_dialog as sd  # noqa: E402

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


def pump(app, pred, timeout=40.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.03)
    return pred()


def main():
    print("=" * 70)
    print("V3 同步弹窗自检（offscreen）")
    print("=" * 70)
    app = QApplication.instance() or QApplication(sys.argv)
    tmp = Path(tempfile.mkdtemp(prefix="syncui_"))
    orig = sd.default_vault_dir
    dialog = None
    try:
        store = PackStore(tmp / "packs")
        src = tmp / "src"; src.mkdir()
        Image.frombytes("RGBA", (180, 180), os.urandom(180 * 180 * 4)).save(src / "a.png")
        StickerImporter(store, ConversionSettings()).import_sources(
            build_sources_from_paths([str(src / "a.png")]), "pack_x", pack_title="X", source="local_folder")

        sd.default_vault_dir = lambda: tmp / "vault"   # 隔离到临时目录

        dialog = sd.SyncDialog(AppConfig.default(), store)
        dialog.show()
        ok = pump(app, lambda: dialog._server is not None and dialog._server.running)
        check("服务已启动", ok)
        check("二维码已生成", dialog._qr_label.pixmap() is not None and not dialog._qr_label.pixmap().isNull())
        check("地址含 http", "http" in dialog._addr_label.text(), dialog._addr_label.text())
        check("token 非空", "Token：" in dialog._token_label.text() and "—" not in dialog._token_label.text())
        check("vault manifest 已落盘", (tmp / "vault" / "manifest.json").is_file())

        dialog.close()
        app.processEvents()
        check("关闭后服务停止", dialog._server is None)
    except Exception:
        global FAIL
        FAIL += 1
        import traceback
        traceback.print_exc()
    finally:
        sd.default_vault_dir = orig
        if dialog is not None:
            try:
                dialog.stop_service()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + "=" * 70)
    print(f"结果：通过 {PASS} 项，失败 {FAIL} 项")
    print("=" * 70)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
