"""阶段 2 验收脚本：下载 → 三格式转码 → 缩略图 → 本地库索引。

用法::

    # 1) 环境体检（ffmpeg / rlottie / Token / 代理 / 目录）
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py doctor

    # 2) 造素材并跑通三格式转码（**不需要 Token**，可离线验证）
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py demo

    # 3) 真实贴纸包导入（需要 Bot Token）
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py set-token 123456:AAH...
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py import https://t.me/addstickers/CatPack

    # 4) 查看本地库
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py list
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py search 😂
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py inspect CatPack
    .venv\\Scripts\\python.exe tools\\stage2_cli_test.py verify CatPack
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PIL import Image  # noqa: E402

from src import config as app_config  # noqa: E402
from src.core import converter  # noqa: E402
from src.core.converter import ConversionSettings  # noqa: E402
from src.core.tg_downloader import (  # noqa: E402
    InvalidPackLinkError,
    InvalidTokenError,
    NetworkError,
    PackNotFoundError,
    ProxyError,
    TgError,
    parse_pack_name,
    resolve_proxy,
)
from src.models import AppConfig, StickerItem, StickerPack  # noqa: E402
from src.storage.library import (  # noqa: E402
    PackStore,
    push_recent_item,
    recent_items,
    sanitize_pack_name,
)

PASS_MARK = "[PASS]"
FAIL_MARK = "[FAIL]"
SKIP_MARK = "[SKIP]"
INFO_MARK = "  ·   "

#: demo 模式生成的套图名（会写进 data/packs/，供阶段 3 的 UI 直接有内容可渲染）
DEMO_PACK_NAME = "tg2qq_demo"

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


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


# --------------------------------------------------------------------------- #
# 素材生成（webp / webm / tgs）
# --------------------------------------------------------------------------- #


def make_webp_sticker(dest: Path, *, size: int = 512, hue: int = 0) -> None:
    """静态透明 webp：一个带渐变色的圆环（外部全透明）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pixels = image.load()
    center = size // 2
    outer = int(size * 0.42)
    inner = int(size * 0.24)
    for y in range(size):
        for x in range(size):
            dx, dy = x - center, y - center
            distance = (dx * dx + dy * dy) ** 0.5
            if inner <= distance <= outer:
                # 简单色相旋转，让不同贴纸有区分度
                red = (hue * 3) % 256
                green = (x * 255) // size
                blue = (y * 255) // size
                pixels[x, y] = (red, green, blue, 255)
    image.save(dest, format="WEBP", lossless=True)
    image.close()


def make_webm_sticker(dest: Path, *, ffmpeg: Path, width: int = 512, height: int = 512, seconds: float = 1.0) -> None:
    """透明 VP9 webm：透明画布上一个横向移动的方块。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    box = max(96, width // 3)
    args = [
        str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=black@0.0:s={width}x{height}:r=20:d={seconds},format=yuva420p",
        "-f", "lavfi", "-i", f"color=c=red@1.0:s={box}x{box}:r=20:d={seconds},format=rgba",
        "-filter_complex",
        f"[0][1]overlay=x='(W-w)*t':y=(H-h)/2:format=auto:shortest=1,format=yuva420p",
        "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
        "-auto-alt-ref", "0", "-b:v", "0", "-crf", "30",
        str(dest),
    ]
    completed = subprocess.run(args, capture_output=True, creationflags=_CREATE_NO_WINDOW)
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or b"").decode("utf-8", "replace")[-500:])


def make_tgs_sticker(dest: Path, *, size: int = 512, hue: float = 0.1) -> None:
    """动态矢量 tgs：把一段最小 Lottie JSON gzip 压缩成 ``.tgs``。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    lottie = {
        "v": "5.5.0", "fr": 30, "ip": 0, "op": 60, "w": size, "h": size,
        "nm": "tg2qq-demo", "ddd": 0, "assets": [], "layers": [
            {
                "ddd": 0, "ind": 1, "ty": 4, "nm": "circle", "sr": 1,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": 0},
                    "p": {"a": 1, "k": [
                        {"t": 0, "s": [size * 0.25, size * 0.5, 0], "e": [size * 0.75, size * 0.5, 0],
                         "i": {"x": 0.4, "y": 1}, "o": {"x": 0.6, "y": 0}},
                        {"t": 60, "s": [size * 0.75, size * 0.5, 0]},
                    ]},
                    "a": {"a": 0, "k": [0, 0, 0]},
                    "s": {"a": 0, "k": [100, 100, 100]},
                },
                "ao": 0,
                "shapes": [{
                    "ty": "gr", "nm": "g", "it": [
                        {"ty": "el", "p": {"a": 0, "k": [0, 0]},
                         "s": {"a": 0, "k": [size * 0.35, size * 0.35]}, "nm": "e"},
                        {"ty": "fl", "c": {"a": 0, "k": [hue, 0.8, 0.3, 1]}, "o": {"a": 0, "k": 100},
                         "r": 1, "nm": "f"},
                        {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]},
                         "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}},
                    ],
                }],
                "ip": 0, "op": 60, "st": 0, "bm": 0,
            }
        ],
    }
    dest.write_bytes(gzip.compress(json.dumps(lottie, separators=(",", ":")).encode("utf-8")))


