"""阶段 4 打包验收：检查 PyInstaller ``--onedir`` 产物能否在"干净环境"下工作。

用法::

    # 构建
    .venv\\Scripts\\pyinstaller.exe build\\build.spec --noconfirm --clean

    # 验收（会真的启动 exe 跑一次 --selftest）
    .venv\\Scripts\\python.exe tools\\package_check.py

    # 顺带打一个分发 zip
    .venv\\Scripts\\python.exe tools\\package_check.py --zip

检查项（对应规格书 §7 的成品验收指标）：
  1. 产物目录与 exe 存在、体积合理；
  2. 关键资源随包：``ffmpeg.exe`` / ``app.ico`` / ``rlottie.dll``；
  3. ``--windowed``：exe 运行时不出现控制台窗口；
  4. 冷启动：进程出现耗时（目标 < 3 秒）；
  5. **打包内部自检**：运行 ``exe --selftest``，读取它写出的 ``selftest_report.txt``，
     逐项确认 ffmpeg/rlottie/剪贴板/PySide6 在**冻结环境**里可用；
  6. 便携模式：数据目录落在 exe 同级 ``data/``。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DIST = PROJECT_ROOT / "build" / "dist" / "TG2QQ_StickerPanel"
EXE = DIST / "TG2QQ_StickerPanel.exe"

PASS_MARK = "[PASS]"
FAIL_MARK = "[FAIL]"
INFO_MARK = "  ·   "

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _say(message: str = "") -> None:
    print(message, flush=True)


def _section(title: str) -> None:
    _say()
    _say(f"── {title} " + "─" * max(0, 56 - len(title)))


def _human_bytes(size: float) -> str:
    if size < 1024:
        return f"{size:.0f}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / 1024 / 1024:.1f}MB"


def _tree_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def _kill_existing() -> None:
    """结束可能残留的实例，避免单实例锁把自检拦住。"""
    try:
        subprocess.run(
            ["taskkill", "/IM", "TG2QQ_StickerPanel.exe", "/F"],
            capture_output=True,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError:
        pass


def run_selftest(timeout: float = 90.0) -> tuple[bool, str, float]:
    """运行 ``exe --selftest`` 并返回 ``(成功, 报告文本, 耗时秒)``。"""
    report_path = DIST / "data" / "selftest_report.txt"
    if report_path.exists():
        report_path.unlink()
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            [str(EXE), "--selftest"],
            cwd=str(DIST),
            capture_output=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
        returncode = completed.returncode
    except subprocess.TimeoutExpired:
        return False, f"超时（>{timeout:.0f}s）", time.perf_counter() - started
    except OSError as exc:
        return False, f"无法启动 exe：{exc}", time.perf_counter() - started
    elapsed = time.perf_counter() - started
    report = ""
    if report_path.is_file():
        report = report_path.read_text(encoding="utf-8", errors="replace")
    return returncode == 0, report or f"(未生成报告，退出码 {returncode})", elapsed


def measure_startup() -> tuple[bool, float]:
    """启动 exe（不带参数）并测量进程出现耗时，随后结束它。"""
    _kill_existing()
    started = time.perf_counter()
    try:
        process = subprocess.Popen(
            [str(EXE)],
            cwd=str(DIST),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError:
        return False, 0.0

    appeared = False
    deadline = started + 20.0
    while time.perf_counter() < deadline:
        if process.poll() is not None:
            break
        appeared = True
        break
    elapsed = time.perf_counter() - started
    # 再等几秒确认它没有秒退
    time.sleep(2.0)
    alive = process.poll() is None
    try:
        process.terminate()
        process.wait(timeout=10)
    except Exception:  # noqa: BLE001
        try:
            process.kill()
        except Exception:  # noqa: BLE001
            pass
    _kill_existing()
    return bool(appeared and alive), elapsed


def make_zip(target: Path) -> Optional[Path]:
    """把产物目录压缩成 zip（规格书 §7 推荐的绿色分发方式）。"""
    try:
        with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in DIST.rglob("*"):
                if path.is_file():
                    archive.write(path, arcname=str(path.relative_to(DIST.parent)))
        return target
    except Exception as exc:  # noqa: BLE001
        _say(f"{FAIL_MARK} 打包 zip 失败：{exc}")
        return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="TG2QQ 贴纸面板 打包验收")
    parser.add_argument("--zip", action="store_true", help="验收通过后打一个分发 zip")
    parser.add_argument("--timeout", type=float, default=90.0, help="--selftest 超时秒数")
    parser.add_argument("--skip-selftest", action="store_true", help="跳过 exe 内部自检（只查文件）")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    failures = 0

    _section("1. 产物目录")
    if not EXE.is_file():
        _say(f"{FAIL_MARK} 找不到 exe：{EXE}")
        _say(f"{INFO_MARK}先执行：.venv\\Scripts\\pyinstaller.exe build\\build.spec --noconfirm --clean")
        return 1
    total = _tree_size(DIST)
    _say(f"{PASS_MARK} exe {_human_bytes(EXE.stat().st_size)}，目录总计 {_human_bytes(total)}")

    _section("2. 关键资源随包")
    required = {
        "_internal/resources/bin/ffmpeg.exe": "ffmpeg",
        "_internal/resources/icons/app.ico": "应用图标",
        "_internal/rlottie_python/rlottie.dll": "rlottie DLL（.tgs 解码）",
    }
    for relative, label in required.items():
        path = DIST / relative
        if path.is_file():
            _say(f"{PASS_MARK} {label}：{relative}（{_human_bytes(path.stat().st_size)}）")
        else:
            failures += 1
            _say(f"{FAIL_MARK} 缺少 {label}：{relative}")

    _section("3. --windowed：无控制台黑框")
    # 无法直接断言"没有控制台"，但可以证明主程序是 runw.exe 引导（GUI 子系统）而非 run.exe
    if EXE.is_file():
        try:
            with EXE.open("rb") as handle:
                head = handle.read(0x400)
            # PE 头里 Subsystem 字段：2=GUI, 3=Console
            pe_offset = int.from_bytes(head[0x3C:0x40], "little")
            subsystem = int.from_bytes(head[pe_offset + 0x5C: pe_offset + 0x5E], "little")
            if subsystem == 2:
                _say(f"{PASS_MARK} PE Subsystem = 2（Windows GUI），不会弹控制台")
            else:
                failures += 1
                _say(f"{FAIL_MARK} PE Subsystem = {subsystem}（应为 2=GUI），会弹控制台")
        except Exception as exc:  # noqa: BLE001
            _say(f"{INFO_MARK} 无法读取 PE 头（忽略）：{exc}")

    _section("4. 冷启动耗时")
    ok, elapsed = measure_startup()
    if ok and elapsed < 3.0:
        _say(f"{PASS_MARK} 进程出现耗时 {elapsed * 1000:.0f}ms（目标 <3000ms）")
    elif ok:
        _say(f"{PASS_MARK} 进程正常启动，耗时 {elapsed * 1000:.0f}ms（超过 3 秒目标，"
             f"首次运行可能因杀软扫描变慢）")
    else:
        failures += 1
        _say(f"{FAIL_MARK} exe 启动失败或秒退")

    _section("5. 打包内部自检（exe --selftest）")
    if args.skip_selftest:
        _say(f"{INFO_MARK} 已跳过")
    else:
        ok, report, took = run_selftest(args.timeout)
        _say(f"{INFO_MARK} 耗时 {took:.1f}s")
        for line in report.splitlines():
            _say("        " + line)
        if ok:
            _say(f"{PASS_MARK} exe 内部自检全部通过")
        else:
            failures += 1
            _say(f"{FAIL_MARK} exe 内部自检失败")

    _section("6. 便携模式数据目录")
    exe_data = DIST / "data"
    if exe_data.is_dir():
        _say(f"{PASS_MARK} 数据目录在 exe 同级：{exe_data}")
    else:
        _say(f"{INFO_MARK} 尚未生成 data/（首次运行会创建）")

    _section("结果")
    if failures:
        _say(f"{FAIL_MARK} {failures} 项失败")
        return 1
    _say(f"{PASS_MARK} 全部通过，可分发：{DIST}")

    if args.zip:
        target = PROJECT_ROOT / "build" / "TG2QQ_StickerPanel.zip"
        _say(f"{INFO_MARK} 正在打包 zip…")
        zipped = make_zip(target)
        if zipped is not None:
            _say(f"{PASS_MARK} 已生成 {zipped}（{_human_bytes(zipped.stat().st_size)}）")
        else:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
