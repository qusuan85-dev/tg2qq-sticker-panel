"""生成 resources/icons/app.ico（多尺寸图标，供托盘与窗口使用）。

图标设计：圆角方块 + 青绿渐变底 + 白色"贴纸笑脸"，在 16x16 托盘中仍可辨识。
运行： .venv\\Scripts\\python.exe tools/make_icon.py
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "resources" / "icons" / "app.ico"
SIZE = 512  # 以 512 绘制再降采样，得到平滑边缘


def _rounded_mask(size: int, radius: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    return mask


def _gradient(size: int, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGB", (size, size))
    draw = ImageDraw.Draw(image)
    for y in range(size):
        ratio = y / max(1, size - 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * ratio) for i in range(3))
        draw.line([(0, y), (size, y)], fill=color)
    return image


def build_icon() -> Image.Image:
    """绘制 512x512 的图标母版。"""
    canvas = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))

    # 底：青绿渐变圆角方块
    background = _gradient(SIZE, (46, 196, 182), (20, 128, 168)).convert("RGBA")
    background.putalpha(_rounded_mask(SIZE, radius=int(SIZE * 0.22)))
    canvas.alpha_composite(background)

    draw = ImageDraw.Draw(canvas)

    # 贴纸主体：白色圆角方形（带一点旋转感用两层错位模拟）
    body = int(SIZE * 0.60)
    offset = (SIZE - body) // 2
    shadow = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (offset + 10, offset + 12, offset + body + 10, offset + body + 12),
        radius=int(body * 0.28), fill=(8, 60, 80, 90),
    )
    canvas.alpha_composite(shadow)

    draw.rounded_rectangle(
        (offset, offset, offset + body, offset + body),
        radius=int(body * 0.28), fill=(255, 255, 255, 255),
    )

    # 笑脸：两只眼睛 + 弧线嘴
    cx = cy = SIZE // 2
    eye_dx = int(body * 0.20)
    eye_r = int(body * 0.075)
    eye_y = cy - int(body * 0.10)
    for sign in (-1, 1):
        ex = cx + sign * eye_dx
        draw.ellipse((ex - eye_r, eye_y - eye_r, ex + eye_r, eye_y + eye_r), fill=(28, 78, 96, 255))

    mouth_w = int(body * 0.34)
    mouth_h = int(body * 0.26)
    draw.arc(
        (cx - mouth_w, cy - int(body * 0.02), cx + mouth_w, cy + mouth_h),
        start=20, end=160, fill=(28, 78, 96, 255), width=max(6, int(body * 0.06)),
    )

    # 右上角小三角折角，暗示"贴纸"
    fold = int(body * 0.22)
    draw.polygon(
        [(offset + body - fold, offset), (offset + body, offset), (offset + body, offset + fold)],
        fill=(214, 240, 248, 255),
    )
    return canvas


def main() -> int:
    icon = build_icon()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)]
    icon.save(OUT, format="ICO", sizes=sizes)
    print(f"已生成 {OUT}（{OUT.stat().st_size} 字节，尺寸 {[s[0] for s in sizes]}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
