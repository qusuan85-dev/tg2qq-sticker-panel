"""V2 阶段 3 剪贴板收图自检：CF_HDROP 优先 / 位图回退 / 去重 / 无图提示。

离屏运行（``QT_QPA_PLATFORM=offscreen``）。用临时库 + 现场生成的图片夹具，
通过 monkeypatch ``clipboard.read_files`` 与 ``_read_clipboard_image`` 模拟两类剪贴板内容。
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

from PIL import Image  # noqa: E402
from PySide6.QtCore import QEventLoop, QTimer  # noqa: E402
from PySide6.QtGui import QGuiApplication, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from src.models import AppConfig  # noqa: E402
from src.storage.library import PackStore  # noqa: E402
from src.ui import capture_controller as cc  # noqa: E402
from src.win32 import clipboard as clipmod  # noqa: E402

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


def wait_signal(signal, timeout_s: float = 30.0):
    """阻塞等待一次信号（带超时），返回信号参数元组或 None。"""
    loop = QEventLoop()
    box: dict = {}

    def on(*args):
        box["args"] = args
        loop.quit()

    signal.connect(on)
    QTimer.singleShot(int(timeout_s * 1000), loop.quit)
    loop.exec()
    try:
        signal.disconnect(on)
    except (RuntimeError, TypeError):
        pass
    return box.get("args")


def capture_and_wait(app, ctl, signal, timeout_s: float = 30.0):
    """先连信号再触发 capture，并循环 pump 事件直到收到信号（兼容同步/异步 emit）。"""
    import time

    box: dict = {}

    def on(*args):
        box["args"] = args

    signal.connect(on)
    ctl.capture()
    deadline = time.time() + timeout_s
    while "args" not in box and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    try:
        signal.disconnect(on)
    except (RuntimeError, TypeError):
        pass
    return box.get("args")


def make_png(path: Path, color) -> None:
    # 带噪声保证 >1KB，避免被当成碎片过滤
    img = Image.frombytes("RGBA", (160, 160), os.urandom(160 * 160 * 4))
    img.save(path)


def make_gif(path: Path) -> None:
    frames = []
    for _ in range(3):
        raw = Image.frombytes("RGBA", (96, 96), os.urandom(96 * 96 * 4))
        frames.append(raw.convert("P", palette=Image.ADAPTIVE))
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=100, loop=0)


def main() -> int:
    print("=" * 70)
    print("V2 阶段 3 剪贴板收图自检（offscreen）")
    print("=" * 70)

    app = QApplication.instance() or QApplication(sys.argv)
    tmp = Path(tempfile.mkdtemp(prefix="v2_capture_test_"))
    try:
        store = PackStore(tmp / "packs")
        config = AppConfig.default()
        config.default_inbox_pack = "local_inbox"
        ctl = cc.CaptureController(config, store)

        src = tmp / "src"
        src.mkdir()
        png1 = src / "a.png"
        make_png(png1, (255, 0, 0, 255))
        gif1 = src / "b.gif"
        make_gif(gif1)

        # --- 1. qimage_to_pil 往返 ---
        print("\n[1] QImage → PIL 转换")
        qi = QImage(32, 32, QImage.Format.Format_ARGB32)
        qi.fill(0xFF00FF00)
        pil = cc.qimage_to_pil(qi)
        check("转换尺寸正确", pil.size == (32, 32), str(pil.size))
        check("转换模式 RGBA", pil.mode == "RGBA", pil.mode)

        # --- 2. CF_HDROP 优先：复制 png + gif 两个文件 ---
        print("\n[2] CF_HDROP 文件优先（保留动图）")
        clipmod.read_files = lambda: [str(png1), str(gif1)]
        res = capture_and_wait(app, ctl, ctl.captured)
        outcome = res[0] if res else None
        check("收到 captured 信号", outcome is not None)
        if outcome:
            check("新增 2 张（png+gif）", outcome.added == 2, outcome.summary())
        pack = store.load_pack("local_inbox")
        check("收件箱分组已创建", pack is not None)
        if pack:
            check("收件箱 2 张", len(pack.items) == 2, str(len(pack.items)))
            anim = sum(1 for it in pack.items if it.is_animated)
            check("其中 1 张动图（GIF 保留动画）", anim == 1, str(anim))

        # --- 3. 去重：同样的文件再收一次 ---
        print("\n[3] 去重")
        res2 = capture_and_wait(app, ctl, ctl.captured)
        o2 = res2[0] if res2 else None
        check("二次收图全部跳过", o2 is not None and o2.added == 0 and o2.skipped_dup == 2,
              o2.summary() if o2 else "no signal")

        # --- 4. 位图回退（无文件时）---
        print("\n[4] 位图回退")
        clipmod.read_files = lambda: []
        qimg = QImage(64, 64, QImage.Format.Format_ARGB32)
        qimg.fill(0xFF112233)
        ctl._read_clipboard_image = lambda: qimg  # 直接桩掉剪贴板位图读取
        res3 = capture_and_wait(app, ctl, ctl.captured)
        o3 = res3[0] if res3 else None
        check("位图入库 1 张", o3 is not None and o3.added == 1, o3.summary() if o3 else "no signal")
        pack2 = store.load_pack("local_inbox")
        check("收件箱累计 3 张", pack2 is not None and len(pack2.items) == 3,
              str(len(pack2.items) if pack2 else None))

        # --- 5. 无图提示 ---
        print("\n[5] 无图提示")
        clipmod.read_files = lambda: []
        ctl._read_clipboard_image = lambda: None
        res4 = capture_and_wait(app, ctl, ctl.skipped)
        msg = res4[0] if res4 else None
        check("收到 skipped 提示", bool(msg), str(msg))

        # --- 6. 魔数过滤：非图片文件被忽略 ---
        print("\n[6] 非图片忽略")
        junk = src / "notes.txt"
        junk.write_text("hello world " * 100, encoding="utf-8")
        clipmod.read_files = lambda: [str(junk)]
        ctl._read_clipboard_image = lambda: None
        res5 = capture_and_wait(app, ctl, ctl.skipped)
        check("纯文本剪贴板→无图提示", bool(res5), "should skip")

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
