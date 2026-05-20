"""Per-image inspection — fast, header-only where possible."""
from __future__ import annotations

import io
from dataclasses import asdict, dataclass

from PIL import Image, ImageFile
from PIL.JpegImagePlugin import get_sampling

# Read truncated images rather than crashing (some old scans have tail noise).
ImageFile.LOAD_TRUNCATED_IMAGES = True


@dataclass
class ImageInfo:
    name: str
    bytes: int               # compressed bytes inside the archive
    format: str | None       # "JPEG", "PNG", "WEBP", ...
    width: int | None
    height: int | None
    mode: str | None         # "RGB", "RGBA", "L", "P", "CMYK"
    bpp: float | None        # bytes * 8 / (w*h) — a strong heuristic
    jpeg_quality: int | None
    jpeg_subsampling: str | None      # "4:4:4" / "4:2:2" / "4:2:0"
    jpeg_progressive: bool | None
    icc_bytes: int           # size of embedded ICC profile, 0 if none
    exif_bytes: int          # size of embedded EXIF, 0 if none
    error: str | None        # populated if we couldn't parse the image

    def to_dict(self) -> dict:
        return asdict(self)


# Standard JPEG Annex K luminance quantization table — sums to 3688.
# libjpeg/Pillow derive Q-tables from this with a piecewise scale:
#   Q >= 50: scale_pct = 200 - 2*Q   → y_sum ≈ STD * scale / 100
#   Q <  50: scale_pct = 5000 / Q    → y_sum ≈ STD * 50 / Q (then clamped at 255)
# We invert that. Accurate to within ±2 for Pillow/cjpeg-encoded files;
# other encoders may use custom tables and give a less reliable estimate.
_STD_LUMA_SUM = 3688


def estimate_jpeg_quality(qtables: dict[int, list[int]]) -> int | None:
    if not qtables or 0 not in qtables:
        return None
    y_sum = sum(qtables[0])
    if y_sum <= 64:
        return 100
    if y_sum <= _STD_LUMA_SUM:
        # high-quality regime (Q >= 50)
        q = 100 - (y_sum * 100) / (_STD_LUMA_SUM * 2)
    else:
        # low-quality regime (Q < 50); cells clamp at 255 so estimate saturates.
        q = (_STD_LUMA_SUM * 50) / y_sum
    return max(1, min(100, round(q)))


_SAMPLING_NAMES = {
    0: "4:4:4",   # JpegImagePlugin.SAMPLING_4_4_4
    1: "4:2:2",
    2: "4:2:0",
    3: "4:1:1",
}


def inspect_image(name: str, data: bytes) -> ImageInfo:
    """Analyse a single image. Cheap — uses PIL's lazy header parse."""
    size = len(data)
    info = ImageInfo(
        name=name, bytes=size, format=None, width=None, height=None,
        mode=None, bpp=None, jpeg_quality=None, jpeg_subsampling=None,
        jpeg_progressive=None, icc_bytes=0, exif_bytes=0, error=None,
    )
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()  # forces full parse so quantization tables are populated
            info.format = im.format
            info.width, info.height = im.size
            info.mode = im.mode
            if info.width and info.height:
                info.bpp = (size * 8) / (info.width * info.height)
            info.icc_bytes = len(im.info.get("icc_profile", b"") or b"")
            info.exif_bytes = len(im.info.get("exif", b"") or b"")

            if im.format == "JPEG":
                qtables = getattr(im, "quantization", None)
                info.jpeg_quality = estimate_jpeg_quality(qtables) if qtables else None
                try:
                    sampling = get_sampling(im)
                    info.jpeg_subsampling = _SAMPLING_NAMES.get(sampling, str(sampling))
                except Exception:
                    info.jpeg_subsampling = None
                info.jpeg_progressive = bool(im.info.get("progressive") or im.info.get("progression"))
    except Exception as e:
        info.error = f"{type(e).__name__}: {e}"
    return info
