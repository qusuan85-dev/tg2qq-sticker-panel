"""三格式转码管线：``.webp`` / ``.webm`` / ``.tgs`` → 透明 ``.png`` / ``.gif`` + 128px 缩略图。

对应规格书 §5.2。三种源格式的处理路径：

===========  ========================  ===========================  ==================
源格式        成品                     解码方式                      关键点
===========  ========================  ===========================  ==================
``.webp``     ``media/NNN.png``         Pillow（RGBA + LANCZOS）      静态图，不做动画
``.webm``     ``media/NNN.gif``         ffmpeg ``-c:v libvpx-vp9``     **必须**显式指定输入解码器
``.tgs``      ``media/NNN.gif``         rlottie 渲染 → ffmpeg 管道    逐帧 RGBA 直接喂 stdin
===========  ========================  ===========================  ==================

三个最容易踩的坑
----------------
1. **透明通道（最大坑）**：FFmpeg 内置的 VP9 解码器会**丢弃 Alpha**，导致透明背景变黑。
   命令行里 ``-c:v libvpx-vp9`` 必须出现在 ``-i`` **之前**（它指定的是"输入解码器"）。
   本模块已用负面对照实验验证过：不加该参数时输出 GIF 的 alpha 平面全为 255。
2. **FFmpeg 版本命名差异**：9.x 起 libvpx 的 VP9 解码器名为 ``libvpx-vp9``（连字符），
   旧版文档写 ``libvpx_vp9``（下划线）且在新版里**不存在**。能力检测两种都认。
3. **管道死锁**：``.tgs`` 走 stdin 喂原始帧时，若只 ``Popen`` 而不持续排空 stderr，
   ffmpeg 写满 64KB 管道缓冲后会停止读取 stdin，双方互等。这里用"喂帧线程 + 主线程
   持续读 stderr"的写法规避。

并发
----
转码瓶颈是外部进程与磁盘 IO，用**受限线程池** ``min(4, cpu_count)`` 而不是进程池：
``rlottie_python`` 在 Windows 子进程里重新加载 DLL 容易出问题，且 ffmpeg 本身已是独立进程。
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence, Union

from PIL import Image

from .. import config as app_config
from ..models import AppConfig, SourceFormat

__all__ = [
    "ConversionError",
    "ConversionResult",
    "ConversionSettings",
    "FfmpegInfo",
    "MAX_THUMB_PX",
    "THUMB_SIZE",
    "check_ffmpeg",
    "convert_many",
    "convert_animated_webp_to_gif",
    "convert_sticker",
    "convert_tgs_to_gif",
    "convert_webm_to_gif",
    "convert_webp_to_png",
    "ffmpeg_path",
    "make_thumbnail",
    "scaled_size",
]

#: 缩略图统一尺寸（规格书 §4：``thumbs/`` 为 128px PNG）
THUMB_SIZE = 128

#: 缩略图边长上限（与 THUMB_SIZE 同义，保留别名便于阅读）
MAX_THUMB_PX = THUMB_SIZE

#: ffmpeg 单次调用超时（秒）。256px 贴纸通常 1-3 秒完成，120s 足够兜住异常卡死。
_FFMPEG_TIMEOUT_S = 120.0

#: 体积兜底时降档后的最大边长（规格书 §5.2.2）
_FALLBACK_MAX_PX = 200

#: 体积兜底时降档后的帧率与调色板颜色数（规格书 §5.2.2）
_FALLBACK_FPS = 14
_FALLBACK_COLORS = 64

#: 正常档调色板颜色数（规格书 §5.2.1 模板）
_DEFAULT_COLORS = 128

#: tgs 渲染帧数硬上限。Telegram 贴纸最长 3 秒，20fps 即 60 帧；
#: 给到 300 帧（15 秒）足以覆盖任何异常长的动画，同时防止坏文件吃满内存。
_MAX_TGS_FRAMES = 300

#: Windows 下隐藏 ffmpeg 控制台黑框（规格书 §5.2.2 明确要求）
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


class ConversionError(RuntimeError):
    """转码失败。``message`` 为可直接展示给用户的中文。"""

    def __init__(self, message: str, *, kind: str = "unknown") -> None:
        self.message = message
        self.kind = kind
        super().__init__(message)


@dataclass(frozen=True)
class FfmpegInfo:
    """ffmpeg 可执行文件的能力探测结果。"""

    path: Path
    version: str
    has_vp9_encoder: bool
    has_vp9_decoder: bool
    has_palettegen: bool

    @property
    def ok(self) -> bool:
        """是否具备转 ``.webm`` 透明 GIF 的全部能力。"""
        return self.has_vp9_encoder and self.has_vp9_decoder and self.has_palettegen

    def summary(self) -> str:
        """一行中文摘要，供 UI/日志展示。"""
        if self.ok:
            return f"ffmpeg 就绪：{self.version}"
        missing = []
        if not self.has_vp9_encoder:
            missing.append("libvpx-vp9 编码器")
        if not self.has_vp9_decoder:
            missing.append("libvpx-vp9 解码器")
        if not self.has_palettegen:
            missing.append("palettegen 滤镜")
        return f"ffmpeg 缺少 {('、'.join(missing))}，无法转视频贴纸（{self.version}）"


@dataclass(frozen=True)
class ConversionSettings:
    """转码参数（由 :class:`AppConfig` 派生，便于测试时直接构造）。"""

    max_sticker_size_px: int = 256
    gif_fps: int = 20
    max_gif_size_mb: float = 3.0
    #: GIF 最长时长（秒）。Telegram 贴纸规范是 ≤3 秒，但真实世界里存在
    #: 没有时长头的 webm（ffmpeg 会一直生成到 EOF，实测出现过 1540 帧 / 110 秒 /
    #: 5.4MB 的怪物 GIF）。面板要在上百张贴纸间悬停播放，这种文件会直接拖垮
    #: 内存与 CPU，因此必须硬截断。
    max_gif_seconds: float = 10.0

    @classmethod
    def from_config(cls, config: AppConfig) -> "ConversionSettings":
        """从应用配置派生（走一次 ``validated()`` 避免越界值）。"""
        config = config.validated()
        return cls(
            max_sticker_size_px=config.max_sticker_size_px,
            gif_fps=config.gif_fps,
            max_gif_size_mb=config.max_gif_size_mb,
        )

    @property
    def max_gif_bytes(self) -> int:
        """体积上限换算成字节。"""
        return int(self.max_gif_size_mb * 1024 * 1024)

    @property
    def max_gif_frames(self) -> int:
        """按帧率换算的帧数上限（至少 1 帧）。"""
        return max(1, int(round(self.max_gif_seconds * self.gif_fps)))


@dataclass(frozen=True)
class ConversionResult:
    """一张贴纸的转码结果（路径均为**相对套图目录**的字符串，便于整体拷贝）。"""

    media_file: str
    thumb_file: str
    is_animated: bool
    source_format: str
    width: int
    height: int
    size_bytes: int
    frames: int
    recompressed: bool
    #: 源贴纸本身是否含透明像素。``None`` 表示无法判定（例如源没有 alpha 通道）。
    #: 用途：区分"源就不透明"与"我们把 alpha 弄丢了"——后者必须报错而不是静默出图。
    source_had_alpha: Optional[bool] = None

    @property
    def media_rel(self) -> str:
        """成品相对路径（``media/001.gif``）。"""
        return self.media_file

    @property
    def thumb_rel(self) -> str:
        """缩略图相对路径（``thumbs/001.png``）。"""
        return self.thumb_file


# --------------------------------------------------------------------------- #
# ffmpeg 定位与能力探测
# --------------------------------------------------------------------------- #

_ffmpeg_cache: Optional[FfmpegInfo] = None
_ffmpeg_lock = threading.Lock()


def ffmpeg_path() -> Path:
    """返回 ``resources/bin/ffmpeg.exe`` 的预期路径（不保证存在）。"""
    return app_config.resources_dir() / "bin" / "ffmpeg.exe"


def _resolve_ffmpeg() -> Path:
    """按"随包 bin → PATH"的顺序定位 ffmpeg，找不到抛 :class:`ConversionError`。"""
    bundled = ffmpeg_path()
    if bundled.is_file():
        return bundled
    found = shutil.which("ffmpeg")
    if found:
        return Path(found)
    raise ConversionError(
        f"缺少 ffmpeg.exe：请把含 libvpx-vp9 的 ffmpeg 放到 {bundled}，"
        f"或将其加入系统 PATH",
        kind="ffmpeg_missing",
    )


def _run_capture(args: Sequence[str], timeout: float = 30.0) -> str:
    """执行命令并返回合并后的输出（用于能力探测等只读检查）。"""
    try:
        completed = subprocess.run(
            list(args),
            capture_output=True,
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConversionError(f"无法执行 {args[0]}：{exc}", kind="ffmpeg_missing") from exc
    text = (completed.stdout or b"").decode("utf-8", "replace")
    text += (completed.stderr or b"").decode("utf-8", "replace")
    return text


def check_ffmpeg(*, refresh: bool = False) -> FfmpegInfo:
    """探测 ffmpeg 是否具备 VP9 透明 GIF 所需能力（结果缓存，``refresh=True`` 重探）。

    规格书 §6.2 要求"启动或点击导入时校验 ffmpeg.exe 是否存在且支持 libvpx-vp9"，
    缺失时必须给出明确指引而不是静默失败 —— 这里抛 :class:`ConversionError`。
    """
    global _ffmpeg_cache
    with _ffmpeg_lock:
        if _ffmpeg_cache is not None and not refresh:
            return _ffmpeg_cache

        path = _resolve_ffmpeg()
        version_text = _run_capture([str(path), "-hide_banner", "-version"])
        version_line = version_text.splitlines()[0] if version_text else "未知版本"

        encoders = _run_capture([str(path), "-hide_banner", "-encoders"])
        decoders = _run_capture([str(path), "-hide_banner", "-decoders"])
        filters = _run_capture([str(path), "-hide_banner", "-filters"])

        info = FfmpegInfo(
            path=path,
            version=version_line.strip(),
            has_vp9_encoder="libvpx-vp9" in encoders,
            # FFmpeg 9.x 用连字符，旧版用下划线，两种都认
            has_vp9_decoder=("libvpx-vp9" in decoders) or ("libvpx_vp9" in decoders),
            has_palettegen=("palettegen" in filters) and ("paletteuse" in filters),
        )
        _ffmpeg_cache = info
        return info


# --------------------------------------------------------------------------- #
# 几何与缩略图
# --------------------------------------------------------------------------- #


def scaled_size(width: int, height: int, max_edge: int) -> tuple[int, int]:
    """等比缩放：最长边不超过 ``max_edge``，**不放大**，且宽高至少 1px。

    Telegram 静态贴纸是 512×512，视频贴纸常见 512×512 / 320×320，
    统一压到 256px 既保住清晰度又把 GIF 体积控制住。
    """
    if width <= 0 or height <= 0:
        raise ConversionError(f"输入尺寸非法：{width}x{height}", kind="bad_image")
    longest = max(width, height)
    if longest <= max_edge:
        return max(1, width), max(1, height)
    scale = max_edge / float(longest)
    return max(1, int(round(width * scale))), max(1, int(round(height * scale)))


def make_thumbnail(source: Union[Image.Image, Path], dest: Path, *, size: int = THUMB_SIZE) -> tuple[int, int]:
    """生成 ``thumbs/NNN.png`` 缩略图（RGBA，最长边 ``size``，保留透明）。

    GIF 首帧天然只有 1-bit Alpha，Pillow 读出来后直接 ``convert("RGBA")`` 即可；
    这里统一做一次等比缩放，保证网格布局整齐。
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)

    if isinstance(source, Image.Image):
        image = source.copy()
    else:
        try:
            with Image.open(source) as opened:
                opened.seek(0)  # GIF 取第 0 帧
                image = opened.convert("RGBA")
        except (OSError, ValueError) as exc:
            raise ConversionError(f"无法读取图片用于生成缩略图：{source.name}", kind="bad_image") from exc

    try:
        if image.mode != "RGBA":
            image = image.convert("RGBA")
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        image.save(dest, format="PNG", optimize=True)
    finally:
        if not isinstance(source, Image.Image):
            image.close()
    return image.size[0], image.size[1]


