"""Generate synthetic CBZ fixtures for end-to-end testing.

Creates a `fixtures/` directory with several CBZ archives covering the
different audit flags. Not meant to look like real comics — just to exercise
the analyzer with controllable parameters.
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def page(text: str, w: int, h: int, *, noise_seed: int = 0) -> Image.Image:
    """A faux comic page: white background, big text, some 'panels'."""
    img = Image.new("RGB", (w, h), "white")
    d = ImageDraw.Draw(img)
    # crude grid to give the JPEG compressor real edges to chew on
    for x in range(0, w, max(40, w // 30)):
        d.line([(x, 0), (x, h)], fill=(0, 0, 0), width=1)
    for y in range(0, h, max(40, h // 40)):
        d.line([(0, y), (w, y)], fill=(0, 0, 0), width=1)
    # a couple of filled rectangles
    d.rectangle([w // 8, h // 8, w * 3 // 8, h * 3 // 8], outline="black", width=4, fill=(220, 220, 220))
    d.rectangle([w * 5 // 8, h * 5 // 8, w * 7 // 8, h * 7 // 8], outline="black", width=4, fill=(180, 200, 220))
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", size=max(40, w // 20))
    except OSError:
        font = ImageFont.load_default()
    d.text((w // 4, h // 2), text, fill="black", font=font)
    return img


def encode_jpeg(img: Image.Image, quality: int, subsampling=0, exif: bytes = b"") -> bytes:
    buf = io.BytesIO()
    kwargs = {"quality": quality, "subsampling": subsampling}
    if exif:
        kwargs["exif"] = exif
    img.save(buf, "JPEG", **kwargs)
    return buf.getvalue()


def encode_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def make_cbz(out: Path, pages: list[tuple[str, bytes]], extras: list[tuple[str, bytes]] = None,
             stored: bool = False):
    out.parent.mkdir(parents=True, exist_ok=True)
    compress = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    with zipfile.ZipFile(out, "w", compression=compress) as zf:
        for name, data in pages:
            zf.writestr(name, data)
        for name, data in (extras or []):
            zf.writestr(name, data)
    print(f"  {out.name}  ({out.stat().st_size:,} bytes, {len(pages)} pages)")


def main():
    here = Path(__file__).parent
    outdir = here / "fixtures"
    outdir.mkdir(exist_ok=True)
    print("Generating fixtures in", outdir)

    # 1) High-quality, well-formed CBZ — no flags expected
    pgs = [(f"page_{i:03d}.jpg", encode_jpeg(page(f"Page {i}", 2400, 3600), 90))
           for i in range(1, 6)]
    make_cbz(outdir / "high_quality.cbz", pgs)

    # 2) Very low resolution thumbnail rip
    pgs = [(f"page_{i:03d}.jpg", encode_jpeg(page(f"Page {i}", 600, 900), 80))
           for i in range(1, 6)]
    make_cbz(outdir / "low_resolution.cbz", pgs)

    # 3) Heavy JPEG compression
    pgs = [(f"page_{i:03d}.jpg", encode_jpeg(page(f"Page {i}", 2000, 3000), 30))
           for i in range(1, 6)]
    make_cbz(outdir / "low_jpeg_quality.cbz", pgs)

    # 4) Mixed source dimensions and qualities
    pgs = []
    for i in range(1, 7):
        w = 2400 if i <= 3 else 1400
        q = 85 if i <= 3 else 55
        pgs.append((f"page_{i:03d}.jpg", encode_jpeg(page(f"Page {i}", w, int(w*1.5)), q)))
    make_cbz(outdir / "mixed_sources.cbz", pgs)

    # 5) Junk files inside
    pgs = [(f"page_{i:03d}.jpg", encode_jpeg(page(f"Page {i}", 2000, 3000), 85))
           for i in range(1, 4)]
    extras = [
        ("__MACOSX/._page_001.jpg", b"\x00" * 4096),
        (".DS_Store", b"\x00" * 6148),
        ("Thumbs.db", b"\x00" * 8000),
    ]
    make_cbz(outdir / "has_junk.cbz", pgs, extras)

    # 6) Bloated EXIF metadata (JPEG EXIF segment caps at 64KB).
    # Even ~30KB per page over a few pages adds up to enough to flag.
    fake_exif = b"Exif\x00\x00" + b"\xFF" * 30_000
    pgs = [(f"page_{i:03d}.jpg", encode_jpeg(page(f"Page {i}", 1200, 1800), 85, exif=fake_exif))
           for i in range(1, 4)]
    make_cbz(outdir / "bloated_metadata.cbz", pgs)

    # 7) Very heavy compression — pushes bpp below 0.3 for the color test.
    # Pages are mostly-blank at huge dimensions and very low quality.
    pgs = []
    for i in range(1, 4):
        img = Image.new("RGB", (3000, 4500), "white")
        d = ImageDraw.Draw(img)
        d.text((100, 100), f"Page {i}", fill="black")
        pgs.append((f"page_{i:03d}.jpg", encode_jpeg(img, 5)))
    make_cbz(outdir / "extreme_compression.cbz", pgs)

    # 8) Uncompressed sidecars + STORED images (synthetic)
    pgs = [(f"page_{i:03d}.jpg", encode_jpeg(page(f"Page {i}", 2000, 3000), 85))
           for i in range(1, 4)]
    extras = [("ComicInfo.xml", b"<ComicInfo>" + b" " * 5000 + b"</ComicInfo>")]
    make_cbz(outdir / "uncompressed_sidecars.cbz", pgs, extras, stored=True)

    print("\nDone.")


if __name__ == "__main__":
    main()