# --------------------------------------------------------------------------- #
# 成品校验
# --------------------------------------------------------------------------- #


def _inspect_media(path: Path) -> dict[str, object]:
    """读取成品的关键指标（尺寸 / 帧数 / 播放时长 / 透明像素比例）。"""
    info: dict[str, object] = {"exists": path.is_file(), "size": 0, "width": 0, "height": 0,
                               "frames": 0, "duration_ms": 0, "transparent_pct": 0.0, "alpha_min": -1}
    if not path.is_file():
        return info
    info["size"] = path.stat().st_size
    with Image.open(path) as image:
        frames = int(getattr(image, "n_frames", 1) or 1)
        durations = []
        for index in range(frames):
            image.seek(index)
            durations.append(int(image.info.get("duration", 0) or 0))
        image.seek(0)
        rgba = image.convert("RGBA")
        try:
            width, height = rgba.size
            alpha = rgba.getchannel("A")
            lowest, _highest = alpha.getextrema()
            histogram = alpha.histogram()
            info.update(
                width=width, height=height, frames=frames,
                duration_ms=sum(durations),
                transparent_pct=histogram[0] * 100.0 / float(width * height),
                alpha_min=lowest,
            )
        finally:
            rgba.close()
    return info


def verify_pack(store: PackStore, pack: StickerPack, settings: ConversionSettings) -> tuple[int, int, int]:
    """逐个校验套图成品与缩略图，返回 ``(通过数, 失败数, 源本就不透明的数量)``。

    关于透明通道的判据：**不能**简单要求"成品必须有透明像素"。真实 Telegram
    贴纸包里大量视频贴纸的容器虽然是 ``yuva420p``，但 alpha 值全是 255
    （典型的 GIF 转制包，背景本就不透明）。所以我们只把这些标为"源不透明"，
    真正的 alpha 丢失由 ``converter`` 在转码时用源文件直接判定并抛错，
    比事后猜测准确得多。
    """
    passed = failed = opaque_count = 0
    for item in pack.items:
        media = store.media_path(pack, item)
        thumb = store.thumb_path(pack, item)
        problems = []
        info: dict[str, object] = {}
        if media is None:
            problems.append("成品缺失")
        else:
            info = _inspect_media(media)
            if max(int(info["width"]), int(info["height"])) > settings.max_sticker_size_px:
                problems.append(f"超出最大边长 {settings.max_sticker_size_px}px")
            if item.is_animated and int(info["frames"]) < 2:
                problems.append("标记为动图但只有 1 帧")
            # 时长/帧数硬上限：防止没有时长头的 webm 产出上百秒的巨型 GIF
            if int(info["duration_ms"]) > settings.max_gif_seconds * 1000 + 250:
                problems.append(f"时长 {info['duration_ms']}ms 超出上限 {settings.max_gif_seconds:g}s")
            if int(info["frames"]) > settings.max_gif_frames + 5:
                problems.append(f"帧数 {info['frames']} 超出上限 {settings.max_gif_frames}")
        if thumb is None:
            problems.append("缩略图缺失")
        else:
            with Image.open(thumb) as tim:
                if max(tim.size) > converter.THUMB_SIZE:
                    problems.append(f"缩略图超出 {converter.THUMB_SIZE}px")
                thumb_mode = tim.mode
            if thumb_mode != "RGBA":
                problems.append(f"缩略图不是 RGBA({thumb_mode})")

        if problems:
            failed += 1
            _say(f"   {FAIL_MARK} #{item.index:03d} {item.source_format:4s} "
                 f"{Path(item.media_file).name:12s} -> {'；'.join(problems)}")
        else:
            passed += 1
            transparent_pct = float(info.get("transparent_pct", 0.0))
            if transparent_pct <= 0.0:
                opaque_count += 1
                alpha_note = "不透明(源本就不透明)"
            else:
                alpha_note = f"{transparent_pct:.0f}%透明"
            detail = (f"{info['width']}x{info['height']}, {info['frames']}帧, "
                      f"{info['duration_ms']}ms, {alpha_note}, {_human_bytes(int(info['size']))}")
            _say(f"   {PASS_MARK} #{item.index:03d} {item.source_format:4s} "
                 f"{Path(item.media_file).name:12s} -> {detail}")
    return passed, failed, opaque_count


