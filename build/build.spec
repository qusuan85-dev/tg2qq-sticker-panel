# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（``--onedir`` 模式，规格书 §7）。

为什么必须 onedir 而不是 onefile
-------------------------------
规格书明确禁止 ``--onefile``：
* onefile 每次启动都要把上百 MB 解压到 ``%TEMP%\\_MEIxxxx``，冷启动 3~8 秒，
  达不到"双击 3 秒内出现在托盘"的验收指标；
* 解压出来的 exe 每次路径都变，杀软会反复扫描、误报率明显升高；
* 崩溃后临时目录残留，用户磁盘会被悄悄吃掉。

用法::

    cd tg2qq_sticker_panel
    .venv\\Scripts\\pyinstaller.exe build\\build.spec --noconfirm --clean

产物：``build/dist/TG2QQ_StickerPanel/``（整个目录压缩成 zip 分发）。
"""

from __future__ import annotations

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_submodules

# --------------------------------------------------------------------------- #
# 路径（spec 文件由 PyInstaller 以 exec 执行，__file__ 可能不存在，需兼容）
# --------------------------------------------------------------------------- #
try:
    SPEC_DIR = Path(SPECPATH).resolve()          # noqa: F821 - PyInstaller 注入
except NameError:                                 # pragma: no cover
    SPEC_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SPEC_DIR.parent

RESOURCES = PROJECT_ROOT / "resources"
FFMPEG = RESOURCES / "bin" / "ffmpeg.exe"
ICON = RESOURCES / "icons" / "app.ico"

missing = [str(p) for p in (FFMPEG, ICON) if not p.is_file()]
if missing:
    raise SystemExit(f"打包前缺少必要资源：{missing}")

# --------------------------------------------------------------------------- #
# 资源收集
# --------------------------------------------------------------------------- #

# resources/ 整体随包：内部分别是 bin/ffmpeg.exe 与 icons/app.ico。
# 放在 _internal/resources 下，config.resources_dir() 会优先查 sys._MEIPASS。
datas: list[tuple[str, str]] = [
    (str(FFMPEG), "resources/bin"),
    (str(ICON), "resources/icons"),
]

# rlottie-python 自带 rlottie.dll，且用 ``os.path.dirname(__file__)`` 相对加载，
# 因此必须把它放到包目录内（dest="rlottie_python"），不能只丢到 _internal 根目录，
# 否则打包后 .tgs 解析会报 "找不到 rlottie.dll"（规格书 §7 点名要求收集）。
# PyInstaller 6.x 已移除 collect_binaries，collect_all 会一并拿到 datas/binaries/hiddenimports。
binaries: list[tuple[str, str]] = []
try:
    _rl_datas, _rl_bins, _rl_hidden = collect_all("rlottie_python")
    binaries += _rl_bins
    datas += _rl_datas
    print(f"[build.spec] rlottie_python：{len(_rl_bins)} 个二进制，{len(_rl_datas)} 个数据文件")
except Exception as exc:  # noqa: BLE001
    print(f"[build.spec] 警告：收集 rlottie_python 失败：{exc}")

# --------------------------------------------------------------------------- #
# 隐藏导入
# --------------------------------------------------------------------------- #

hiddenimports: list[str] = [
    # 本项目用延迟导入（函数内部 import）的模块，PyInstaller 静态分析看不到
    "src.core.converter",
    "src.core.pipeline",
    "src.core.tg_downloader",
    "src.core.account_sync",
    "src.core.qq_importer",
    "src.core.onebot_importer",
    "src.core.vault",
    "src.core.sync_server",
    "src.ui.sync_dialog",
    "src.ui.floating_panel",
    "src.ui.sticker_tile",
    "src.ui.manager_dialog",
    "src.ui.account_tab",
    "src.ui.qq_import_tab",
    "src.ui.category_tab",
    "src.ui.import_preview_dialog",
    "src.ui.capture_controller",
    "src.ui.tray",
    "src.ui.hotkey_bridge",
    "src.win32.clipboard",
    "src.win32.input_sim",
    "src.win32.window_helper",
    "src.win32.hotkey",
    "src.win32.single_instance",
    "src.storage.library",
]

# Telethon 是可选功能（账号同步），装了才收集——没装时程序应正常降级
try:
    import telethon  # noqa: F401

    hiddenimports += collect_submodules("telethon")
    print("[build.spec] 已收集 telethon 全部子模块")
except Exception:  # noqa: BLE001
    print("[build.spec] 未安装 telethon，账号同步功能将降级（其余功能不受影响）")

# python-socks：Telethon 走代理时才惰性导入它，静态分析看不到，必须显式收集。
# 缺了它，账号登录会在国内网络下直接报"无法连接 Telegram"。
try:
    import python_socks  # noqa: F401

    hiddenimports += collect_submodules("python_socks")
    print("[build.spec] 已收集 python_socks（Telethon 代理支持）")
except Exception:  # noqa: BLE001
    print("[build.spec] 未安装 python-socks：账号登录将不支持代理")

# qrcode：同步到手机的二维码生成，惰性导入，显式收集（含 PIL 图像工厂子模块）
try:
    import qrcode  # noqa: F401

    hiddenimports += collect_submodules("qrcode")
    print("[build.spec] 已收集 qrcode（同步二维码）")
except Exception:  # noqa: BLE001
    print("[build.spec] 未安装 qrcode：同步弹窗将无法生成二维码（其余功能正常）")

# --------------------------------------------------------------------------- #
# 明确排除的模块（显著减小体积；这些包本机可能有，但我们完全没用到）
# --------------------------------------------------------------------------- #
excludes: list[str] = [
    "tkinter", "unittest", "pydoc", "doctest", "test", "tests",
    "numpy", "pandas", "matplotlib", "scipy", "IPython", "notebook",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
    "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.QtCharts", "PySide6.QtDataVisualization",
    "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets", "PySide6.QtQuick", "PySide6.QtQml",
    "PySide6.QtPdf", "PySide6.QtPdfWidgets", "PySide6.QtSql", "PySide6.QtTest",
    "PySide6.QtBluetooth", "PySide6.QtNfc", "PySide6.QtPositioning", "PySide6.QtSerialPort",
    "PySide6.QtRemoteObjects", "PySide6.QtSensors", "PySide6.QtSpatialAudio",
    "PySide6.QtTextToSpeech", "PySide6.QtWebChannel", "PySide6.QtWebSockets",
    "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtUiTools", "PySide6.QtSvgWidgets",
]

# --------------------------------------------------------------------------- #
# 分析与构建
# --------------------------------------------------------------------------- #

app = Analysis(
    [str(PROJECT_ROOT / "main.py")],
    pathex=[str(PROJECT_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(app.pure)

exe = EXE(
    pyz,
    app.scripts,
    [],
    exclude_binaries=True,
    name="TG2QQ_StickerPanel",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,               # UPX 压缩会显著提高杀软误报率，规格书要求避免误报
    console=False,           # --windowed：绝不出现控制台黑框
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON),
)

coll = COLLECT(
    exe,
    app.binaries,
    app.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="TG2QQ_StickerPanel",
)
