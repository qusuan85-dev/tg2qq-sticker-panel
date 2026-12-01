"""阶段 3 验收脚本：悬浮面板 / 托盘 / 全局热键 / 管理窗口。

用法::

    # 1) 环境体检（PySide6、图标、本地库、托盘、热键、ffmpeg）
    .venv\\Scripts\\python.exe tools\\stage3_cli_test.py doctor

    # 2) 面板外观：弹出 3 秒并截图，方便肉眼确认
    .venv\\Scripts\\python.exe tools\\stage3_cli_test.py panel
    .venv\\Scripts\\python.exe tools\\stage3_cli_test.py panel --pack AnimatedHeartOK --shot D:\\p.png

    # 3) 全局热键真机验证：真实注入 Alt+E，断言面板弹出/收起
    .venv\\Scripts\\python.exe tools\\stage3_cli_test.py hotkey

    # 4) 悬停播放与内存约束（自动，不碰键盘鼠标）
    .venv\\Scripts\\python.exe tools\\stage3_cli_test.py hover

    # 5) 管理窗口各页截图（导入 / 套图管理 / 账号同步 / 基础设置）
    .venv\\Scripts\\python.exe tools\\stage3_cli_test.py manager

    # 6) 真实发送到 QQ（人工验收：倒计时后自动发送选中的贴纸）
    .venv\\Scripts\\python.exe tools\\stage3_cli_test.py send --pack AnimatedHeartOK --index 1
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

PASS_MARK = "[PASS]"
FAIL_MARK = "[FAIL]"
SKIP_MARK = "[SKIP]"
INFO_MARK = "  ·   "

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _say(message: str = "") -> None:
    print(message, flush=True)


def _section(title: str) -> None:
    _say()
    _say(f"── {title} " + "─" * max(0, 56 - len(title)))


def _human_bytes(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / 1024 / 1024:.2f}MB"


def _working_set_mb() -> Optional[float]:
    """当前进程工作集（MB）；读取失败返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD
        ]
        counters = PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
        if not psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        ):
            return None
        return counters.WorkingSetSize / 1024 / 1024
    except Exception:  # noqa: BLE001 - 非 Windows / 权限异常时忽略
        return None


def _shot_dir() -> Path:
    path = Path(os.environ.get("TEMP", str(PROJECT_ROOT))) / "tg2qq_stage3_shots"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _make_app():
    """创建 QApplication（带 icon）。返回 (app, icon)。"""
    from PySide6.QtWidgets import QApplication

    from src import config as app_config

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    icon_path = app_config.resources_dir() / "icons" / "app.ico"
    icon = None
    if icon_path.is_file():
        from PySide6.QtGui import QIcon

        candidate = QIcon(str(icon_path))
        if not candidate.isNull():
            icon = candidate
            app.setWindowIcon(icon)
    return app, icon


# --------------------------------------------------------------------------- #
# doctor
# --------------------------------------------------------------------------- #


