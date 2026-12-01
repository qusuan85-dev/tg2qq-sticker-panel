"""下载并解压 FFmpeg（含 libvpx-vp9）到 ``resources/bin/ffmpeg.exe``。

为什么仓库里不放 ffmpeg.exe
---------------------------
GitHub 单文件上限 100MB，而完整静态构建约 **105MB**；此外它是 GPL 二进制，
放进版本库既臃肿又会让 clone 体验变差。所以仓库只保存来源记录
（``resources/bin/FFMPEG_BUILD.txt``），二进制由本脚本按需拉取。

用法::

    .venv\\Scripts\\python.exe tools\\fetch_ffmpeg.py
    .venv\\Scripts\\python.exe tools\\fetch_ffmpeg.py --url <自定义下载地址>
    .venv\\Scripts\\python.exe tools\\fetch_ffmpeg.py --force   # 已存在也重新下载

下载后会自动做能力校验（libvpx-vp9 编解码器 + palettegen/paletteuse），
不满足就直接报错，避免装了个"能跑但转不出透明 GIF"的版本。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TARGET = PROJECT_ROOT / "resources" / "bin" / "ffmpeg.exe"

#: 默认下载地址（gyan.dev essentials 构建，已验证含 libvpx-vp9）
DEFAULT_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _human(size: float) -> str:
    if size < 1024:
        return f"{size:.0f}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / 1024 / 1024:.1f}MB"


def _download(url: str, dest: Path) -> None:
    """带进度显示的下载（跟随系统代理；http_proxy 环境变量同样生效）。"""
    print(f"正在下载 {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "tg2qq-fetch-ffmpeg"})
    with urllib.request.urlopen(request, timeout=60) as response:
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with dest.open("wb") as handle:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                handle.write(chunk)
                done += len(chunk)
                if total:
                    percent = done * 100 // total
                    sys.stdout.write(f"\r  {_human(done)} / {_human(total)}  ({percent}%)")
                    sys.stdout.flush()
    sys.stdout.write("\n")


def _extract(archive: Path, workdir: Path) -> Path:
    """从压缩包里找出 ``ffmpeg.exe``（不同构建的目录层级不一样）。"""
    with zipfile.ZipFile(archive) as bundle:
        candidates = [n for n in bundle.namelist() if n.lower().endswith("bin/ffmpeg.exe")]
        if not candidates:
            raise SystemExit("压缩包里找不到 bin/ffmpeg.exe，请换一个下载地址")
        member = candidates[0]
        bundle.extract(member, workdir)
        return workdir / member


def _probe(exe: Path) -> tuple[bool, str]:
    """校验 libvpx-vp9 编解码器与调色板滤镜是否齐全。"""
    def run(*args: str) -> str:
        completed = subprocess.run(
            [str(exe), "-hide_banner", *args],
            capture_output=True, timeout=60, creationflags=_CREATE_NO_WINDOW,
        )
        return ((completed.stdout or b"") + (completed.stderr or b"")).decode("utf-8", "replace")

    version = run("-version").splitlines()[0] if run("-version") else "未知版本"
    encoders = run("-encoders")
    decoders = run("-decoders")
    filters = run("-filters")
    has_enc = "libvpx-vp9" in encoders
    has_dec = ("libvpx-vp9" in decoders) or ("libvpx_vp9" in decoders)
    has_pal = ("palettegen" in filters) and ("paletteuse" in filters)
    ok = has_enc and has_dec and has_pal
    detail = f"{version}\n  libvpx-vp9 编码器={has_enc} 解码器={has_dec} palettegen/paletteuse={has_pal}"
    return ok, detail


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载 ffmpeg.exe 到 resources/bin/")
    parser.add_argument("--url", default=DEFAULT_URL, help="下载地址（默认 gyan.dev essentials）")
    parser.add_argument("--force", action="store_true", help="已存在也重新下载")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass

    if TARGET.is_file() and not args.force:
        ok, detail = _probe(TARGET)
        print(f"已存在：{TARGET}（{_human(TARGET.stat().st_size)}）")
        print(f"能力校验：{'通过' if ok else '不通过'}\n  {detail}")
        print("加 --force 可重新下载")
        return 0 if ok else 1

    TARGET.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        archive = workdir / "ffmpeg.zip"
        _download(args.url, archive)
        print("正在解压…")
        extracted = _extract(archive, workdir)
        shutil.move(str(extracted), str(TARGET))

    ok, detail = _probe(TARGET)
    print(f"已安装：{TARGET}（{_human(TARGET.stat().st_size)}）")
    print(f"能力校验：{'通过' if ok else '不通过'}\n  {detail}")
    if not ok:
        print("⚠ 该构建缺少 libvpx-vp9 或调色板滤镜，视频/矢量贴纸无法转码。", file=sys.stderr)
        return 1
    print("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
