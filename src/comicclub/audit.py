"""Rule-based heuristics that turn a ComicReport into a list of audit flags.

Severity ladder:
  error    — almost certainly low quality, worth re-acquiring
  warning  — likely sub-optimal, worth a look
  info     — informational (mixed sources, format choice)
  optimize — safe to losslessly improve (junk files, CBR, etc.)
"""
from __future__ import annotations

from dataclasses import dataclass

from .analyze import ComicReport


@dataclass
class Flag:
    code: str
    severity: str       # error | warning | info | optimize
    message: str


# Quality thresholds — tuned for "modern digital" comics. Adjust to taste.
WIDTH_LOW = 1500          # below this, you'll see blur on a 27" display
WIDTH_VERY_LOW = 1000     # below this, it's basically a thumbnail
BPP_HEAVY_COMPRESSION = 0.5   # under 0.5 bits/pixel is heavy JPEG compression
JPEG_QUALITY_LOW = 70
JPEG_QUALITY_VERY_LOW = 50
WIDTH_CV_MIXED = 0.10     # 10% width spread suggests mixed sources
JPEG_QUALITY_SPREAD_MIXED = 15
METADATA_FRACTION_BLOATED = 0.05  # ICC+EXIF > 5% of image bytes


def audit(rep: ComicReport) -> list[Flag]:
    flags: list[Flag] = []
    if rep.error:
        flags.append(Flag("UNREADABLE", "error", f"Could not analyze archive: {rep.error}"))
        return flags
    if rep.page_count == 0:
        flags.append(Flag("NO_IMAGES", "error", "Archive contains no image files"))
        return flags

    _resolution_flags(rep, flags)
    _jpeg_quality_flags(rep, flags)
    _mixed_source_flags(rep, flags)
    _format_flags(rep, flags)
    _optimization_flags(rep, flags)
    return flags


def _resolution_flags(rep: ComicReport, flags: list[Flag]) -> None:
    wm = rep.width_median
    if wm is None:
        return
    if wm < WIDTH_VERY_LOW:
        flags.append(Flag("VERY_LOW_RESOLUTION", "error",
            f"Median page width {wm}px — likely a thumbnail rip"))
    elif wm < WIDTH_LOW:
        flags.append(Flag("LOW_RESOLUTION", "warning",
            f"Median page width {wm}px — below modern reading quality (1500px)"))


def _jpeg_quality_flags(rep: ComicReport, flags: list[Flag]) -> None:
    bpp = rep.bpp_median
    if bpp is not None and bpp < BPP_HEAVY_COMPRESSION and (rep.formats.get("JPEG", 0) > 0):
        flags.append(Flag("HEAVY_COMPRESSION", "warning",
            f"Median {bpp:.2f} bits/pixel — pages are heavily compressed"))

    q = rep.jpeg_quality_median
    if q is None:
        return
    if q < JPEG_QUALITY_VERY_LOW:
        flags.append(Flag("VERY_LOW_JPEG_QUALITY", "error",
            f"Estimated JPEG quality ~{q} (median) — visible artifacts likely"))
    elif q < JPEG_QUALITY_LOW:
        flags.append(Flag("LOW_JPEG_QUALITY", "warning",
            f"Estimated JPEG quality ~{q} (median) — below typical 75–85 range"))


def _mixed_source_flags(rep: ComicReport, flags: list[Flag]) -> None:
    if rep.width_cv is not None and rep.width_cv > WIDTH_CV_MIXED:
        flags.append(Flag("MIXED_DIMENSIONS", "info",
            f"Page widths vary by {rep.width_cv * 100:.0f}% — likely mixed sources"))

    if rep.jpeg_quality_min is not None and rep.jpeg_quality_max is not None:
        spread = rep.jpeg_quality_max - rep.jpeg_quality_min
        if spread >= JPEG_QUALITY_SPREAD_MIXED:
            flags.append(Flag("MIXED_QUALITY", "info",
                f"JPEG quality varies from {rep.jpeg_quality_min} to "
                f"{rep.jpeg_quality_max} across pages"))


def _format_flags(rep: ComicReport, flags: list[Flag]) -> None:
    if rep.formats.get("GIF", 0) > 0:
        flags.append(Flag("LEGACY_FORMAT", "warning",
            f"{rep.formats['GIF']} GIF page(s) — limited to 256 colors"))
    if rep.formats.get("BMP", 0) > 0:
        flags.append(Flag("LEGACY_FORMAT", "warning",
            f"{rep.formats['BMP']} BMP page(s) — uncompressed, wastes space"))


def _optimization_flags(rep: ComicReport, flags: list[Flag]) -> None:
    if rep.kind == "cbr":
        flags.append(Flag("CBR_FORMAT", "optimize",
            "CBR (RAR) is proprietary — converting to CBZ is lossless and standard"))
    if rep.junk_file_count > 0:
        flags.append(Flag("JUNK_FILES", "optimize",
            f"{rep.junk_file_count} junk file(s) ({rep.junk_bytes:,} bytes) — "
            "macOS metadata, Thumbs.db, etc."))
    if rep.unknown_file_count > 0:
        flags.append(Flag("UNKNOWN_FILES", "optimize",
            f"{rep.unknown_file_count} unrecognized file(s) ({rep.unknown_bytes:,} bytes) — "
            "not images, sidecars, or known junk (e.g. .pdf, .html, .mp3)"))
    if rep.empty_file_count > 0:
        flags.append(Flag("EMPTY_FILES", "optimize",
            f"{rep.empty_file_count} zero-byte file(s) — useless overhead"))

    metadata_total = rep.icc_bytes_total + rep.exif_bytes_total
    if rep.total_image_bytes and metadata_total / rep.total_image_bytes > METADATA_FRACTION_BLOATED:
        flags.append(Flag("BLOATED_METADATA", "optimize",
            f"Embedded EXIF/ICC = {metadata_total:,} bytes "
            f"({metadata_total / rep.total_image_bytes * 100:.1f}% of images) — "
            "can be stripped losslessly"))

    if rep.kind == "cbz" and rep.sidecars_stored > 0:
        flags.append(Flag("UNCOMPRESSED_SIDECARS", "optimize",
            f"{rep.sidecars_stored} sidecar file(s) stored uncompressed — "
            "text compresses ~30–70% with DEFLATE"))
