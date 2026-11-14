#!/usr/bin/env python3
"""Thumbnails and contact sheets.

  python3 make_thumbs.py --all              make every missing / outdated 160px webp thumbnail
                                            (first frame for animations, transparency kept) in the thumbnails dir
  python3 make_thumbs.py --one SRC DST      make a single thumbnail
  python3 make_thumbs.py --sheet OUT SRC... numbered 6x6 contact sheet (number in each cell's top-left corner,
                                            starting at 1), saved as OUT (png) plus a .jpg next to it
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence

SIZE = 160
CELL = 200
COLS = 6


def _first_frame(src: Path) -> Image.Image:
    with Image.open(src) as im:
        frame = next(ImageSequence.Iterator(im)).copy()
    return frame.convert("RGBA")


def make(src: Path, dst: Path) -> None:
    frame = _first_frame(src)
    frame.thumbnail((SIZE, SIZE))
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp")
    frame.save(tmp, "WEBP", quality=72, method=4)
    tmp.replace(dst)


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def sheet(out: Path, srcs: list) -> None:
    rows = max(1, (len(srcs) + COLS - 1) // COLS)
    canvas = Image.new("RGB", (COLS * CELL, rows * CELL), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    font = _font(30)
    for i, src in enumerate(srcs):
        x, y = (i % COLS) * CELL, (i // COLS) * CELL
        try:
            frame = _first_frame(src)
            frame.thumbnail((CELL - 8, CELL - 8))
            canvas.paste(frame, (x + (CELL - frame.width) // 2, y + (CELL - frame.height) // 2), frame)
        except Exception:  # noqa: BLE001  a broken image gets a cross instead of breaking the whole sheet
            draw.line([x + 30, y + 30, x + CELL - 30, y + CELL - 30], fill=(160, 160, 160), width=4)
            draw.line([x + CELL - 30, y + 30, x + 30, y + CELL - 30], fill=(160, 160, 160), width=4)
        draw.rectangle([x, y, x + CELL - 1, y + CELL - 1], outline=(200, 200, 200))
        label = str(i + 1)
        l, t, r, b = draw.textbbox((0, 0), label, font=font)
        draw.rectangle([x, y, x + (r - l) + 12, y + (b - t) + 12], fill=(210, 30, 60))
        draw.text((x + 6 - l, y + 6 - t), label, fill=(255, 255, 255), font=font)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out, "PNG", optimize=True)
    canvas.save(out.with_suffix(".jpg"), "JPEG", quality=85)


def stale(src: Path, dst: Path) -> bool:
    try:
        return dst.stat().st_mtime < src.stat().st_mtime
    except OSError:
        return True


def main(argv: list) -> int:
    if len(argv) == 3 and argv[0] == "--one":
        make(Path(argv[1]), Path(argv[2]))
        return 0
    if len(argv) >= 3 and argv[0] == "--sheet":
        sheet(Path(argv[1]), [Path(a) for a in argv[2:]])
        return 0
    if argv == ["--all"]:
        import sticker_mcp
        items = sticker_mcp.load_index()["items"]
        done = bad = 0
        for it in items:
            src, dst = Path(it["path"]), sticker_mcp.THUMBS / f"{it['id']}.webp"
            if not stale(src, dst):
                continue
            try:
                make(src, dst)
                done += 1
            except Exception as e:  # noqa: BLE001  skip broken images
                bad += 1
                print(f"skip {it['id']} {type(e).__name__}", file=sys.stderr)
        print(f"thumbs: made {done}, skipped {bad}, total {len(items)} -> {sticker_mcp.THUMBS}")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
