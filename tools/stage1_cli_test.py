"""阶段 1 验收脚本：不抢焦点 + `CF_HDROP` + `SendInput` 的三层验证。

用法::

    # 自动自检（无需人工，不会把按键发到别的程序上）
    .venv\\Scripts\\python.exe tools\\stage1_cli_test.py selftest

    # 对着真实 QQ 手动验证"秒发"（推荐先跑这个）
    .venv\\Scripts\\python.exe tools\\stage1_cli_test.py deliver --mode hotkey

    # 环境/能力体检（Python、ffmpeg、PySide6、QQ 进程、权限级别、系统代理）
    .venv\\Scripts\\python.exe tools\\stage1_cli_test.py doctor

自检覆盖的链路：

1. Win32 结构体尺寸（``INPUT`` 必须 40 字节 / ``DROPFILES`` 20 字节）
2. ``DROPFILES`` 字节布局（pFiles / fNC / fWide / 双 NUL 结尾）
3. ``CF_HDROP`` 写入 → 手工解析 → ``DragQueryFileW`` 交叉校验 → 原始字节一致
4. 第三方消费者（PowerShell ``Get-Clipboard -Format FileDropList``）能读到该文件
5. ``SendInput`` 合成 ``Ctrl+V`` 确实送达前台窗口（用 EDIT 控件回读文本验证）
6. 生产路径 ``send_sticker_file(action="paste_only")``：粘贴瞬间剪贴板必须仍是本贴纸
7. 生产路径 ``action="send"``：Enter 必须晚于粘贴 ``paste_to_send_delay_ms`` 才到达
8. 残留修饰键清理：按住 Shift 时粘贴不会被识别成 ``Ctrl+Shift+V``
9. ``WS_EX_NOACTIVATE``：加上无焦点样式后显示窗口不会改变前台窗口

自检通过即代表"贴纸上屏"的底层链路正确；贴纸在 QQ 里的**动画与透明度**表现
需要 ``deliver`` 的人工确认（脚本无法替你判断 QQ 渲染结果）。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.win32 import clipboard, input_sim  # noqa: E402

try:  # 阶段 1 允许单独验证，缺失时相应检查自动跳过
    from src.win32 import window_helper  # noqa: E402
except Exception:  # pragma: no cover - 仅在模块未就绪时触发
    window_helper = None  # type: ignore[assignment]

try:
    from src.win32 import hotkey  # noqa: E402
except Exception:  # pragma: no cover
    hotkey = None  # type: ignore[assignment]

CREATE_NO_WINDOW = 0x08000000
PM_REMOVE = 0x0001
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_PASTE = 0x0302
GWLP_WNDPROC = -4
VK_RETURN = 0x0D
VK_V = 0x56

DATA_DIR = PROJECT_ROOT / "data" / "_selftest"
DEFAULT_GIF = DATA_DIR / "stage1_test.gif"

# --------------------------------------------------------------------------- #
# 输出辅助
# --------------------------------------------------------------------------- #

PASS_MARK = "[PASS]"
FAIL_MARK = "[FAIL]"
SKIP_MARK = "[SKIP]"
INFO_MARK = "  ·   "


def _say(message: str = "") -> None:
    print(message, flush=True)


def _section(title: str) -> None:
    _say()
    _say(f"── {title} " + "─" * max(0, 58 - len(title)))


@dataclass
class Result:
    name: str
    ok: bool
    detail: str = ""
    skipped: bool = False


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)

    def ok(self, name: str, detail: str = "") -> None:
        self.results.append(Result(name, True, detail))
        _say(f"{PASS_MARK} {name}" + (f"  — {detail}" if detail else ""))

    def fail(self, name: str, detail: str = "") -> None:
        self.results.append(Result(name, False, detail))
        _say(f"{FAIL_MARK} {name}" + (f"  — {detail}" if detail else ""))

    def skip(self, name: str, detail: str = "") -> None:
        self.results.append(Result(name, False, detail, skipped=True))
        _say(f"{SKIP_MARK} {name}" + (f"  — {detail}" if detail else ""))

    @property
    def failures(self) -> list[Result]:
        return [r for r in self.results if not r.ok and not r.skipped]

    def summary(self) -> int:
        passed = sum(1 for r in self.results if r.ok)
        skipped = sum(1 for r in self.results if r.skipped)
        failed = len(self.failures)
        _say()
        _section("结果汇总")
        _say(f"通过 {passed} 项 / 失败 {failed} 项 / 跳过 {skipped} 项")
        if failed:
            for item in self.failures:
                _say(f"  {FAIL_MARK} {item.name}：{item.detail}")
            return 1
        _say("阶段 1 自动自检全部通过。")
        return 0


# --------------------------------------------------------------------------- #
# 测试素材
# --------------------------------------------------------------------------- #


def ensure_test_gif(path: Path = DEFAULT_GIF, *, size: int = 256, frames: int = 12) -> Path:
    """生成一张"透明背景 + 动图"的测试 GIF（模拟 Telegram 视频贴纸转码产物）。"""
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    images = []
    for index in range(frames):
        frame = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        pixels = frame.load()
        top = 40 + index * 8
        for x in range(50, size - 50):
            for y in range(top, top + 90):
                if 0 <= y < size:
                    pixels[x, y] = (255, 40 + index * 15, 90, 255)
        images.append(frame)
    images[0].save(
        path,
        save_all=True,
        append_images=images[1:],
        duration=50,
        loop=0,
        disposal=2,
        transparency=0,
    )
    return path


def _gif_has_transparency(path: Path) -> bool:
    """回读 GIF：确认确实存在透明像素（防止素材本身就不透明导致误判）。"""
    from PIL import Image

    with Image.open(path) as image:
        if image.mode != "RGBA":
            image = image.convert("RGBA")
        alpha = image.getchannel("A")
        return alpha.getextrema()[0] < 255


# --------------------------------------------------------------------------- #
# 无焦点窗口 + 可记录输入的目标窗口（纯 ctypes，模拟 QQ 聊天输入框）
# --------------------------------------------------------------------------- #

_WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.DefWindowProcW.restype = ctypes.c_ssize_t
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.RegisterClassExW.argtypes = [ctypes.c_void_p]
_user32.RegisterClassExW.restype = wintypes.WORD
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.SetFocus.argtypes = [wintypes.HWND]
_user32.SetFocus.restype = wintypes.HWND
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
_user32.PeekMessageW.restype = wintypes.BOOL
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.restype = ctypes.c_ssize_t
_user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p]
_user32.SendMessageW.restype = ctypes.c_ssize_t
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.restype = wintypes.BOOL
_user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_user32.UnregisterClassW.restype = wintypes.BOOL
_user32.UpdateWindow.argtypes = [wintypes.HWND]
_user32.UpdateWindow.restype = wintypes.BOOL
_user32.GetKeyState.argtypes = [ctypes.c_int]
_user32.GetKeyState.restype = ctypes.c_short
_user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
_user32.SetWindowLongPtrW.restype = ctypes.c_void_p
_user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_user32.CallWindowProcW.restype = ctypes.c_ssize_t
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE

WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
SW_SHOWNORMAL = 1


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


@dataclass
class KeyEvent:
    """目标窗口在指定时刻观测到的一次输入事件。"""

    message: int
    vk: int
    elapsed_ms: float
    ctrl_down: bool
    clipboard_files: tuple[str, ...]


class ScratchChatWindow:
    """模拟聊天输入框的临时窗口，能记录注入按键到达的精确时刻与当时的剪贴板状态。

    ``EDIT`` 子控件被 subclass 以捕获 ``WM_KEYDOWN`` / ``WM_PASTE``：在"粘贴按键
    到达的瞬间"快照剪贴板内容，这正好是 QQ 会读取 ``CF_HDROP`` 的时刻。
    """

    _class_name = "TG2QQStage1ScratchWindow"
    _class_registered = False

    def __init__(self, title: str = "TG2QQ Stage1 Scratch") -> None:
        self.events: list[KeyEvent] = []
        self._started = time.perf_counter()
        self._class_atom = 0
        self._old_edit_proc: Optional[int] = None
        self._wndproc_ref = _WNDPROC(self._wnd_proc)
        self._editproc_ref = _WNDPROC(self._edit_proc)
        self._hinstance = _kernel32.GetModuleHandleW(None)
        self._create(title)

    # -- 创建/销毁 ------------------------------------------------------ #
    def _create(self, title: str) -> None:
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = self._hinstance
        wc.hCursor = _user32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
        wc.hbrBackground = ctypes.cast(ctypes.c_void_p(16), wintypes.HBRUSH)  # COLOR_WINDOW+1
        wc.lpszClassName = self._class_name
        atom = _user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            error = ctypes.get_last_error()
            if error != 1410:  # ERROR_CLASS_ALREADY_EXISTS
                raise OSError(f"RegisterClassExW 失败：{error}")
        self._class_atom = atom

        WS_OVERLAPPEDWINDOW = 0x00CF0000
        WS_VISIBLE = 0x10000000
        self.hwnd = _user32.CreateWindowExW(
            0, self._class_name, title, WS_OVERLAPPEDWINDOW | WS_VISIBLE,
            120, 120, 460, 240, None, None, self._hinstance, None,
        )
        if not self.hwnd:
            raise OSError(f"CreateWindowExW 失败：{ctypes.get_last_error()}")

        WS_CHILD, WS_BORDER, WS_TABSTOP = 0x40000000, 0x00800000, 0x00010000
        ES_MULTILINE, ES_AUTOVSCROLL = 0x0004, 0x0040
        self.edit = _user32.CreateWindowExW(
            0, "EDIT", "", WS_CHILD | WS_VISIBLE | WS_BORDER | WS_TABSTOP | ES_MULTILINE | ES_AUTOVSCROLL,
            12, 12, 420, 180, self.hwnd, None, self._hinstance, None,
        )
        if not self.edit:
            raise OSError(f"创建 EDIT 子控件失败：{ctypes.get_last_error()}")

        self._old_edit_proc = _user32.SetWindowLongPtrW(
            self.edit, GWLP_WNDPROC, ctypes.cast(self._editproc_ref, ctypes.c_void_p)
        )
        _user32.ShowWindow(self.hwnd, SW_SHOWNORMAL)
        _user32.UpdateWindow(self.hwnd)

    def focus(self) -> bool:
        """把本窗口激活并聚焦到输入框，返回是否真的成为前台窗口。"""
        _user32.SetForegroundWindow(self.hwnd)
        _user32.SetFocus(self.edit)
        time.sleep(0.05)
        return _user32.GetForegroundWindow() == self.hwnd

    def text(self) -> str:
        length = int(_user32.SendMessageW(self.edit, WM_GETTEXTLENGTH, 0, None))
        buffer = ctypes.create_unicode_buffer(length + 1)
        _user32.SendMessageW(self.edit, WM_GETTEXT, length + 1, ctypes.cast(buffer, ctypes.c_void_p))
        return buffer.value

    def close(self) -> None:
        try:
            if self._old_edit_proc:
                _user32.SetWindowLongPtrW(self.edit, GWLP_WNDPROC, ctypes.cast(self._old_edit_proc, ctypes.c_void_p))
            if getattr(self, "hwnd", None):
                _user32.DestroyWindow(self.hwnd)
                self.hwnd = None
        except Exception:
            pass

    # -- 消息循环 ------------------------------------------------------- #
    def pump_for(self, seconds: float) -> None:
        """在主线程抽取消息 ``seconds`` 秒。

        必须在**创建窗口的那个线程**里抽消息：``PeekMessageW(&msg, NULL, ...)``
        取的是调用线程自己的消息队列，在别的线程里抽不到本窗口的按键消息。
        """
        end = time.perf_counter() + seconds
        msg = wintypes.MSG()
        while time.perf_counter() < end:
            if _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
            else:
                time.sleep(0.002)

    def run_action(self, action: Callable[[], object], *, timeout: float = 8.0, settle: float = 0.35) -> object:
        """在工作线程执行 ``action``，主线程同时抽消息。

        这样"注入按键"与"派发按键"是并行进行的，按键到达时间戳才真实
        （若把注入放在主线程同步执行，消息会堆到注入结束后才派发）。
        """
        box: dict[str, object] = {}

        def worker() -> None:
            try:
                box["result"] = action()
            except BaseException as exc:  # noqa: BLE001 - 原样抛回调用方
                box["error"] = exc
            finally:
                box["done"] = True

        thread = threading.Thread(target=worker, name="scratch-action", daemon=True)
        thread.start()
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline and not box.get("done"):
            self.pump_for(0.01)
        self.pump_for(settle)
        thread.join(timeout=1.0)
        if "error" in box:
            raise box["error"]  # type: ignore[misc]
        return box.get("result")

    # -- 窗口过程 ------------------------------------------------------- #
    def _wnd_proc(self, hwnd, message, wparam, lparam):  # noqa: ANN001
        return _user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def _edit_proc(self, hwnd, message, wparam, lparam):  # noqa: ANN001
        if message in (WM_KEYDOWN, WM_PASTE):
            vk = int(wparam) if message == WM_KEYDOWN else -1
            if message == WM_PASTE or (message == WM_KEYDOWN and vk in (VK_V, VK_RETURN)):
                files: tuple[str, ...] = ()
                try:
                    if clipboard.has_files():
                        files = tuple(clipboard.read_files())
                except Exception:
                    files = ()
                self.events.append(
                    KeyEvent(
                        message=message,
                        vk=vk,
                        elapsed_ms=(time.perf_counter() - self._started) * 1000.0,
                        ctrl_down=bool(int(_user32.GetKeyState(input_sim.VK_CONTROL)) & 0x8000),
                        clipboard_files=files,
                    )
                )
        return _user32.CallWindowProcW(self._old_edit_proc, hwnd, message, wparam, lparam)

    # -- 便捷查询 ------------------------------------------------------- #
    def wait_for(self, predicate: Callable[[], bool], timeout: float) -> bool:
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            if predicate():
                return True
            time.sleep(0.01)
        return False

    def v_key_events(self) -> list[KeyEvent]:
        return [e for e in self.events if e.message == WM_KEYDOWN and e.vk == VK_V]

    def paste_events(self) -> list[KeyEvent]:
        return [e for e in self.events if e.message == WM_PASTE]

    def return_events(self) -> list[KeyEvent]:
        return [e for e in self.events if e.message == WM_KEYDOWN and e.vk == VK_RETURN]


# --------------------------------------------------------------------------- #
# 自检项
# --------------------------------------------------------------------------- #


def check_layout(report: Report) -> None:
    _section("1. Win32 结构体布局")
    try:
        input_sim.verify_input_layout()
        size = ctypes.sizeof(input_sim.INPUT)
        report.ok("INPUT 结构体尺寸", f"{size} 字节（x64 期望 40）")
    except Exception as exc:
        report.fail("INPUT 结构体尺寸", str(exc))

    dropfiles_size = ctypes.sizeof(clipboard.DROPFILES)
    if dropfiles_size == 20:
        report.ok("DROPFILES 结构体尺寸", f"{dropfiles_size} 字节")
    else:
        report.fail("DROPFILES 结构体尺寸", f"{dropfiles_size} 字节（期望 20）")

    keybdinput = ctypes.sizeof(input_sim.KEYBDINPUT)
    if keybdinput == 24:
        report.ok("KEYBDINPUT 结构体尺寸", f"{keybdinput} 字节")
    else:
        report.fail("KEYBDINPUT 结构体尺寸", f"{keybdinput} 字节（期望 24）")


def check_dropfiles_blob(report: Report, gif: Path) -> None:
    _section("2. DROPFILES 字节布局（纯内存，不碰剪贴板）")
    try:
        blob = clipboard.build_hdrop_blob([gif])
        p_files = int.from_bytes(blob[0:4], "little")
        f_nc = int.from_bytes(blob[8:12], "little")
        f_wide = int.from_bytes(blob[16:20], "little")

        problems = []
        if p_files != 20:
            problems.append(f"pFiles={p_files}（应为 20）")
        if f_nc != 0:
            problems.append(f"fNC={f_nc}（应为 0）")
        if f_wide != 1:
            problems.append(f"fWide={f_wide}（应为 1，UTF-16LE）")
        if blob[-4:] != b"\x00\x00\x00\x00":
            problems.append(f"结尾不是双 NUL：{blob[-4:].hex()}")

        parsed = clipboard.parse_dropfiles_blob(blob)
        expected = str(gif.resolve())
        if not parsed or os.path.normcase(parsed[0]) != os.path.normcase(expected):
            problems.append(f"反序列化不一致：{parsed!r}")

        payload = blob[20:]
        if payload.decode("utf-16-le").count("\x00") < 2:
            problems.append("载荷不是 UTF-16LE 双 NUL 结尾")
        if str(gif.name) not in payload.decode("utf-16-le"):
            problems.append("载荷中缺少文件名")

        if problems:
            report.fail("DROPFILES 布局校验", "；".join(problems))
        else:
            report.ok(
                "DROPFILES 布局校验",
                f"pFiles=20, fNC=0, fWide=1, 长度={len(blob)}B, 路径={parsed[0]}",
            )
    except Exception as exc:
        report.fail("DROPFILES 布局校验", f"{type(exc).__name__}: {exc}")


def check_clipboard_roundtrip(report: Report, gif: Path) -> None:
    _section("3. CF_HDROP 剪贴板写入 / 读取往返")
    try:
        before = clipboard.clipboard_sequence_number()
        clipboard.write_files([gif])
        after = clipboard.clipboard_sequence_number()

        if after == before:
            report.fail("剪贴板写入生效", f"序号未变化（{before}）")
        else:
            report.ok("剪贴板写入生效", f"序号 {before} → {after}")

        if not clipboard.has_files():
            report.fail("剪贴板含 CF_HDROP", "IsClipboardFormatAvailable 返回 False")
            return
        report.ok("剪贴板含 CF_HDROP")

        manual = clipboard.read_files()
        via_shell = clipboard.read_files_via_shell()
        expected = os.path.normcase(str(gif.resolve()))
        if manual and os.path.normcase(manual[0]) == expected:
            report.ok("手工解析 DROPFILES", manual[0])
        else:
            report.fail("手工解析 DROPFILES", f"{manual!r}")

        if via_shell and os.path.normcase(via_shell[0]) == expected:
            report.ok("DragQueryFileW 交叉校验", via_shell[0])
        else:
            report.fail("DragQueryFileW 交叉校验", f"{via_shell!r}")

        raw = clipboard.read_raw_hdrop()
        if raw == clipboard.build_hdrop_blob([gif]):
            report.ok("剪贴板原始字节与写入一致", f"{len(raw)} 字节")
        else:
            report.fail("剪贴板原始字节与写入一致", f"实际 {len(raw) if raw else 0} 字节")
    except Exception as exc:
        report.fail("CF_HDROP 往返", f"{type(exc).__name__}: {exc}")


def check_external_consumer(report: Report, gif: Path) -> None:
    _section("4. 第三方消费者（PowerShell FileDropList）能否识别")
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if not powershell:
        report.skip("PowerShell FileDropList 读取", "未找到 powershell / pwsh")
        return
    script = "(Get-Clipboard -Format FileDropList -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName }) -join '|'"
    try:
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        output = (completed.stdout or "").strip()
        expected = os.path.normcase(str(gif.resolve()))
        found = any(os.path.normcase(os.path.normpath(p)) == expected for p in output.split("|") if p)
        if found:
            report.ok("PowerShell FileDropList 读取", output)
        else:
            report.fail("PowerShell FileDropList 读取", f"输出={output!r}")
    except Exception as exc:
        report.skip("PowerShell FileDropList 读取", f"{type(exc).__name__}: {exc}")


def check_sendinput_delivery(report: Report) -> None:
    _section("5. SendInput 合成 Ctrl+V 能否送达前台窗口")
    window: Optional[ScratchChatWindow] = None
    previous_foreground = 0
    try:
        if window_helper is not None:
            previous_foreground = window_helper.get_foreground_window()
        token = f"tg2qq-selftest-{int(time.time() * 1000)}"
        clipboard.set_text(token)

        window = ScratchChatWindow("TG2QQ Stage1 - SendInput")
        if not window.focus():
            report.skip("SendInput 送达", "无法把测试窗口切到前台（前台锁定），跳过以避免按键打到其它程序")
            return

        released = window.run_action(input_sim.send_ctrl_v)
        text = window.text()

        if token in text:
            report.ok("SendInput 送达", f"EDIT 回读到 {text!r}，清理的修饰键={released}")
        else:
            report.fail("SendInput 送达", f"EDIT 内容={text!r}（期望包含 {token!r}）")

        if window_helper is not None and previous_foreground:
            window_helper.restore_foreground(previous_foreground, delay_ms=20)
    except Exception as exc:
        report.fail("SendInput 送达", f"{type(exc).__name__}: {exc}")
    finally:
        if window is not None:
            window.close()


def check_production_paste_only(report: Report, gif: Path) -> None:
    _section("6. 生产路径 send_sticker_file(action='paste_only')")
    window: Optional[ScratchChatWindow] = None
    previous_foreground = 0
    try:
        if window_helper is None:
            report.skip("paste_only 生产路径", "window_helper 模块尚不可用")
            return
        previous_foreground = window_helper.get_foreground_window()

        window = ScratchChatWindow("TG2QQ Stage1 - PasteOnly")
        if not window.focus():
            report.skip("paste_only 生产路径", "无法把测试窗口切到前台，跳过")
            return

        # 用户剪贴板上原本有一段文字，用来验证"延迟还原"分支
        clipboard.set_text("用户原本复制的文字")
        window.events.clear()

        outcome = window.run_action(
            lambda: input_sim.send_sticker_file(
                gif,
                action="paste_only",
                target_hwnd=window.hwnd,
                restore_clipboard_text=True,
                focus_restore_delay_ms=60,
            )
        )
        assert isinstance(outcome, input_sim.SendOutcome)

        problems = []
        if outcome.action != "paste_only":
            problems.append(f"action={outcome.action}")
        if outcome.sent:
            problems.append("paste_only 不应发出 Enter")
        if not outcome.focus_restored:
            problems.append("焦点未回切到目标窗口")

        v_events = window.v_key_events()
        paste_events = window.paste_events()
        if not v_events and not paste_events:
            problems.append("目标窗口未收到 V 键或 WM_PASTE")

        moment = (v_events or paste_events or [None])[0]
        if moment is not None:
            if not moment.ctrl_down:
                problems.append("V 键到达时 Ctrl 未处于按下状态")
            if not moment.clipboard_files or os.path.normcase(moment.clipboard_files[0]) != os.path.normcase(str(gif)):
                problems.append(f"粘贴瞬间剪贴板不含目标贴纸：{moment.clipboard_files!r}")

        if problems:
            report.fail("paste_only 生产路径", "；".join(problems))
        else:
            report.ok(
                "paste_only 生产路径",
                f"V 键到达 {moment.elapsed_ms:.0f}ms, Ctrl 按下={moment.ctrl_down}, "
                f"剪贴板含 {Path(moment.clipboard_files[0]).name}, 耗时 {outcome.elapsed_ms:.0f}ms",
            )

        # 延迟还原：600ms 后剪贴板文字应恢复，且 CF_HDROP 已被清掉
        window.pump_for(0.8)
        time.sleep(0.2)
        restored = clipboard.get_text()
        if restored == "用户原本复制的文字" and not clipboard.has_files():
            report.ok("剪贴板文字延迟还原", f"已恢复为 {restored!r}")
        else:
            report.fail(
                "剪贴板文字延迟还原",
                f"文字={restored!r}, 仍有 CF_HDROP={clipboard.has_files()}",
            )
    except Exception as exc:
        report.fail("paste_only 生产路径", f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if window is not None:
            window.close()
        if window_helper is not None and previous_foreground:
            window_helper.restore_foreground(previous_foreground, delay_ms=20)


def check_production_send(report: Report, gif: Path, *, delay_ms: int = 250) -> None:
    _section("7. 生产路径 send_sticker_file(action='send') 的 Enter 时序")
    window: Optional[ScratchChatWindow] = None
    previous_foreground = 0
    try:
        if window_helper is None:
            report.skip("send 生产路径", "window_helper 模块尚不可用")
            return
        previous_foreground = window_helper.get_foreground_window()

        window = ScratchChatWindow("TG2QQ Stage1 - Send")
        if not window.focus():
            report.skip("send 生产路径", "无法把测试窗口切到前台，跳过")
            return
        window.events.clear()

        outcome = window.run_action(
            lambda: input_sim.send_sticker_file(
                gif,
                action="send",
                send_shortcut="Enter",
                paste_to_send_delay_ms=delay_ms,
                target_hwnd=window.hwnd,
            )
        )
        assert isinstance(outcome, input_sim.SendOutcome)

        problems = []
        if not outcome.sent:
            problems.append("outcome.sent 为 False")
        returns = window.return_events()
        if not returns:
            problems.append("目标窗口未收到 Enter")
        v_events = window.v_key_events()
        if not v_events:
            problems.append("目标窗口未收到 V 键")

        gap_ms = 0.0
        if returns and v_events:
            gap_ms = returns[0].elapsed_ms - v_events[0].elapsed_ms
            if gap_ms < delay_ms - 60:  # 允许 60ms 的调度抖动
                problems.append(f"Enter 早于粘贴 {gap_ms:.0f}ms（应 ≥ {delay_ms - 60}ms）")

        if problems:
            report.fail("send 生产路径", "；".join(problems))
        else:
            report.ok(
                "send 生产路径",
                f"V→Enter 间隔 {gap_ms:.0f}ms（配置 {delay_ms}ms）, 总耗时 {outcome.elapsed_ms:.0f}ms",
            )
    except Exception as exc:
        report.fail("send 生产路径", f"{type(exc).__name__}: {exc}")
    finally:
        if window is not None:
            window.close()
        if window_helper is not None and previous_foreground:
            window_helper.restore_foreground(previous_foreground, delay_ms=20)


def check_modifier_cleanup(report: Report) -> None:
    _section("8. 残留修饰键清理（防 Ctrl+Shift+V 变成「粘贴纯文本」）")
    window: Optional[ScratchChatWindow] = None
    previous_foreground = 0
    try:
        if window_helper is not None:
            previous_foreground = window_helper.get_foreground_window()
        if input_sim.is_key_down(input_sim.VK_SHIFT):
            report.skip("残留修饰键清理", "当前 Shift 已被物理按下，跳过以免干扰")
            return

        # 注意：GetAsyncKeyState 只在"前台窗口属于本进程"时可信，所以这里必须
        # 先把测试窗口切到前台，模拟"用户按着 Shift/Alt"的真实状态。
        window = ScratchChatWindow("TG2QQ Stage1 - Modifiers")
        if not window.focus():
            report.skip("残留修饰键清理", "无法把测试窗口切到前台，跳过")
            return

        input_sim.key_down(input_sim.VK_LSHIFT)
        window.pump_for(0.08)
        if not input_sim.is_key_down(input_sim.VK_SHIFT):
            report.fail("残留修饰键清理", "注入 Shift 后状态仍显示未按下（前台不是本进程窗口？）")
            return

        released = input_sim.release_lingering_modifiers()
        window.pump_for(0.08)
        still_down = input_sim.is_key_down(input_sim.VK_SHIFT)
        if (input_sim.VK_LSHIFT in released or input_sim.VK_SHIFT in released) and not still_down:
            report.ok("残留修饰键清理", f"检测到并按下的键={released}，清理后 Shift 已抬起")
        else:
            report.fail("残留修饰键清理", f"released={released}, Shift 仍按下={still_down}")
    except Exception as exc:
        report.fail("残留修饰键清理", f"{type(exc).__name__}: {exc}")
    finally:
        # 无论成败都确保修饰键回到抬起状态，避免影响用户键盘
        for vk in (input_sim.VK_LSHIFT, input_sim.VK_RSHIFT, input_sim.VK_SHIFT,
                   input_sim.VK_LCONTROL, input_sim.VK_RCONTROL, input_sim.VK_CONTROL,
                   input_sim.VK_LMENU, input_sim.VK_RMENU, input_sim.VK_MENU):
            try:
                input_sim.key_up(vk)
            except Exception:
                pass
        if window is not None:
            window.close()
        if window_helper is not None and previous_foreground:
            window_helper.restore_foreground(previous_foreground, delay_ms=20)


def check_no_activate_window(report: Report) -> None:
    _section("9. WS_EX_NOACTIVATE：显示无焦点窗口不抢焦点")
    window: Optional[ScratchChatWindow] = None
    previous_foreground = 0
    try:
        if window_helper is None:
            report.skip("WS_EX_NOACTIVATE", "window_helper 模块尚不可用")
            return
        previous_foreground = window_helper.get_foreground_window()

        window = ScratchChatWindow("TG2QQ Stage1 - NoActivate")
        if not window.focus():
            report.skip("WS_EX_NOACTIVATE", "无法先把测试窗口切到前台，跳过")
            return
        before = window_helper.get_foreground_window()

        if not window_helper.set_no_activate(window.hwnd, True):
            report.fail("WS_EX_NOACTIVATE", "set_no_activate 返回 False")
            return
        if not window_helper.is_no_activate(window.hwnd):
            report.fail("WS_EX_NOACTIVATE", "样式位未生效")
            return

        # 再 show 一次：带 NOACTIVATE 的窗口显示时不应改变前景窗口
        _user32.ShowWindow(window.hwnd, SW_SHOWNORMAL)
        window.pump_for(0.15)
        after = window_helper.get_foreground_window()
        if after == before:
            report.ok(
                "WS_EX_NOACTIVATE",
                f"样式生效且显示后前景窗口未变化（hwnd=0x{before:X}）",
            )
        else:
            report.fail("WS_EX_NOACTIVATE", f"前台窗口被改变：0x{before:X} → 0x{after:X}")

        window_helper.set_no_activate(window.hwnd, False)
    except Exception as exc:
        report.fail("WS_EX_NOACTIVATE", f"{type(exc).__name__}: {exc}")
    finally:
        if window is not None:
            window.close()
        if window_helper is not None and previous_foreground:
            window_helper.restore_foreground(previous_foreground, delay_ms=20)


def check_hotkey_listener(report: Report) -> None:
    _section("10. 全局热键 RegisterHotKey + 独立监听线程")
    if hotkey is None:
        report.skip("全局热键监听", "hotkey 模块尚未就绪")
        return

    spec_text = "Ctrl+Alt+Shift+F9"  # 刻意选一个不会与常用软件冲突的组合
    try:
        spec = hotkey.parse_hotkey(spec_text)
        if spec.modifiers != (hotkey.MOD_CONTROL | hotkey.MOD_ALT | hotkey.MOD_SHIFT):
            report.fail("热键解析", f"{spec_text} → {spec}")
            return
        if spec.vk != 0x78:
            report.fail("热键解析", f"F9 的虚拟键码应为 0x78，实际 0x{spec.vk:X}")
            return
        report.ok("热键解析", f"{spec_text} → {spec.text} (modifiers=0x{spec.modifiers:X}, vk=0x{spec.vk:X})")
    except Exception as exc:
        report.fail("热键解析", f"{type(exc).__name__}: {exc}")
        return

    window: Optional[ScratchChatWindow] = None
    listener = None
    previous_foreground = 0
    try:
        pressed = threading.Event()
        captured: dict[str, int] = {}

        def _on_press(hotkey_id: int) -> None:
            captured["id"] = hotkey_id
            # 与阶段 3 面板的真实调用一致：热键触发的瞬间缓存"当前前台窗口"作为粘贴目标
            if window_helper is not None:
                captured["hwnd"] = window_helper.remember_target_window()
            pressed.set()

        if window_helper is not None:
            previous_foreground = window_helper.get_foreground_window()
        window = ScratchChatWindow("TG2QQ Stage1 - Hotkey")
        window.focus()

        listener = hotkey.HotkeyListener(spec_text, _on_press)
        listener.start()

        def _inject() -> None:
            time.sleep(0.15)  # 等监听线程完成注册后再按键
            keys = [input_sim.VK_CONTROL, input_sim.VK_MENU, input_sim.VK_SHIFT]
            for vk in keys:
                input_sim.key_down(vk)
            input_sim.key_down(0x78)  # F9
            time.sleep(0.03)
            input_sim.key_up(0x78)
            for vk in reversed(keys):
                input_sim.key_up(vk)

        window.run_action(_inject, timeout=4.0, settle=0.2)

        if not pressed.wait(timeout=3.0):
            report.fail("全局热键监听", "注入组合键后回调未触发（热键可能被其它程序占用）")
            return

        own_hwnd = window.hwnd
        cached = captured.get("hwnd", 0)
        if cached == own_hwnd and own_hwnd:
            report.fail("全局热键监听", "回调触发，但把本进程窗口缓存成了粘贴目标（应过滤自身）")
        else:
            report.ok(
                "全局热键监听",
                f"回调触发 hotkey_id=0x{captured.get('id', 0):X}，"
                f"缓存粘贴目标=0x{cached:X}（未误缓存本进程窗口 0x{own_hwnd:X}）",
            )

        # 重复注册同一组合键必须报"已被占用"
        try:
            duplicate = hotkey.HotkeyListener(spec_text, lambda _id: None)
            duplicate.start()
            duplicate.stop()
            report.fail("热键占用检测", "重复注册同一组合键未抛出 HotkeyError")
        except hotkey.HotkeyError as exc:
            report.ok("热键占用检测", f"重复注册被拒绝：{exc.message}")
    except Exception as exc:
        report.fail("全局热键监听", f"{type(exc).__name__}: {exc}")
    finally:
        if listener is not None:
            listener.stop()
        if window is not None:
            window.close()
        if window_helper is not None and previous_foreground:
            window_helper.restore_foreground(previous_foreground, delay_ms=20)


# --------------------------------------------------------------------------- #
# 命令：selftest
# --------------------------------------------------------------------------- #


def cmd_selftest(args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 阶段 1 底层链路自检")
    _say(f"Python {sys.version.split()[0]} ({'x64' if sys.maxsize > 2**32 else 'x86'}) | 工程 {PROJECT_ROOT}")
    _say("注意：本次自检会短暂操作剪贴板并注入 Ctrl+V / Shift 等按键，请先保存手头工作。")

    report = Report()

    try:
        gif = Path(args.gif).resolve() if args.gif else DEFAULT_GIF
        if not gif.exists():
            gif = ensure_test_gif(gif)
            _say(f"{INFO_MARK}已生成测试动图：{gif}")
        if not _gif_has_transparency(gif):
            _say(f"{INFO_MARK}警告：测试图 {gif.name} 不含透明像素，透明通道验证意义有限")
    except Exception as exc:
        _say(f"{FAIL_MARK} 生成测试素材失败：{exc}")
        return 1

    check_layout(report)
    check_dropfiles_blob(report, gif)
    check_clipboard_roundtrip(report, gif)
    check_external_consumer(report, gif)
    check_sendinput_delivery(report)
    check_production_paste_only(report, gif)
    check_production_send(report, gif, delay_ms=args.send_delay)
    check_modifier_cleanup(report)
    check_no_activate_window(report)
    check_hotkey_listener(report)

    return report.summary()


# --------------------------------------------------------------------------- #
# 命令：deliver（真实 QQ 验证）
# --------------------------------------------------------------------------- #


def cmd_deliver(args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 阶段 1 真实链路验证（不抢焦点秒发）")
    _say()

    gif = Path(args.gif).resolve() if args.gif else DEFAULT_GIF
    if not gif.exists():
        gif = ensure_test_gif(gif)
        _say(f"已生成测试动图：{gif}")
    if not gif.is_file():
        _say(f"{FAIL_MARK} 找不到贴纸文件：{gif}")
        return 1

    action = args.action
    _say(f"贴纸文件：{gif}（{gif.stat().st_size / 1024:.1f} KB）")
    _say(f"点击动作：{'直接发送 (send)' if action == 'send' else '仅上屏 (paste_only)'}")
    _say()

    target_hwnd = 0
    if args.mode == "hotkey":
        if hotkey is None:
            _say(f"{FAIL_MARK} hotkey 模块不可用，请改用 --mode countdown")
            return 1
        spec_text = args.hotkey
        _say(f"请把焦点切到 QQ 聊天输入框，然后按 {spec_text} 呼出并发送。")
        _say("（面板窗口此时还不存在，本脚本只用热键捕获目标窗口句柄并复用阶段 3 的发送流程）")
        pressed = threading.Event()
        captured: dict[str, int] = {}

        def _on_hotkey(_hotkey_id: int) -> None:
            if window_helper is not None:
                captured["hwnd"] = window_helper.remember_target_window()
            pressed.set()

        listener = hotkey.HotkeyListener(spec_text, _on_hotkey)
        listener.start()
        try:
            if not pressed.wait(timeout=args.timeout):
                _say(f"{FAIL_MARK} 等待热键超时（{args.timeout}s）")
                return 1
        finally:
            listener.stop()
        target_hwnd = int(captured.get("hwnd", 0))
    else:
        _say(f"请在 {args.countdown} 秒内把鼠标点进 QQ 的聊天输入框（光标要在输入框里）。")
        for remaining in range(args.countdown, 0, -1):
            _say(f"  {remaining}...")
            time.sleep(1.0)
        if window_helper is not None:
            target_hwnd = window_helper.remember_target_window()

    if window_helper is not None:
        name = window_helper.get_window_process_name(target_hwnd) if target_hwnd else ""
        title = window_helper.get_window_title(target_hwnd) if target_hwnd else ""
        _say(f"目标窗口：hwnd=0x{target_hwnd:X}  进程={name or '未知'}  标题={title or '（无）'}")
        report = window_helper.check_ui_access(target_hwnd) if target_hwnd else None
        if report is not None and not report.ok:
            _say(f"{INFO_MARK}权限提示：{report.message}")
    else:
        _say(f"{INFO_MARK}window_helper 不可用，将直接使用当前前台窗口")

    try:
        outcome = input_sim.send_sticker_file(
            gif,
            action=action,
            send_shortcut=args.shortcut,
            paste_to_send_delay_ms=args.paste_delay,
            target_hwnd=target_hwnd or None,
            restore_clipboard_text=args.restore_clipboard,
        )
    except Exception as exc:
        _say(f"{FAIL_MARK} 发送失败：{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1

    _say()
    _say(f"{PASS_MARK} 已完成一次 {outcome.action} 操作，耗时 {outcome.elapsed_ms:.0f}ms")
    _say(f"{INFO_MARK}焦点已回切：{outcome.focus_restored}")
    _say(f"{INFO_MARK}已清理的残留修饰键：{outcome.released_modifiers or '无'}")
    _say(f"{INFO_MARK}是否发出 Enter：{outcome.sent}")
    if not outcome.ui_access_ok:
        _say(f"{INFO_MARK}权限提示：{outcome.ui_access_message}")
    _say()
    _say("请人工确认以下 3 点（脚本无法自动判断 QQ 的渲染结果）：")
    _say("  1. 贴纸上屏后仍保持【动图】效果，而不是一张静态首帧；")
    _say("  2. 贴纸背景是【透明】的，没有变成黑底或白底方块；")
    _say("  3. 呼出/发送过程中，QQ 输入框【没有失焦闪烁】，仍可直接继续打字。")
    return 0


# --------------------------------------------------------------------------- #
# 命令：doctor
# --------------------------------------------------------------------------- #


def _run_quiet(command: list[str], timeout: float = 20.0) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, creationflags=CREATE_NO_WINDOW
        )
        return completed.returncode, (completed.stdout or "") + (completed.stderr or "")
    except Exception as exc:
        return -1, f"{type(exc).__name__}: {exc}"


def cmd_doctor(_args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 环境体检")
    _section("Python / 结构体")
    _say(f"{INFO_MARK}Python {sys.version.split()[0]}，{'x64' if sys.maxsize > 2**32 else 'x86'}，{sys.executable}")
    try:
        input_sim.verify_input_layout()
        _say(f"{INFO_MARK}INPUT={ctypes.sizeof(input_sim.INPUT)}B, DROPFILES={ctypes.sizeof(clipboard.DROPFILES)}B")
    except Exception as exc:
        _say(f"{FAIL_MARK} 结构体校验：{exc}")

    _section("可选依赖 / 资源")
    try:
        import PySide6  # noqa: F401

        _say(f"{INFO_MARK}PySide6 {PySide6.__version__}（界面阶段使用）")
    except Exception:
        _say(f"{INFO_MARK}PySide6 未安装（阶段 3 前需要）")
    try:
        import httpx

        _say(f"{INFO_MARK}httpx {httpx.__version__}（阶段 2 下载使用）")
    except Exception:
        _say(f"{INFO_MARK}httpx 未安装（阶段 2 前需要）")
    try:
        import rlottie_python  # noqa: F401

        _say(f"{INFO_MARK}rlottie-python 可用（.tgs 解码）")
    except Exception:
        _say(f"{INFO_MARK}rlottie-python 未安装（阶段 2 前需要）")

    ffmpeg = PROJECT_ROOT / "resources" / "bin" / "ffmpeg.exe"
    if ffmpeg.is_file():
        code, out = _run_quiet([str(ffmpeg), "-hide_banner", "-version"])
        first_line = out.splitlines()[0] if out else ""
        code2, encoders = _run_quiet([str(ffmpeg), "-hide_banner", "-encoders"])
        code3, decoders = _run_quiet([str(ffmpeg), "-hide_banner", "-decoders"])
        has_encode = "libvpx-vp9" in encoders
        # FFmpeg 9.x 的 libvpx 解码器列名为 ``libvpx-vp9``，旧版本是 ``libvpx_vp9``，两种都认
        has_decode = ("libvpx-vp9" in decoders) or ("libvpx_vp9" in decoders)
        _say(f"{INFO_MARK}ffmpeg：{ffmpeg.stat().st_size / 1024 / 1024:.1f} MB，{first_line}")
        _say(f"{INFO_MARK}libvpx-vp9 编码器：{'有' if has_encode else '缺失（.webm 转码会失败）'}")
        _say(f"{INFO_MARK}libvpx-vp9 解码器：{'有' if has_decode else '缺失（透明通道会丢失）'}")
        gpl = "--enable-gpl" in out
        _say(f"{INFO_MARK}构建许可：{'GPL（分发时需遵守 GPL 条款）' if gpl else 'LGPL'}")
    else:
        _say(f"{INFO_MARK}ffmpeg 未就位：{ffmpeg}（阶段 2 前需要）")

    _section("窗口 / 权限")
    if window_helper is not None:
        own_rid = window_helper.get_integrity_rid()
        fg = window_helper.get_foreground_window()
        _say(f"{INFO_MARK}前台窗口 hwnd=0x{fg:X} 进程={window_helper.get_window_process_name(fg) or '未知'}")
        _say(f"{INFO_MARK}本进程完整性级别 RID=0x{own_rid:X}（提升={window_helper.is_elevated()}）")
        if own_rid < 0x2000:
            # 关键排查点：Low 完整性进程无法向 QQ（Medium）注入按键，常见原因是
            # 从带 Low 完整性标签的目录启动（如某些沙箱/受控目录）。
            _say(f"{INFO_MARK}警告：当前是 Low 完整性，向 QQ 注入按键会被 UIPI 拦截；"
                 f"请把程序放到普通目录（非受控/沙箱目录）再运行")
        report = window_helper.check_ui_access(fg)
        _say(f"{INFO_MARK}对前台窗口的可注入性：{report.reason} — {report.message}")
    else:
        _say(f"{INFO_MARK}window_helper 不可用")

    _section("剪贴板")
    info = clipboard.describe_clipboard()
    _say(f"{INFO_MARK}序号={info['sequence']} 含CF_HDROP={info['has_hdrop']} 含文本={info['has_text']}")
    _say(f"{INFO_MARK}当前文件列表={info.get('files')!r}")

    _section("系统代理（阶段 2 下载会用到）")
    try:
        import urllib.request

        proxies = urllib.request.getproxies()
        cleaned = {k: v for k, v in proxies.items() if k in ("http", "https", "socks5")}
        _say(f"{INFO_MARK}getproxies() → {json.dumps(cleaned, ensure_ascii=False)}")
        junk = [k for k in proxies if k not in ("http", "https", "socks5", "no")]
        if junk:
            _say(f"{INFO_MARK}注意：系统代理档里存在非 URL 键 {junk}，读取时必须过滤")
    except Exception as exc:
        _say(f"{INFO_MARK}代理读取失败：{exc}")

    _section("QQ / 微信进程")
    code, out = _run_quiet(["powershell", "-NoProfile", "-Command",
                            "Get-Process | Where-Object { $_.ProcessName -match '^(QQ|WeChat|Weixin)$' } | "
                            "Select-Object -ExpandProperty ProcessName -Unique"])
    names = [line.strip() for line in out.splitlines() if line.strip()]
    _say(f"{INFO_MARK}检测到的聊天客户端进程：{names or '未运行'}")
    return 0


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TG2QQ 贴纸面板 阶段 1 验证脚本（CF_HDROP + SendInput + 无焦点窗口）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    selftest = sub.add_parser("selftest", help="自动自检（默认命令）")
    selftest.add_argument("--gif", help="使用指定动图作为测试素材")
    selftest.add_argument("--send-delay", type=int, default=250, help="验证 Enter 时序时使用的粘贴→发送延迟（ms）")
    selftest.set_defaults(func=cmd_selftest)

    deliver = sub.add_parser("deliver", help="对真实 QQ 窗口验证不抢焦点秒发")
    deliver.add_argument("--gif", help="贴纸文件（不填则自动生成测试动图）")
    deliver.add_argument("--mode", choices=("countdown", "hotkey"), default="countdown")
    deliver.add_argument("--hotkey", default="Alt+E", help="hotkey 模式下使用的全局热键")
    deliver.add_argument("--timeout", type=float, default=30.0, help="hotkey 模式等待秒数")
    deliver.add_argument("--countdown", type=int, default=5, help="countdown 模式倒计时秒数")
    deliver.add_argument("--action", choices=("send", "paste_only"), default="send")
    deliver.add_argument("--shortcut", default="Enter", choices=("Enter", "Ctrl+Enter"))
    deliver.add_argument("--paste-delay", type=int, default=220)
    deliver.add_argument("--restore-clipboard", action="store_true", help="发送后还原剪贴板文字")
    deliver.set_defaults(func=cmd_deliver)

    doctor = sub.add_parser("doctor", help="环境体检")
    doctor.set_defaults(func=cmd_doctor)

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
        args = parser.parse_args(["selftest"])
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