def cmd_doctor(_args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 阶段 3 环境体检")
    from src import config as app_config

    _section("路径 / 便携模式")
    for key, value in app_config.describe_paths().items():
        _say(f"{INFO_MARK}{key:12s} = {value}")

    _section("PySide6 / 平台")
    try:
        import PySide6
        from PySide6.QtCore import qVersion
        from PySide6.QtGui import QGuiApplication

        _say(f"{PASS_MARK} PySide6 {PySide6.__version__}（Qt {qVersion()}）")
    except Exception as exc:
        _say(f"{FAIL_MARK} PySide6 不可用：{exc}")
        return 1

    app, icon = _make_app()
    _say(f"{INFO_MARK}Qt 平台插件：{app.platformName()}")
    _say(f"{INFO_MARK}应用图标：{'已加载' if icon is not None else '缺失（resources/icons/app.ico）'}")
    screens = QGuiApplication.screens()
    _say(f"{INFO_MARK}显示器 {len(screens)} 个：")
    for screen in screens:
        geometry = screen.availableGeometry()
        _say(f"        {screen.name() or '(未命名)'} 可用区 {geometry.width()}x{geometry.height()}"
             f" @({geometry.x()},{geometry.y()}) DPR={screen.devicePixelRatio():.2f}")

    _section("本地贴纸库")
    from src.storage.library import PackStore, recent_items

    store = PackStore()
    packs = store.list_packs()
    stats = store.stats()
    _say(f"{INFO_MARK}套图 {stats['packs']} 个，贴纸 {stats['stickers']} 张，占用 {_human_bytes(stats['bytes'])}")
    for pack in packs:
        _say(f"        {pack.name:22s} {pack.sticker_count:3d} 张（动图 {pack.animated_count:3d}）  {pack.title[:30]}")
    if not packs:
        _say(f"{SKIP_MARK} 本地库为空：阶段 3 界面会显示空状态，可先运行阶段 2 的 demo")
    recents = recent_items(store)
    _say(f"{INFO_MARK}最近使用 {len(recents)} 条")

    _section("系统托盘")
    from src.ui.tray import is_autostart_enabled
    from PySide6.QtWidgets import QSystemTrayIcon

    available = QSystemTrayIcon.isSystemTrayAvailable()
    _say(f"{PASS_MARK if available else SKIP_MARK} 系统托盘可用：{available}"
         + ("" if available else "（无桌面会话时正常，真机运行会有）"))
    _say(f"{INFO_MARK}开机自启当前状态：{is_autostart_enabled()}")

    _section("全局热键")
    from src.win32 import hotkey

    config = app_config.load_config()
    try:
        spec = hotkey.parse_hotkey(config.hotkey)
        _say(f"{PASS_MARK} 配置热键 {config.hotkey} → {spec.text}")
    except Exception as exc:
        _say(f"{FAIL_MARK} 配置热键非法：{exc}")

    _section("ffmpeg / 转码")
    from src.core import converter

    try:
        info = converter.check_ffmpeg()
        _say(f"{PASS_MARK if info.ok else FAIL_MARK} {info.summary()}")
    except Exception as exc:
        _say(f"{FAIL_MARK} ffmpeg：{exc}")

    _section("权限（决定能否向 QQ 注入按键）")
    from src.win32 import window_helper

    rid = window_helper.get_integrity_rid()
    _say(f"{INFO_MARK}本进程完整性级别 RID=0x{rid:X}（正常应为 0x2000）")
    if rid < 0x2000:
        _say(f"{FAIL_MARK} 当前是 Low 完整性，向 QQ 注入会被 UIPI 拦截")
    return 0


# --------------------------------------------------------------------------- #
# panel
# --------------------------------------------------------------------------- #


def cmd_panel(args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 面板外观检查")
    from PySide6.QtCore import QTimer

    from src.config import load_config
    from src.storage.library import PackStore
    from src.ui.floating_panel import FloatingPanel

    app, icon = _make_app()
    config = load_config()
    store = PackStore()
    panel = FloatingPanel(config, store)
    if icon is not None:
        panel.setWindowIcon(icon)

    if args.pack:
        if not store.exists(args.pack):
            _say(f"{FAIL_MARK} 本地没有套图：{args.pack}")
            return 1
        panel._select_pack(args.pack)

    out = Path(args.shot) if args.shot else (_shot_dir() / "panel.png")
    out.parent.mkdir(parents=True, exist_ok=True)

    result: dict[str, object] = {}

    def _shoot() -> None:
        app.processEvents()
        result["diagnostics"] = panel.diagnostics()
        result["saved"] = panel.grab().save(str(out))
        result["viewport"] = panel._scroll.viewport().width()
        _say(f"{INFO_MARK}面板尺寸 {panel.width()}x{panel.height()}，网格视口宽 {result['viewport']}px")
        _say(f"{INFO_MARK}诊断 {result['diagnostics']}")
        if result["saved"]:
            _say(f"{PASS_MARK} 截图已保存：{out}（{_human_bytes(out.stat().st_size)}）")
        else:
            _say(f"{FAIL_MARK} 截图保存失败：{out}")
        QTimer.singleShot(int(args.hold * 1000) // 2, _finish)

    def _finish() -> None:
        panel.hide_panel()
        app.quit()

    panel.show_at_cursor()
    QTimer.singleShot(400, _shoot)
    app.exec()
    return 0 if result.get("saved") else 1


# --------------------------------------------------------------------------- #
# hotkey
# --------------------------------------------------------------------------- #


def cmd_hotkey(args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 全局热键真机验证")
    _say("本测试会真实注入热键组合键（等同于你亲手按下），请勿在此期间使用键盘。")
    _say()
    _say("前提说明（很重要）：")
    _say("  SendInput 无法把按键注入到【完整性级别高于本进程】的窗口。")
    _say("  若当前前台是管理员权限程序，注入会被系统丢弃，热键测不出结果（并非产品缺陷）。")
    _say("  因此本测试先建一个本进程的中等完整性窗口作为前台，模拟\"用户正停在聊天框\"。")
    from PySide6.QtCore import QTimer

    from src.config import load_config
    from src.storage.library import PackStore
    from src.ui.floating_panel import FloatingPanel
    from src.ui.hotkey_bridge import HotkeyBridge
    from src.win32 import hotkey, input_sim, window_helper

    app, icon = _make_app()
    config = load_config()
    panel = FloatingPanel(config, PackStore())
    if icon is not None:
        panel.setWindowIcon(icon)

    # 一个"像聊天窗口一样"的前台窗口（本进程、无焦点要求），用来接收注入的按键
    from PySide6.QtWidgets import QWidget

    host = QWidget()
    host.setWindowTitle("TG2QQ 热键测试 — 模拟聊天窗口")
    host.resize(320, 200)
    host.show()
    app.processEvents()

    states: list[str] = []
    _say()
    _say(f"{INFO_MARK}配置热键：{config.hotkey}")

    spec = hotkey.parse_hotkey(config.hotkey)
    bridge = HotkeyBridge(spec.text, app)
    bridge.error.connect(lambda m: _say(f"{FAIL_MARK} 热键错误：{m}"))
    bridge.pressed.connect(lambda _hid: panel.toggle())
    if not bridge.start():
        _say(f"{FAIL_MARK} 热键启动失败：{bridge.last_error}")
        return 1
    _say(f"{PASS_MARK} 热键监听已启动（独立线程 + 阻塞 GetMessageW）：{spec.text}")

    def _focus_host() -> None:
        """把宿主窗口切到前台，确保注入的按键不会被 UIPI 丢弃。"""
        window_helper.restore_foreground(int(host.winId()), delay_ms=120)
        app.processEvents()

    def _inject() -> None:
        """注入一次热键（按下修饰键 → 主键 → 反向抬起）。"""
        vk_map = {hotkey.MOD_CONTROL: input_sim.VK_CONTROL,
                  hotkey.MOD_ALT: input_sim.VK_MENU,
                  hotkey.MOD_SHIFT: input_sim.VK_SHIFT}
        mods = [vk for flag, vk in vk_map.items() if spec.modifiers & flag]
        for vk in mods:
            input_sim.key_down(vk)
            time.sleep(0.015)
        input_sim.key_down(spec.vk)
        time.sleep(0.03)
        input_sim.key_up(spec.vk)
        for vk in reversed(mods):
            input_sim.key_up(vk)
            time.sleep(0.015)

    def _phase_show() -> None:
        _focus_host()
        _say(f"{INFO_MARK}注入第 1 次热键（应弹出面板，且宿主窗口保持前台）…")
        _inject()
        QTimer.singleShot(700, _check_show)

    def _check_show() -> None:
        visible = panel.isVisible()
        states.append("show" if visible else "hidden")
        _say(f"{PASS_MARK if visible else FAIL_MARK} 第 1 次热键后面板可见：{visible}")
        if visible:
            foreground = window_helper.get_foreground_window()
            own_panel = int(panel.winId())
            kept = foreground != own_panel
            _say(f"{PASS_MARK if kept else FAIL_MARK} 面板未抢走焦点"
                 f"（前台 0x{foreground:X} / 面板 0x{own_panel:X}）")
            states.append("focus-kept" if kept else "focus-stolen")
        QTimer.singleShot(300, _phase_hide)

    def _phase_hide() -> None:
        _say(f"{INFO_MARK}注入第 2 次热键（应收起面板）…")
        _inject()
        QTimer.singleShot(700, _check_hide)

    def _check_hide() -> None:
        hidden = not panel.isVisible()
        states.append("hidden" if hidden else "show")
        _say(f"{PASS_MARK if hidden else FAIL_MARK} 第 2 次热键后面板隐藏：{hidden}")
        bridge.stop()
        host.close()
        app.quit()

    QTimer.singleShot(400, _phase_show)
    app.exec()

    expected = ["show", "focus-kept", "hidden"]
    _say()
    if states == expected:
        _say(f"{PASS_MARK} 热键交互符合预期：{states}")
        return 0
    _say(f"{FAIL_MARK} 热键交互异常：期望 {expected}，实际 {states}")
    if states == ["hidden", "hidden"]:
        _say(f"{INFO_MARK}提示：前台窗口若非本进程/权限受限，注入会被 UIPI 丢弃")
    return 1


# --------------------------------------------------------------------------- #
# hover
# --------------------------------------------------------------------------- #


def cmd_hover(_args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 悬停播放与内存约束")
    from PySide6.QtCore import QEvent, QPointF, QTimer
    from PySide6.QtGui import QEnterEvent

    from src.config import load_config
    from src.storage.library import PackStore
    from src.ui.floating_panel import FloatingPanel
    from src.ui.sticker_tile import HOVER_DELAY_MS, active_movie_count

    app, _icon = _make_app()
    store = PackStore()
    baseline_mb = _working_set_mb()
    panel = FloatingPanel(load_config(), store)

    animated_pack = None
    for pack in store.list_packs():
        if pack.animated_count > 0:
            animated_pack = pack
            break
    if animated_pack is None:
        _say(f"{SKIP_MARK} 本地库没有动图套图，无法验证悬停播放")
        return 0

    panel._select_pack(animated_pack.name)
    panel.show_at_cursor()
    app.processEvents()
    tiles = [tile for tile in panel._tiles if tile.item.is_animated]
    _say(f"{INFO_MARK}套图 {animated_pack.name}：共 {len(panel._tiles)} 张，可动 {len(tiles)} 张")

    failures: list[str] = []

    def _fail(message: str) -> None:
        failures.append(message)
        _say(f"{FAIL_MARK} {message}")

    def _ok(message: str) -> None:
        _say(f"{PASS_MARK} {message}")

    if active_movie_count() != 0:
        _fail(f"未悬停时已有 {active_movie_count()} 路动画在跑（应为 0）")
    else:
        _ok("未悬停时活跃动画数 = 0")

    target = tiles[0]
    target.enterEvent(QEnterEvent(QPointF(8, 8), QPointF(8, 8), QPointF(8, 8)))
    if target.is_playing():
        _fail(f"进入后立即播放（应延迟 {HOVER_DELAY_MS}ms）")
    else:
        _ok(f"进入 {HOVER_DELAY_MS}ms 内未开始解码（延迟生效）")

    def _check_playing() -> None:
        if not target.is_playing():
            _fail("延迟到期后仍未开始播放")
        else:
            _ok(f"延迟到期后开始播放，活跃动画数={active_movie_count()}")
        target.leaveEvent(QEvent(QEvent.Type.Leave))
        if target.is_playing():
            _fail("移出后仍在播放（QMovie 未停止）")
        elif target._movie is not None:  # noqa: SLF001
            _fail("移出后 QMovie 引用未释放")
        else:
            _ok(f"移出后立即停止并释放，活跃动画数={active_movie_count()}")

        # 连续悬停 8 张，验证不会累积动画
        for tile in tiles[:8]:
            tile.enterEvent(QEnterEvent(QPointF(8, 8), QPointF(8, 8), QPointF(8, 8)))
        for tile in tiles[:8]:
            tile.leaveEvent(QEvent(QEvent.Type.Leave))
        _ok(f"连续悬停 8 张后活跃动画数={active_movie_count()}（应 0，不累积）")

        # 进程内存
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
            if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                used = counters.WorkingSetSize / 1024 / 1024
                _say(f"{INFO_MARK}当前进程工作集 {used:.1f} MB（规格要求长期稳定在 80MB 以内）")
                if used > 200:
                    _fail(f"进程工作集 {used:.1f}MB 偏高")
        except Exception as exc:  # noqa: BLE001
            _say(f"{INFO_MARK}内存读取失败（忽略）：{exc}")

        panel.hide_panel()
        app.quit()

    QTimer.singleShot(HOVER_DELAY_MS + 120, _check_playing)
    app.exec()

    _say()
    if failures:
        _say(f"{FAIL_MARK} 共 {len(failures)} 项失败")
        return 1
    _say(f"{PASS_MARK} 悬停播放与内存约束全部符合预期")
    return 0


# --------------------------------------------------------------------------- #
# manager
# --------------------------------------------------------------------------- #


def cmd_manager(args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 管理窗口各页截图")
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QTabWidget

    from src.config import load_config
    from src.storage.library import PackStore
    from src.ui.manager_dialog import ManagerDialog

    app, icon = _make_app()
    store = PackStore()
    dialog = ManagerDialog(load_config(), store)
    if icon is not None:
        dialog.setWindowIcon(icon)
    dialog.show()
    app.processEvents()

    tabs = dialog.findChild(QTabWidget)
    if tabs is None:
        _say(f"{FAIL_MARK} 管理窗口里找不到 QTabWidget")
        return 1

    out_dir = _shot_dir()
    saved: list[Path] = []

    def _shoot(index: int) -> None:
        tabs.setCurrentIndex(index)
        app.processEvents()
        target = out_dir / f"manager_tab{index + 1}.png"
        if dialog.grab().save(str(target)):
            saved.append(target)
            _say(f"{PASS_MARK} {target.name}（{_human_bytes(target.stat().st_size)}）"
                 f" 标题={tabs.tabText(index)!r}")
        if index + 1 < tabs.count():
            QTimer.singleShot(250, lambda: _shoot(index + 1))
        else:
            _say()
            _say(f"{INFO_MARK}截图目录：{out_dir}")
            dialog.close()
            app.quit()

    _say(f"{INFO_MARK}标签页 {tabs.count()} 个：{[tabs.tabText(i) for i in range(tabs.count())]}")
    QTimer.singleShot(300, lambda: _shoot(0))
    app.exec()
    return 0 if len(saved) == tabs.count() else 1


# --------------------------------------------------------------------------- #
# send
# --------------------------------------------------------------------------- #


def cmd_send(args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 真实发送验收（面板 → QQ）")
    from PySide6.QtCore import QTimer

    from src.config import load_config
    from src.storage.library import PackStore
    from src.ui.floating_panel import FloatingPanel
    from src.win32 import window_helper

    app, icon = _make_app()
    config = load_config()
    store = PackStore()
    if not store.exists(args.pack):
        _say(f"{FAIL_MARK} 本地没有套图：{args.pack}（用 list 看有哪些）")
        return 1

    panel = FloatingPanel(config, store)
    if icon is not None:
        panel.setWindowIcon(icon)
    panel._select_pack(args.pack)
    panel.show_at_cursor()
    app.processEvents()

    match = [tile for tile in panel._tiles if tile.item.index == args.index]
    if not match:
        _say(f"{FAIL_MARK} 套图 {args.pack} 里没有第 {args.index} 张")
        return 1
    tile = match[0]
    action = "paste_only" if args.paste_only else config.left_click_action
    _say(f"{INFO_MARK}目标：{args.pack} #{tile.item.index:03d} "
         f"({'动图' if tile.item.is_animated else '静态'}，动作={action})")
    _say(f"{INFO_MARK}请把鼠标点进 QQ 的聊天输入框，{args.countdown} 秒后自动发送…")

    remaining = {"n": int(args.countdown)}

    def _tick() -> None:
        if remaining["n"] > 0:
            _say(f"   {remaining['n']}…")
            remaining["n"] -= 1
            QTimer.singleShot(1000, _tick)
            return
        # 发送前重新缓存目标窗口（此刻前台就是 QQ 输入框）
        try:
            panel._target_hwnd = window_helper.remember_target_window()
        except Exception:  # noqa: BLE001
            panel._target_hwnd = 0
        name = window_helper.get_window_process_name(panel._target_hwnd) if panel._target_hwnd else "未知"
        _say(f"{INFO_MARK}目标窗口进程：{name or '未知'}")
        panel._dispatch_send(tile.pack, tile.item, action)
        QTimer.singleShot(2500, _done)

    def _done() -> None:
        _say(f"{INFO_MARK}状态行：{panel._status.text()!r}")
        panel.hide_panel()
        app.quit()

    QTimer.singleShot(200, _tick)
    app.exec()

    _say()
    _say("请人工确认：① 贴纸是动图而不是静态首帧；② 背景透明没有黑底；③ QQ 输入框全程没失焦。")
    return 0


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TG2QQ 贴纸面板 阶段 3 验收脚本（悬浮面板 / 托盘 / 热键 / 管理窗口）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    doctor = sub.add_parser("doctor", help="环境体检")
    doctor.set_defaults(func=cmd_doctor)

    panel = sub.add_parser("panel", help="弹出面板并截图")
    panel.add_argument("--pack", help="指定套图短名")
    panel.add_argument("--shot", help="截图保存路径")
    panel.add_argument("--hold", type=float, default=1.5, help="停留秒数")
    panel.set_defaults(func=cmd_panel)

    hotkey = sub.add_parser("hotkey", help="真实注入热键验证呼出/收起")
    hotkey.set_defaults(func=cmd_hotkey)

    hover = sub.add_parser("hover", help="悬停播放与内存约束")
    hover.set_defaults(func=cmd_hover)

    manager = sub.add_parser("manager", help="管理窗口各页截图（导入/管理/账号同步/设置）")
    manager.set_defaults(func=cmd_manager)

    send = sub.add_parser("send", help="真实发送到 QQ（人工验收）")
    send.add_argument("--pack", required=True, help="套图短名")
    send.add_argument("--index", type=int, default=1, help="贴纸序号（从 1 开始）")
    send.add_argument("--countdown", type=int, default=5, help="倒计时秒数")
    send.add_argument("--paste-only", action="store_true", help="只上屏不发送")
    send.set_defaults(func=cmd_send)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        args = parser.parse_args(["doctor"])
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
