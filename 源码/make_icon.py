# -*- coding: utf-8 -*-
"""开发期工具：绘制程序图标，生成 icon.ico 与 icon_data.py（内嵌 base64，供程序运行时释放使用）。

运行时程序不依赖 Pillow；只有改图标时才需要在本机跑一次本脚本：
    python make_icon.py
"""
import base64
import os

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))


def render_icon(size: int = 256):
    S = 1024
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # 圆角方形底 + 纵向渐变（深空蓝黑 → 石板蓝）
    grad = Image.new("RGB", (S, S), (12, 24, 44))
    gd = ImageDraw.Draw(grad)
    top, bot = (10, 20, 38), (25, 49, 84)
    for y in range(S):
        t = y / (S - 1)
        gd.line([(0, y), (S, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3)))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, S - 1, S - 1), radius=int(S * 0.235), fill=255)
    img.paste(grad, (0, 0), mask)

    # 月牙（蒙版挖出，避免色块拼接）
    cx, cy, r = S * 0.50, S * 0.405, S * 0.128
    moon = Image.new("L", (S, S), 0)
    md = ImageDraw.Draw(moon)
    md.ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)
    r2, off = r * 0.86, r * 0.50
    md.ellipse((cx - r2 + off, cy - r2 - r * 0.10, cx + r2 + off, cy + r2 - r * 0.10), fill=0)
    img.paste(Image.new("RGB", (S, S), (228, 244, 255)), (0, 0), moon)

    d = ImageDraw.Draw(img)
    for sx, sy, sr in ((0.685, 0.295, 0.021), (0.75, 0.405, 0.014), (0.295, 0.305, 0.013)):
        d.ellipse((S * sx - S * sr, S * sy - S * sr, S * sx + S * sr, S * sy + S * sr), fill=(140, 214, 255))

    # 显示器描边
    mx0, my0, mx1, my1 = int(S * .155), int(S * .185), int(S * .845), int(S * .635)
    bw = int(S * .046)
    d.rounded_rectangle((mx0, my0, mx1, my1), radius=int(S * .065), outline=(64, 196, 250), width=bw)

    # 支架
    stem = (122, 158, 204)
    d.rounded_rectangle((S * .458, my1 - bw // 2, S * .542, S * .757), radius=int(S * .012), fill=stem)
    d.rounded_rectangle((S * .335, S * .753, S * .665, S * .803), radius=int(S * .025), fill=stem)

    return img.resize((size, size), Image.LANCZOS)


def main():
    ico_path = os.path.join(HERE, "icon.ico")
    img = render_icon(256)
    img.save(ico_path, format="ICO", sizes=[(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
    raw = open(ico_path, "rb").read()
    b64 = base64.b64encode(raw).decode("ascii")
    data_py = os.path.join(HERE, "icon_data.py")
    with open(data_py, "w", encoding="utf-8") as fh:
        fh.write("# -*- coding: utf-8 -*-\n")
        fh.write('"""由 make_icon.py 自动生成：icon.ico 的 base64。请勿手改。"""\n')
        fh.write(f'ICO_SIZE = {len(raw)}\n')
        fh.write('ICO_B64 = (\n')
        for i in range(0, len(b64), 100):
            fh.write(f'    "{b64[i:i + 100]}"\n')
        fh.write(')\n')
    print("ico bytes:", len(raw), "icon_data.py bytes:", os.path.getsize(data_py))


if __name__ == "__main__":
    main()