# --------------------------------------------------------------------------- #
# 命令：doctor
# --------------------------------------------------------------------------- #


def cmd_doctor(_args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 阶段 2 环境体检")
    _section("路径 / 便携模式")
    for key, value in app_config.describe_paths().items():
        _say(f"{INFO_MARK}{key:12s} = {value}")

    _section("Python / 依赖")
    _say(f"{INFO_MARK}Python {sys.version.split()[0]} ({'x64' if sys.maxsize > 2**32 else 'x86'})")
    for module_name, label in (("httpx", "网络请求"), ("PIL", "静态图处理"), ("rlottie_python", "矢量贴纸解码")):
        try:
            module = __import__(module_name)
            _say(f"{INFO_MARK}{module_name:16s} 可用（{label}）  {getattr(module, '__version__', '')}")
        except Exception as exc:
            _say(f"{FAIL_MARK} {module_name:16s} 不可用（{label}）：{exc}")

    _section("ffmpeg（转码核心）")
    try:
        info = converter.check_ffmpeg(refresh=True)
        _say(f"{INFO_MARK}路径：{info.path}")
        _say(f"{INFO_MARK}版本：{info.version}")
        _say(f"{INFO_MARK}libvpx-vp9 编码器={info.has_vp9_encoder} 解码器={info.has_vp9_decoder} "
             f"调色板滤镜={info.has_palettegen}")
        _say(f"{PASS_MARK if info.ok else FAIL_MARK} {info.summary()}")
    except Exception as exc:
        _say(f"{FAIL_MARK} ffmpeg 检测失败：{exc}")

    _section("Telegram 配置")
    config = app_config.load_config()
    if config.has_token:
        _say(f"{PASS_MARK} 已配置 Bot Token：{config.masked_token()}")
    else:
        _say(f"{SKIP_MARK} 尚未配置 Bot Token（demo 模式无需 Token；真实导入需要）")
    proxy = resolve_proxy(config)
    _say(f"{INFO_MARK}代理模式={config.proxy_mode} 解析结果={proxy.url or '直连'}")
    try:
        import urllib.request
        raw_proxies = urllib.request.getproxies()
        junk = [key for key in raw_proxies if key not in ("http", "https", "socks5", "all", "no")]
        if junk:
            _say(f"{INFO_MARK}系统代理档含非代理键 {junk}（已被过滤，不影响使用）")
    except Exception:
        pass

    _section("本地贴纸库")
    store = PackStore()
    stats = store.stats()
    _say(f"{INFO_MARK}套图 {stats['packs']} 个，贴纸 {stats['stickers']} 张，"
         f"占用 {_human_bytes(stats['bytes'])}")
    for pack in store.list_packs():
        _say(f"        - {pack.name:24s} {pack.sticker_count:3d} 张  {pack.title}")

    _section("转码参数")
    settings = ConversionSettings.from_config(config)
    _say(f"{INFO_MARK}最长边 ≤ {settings.max_sticker_size_px}px，"
         f"GIF {settings.gif_fps}fps，体积上限 {settings.max_gif_size_mb}MB，"
         f"缩略图 {converter.THUMB_SIZE}px")
    return 0


# --------------------------------------------------------------------------- #
# 命令：demo（无 Token 验证三格式转码）
# --------------------------------------------------------------------------- #


def cmd_demo(args: argparse.Namespace) -> int:
    _say("TG2QQ 贴纸面板 — 阶段 2 转码管线自检（无需 Token）")
    config = app_config.load_config()
    settings = ConversionSettings.from_config(config)
    store = PackStore()

    try:
        info = converter.check_ffmpeg()
    except Exception as exc:
        _say(f"{FAIL_MARK} {exc}")
        return 1
    _say(f"{INFO_MARK}ffmpeg 就绪：{info.version}")
    _say(f"{INFO_MARK}参数：最长边≤{settings.max_sticker_size_px}px，{settings.gif_fps}fps，"
         f"体积≤{settings.max_gif_size_mb}MB")

    work = Path(os.environ.get("TEMP", str(PROJECT_ROOT))) / "tg2qq_stage2_demo"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)

    _section("1. 生成三种格式的测试素材")
    fixtures: list[tuple[Path, str]] = []
    try:
        for index in range(1, 3):
            path = work / f"{index:03d}.webp"
            make_webp_sticker(path, hue=index * 40)
            fixtures.append((path, "webp"))
            _say(f"{PASS_MARK} {path.name:12s} {_human_bytes(path.stat().st_size)}")

            path = work / f"{index:03d}.webm"
            make_webm_sticker(path, ffmpeg=info.path)
            fixtures.append((path, "webm"))
            _say(f"{PASS_MARK} {path.name:12s} {_human_bytes(path.stat().st_size)}")

            path = work / f"{index:03d}.tgs"
            make_tgs_sticker(path, hue=0.1 * index)
            fixtures.append((path, "tgs"))
            _say(f"{PASS_MARK} {path.name:12s} {_human_bytes(path.stat().st_size)}")
    except Exception as exc:
        _say(f"{FAIL_MARK} 素材生成失败：{type(exc).__name__}: {exc}")
        return 1

    _section("2. 逐张转码（webp→png / webm→gif / tgs→gif）")
    # 直接转码进本地库目录，成品才会被 PackStore.media_path 找到（与真实导入路径一致）
    demo_pack_dir = store.pack_dir(DEMO_PACK_NAME)
    if demo_pack_dir.exists():
        shutil.rmtree(demo_pack_dir, ignore_errors=True)
    demo_pack_dir.mkdir(parents=True, exist_ok=True)
    pack = StickerPack(name=DEMO_PACK_NAME, title="TG2QQ 自检演示套图", sticker_type="regular")
    failures = 0
    for position, (source, source_format) in enumerate(fixtures, start=1):
        started = time.perf_counter()
        try:
            outcome = converter.convert_sticker(source, demo_pack_dir, position, source_format, settings)  # type: ignore[arg-type]
        except converter.ConversionError as exc:
            failures += 1
            _say(f"{FAIL_MARK} #{position:03d} {source_format:4s} -> {exc.message}")
            continue
        elapsed = (time.perf_counter() - started) * 1000
        pack.items.append(StickerItem(
            index=position,
            file_unique_id=f"demo_{source_format}_{position:03d}",
            emoji="🙂" if source_format == "webp" else ("🎬" if source_format == "webm" else "✨"),
            source_format=source_format,  # type: ignore[arg-type]
            media_file=outcome.media_file,
            thumb_file=outcome.thumb_file,
            is_animated=outcome.is_animated,
        ))
        _say(f"{PASS_MARK} #{position:03d} {source_format:4s} -> {outcome.media_file:14s} "
             f"{outcome.width}x{outcome.height} {outcome.frames}帧 "
             f"{_human_bytes(outcome.size_bytes)} {elapsed:.0f}ms"
             f"{'（已降档压缩）' if outcome.recompressed else ''}")

    if failures:
        _say(f"{FAIL_MARK} 有 {failures} 张转码失败")
        return 1

    _section("3. 成品校验（透明通道 / 尺寸 / 帧数）")
    pack.touch()
    store.save_pack(pack)
    passed, failed, opaque = verify_pack(store, pack, settings)
    _say(f"{INFO_MARK}通过 {passed} 项，失败 {failed} 项，其中 {opaque} 张源贴纸本就不透明")
    if failed:
        return 1

    _section("4. 本地库与搜索")
    _say(f"{INFO_MARK}已写入 {store.pack_dir(DEMO_PACK_NAME)}")
    _say(f"{INFO_MARK}list_packs 共 {len(store.list_packs())} 个套图")
    hits = store.search("🎬")
    _say(f"{INFO_MARK}search('🎬') 命中 {len(hits)} 张")
    if hits:
        push_recent_item(store, hits[0][0], hits[0][1])
        recents = recent_items(store)
        _say(f"{INFO_MARK}最近使用已记录 {len(recents)} 条（首条={recents[0][1].emoji if recents else '无'}）")

    _section("5. 并发批量转码（convert_many）")
    batch = [(source, 100 + index, fmt) for index, (source, fmt) in enumerate(fixtures)]
    ticked: list[str] = []
    started = time.perf_counter()
    outcomes = converter.convert_many(batch, work / "batch", settings,
                                      progress=lambda done, total, msg: ticked.append(msg))
    elapsed = (time.perf_counter() - started) * 1000
    ok_count = sum(1 for _index, outcome, _error in outcomes if outcome is not None)
    _say(f"{INFO_MARK}{ok_count}/{len(batch)} 张完成，总耗时 {elapsed:.0f}ms，进度回调 {len(ticked)} 次")
    if ok_count != len(batch):
        _say(f"{FAIL_MARK} 并发转码有失败")
        return 1

    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
        _say(f"{INFO_MARK}已清理临时目录 {work}")
    else:
        _say(f"{INFO_MARK}已保留临时目录 {work}")

    _say()
    _say(f"三格式转码管线全部通过。演示套图已写入本地库（{DEMO_PACK_NAME}），"
         f"阶段 3 的界面可以直接用它渲染。")
    return 0