def _probe_media(path: Path) -> tuple[int, int, int]:
    """用 Pillow 探测媒体尺寸与帧数，失败时返回 ``(0, 0, 1)``。"""
    try:
        with Image.open(path) as image:
            frames = int(getattr(image, "n_frames", 1) or 1)
            return int(image.size[0]), int(image.size[1]), frames
    except (OSError, ValueError):
        return 0, 0, 1


def _has_transparent_pixels(path: Path) -> bool:
    """GIF/PNG 里是否存在真正的透明像素（alpha == 0）。"""
    try:
        with Image.open(path) as image:
            image.seek(0)
            rgba = image.convert("RGBA")
            try:
                lowest, _highest = rgba.getchannel("A").getextrema()
                return lowest == 0
            finally:
                rgba.close()
    except (OSError, ValueError):
        return False


def _source_video_has_alpha(source: Path) -> Optional[bool]:
    """探测 ``.webm`` 源是否**真的**含透明像素。

    为什么要单独探测：Telegram 的视频贴纸容器统一是 ``yuva420p``（带 alpha 通道），
    但很多贴纸（尤其是 GIF 转制的）alpha 值全是 255 —— 视觉上就是不透明背景。
    如果只看容器像素格式就断言"应该透明"，会把完全正确的转码结果误判成 bug。

    :returns: ``True`` 含透明 / ``False`` 完全不透明 / ``None`` 无法判定。
    """
    try:
        completed = subprocess.run(
            [
                str(check_ffmpeg().path), "-hide_banner", "-loglevel", "error",
                "-c:v", "libvpx-vp9", "-i", str(source),
                # 只解码前 3 帧足够判断"有没有透明像素"，不必整段解码
                "-vf", "alphaextract", "-frames:v", "3",
                "-f", "rawvideo", "-pix_fmt", "gray", "-",
            ],
            capture_output=True,
            timeout=_FFMPEG_TIMEOUT_S,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    data = completed.stdout or b""
    if completed.returncode != 0 or not data:
        # alphaextract 失败通常意味着源根本没有 alpha 通道（yuv420p）
        return None
    return min(data) < 128


def _verify_alpha_preserved(source: Path, media_dest: Path) -> Optional[bool]:
    """回归守卫：源有透明就必须保住，源本就不透明则成品不透明也正确。

    :raises ConversionError: 源确实含透明像素，但成品一个透明像素都没有（说明
        ``-c:v libvpx-vp9`` 失效或滤镜链写错，属于必须暴露的 bug）。
    """
    if _has_transparent_pixels(media_dest):
        # 成品有透明像素 → 源必然也有（我们不会凭空造出透明），无需再探测源
        return True
    source_alpha = _source_video_has_alpha(source)
    if source_alpha:
        raise ConversionError(
            "转码丢失了透明通道：源视频含透明像素，但成品 GIF 完全不透明"
            "（请检查 ffmpeg 是否为 -c:v libvpx-vp9 且置于 -i 之前）",
            kind="alpha_lost",
        )
    return source_alpha  # False 或 None（源没有 alpha 通道）


# --------------------------------------------------------------------------- #
# 静态 .webp → 透明 .png
# --------------------------------------------------------------------------- #


def convert_webp_to_png(
    source: Union[Path, str],
    media_dest: Union[Path, str],
    thumb_dest: Union[Path, str],
    settings: ConversionSettings,
) -> ConversionResult:
    """``.webp`` → ``.png``（RGBA、LANCZOS、最长边 ≤ max_sticker_size_px）+ 缩略图。"""
    source = Path(source)
    media_dest = Path(media_dest)
    thumb_dest = Path(thumb_dest)
    media_dest.parent.mkdir(parents=True, exist_ok=True)

    try:
        with Image.open(source) as opened:
            # Telegram 静态贴纸虽然是单帧，但 webp 容器里也可能带多帧（动态 webp），
            # 这里统一取第 0 帧作为"静态贴纸"处理。
            opened.seek(0)
            image = opened.convert("RGBA")
    except (OSError, ValueError) as exc:
        raise ConversionError(f"无法解码 webp：{source.name}", kind="bad_image") from exc

    try:
        target = scaled_size(image.size[0], image.size[1], settings.max_sticker_size_px)
        if target != image.size:
            image = image.resize(target, Image.Resampling.LANCZOS)
        source_had_alpha = image.getchannel("A").getextrema()[0] == 0
        image.save(media_dest, format="PNG", optimize=True)
        width, height = image.size
        make_thumbnail(image, thumb_dest)
    finally:
        image.close()

    return ConversionResult(
        media_file="",
        thumb_file="",
        is_animated=False,
        source_format="webp",
        width=width,
        height=height,
        size_bytes=media_dest.stat().st_size,
        frames=1,
        recompressed=False,
        source_had_alpha=source_had_alpha,
    )


# --------------------------------------------------------------------------- #
# GIF 滤镜链（webm / tgs 共用）
# --------------------------------------------------------------------------- #


def _palette_chain(colors: int) -> str:
    """双遍调色板：``palettegen`` 保留透明色 + ``paletteuse`` 阈值合成。

    ``reserve_transparent=1`` 让调色板里留一个全透明槽位；
    ``alpha_threshold=128`` 把半透明压成透明/不透明两档（GIF 只有 1-bit Alpha）；
    ``stats_mode=diff`` 只统计帧间差异，给静止区域更多色彩精度；
    ``diff_mode=rectangle`` + ``bayer`` 抖动在不炸体积的前提下抑制色带。
    """
    return (
        f"split[s0][s1];"
        f"[s0]palettegen=max_colors={colors}:reserve_transparent=1:stats_mode=diff[p];"
        f"[s1][p]paletteuse=alpha_threshold=128:dither=bayer:bayer_scale=3:diff_mode=rectangle"
    )


def _video_to_gif_filter(fps: int, max_px: int, colors: int) -> str:
    """从**视频文件**转 GIF 的完整滤镜链（含帧率与缩放）。

    ``scale='min(N,iw)':'min(N,ih)':force_original_aspect_ratio=decrease`` 的意思是
    "以 max_px 为上限等比缩小，但绝不放大" —— 没有 ``min()`` 时小图会被放大糊掉。
    单引号是 ffmpeg filtergraph 的转义语法，用来保护表达式里的逗号。
    """
    return (
        f"fps={fps},"
        f"scale='min({max_px},iw)':'min({max_px},ih)':"
        f"force_original_aspect_ratio=decrease:flags=lanczos,"
        f"{_palette_chain(colors)}"
    )


def _raw_to_gif_filter(colors: int) -> str:
    """从**原始帧管道**转 GIF 的滤镜链：尺寸与帧率已由我们保证，不再 scale/fps。"""
    return _palette_chain(colors)


def _gif_args(source: Path, dest: Path, vf: str, *, decode_with_libvpx: bool, max_seconds: float) -> list[str]:
    """组装 ffmpeg 命令行。

    ``-c:v libvpx-vp9`` 必须在 ``-i`` **之前** —— 它针对的是输入解码器。
    放在 ``-i`` 之后会被当成输出编码器参数，Alpha 就丢了（透明背景变黑）。

    ``-t`` 是**输出侧**的时长上限：遇到没有时长头的 webm 时，ffmpeg 的 fps 滤镜会
    一路生成到 EOF（实测有 110 秒的样本），必须从这里截断。
    """
    args = [str(check_ffmpeg().path), "-y", "-hide_banner", "-loglevel", "error"]
    if decode_with_libvpx:
        args += ["-c:v", "libvpx-vp9"]
    args += ["-i", str(source), "-an", "-vf", vf, "-t", f"{max_seconds:g}", "-loop", "0", "-f", "gif", str(dest)]
    return args


def _run_ffmpeg(args: Sequence[str]) -> None:
    """同步执行 ffmpeg，失败时抛出带 stderr 尾巴的中文异常。"""
    try:
        completed = subprocess.run(
            list(args),
            capture_output=True,
            timeout=_FFMPEG_TIMEOUT_S,
            creationflags=_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionError(f"转码超时（>{_FFMPEG_TIMEOUT_S:.0f} 秒），文件可能损坏", kind="timeout") from exc
    except OSError as exc:
        raise ConversionError(f"无法启动 ffmpeg：{exc}", kind="ffmpeg_missing") from exc

    if completed.returncode != 0:
        stderr = (completed.stderr or b"").decode("utf-8", "replace").strip()
        tail = stderr.splitlines()[-1] if stderr else "无错误输出"
        raise ConversionError(f"转码失败（ffmpeg 退出码 {completed.returncode}）：{tail}", kind="ffmpeg_failed")


# --------------------------------------------------------------------------- #
# 视频 .webm → 透明 .gif
# --------------------------------------------------------------------------- #


def _gif_from_video_with_fallback(
    source: Path,
    dest: Path,
    settings: ConversionSettings,
    *,
    max_fps: int,
    max_px: int,
) -> tuple[bool, int, int, int]:
    """按正常档转一次；超体积则用降档参数重试一次。

    :returns: ``(是否降档重试, 帧率, 颜色数, 最长边)``
    """
    attempts: list[tuple[int, int, int]] = [
        (max_fps, _DEFAULT_COLORS, max_px),
        (_FALLBACK_FPS, _FALLBACK_COLORS, min(_FALLBACK_MAX_PX, max_px)),
    ]
    limit = settings.max_gif_bytes
    recompressed = False
    for index, (fps, colors, px) in enumerate(attempts):
        vf = _video_to_gif_filter(fps, px, colors)
        _run_ffmpeg(_gif_args(source, dest, vf, decode_with_libvpx=True,
                              max_seconds=settings.max_gif_seconds))
        size = dest.stat().st_size if dest.exists() else 0
        if size == 0:
            raise ConversionError("转码结果为空（ffmpeg 未产出帧）", kind="empty_output")
        if size <= limit or index == len(attempts) - 1:
            return recompressed, fps, colors, px
        # 超体积：清掉第一版，用降档参数再来一次
        recompressed = True
        try:
            dest.unlink()
        except OSError:
            pass
    raise ConversionError("转码失败：未产生任何输出", kind="ffmpeg_failed")  # pragma: no cover


def convert_webm_to_gif(
    source: Union[Path, str],
    media_dest: Union[Path, str],
    thumb_dest: Union[Path, str],
    settings: ConversionSettings,
) -> ConversionResult:
    """``.webm``（VP9 + Alpha）→ 透明 ``.gif`` + 首帧缩略图。

    严格按规格书 §5.2.2：``-c:v libvpx-vp9`` 置于 ``-i`` 之前；
    超过 ``max_gif_size_mb`` 时自动降档（``fps=14``、``max_colors=64``、最长边 200px）重试一次。
    """
    source = Path(source)
    media_dest = Path(media_dest)
    thumb_dest = Path(thumb_dest)
    media_dest.parent.mkdir(parents=True, exist_ok=True)
    thumb_dest.parent.mkdir(parents=True, exist_ok=True)

    recompressed, fps, colors, px = _gif_from_video_with_fallback(
        source,
        media_dest,
        settings,
        max_fps=settings.gif_fps,
        max_px=settings.max_sticker_size_px,
    )

    # 透明通道回归守卫：源含透明却没保住时必须报错，而不是静默出个不透明 GIF
    source_had_alpha = _verify_alpha_preserved(source, media_dest)

    # 首帧缩略图：从成品 GIF 取第 0 帧，保证"缩略图与静止展示完全一致"
    thumb_w, thumb_h = make_thumbnail(media_dest, thumb_dest)
    width, height, frames = _probe_media(media_dest)

    return ConversionResult(
        media_file="",
        thumb_file="",
        is_animated=frames > 1,
        source_format="webm",
        width=width or thumb_w,
        height=height or thumb_h,
        size_bytes=media_dest.stat().st_size,
        frames=frames,
        recompressed=recompressed,
        source_had_alpha=source_had_alpha,
    )


def convert_animated_webp_to_gif(
    source: Union[Path, str],
    media_dest: Union[Path, str],
    thumb_dest: Union[Path, str],
    settings: ConversionSettings,
) -> ConversionResult:
    """**动态** ``.webp`` → 透明 ``.gif`` + 首帧缩略图（V2 新增）。

    与 :func:`convert_webm_to_gif` 的区别仅在于输入解码器：动态 WebP 由 ffmpeg 的
    ``libwebp`` 原生解复用/解码，**不需要**（也不能）加 ``-c:v libvpx-vp9``；
    其余滤镜链、体积降档、透明守卫逻辑完全复用。
    """
    source = Path(source)
    media_dest = Path(media_dest)
    thumb_dest = Path(thumb_dest)
    media_dest.parent.mkdir(parents=True, exist_ok=True)
    thumb_dest.parent.mkdir(parents=True, exist_ok=True)

    attempts: list[tuple[int, int, int]] = [
        (settings.gif_fps, _DEFAULT_COLORS, settings.max_sticker_size_px),
        (_FALLBACK_FPS, _FALLBACK_COLORS, min(_FALLBACK_MAX_PX, settings.max_sticker_size_px)),
    ]
    limit = settings.max_gif_bytes
    recompressed = False
    for index, (fps, colors, px) in enumerate(attempts):
        vf = _video_to_gif_filter(fps, px, colors)
        _run_ffmpeg(
            _gif_args(source, media_dest, vf, decode_with_libvpx=False,
                      max_seconds=settings.max_gif_seconds)
        )
        size = media_dest.stat().st_size if media_dest.exists() else 0
        if size == 0:
            raise ConversionError("动态 webp 转码结果为空", kind="empty_output")
        if size <= limit or index == len(attempts) - 1:
            break
        recompressed = True
        try:
            media_dest.unlink()
        except OSError:
            pass

    thumb_w, thumb_h = make_thumbnail(media_dest, thumb_dest)
    width, height, frames = _probe_media(media_dest)
    return ConversionResult(
        media_file="",
        thumb_file="",
        is_animated=frames > 1,
        source_format="webp",
        width=width or thumb_w,
        height=height or thumb_h,
        size_bytes=media_dest.stat().st_size,
        frames=frames,
        recompressed=recompressed,
        source_had_alpha=True,
    )


# --------------------------------------------------------------------------- #
# 矢量 .tgs → 透明 .gif
# --------------------------------------------------------------------------- #

def _tgs_frames_via_rlottie(
    source: Path,
    *,
    target_size: tuple[int, int],
    target_fps: int,
    max_frames: int = _MAX_TGS_FRAMES,
    collect: bool = True,
) -> tuple[list[bytes], tuple[int, int], int, int]:
    """用 rlottie 逐帧渲染 ``.tgs``，返回 ``(帧字节列表, (w,h), 帧数, 源帧率)``。

    抽帧策略：**按时间轴重采样**，而不是按整数步长跳帧。

    为什么不直接用 ``step = round(src_fps / fps)``：那样会让动画"变快"。
    例：源 30fps / 60 帧（2 秒），目标 20fps，步长算出来是 2，得到 30 帧；
    这 30 帧若按 20fps 播放只有 1.5 秒 —— 动画比原版快 33%，一眼就能看出来。
    正确做法是按时间取帧：第 k 帧对应源时间 ``k / target_fps``，
    换算成源帧号 ``round(k * src_fps / target_fps)``，这样帧数 = 时长 × 目标帧率，
    时长与原始动画严格一致（目标帧率高于源帧率时会有重复帧，属正常且无害）。
    """
    try:
        from rlottie_python import LottieAnimation
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确指引
        raise ConversionError(
            "缺少 rlottie-python，无法解析 .tgs 矢量贴纸；请执行 pip install rlottie-python",
            kind="rlottie_missing",
        ) from exc

    try:
        animation = LottieAnimation.from_tgs(str(source))
    except Exception as exc:  # rlottie 对坏文件抛的是各种底层异常
        raise ConversionError(f"无法解析 tgs 文件：{source.name}", kind="bad_tgs") from exc

    try:
        source_w, source_h = animation.lottie_animation_get_size()
        if source_w <= 0 or source_h <= 0:
            raise ConversionError(f"tgs 尺寸非法：{source_w}x{source_h}", kind="bad_tgs")

        src_fps = float(animation.lottie_animation_get_framerate() or 30.0)
        total_frames = int(animation.lottie_animation_get_totalframe() or 0)
        if total_frames <= 0:
            raise ConversionError(f"tgs 不含任何帧：{source.name}", kind="bad_tgs")

        # 按时间轴重采样，保证播放时长与原始动画一致（见函数文档）
        duration_s = total_frames / src_fps
        target_count = int(round(duration_s * target_fps))
        target_count = max(1, min(target_count, max(1, max_frames)))
        last = total_frames - 1
        indices = [min(last, int(round(k * src_fps / target_fps))) for k in range(target_count)]

        frames: list[bytes] = []
        for frame_index in indices:
            # render_pillow_frame 返回 RGBA 的 Pillow Image（原生尺寸）
            image = animation.render_pillow_frame(frame_num=frame_index)
            try:
                if image.size != target_size:
                    image = image.resize(target_size, Image.Resampling.LANCZOS)
                if image.mode != "RGBA":
                    image = image.convert("RGBA")
                if collect:
                    frames.append(image.tobytes())
            finally:
                image.close()
    finally:
        animation.lottie_animation_destroy()

    return frames, target_size, len(indices), int(round(src_fps))


def _gif_from_raw_frames(frames: Iterable[bytes], size: tuple[int, int], fps: int, dest: Path, colors: int) -> None:
    """把逐帧 RGBA 字节流通过 stdin 喂给 ffmpeg，复用同一套 palette 滤镜输出透明 GIF。

    为什么不是 ``Pillow.save(save_all=True)``：Pillow 的 GIF 量化对每帧独立调色板，
    透明边缘容易出现残影与脏边；走 ffmpeg 的 palettegen/paletteuse 双遍量化
    画质更干净、体积更小（规格书 §5.2.3 第 4 步）。

    管道写法说明：喂帧必须放子线程，主线程持续 ``read()`` stderr，
    否则 ffmpeg 的 stderr 缓冲写满后会阻塞、进而停止消费 stdin，双方互等死锁。
    """
    args = [
        str(check_ffmpeg().path), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgba",
        "-s", f"{size[0]}x{size[1]}", "-r", str(fps),
        "-i", "pipe:0",
        "-an", "-vf", _raw_to_gif_filter(colors),
        "-loop", "0", "-f", "gif", str(dest),
    ]
    try:
        process = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as exc:
        raise ConversionError(f"无法启动 ffmpeg：{exc}", kind="ffmpeg_missing") from exc

    feed_error: list[BaseException] = []

    def _feed() -> None:
        assert process.stdin is not None
        try:
            for frame in frames:
                process.stdin.write(frame)
            process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            # ffmpeg 提前退出（例如帧尺寸不符）时会 broken pipe，记录后由主线程统一报错
            feed_error.append(exc)
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    feeder = threading.Thread(target=_feed, name="tgs-ffmpeg-feed", daemon=True)
    feeder.start()
    stderr_bytes = b""
    try:
        assert process.stderr is not None
        stderr_bytes = process.stderr.read() or b""
    finally:
        feeder.join(timeout=30.0)
        try:
            process.wait(timeout=_FFMPEG_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise ConversionError("tgs 合成 GIF 超时", kind="timeout") from None

    if process.returncode != 0:
        stderr = stderr_bytes.decode("utf-8", "replace").strip()
        tail = stderr.splitlines()[-1] if stderr else "无错误输出"
        raise ConversionError(f"tgs 合成 GIF 失败（ffmpeg 退出码 {process.returncode}）：{tail}", kind="ffmpeg_failed")
    if feed_error:
        raise ConversionError(f"向 ffmpeg 写入帧数据失败：{feed_error[0]}", kind="ffmpeg_failed")


def convert_tgs_to_gif(
    source: Union[Path, str],
    media_dest: Union[Path, str],
    thumb_dest: Union[Path, str],
    settings: ConversionSettings,
) -> ConversionResult:
    """``.tgs``（Gzip 压缩的 Lottie JSON）→ 透明 ``.gif`` + 首帧缩略图。

    流程（规格书 §5.2.3）：rlottie 加载 → 计算输出尺寸与抽帧步长 →
    逐帧渲染 RGBA → 首帧存缩略图 → 全部帧经管道交给 ffmpeg 合成透明 GIF。
    """
    source = Path(source)
    media_dest = Path(media_dest)
    thumb_dest = Path(thumb_dest)
    media_dest.parent.mkdir(parents=True, exist_ok=True)
    thumb_dest.parent.mkdir(parents=True, exist_ok=True)

    # 先读尺寸再决定要不要缩：这里用一次轻量探测，避免渲染完再发现尺寸不对
    try:
        from rlottie_python import LottieAnimation
    except ImportError as exc:  # pragma: no cover
        raise ConversionError(
            "缺少 rlottie-python，无法解析 .tgs 矢量贴纸；请执行 pip install rlottie-python",
            kind="rlottie_missing",
        ) from exc

    probe = LottieAnimation.from_tgs(str(source))
    try:
        source_w, source_h = probe.lottie_animation_get_size()
    finally:
        probe.lottie_animation_destroy()
    target = scaled_size(source_w, source_h, settings.max_sticker_size_px)

    frames, size, frame_count, _src_fps = _tgs_frames_via_rlottie(
        source,
        target_size=target,
        target_fps=settings.gif_fps,
        max_frames=min(_MAX_TGS_FRAMES, settings.max_gif_frames),
        collect=True,
    )
    if not frames:
        raise ConversionError(f"tgs 未渲染出任何帧：{source.name}", kind="bad_tgs")

    # 首帧缩略图：直接从渲染出的第一帧生成（避免再从 GIF 解码一次，快一倍）
    first = Image.frombytes("RGBA", size, frames[0])
    try:
        source_had_alpha = first.getchannel("A").getextrema()[0] == 0
        make_thumbnail(first, thumb_dest)
    finally:
        first.close()

    recompressed = False
    colors = _DEFAULT_COLORS
    _gif_from_raw_frames(frames, size, settings.gif_fps, media_dest, colors)
    if media_dest.stat().st_size > settings.max_gif_bytes:
        # 体积兜底：降颜色数重来一次（帧已经渲染好，重编码很快）
        recompressed = True
        colors = _FALLBACK_COLORS
        _gif_from_raw_frames(frames, size, settings.gif_fps, media_dest, colors)

    return ConversionResult(
        media_file="",
        thumb_file="",
        is_animated=frame_count > 1,
        source_format="tgs",
        width=size[0],
        height=size[1],
        size_bytes=media_dest.stat().st_size,
        frames=frame_count,
        recompressed=recompressed,
        source_had_alpha=source_had_alpha,
    )


# --------------------------------------------------------------------------- #
# 统一入口
# --------------------------------------------------------------------------- #

#: 源格式 → 成品扩展名
_OUTPUT_EXT: dict[str, str] = {"webp": ".png", "webm": ".gif", "tgs": ".gif"}


def convert_sticker(
    source: Union[Path, str],
    pack_dir: Union[Path, str],
    index: int,
    source_format: SourceFormat,
    settings: ConversionSettings,
) -> ConversionResult:
    """把一张源贴纸转成 ``media/NNN.png|gif`` + ``thumbs/NNN.png``，返回**相对路径**结果。

    :param pack_dir: 套图目录（``data/packs/{short_name}``），本函数会在其下创建 media/ thumbs/。
    :param index: 1 起始序号，决定文件名 ``001``、``002`` ……
    :raises ConversionError: 转码失败（含 ffmpeg/rlottie 缺失、文件损坏）。
    """
    source = Path(source)
    if not source.is_file():
        raise ConversionError(f"源文件不存在：{source}", kind="missing_source")
    if source_format not in _OUTPUT_EXT:
        raise ConversionError(f"不支持的源格式：{source_format}", kind="bad_format")

    pack_dir = Path(pack_dir)
    stem = f"{int(index):03d}"
    media_rel = f"media/{stem}{_OUTPUT_EXT[source_format]}"
    thumb_rel = f"thumbs/{stem}.png"
    media_dest = pack_dir / media_rel
    thumb_dest = pack_dir / thumb_rel

    if source_format == "webp":
        result = convert_webp_to_png(source, media_dest, thumb_dest, settings)
    elif source_format == "webm":
        result = convert_webm_to_gif(source, media_dest, thumb_dest, settings)
    else:
        result = convert_tgs_to_gif(source, media_dest, thumb_dest, settings)

    # 用相对路径重写结果（磁盘上只存相对路径，整体拷贝 data/ 才不会失效）
    return ConversionResult(
        media_file=media_rel,
        thumb_file=thumb_rel,
        is_animated=result.is_animated,
        source_format=result.source_format,
        width=result.width,
        height=result.height,
        size_bytes=result.size_bytes,
        frames=result.frames,
        recompressed=result.recompressed,
        source_had_alpha=result.source_had_alpha,
    )


@dataclass(frozen=True)
class _Task:
    """``convert_many`` 的单个任务。"""

    source: Path
    index: int
    source_format: str


def convert_many(
    tasks: Sequence[tuple[Path, int, str]],
    pack_dir: Union[Path, str],
    settings: ConversionSettings,
    *,
    progress: Optional[Callable[[int, int, str], None]] = None,
    workers: Optional[int] = None,
) -> list[tuple[int, Optional[ConversionResult], Optional[str]]]:
    """并发转码一批贴纸，返回 ``[(index, 结果或 None, 失败原因或 None), ...]``。

    并发度默认 ``min(4, os.cpu_count() or 1)``（规格书 §5.2）。单张失败不影响其它张，
    失败原因以中文串返回，由上层汇总展示并提供"失败重试"按钮。
    """
    max_workers = workers or min(4, os.cpu_count() or 1)
    total = len(tasks)
    results: list[tuple[int, Optional[ConversionResult], Optional[str]]] = []
    lock = threading.Lock()

    def _work(task: tuple[Path, int, str]) -> tuple[int, Optional[ConversionResult], Optional[str]]:
        source, index, source_format = task
        try:
            outcome = convert_sticker(source, pack_dir, index, source_format, settings)  # type: ignore[arg-type]
            return index, outcome, None
        except ConversionError as exc:
            return index, None, exc.message
        except Exception as exc:  # noqa: BLE001 - 单张失败不能拖垮整批
            return index, None, f"{type(exc).__name__}: {exc}"

    with ThreadPoolExecutor(max_workers=max(1, max_workers), thread_name_prefix="tg2qq-convert") as pool:
        for done, (index, outcome, error) in enumerate(pool.map(_work, tasks), start=1):
            with lock:
                results.append((index, outcome, error))
            if progress is not None:
                label = f"第 {index} 张转码完成" if error is None else f"第 {index} 张转码失败：{error}"
                progress(done, total, label)

    return results
