"""Generate a crisp 64x64 launcher icon for Cardputer Zero APPLaunch."""

from __future__ import annotations

import sys
from pathlib import Path
from PIL import Image, ImageDraw


def generate_icon(output_path: Path, pixels: int = 100) -> None:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Dark slate rounded tile background
    draw.rounded_rectangle([2, 2, 61, 61], radius=12, fill=(18, 28, 38, 255), outline=(45, 212, 191, 255), width=2)

    # Three stacked compact "app batch" tiles inside
    box_colors = [
        (34, 211, 238, 255),  # cyan
        (52, 211, 153, 255),  # emerald
        (251, 191, 36, 255),  # amber
    ]
    for i, col in enumerate(box_colors):
        y0 = 13 + i * 11
        draw.rounded_rectangle([12, y0, 38, y0 + 7], radius=2, fill=col)

    # Downward batch install arrow on right side
    draw.rectangle([45, 14, 51, 36], fill=(248, 250, 252, 255))
    draw.polygon([(40, 34), (56, 34), (48, 46)], fill=(248, 250, 252, 255))
    # Tray bar under arrow
    draw.rounded_rectangle([40, 49, 56, 53], radius=1, fill=(45, 212, 191, 255))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if pixels != size:  # redraw at scale so edges stay sharp
        img = img.resize((pixels, pixels), Image.LANCZOS)
    img.save(output_path, format="PNG")


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("packaging/cz-batch-store.png")
    generate_icon(out, int(sys.argv[2]) if len(sys.argv) > 2 else 100)