# --------------------------------------------------------------------------- #
# 命令：set-token / import / list / search / inspect / verify / delete
# --------------------------------------------------------------------------- #


def cmd_set_token(args: argparse.Namespace) -> int:
    config = app_config.load_config()
    token = (args.token or "").strip()
    if not token:
        _say(f"{FAIL_MARK} Token 不能为空")
        return 1
    # Bot Token 形如 123456789:AAH...（数字:字母数字串）
    if ":" not in token or not token.split(":", 1)[0].isdigit():
        _say(f"{FAIL_MARK} Token 格式不对，应形如 123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxx")
        return 1
    config.bot_token = token
    path = app_config.save_config(config)
    _say(f"{PASS_MARK} 已保存到 {path}（{config.masked_token()}）")
    _say(f"{INFO_MARK}正在测试连接…")
    return _test_connection(config)


def _test_connection(config: AppConfig) -> int:
    from src.core.tg_downloader import TgDownloader

    try:
        result = TgDownloader(config).test_connection()
    except TgError as exc:
        _say(f"{FAIL_MARK} 连接失败：{exc.message}")
        return 1
    _say(f"{PASS_MARK} 连接成功：@{result.get('username')}（id={result.get('id')}）")
    return 0


def cmd_import(args: argparse.Namespace) -> int:
    from src.core.pipeline import ImportPipeline

    config = app_config.load_config()
    if args.token:
        config.bot_token = args.token.strip()
    if not config.has_token:
        _say(f"{FAIL_MARK} 尚未配置 Bot Token，请先运行：stage2_cli_test.py set-token <TOKEN>")
        _say(f"{INFO_MARK}没有 Token 也可以先跑 demo 验证转码管线")
        return 1

    store = PackStore()
    pipeline = ImportPipeline(config, store=store, keep_raw=args.keep_raw)
    exit_code = 0

    for link in args.links:
        _say()
        _section(f"导入：{link}")
        try:
            name = parse_pack_name(link)
        except InvalidPackLinkError as exc:
            _say(f"{FAIL_MARK} {exc.message}")
            exit_code = 1
            continue
        _say(f"{INFO_MARK}套图短名：{name}")

        last_line = [""]

        def _progress(stage: str, done: int, total: int, message: str) -> None:
            # 用 \r 原地刷新，避免刷屏
            line = f"\r{INFO_MARK}[{stage:8s}] {done:3d}/{total:<3d} {message[:70]:<70s}"
            sys.stdout.write(line)
            sys.stdout.flush()
            last_line[0] = line

        try:
            result = pipeline.import_pack(link, progress=_progress)
        except InvalidTokenError as exc:
            _say(f"\r{FAIL_MARK} Token 无效：{exc.message}")
            exit_code = 1
            continue
        except PackNotFoundError as exc:
            _say(f"\r{FAIL_MARK} 贴纸包不存在：{exc.message}")
            exit_code = 1
            continue
        except ProxyError as exc:
            _say(f"\r{FAIL_MARK} 代理异常：{exc.message}")
            exit_code = 1
            continue
        except NetworkError as exc:
            _say(f"\r{FAIL_MARK} 网络异常：{exc.message}")
            exit_code = 1
            continue
        except TgError as exc:
            _say(f"\r{FAIL_MARK} Telegram 接口错误：{exc.message}")
            exit_code = 1
            continue
        except converter.ConversionError as exc:
            _say(f"\r{FAIL_MARK} 转码环境错误：{exc.message}")
            exit_code = 1
            continue

        _say()
        _say(f"{PASS_MARK} {result.summary()}")
        if result.failed:
            _say(f"{INFO_MARK}失败明细（前 10 条）：")
            for failure in result.failed[:10]:
                _say(f"        - {failure.file_unique_id}: {failure.reason}")

        _section("成品校验")
        passed, failed, opaque = verify_pack(store, result.pack, pipeline.settings)
        _say(f"{INFO_MARK}通过 {passed} 项，失败 {failed} 项，其中 {opaque} 张源贴纸本就不透明")
        if failed:
            exit_code = 1

    return exit_code


