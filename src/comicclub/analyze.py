"""Aggregate per-image stats into a per-comic record."""
from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .archive import ArchiveInfo, open_archive
from .image_info import ImageInfo, inspect_image


@dataclass
class ComicReport:
    path: str
    kind: str               # "cbz" or "cbr"
    file_size: int
    page_count: int
    total_image_bytes: int
    formats: dict[str, int]              # {"JPEG": 22, "PNG": 1}
    width_min: int | None
    width_median: int | None
    width_max: int | None
    height_min: int | None
    height_median: int | None
    height_max: int | None
    bpp_median: float | None
    jpeg_quality_min: int | None
    jpeg_quality_median: int | None
    jpeg_quality_max: int | None
    jpeg_subsamplings: dict[str, int]
    progressive_count: int
    icc_bytes_total: int
    exif_bytes_total: int
    junk_file_count: int
    junk_bytes: int
    sidecar_count: int
    unknown_file_count: int
    unknown_bytes: int
    empty_file_count: int
    image_compression: dict[str, int]    # {"stored": 22, "deflate": 0}
    sidecar_compression: dict[str, int]  # ditto, for sidecars
    sidecars_stored: int                 # count of sidecars stored uncompressed
    width_cv: float | None    # coefficient of variation — measures dim consistency
    flags: list[dict] = field(default_factory=list)  # populated by audit.py
    error: str | None = None
    pages: list[dict] = field(default_factory=list)  # full per-page detail (images)
    other_entries: list[dict] = field(default_factory=list)  # sidecars + junk: name, kind, bytes, compression

    def to_dict(self) -> dict:
        return asdict(self)


def _median_int(values: list[int]) -> int | None:
    return int(statistics.median(values)) if values else None


def _median_float(values: list[float]) -> float | None:
    return float(statistics.median(values)) if values else None


def analyze_archive(path: Path, *, include_pages: bool = True) -> ComicReport:
    """Open an archive, inspect every image, return aggregated stats."""
    try:
        with open_archive(path) as arc:
            return _build_report(arc, include_pages=include_pages)
    except Exception as e:
        return ComicReport(
            path=str(path),
            kind=path.suffix.lower().lstrip("."),
            file_size=path.stat().st_size if path.exists() else 0,
            page_count=0, total_image_bytes=0, formats={},
            width_min=None, width_median=None, width_max=None,
            height_min=None, height_median=None, height_max=None,
            bpp_median=None,
            jpeg_quality_min=None, jpeg_quality_median=None, jpeg_quality_max=None,
            jpeg_subsamplings={}, progressive_count=0,
            icc_bytes_total=0, exif_bytes_total=0,
            junk_file_count=0, junk_bytes=0, sidecar_count=0,
            unknown_file_count=0, unknown_bytes=0, empty_file_count=0,
            image_compression={}, sidecar_compression={}, sidecars_stored=0,
            width_cv=None,
            error=f"{type(e).__name__}: {e}",
        )


def _build_report(arc, *, include_pages: bool) -> ComicReport:
    info: ArchiveInfo = arc.info
    # Per-image inspection. Skip zero-byte entries — they're accounted for
    # in other_entries as "empty" and contribute nothing as pages.
    pages_with_entry: list[tuple[ImageInfo, object]] = []
    for entry in info.images:
        if entry.is_empty:
            continue
        data = arc.read(entry.name)
        pages_with_entry.append((inspect_image(entry.name, data), entry))
    pages = [p for p, _ in pages_with_entry]

    widths = [p.width for p in pages if p.width]
    heights = [p.height for p in pages if p.height]
    bpps = [p.bpp for p in pages if p.bpp is not None]
    jq = [p.jpeg_quality for p in pages if p.jpeg_quality is not None]

    formats: dict[str, int] = {}
    for p in pages:
        if p.format:
            formats[p.format] = formats.get(p.format, 0) + 1

    subsamplings: dict[str, int] = {}
    for p in pages:
        if p.jpeg_subsampling:
            subsamplings[p.jpeg_subsampling] = subsamplings.get(p.jpeg_subsampling, 0) + 1

    # Per-entry-type compression — sidecars are the ones that matter for the
    # UNCOMPRESSED_SIDECARS flag; image STORED is the *correct* default.
    image_comp: dict[str, int] = {}
    sidecar_comp: dict[str, int] = {}
    other_entries: list[dict] = []
    unknown_count = unknown_bytes_sum = empty_count = 0
    for e in info.entries:
        # An empty file is always classified as "empty" first — even an empty
        # .jpg or .xml is just useless overhead, not a real image/sidecar.
        if e.is_empty:
            empty_count += 1
            other_entries.append({
                "name": e.name, "kind": "empty", "bytes": 0,
                "compressed_bytes": e.compressed_size, "compression": e.compression,
            })
            continue
        if e.is_image:
            image_comp[e.compression] = image_comp.get(e.compression, 0) + 1
            continue
        if e.is_sidecar:
            sidecar_comp[e.compression] = sidecar_comp.get(e.compression, 0) + 1
            kind = "sidecar"
        elif e.is_junk:
            kind = "junk"
        else:
            kind = "unknown"
            unknown_count += 1
            unknown_bytes_sum += e.size
        other_entries.append({
            "name": e.name, "kind": kind, "bytes": e.size,
            "compressed_bytes": e.compressed_size, "compression": e.compression,
        })

    sidecars_stored = sidecar_comp.get("stored", 0)

    width_cv = None
    if len(widths) >= 2 and statistics.median(widths) > 0:
        width_cv = statistics.stdev(widths) / statistics.median(widths)

    return ComicReport(
        path=str(info.path),
        kind=info.kind,
        file_size=info.file_size,
        page_count=len(pages),
        total_image_bytes=sum(p.bytes for p in pages),
        formats=formats,
        width_min=min(widths) if widths else None,
        width_median=_median_int(widths),
        width_max=max(widths) if widths else None,
        height_min=min(heights) if heights else None,
        height_median=_median_int(heights),
        height_max=max(heights) if heights else None,
        bpp_median=_median_float(bpps),
        jpeg_quality_min=min(jq) if jq else None,
        jpeg_quality_median=_median_int(jq),
        jpeg_quality_max=max(jq) if jq else None,
        jpeg_subsamplings=subsamplings,
        progressive_count=sum(1 for p in pages if p.jpeg_progressive),
        icc_bytes_total=sum(p.icc_bytes for p in pages),
        exif_bytes_total=sum(p.exif_bytes for p in pages),
        junk_file_count=len(info.junk),
        junk_bytes=sum(e.compressed_size for e in info.junk),
        sidecar_count=sum(1 for e in info.entries if e.is_sidecar and not e.is_empty),
        unknown_file_count=unknown_count,
        unknown_bytes=unknown_bytes_sum,
        empty_file_count=empty_count,
        image_compression=image_comp,
        sidecar_compression=sidecar_comp,
        sidecars_stored=sidecars_stored,
        width_cv=width_cv,
        pages=[{**p.to_dict(), "compression": e.compression}
               for p, e in pages_with_entry] if include_pages else [],
        other_entries=other_entries if include_pages else [],
    )
