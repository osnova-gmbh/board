"""Generate the board's page icon (static/favicon.ico) from the same geometry as static/favicon.svg.

Needs Pillow.  Run:  python scripts/generate_icon.py   (add --preview to also write 16/32/256 px PNGs next to it)
A pale outer circle, a green inner disc, and pale dots: the orchestrator in the middle, three agents around it.
"""

import sys
from pathlib import Path

from PIL import Image, ImageDraw

OUTPUT = Path(__file__).resolve().parents[1] / "static"
SIZES = [16, 24, 32, 48, 64, 128, 256]
SCALE = 4  # drawn four times larger, then downscaled with Lanczos

# The 32x32 grid of static/favicon.svg: (cx, cy, r, colour).
CIRCLES = [
    (16, 16, 14.7, "#fbfaf5"),
    (16, 16, 11.2, "#3b5948"),
    (16, 16, 4.8, "#ecefdf"),
    (16, 7.7, 2, "#ecefdf"),
    (23.19, 20.15, 2, "#ecefdf"),
    (8.81, 20.15, 2, "#ecefdf"),
]


def icon(size: int) -> Image.Image:
    big = size * SCALE
    unit = big / 32
    canvas = Image.new("RGBA", (big, big), (0, 0, 0, 0))  # transparent outside the outer circle
    draw = ImageDraw.Draw(canvas)
    for cx, cy, r, colour in CIRCLES:
        draw.ellipse(((cx - r) * unit, (cy - r) * unit, (cx + r) * unit, (cy + r) * unit), fill=colour)
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


if __name__ == "__main__":
    icon(256).save(OUTPUT / "favicon.ico", sizes=[(s, s) for s in SIZES])
    print("wrote", OUTPUT / "favicon.ico")
    if "--preview" in sys.argv:
        for s in (16, 32, 256):
            icon(s).save(OUTPUT / f"favicon-preview-{s}.png")