def cmd_list(_args: argparse.Namespace) -> int:
    store = PackStore()
    packs = store.list_packs()
    if not packs:
        _say("本地还没有导入任何贴纸包。")
        _say(f"{INFO_MARK}没有 Token 时可以先运行 demo 生成演示套图")
        return 0
    _section(f"本地贴纸库（{len(packs)} 个套图，共 {sum(p.sticker_count for p in packs)} 张）")
    for pack in packs:
        usage = store.disk_usage(pack.name)
        _say(f"{pack.name:26s} {pack.sticker_count:3d}张 "
             f"(动图 {pack.animated_count:3d}) {_human_bytes(usage):>8s}  {pack.title}")
    _section("最近使用")
    recents = recent_items(store)
    if not recents:
        _say(f"{INFO_MARK}（无记录）")
    for pack, item in recents[:10]:
        _say(f"{INFO_MARK}{pack.title or pack.name} / #{item.index:03d} {item.emoji}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    store = PackStore()
    hits = store.search(args.query)
    _say(f"搜索 {args.query!r} 命中 {len(hits)} 张")
    for pack, item in hits[:40]:
        _say(f"   {pack.name:20s} #{item.index:03d} {item.emoji:2s} {Path(item.media_file).name}")
    if len(hits) > 40:
        _say(f"   … 其余 {len(hits) - 40} 条省略")
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    store = PackStore()
    pack = store.load_pack(args.pack)
    if pack is None:
        _say(f"{FAIL_MARK} 本地没有套图：{args.pack}")
        return 1
    _section(f"meta.json：{store.pack_dir(pack.name) / 'meta.json'}")
    config = app_config.load_config()
    settings = ConversionSettings.from_config(config)
    payload = {
        "name": pack.name,
        "title": pack.title,
        "sticker_type": pack.sticker_type,
        "updated_at": pack.updated_at,
        "items": [item.to_dict() for item in pack.items[:3]],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if len(pack.items) > 3:
        text = text.replace(f'"items": [', f'"items": [  ... 共 {len(pack.items)} 项，此处只显示前 3 项', 1)
    _say(text)
    _section("成品校验")
    passed, failed, opaque = verify_pack(store, pack, settings)
    _say(f"{INFO_MARK}通过 {passed} 项，失败 {failed} 项，其中 {opaque} 张源贴纸本就不透明")
    return 0 if failed == 0 else 1


def cmd_verify(args: argparse.Namespace) -> int:
    store = PackStore()
    pack = store.load_pack(args.pack)
    if pack is None:
        _say(f"{FAIL_MARK} 本地没有套图：{args.pack}")
        return 1
    config = app_config.load_config()
    settings = ConversionSettings.from_config(config)
    _section(f"校验套图 {pack.name}（{pack.sticker_count} 张）")
    passed, failed, opaque = verify_pack(store, pack, settings)
    _say(f"{INFO_MARK}通过 {passed} 项，失败 {failed} 项，其中 {opaque} 张源贴纸本就不透明")
    return 0 if failed == 0 else 1


def cmd_delete(args: argparse.Namespace) -> int:
    store = PackStore()
    if not store.exists(args.pack):
        _say(f"{FAIL_MARK} 本地没有套图：{args.pack}")
        return 1
    if not args.yes:
        _say(f"{INFO_MARK}将删除 {store.pack_dir(args.pack)}，加 --yes 确认执行")
        return 1
    ok = store.delete_pack(args.pack)
    _say(f"{PASS_MARK if ok else FAIL_MARK} {'已删除' if ok else '删除失败'}：{args.pack}")
    return 0 if ok else 1


def cmd_parse_link(args: argparse.Namespace) -> int:
    for text in args.inputs:
        try:
            _say(f"{PASS_MARK} {text!r} -> {parse_pack_name(text)!r}")
        except InvalidPackLinkError as exc:
            _say(f"{FAIL_MARK} {text!r} -> {exc.message}")
    return 0


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TG2QQ 贴纸面板 阶段 2 验证脚本（下载 + 三格式转码 + 本地库）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    doctor = sub.add_parser("doctor", help="环境体检")
    doctor.set_defaults(func=cmd_doctor)

    demo = sub.add_parser("demo", help="无 Token 跑通三格式转码并写入演示套图")
    demo.add_argument("--keep", action="store_true", help="保留临时素材目录")
    demo.set_defaults(func=cmd_demo)

    set_token = sub.add_parser("set-token", help="保存 Bot Token 并测试连接")
    set_token.add_argument("token", help="BotFather 给的 Token")
    set_token.set_defaults(func=cmd_set_token)

    import_cmd = sub.add_parser("import", help="导入/更新贴纸包（需要 Token）")
    import_cmd.add_argument("links", nargs="+", help="t.me/addstickers 链接或短名，可多个")
    import_cmd.add_argument("--token", help="本次使用的 Token（不写入配置）")
    import_cmd.add_argument("--keep-raw", action="store_true", help="保留 raw/ 原文件不清理")
    import_cmd.set_defaults(func=cmd_import)

    list_cmd = sub.add_parser("list", help="查看本地贴纸库")
    list_cmd.set_defaults(func=cmd_list)

    search = sub.add_parser("search", help="按 emoji/标题/备注搜索")
    search.add_argument("query", help="搜索词")
    search.set_defaults(func=cmd_search)

    inspect = sub.add_parser("inspect", help="查看套图 meta.json 并校验成品")
    inspect.add_argument("pack", help="套图短名")
    inspect.set_defaults(func=cmd_inspect)

    verify = sub.add_parser("verify", help="校验套图成品（透明/尺寸/帧数）")
    verify.add_argument("pack", help="套图短名")
    verify.set_defaults(func=cmd_verify)

    delete = sub.add_parser("delete", help="删除本地套图")
    delete.add_argument("pack", help="套图短名")
    delete.add_argument("--yes", action="store_true", help="确认删除")
    delete.set_defaults(func=cmd_delete)

    parse_link = sub.add_parser("parse-link", help="测试链接解析")
    parse_link.add_argument("inputs", nargs="+")
    parse_link.set_defaults(func=cmd_parse_link)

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
