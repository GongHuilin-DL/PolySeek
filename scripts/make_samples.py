# scripts/make_samples.py
"""生成 20 张管线冒烟测试图。仅用于打通链路与自检索验收（G2）；
召回质量基线（G3）必须用真实照片，合成图没有语义评审价值。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import colorsys
from PIL import Image, ImageDraw


def main():
    out = Path("data/samples")
    out.mkdir(parents=True, exist_ok=True)
    for i in range(20):
        r, g, b = [int(c * 255) for c in colorsys.hsv_to_rgb(i / 20, 0.65, 0.95)]
        img = Image.new("RGB", (512, 512), (r, g, b))
        d = ImageDraw.Draw(img)
        comp = (255 - r, 255 - g, 255 - b)
        for j in range(5):
            x0 = (i * 37 + j * 97) % 400
            y0 = (i * 53 + j * 71) % 400
            x1, y1 = x0 + 60 + j * 20, y0 + 60 + j * 15
            if (i + j) % 2:
                d.ellipse([x0, y0, x1, y1], fill=comp)
            else:
                d.rectangle([x0, y0, x1, y1], outline=comp, width=6)
        d.text((16, 16), f"sample-{i:02d}", fill=(0, 0, 0))
        img.save(out / f"sample_{i:02d}.jpg", quality=90)
    print(f"已生成 20 张测试图 → {out.resolve()}")


if __name__ == "__main__":
    main()