"""Lossless re-pack: CBR→CBZ, strip junk, jpegtran-optimize JPEGs.

All operations are pixel-lossless. Worst case the output is bit-identical
to the input (no savings) — never worse quality.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

# (current_index, total, entry_name) — called per-entry inside the inner loop.
ProgressCallback = Callable[[int, int, str], None]

from .archive import natural_key, open_archive


@dataclass
class RepackResult:
    src: Path
    dst: Path
    src_size: int
    dst_size: int
    converted_cbr_to_cbz: bool = False
    junk_files_removed: int = 0
    junk_bytes_removed: int = 0
    unknown_files_removed: int = 0
    empty_files_removed: int = 0
    jpegs_optimized: int = 0
    jpeg_bytes_saved: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def bytes_saved(self) -> int:
        return self.src_size - self.dst_size

    @property
    def pct_saved(self) -> float:
        return (self.bytes_saved / self.src_size * 100) if self.src_size else 0.0


def have_jpegtran() -> bool:
    return shutil.which("jpegtran") is not None


def _best_zip_method(data: bytes) -> int:
    """Pick STORED or DEFLATE per entry, whichever encodes smaller.

    Real comic JPEGs/PNGs are nearly incompressible — STORED wins. But for
    sidecars (XML, JSON) or oddly-blank images, DEFLATE wins big. Checking
    both costs one deflate per entry; cheap relative to image I/O.
    """
    # Negative wbits gives a raw deflate stream — what ZIP_DEFLATED uses internally.
    c = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    deflated = len(c.compress(data)) + len(c.flush())
    # 5-byte buffer covers the ~constant difference in local header overhead.
    return zipfile.ZIP_DEFLATED if deflated + 5 < len(data) else zipfile.ZIP_STORED


def jpegtran_optimize(data: bytes) -> bytes:
    """Lossless JPEG re-encode: optimize Huffman, make progressive, strip metadata.

    Returns the smaller of original / optimized — never larger.
    """
    try:
        proc = subprocess.run(
            ["jpegtran", "-optimize", "-progressive", "-copy", "none"],
            input=data, capture_output=True, check=True,
        )
        out = proc.stdout
        return out if len(out) < len(data) else data
    except (subprocess.CalledProcessError, FileNotFoundError):
        return data


def repack(
    src: Path,
    *,
    dst: Path | None = None,
    optimize_jpegs: bool = True,
    strip_extras: bool = True,
    convert_cbr: bool = True,
    progress: ProgressCallback | None = None,
) -> RepackResult:
    """Build a re-packed CBZ from src. Writes to dst (or src with .opt.cbz suffix).

    strip_extras: when True, drop entries that aren't real comic content —
    known junk (.DS_Store, __MACOSX/, Thumbs.db), unknown files (.pdf, .html,
    .mp3 etc.), and zero-byte files of any classification. Sidecars and images
    are always preserved.
    """
    src = src.resolve()
    if dst is None:
        # Always emit CBZ; .opt suffix avoids overwriting.
        dst = src.with_suffix(".opt.cbz")
    dst = dst.resolve()
    if dst == src:
        raise ValueError("Refusing to write repacked archive on top of source")

    result = RepackResult(src=src, dst=dst, src_size=src.stat().st_size, dst_size=0)
    do_jpegtran = optimize_jpegs and have_jpegtran()
    if optimize_jpegs and not do_jpegtran:
        result.notes.append("jpegtran not found — skipping JPEG optimization")

    # Stream into a temp file, then atomic move on success.
    tmp_fd, tmp_path_s = tempfile.mkstemp(prefix=".comicclub.", suffix=".cbz", dir=dst.parent)
    os.close(tmp_fd)  # zipfile.ZipFile takes a path; we just needed exclusive create.
    tmp_path = Path(tmp_path_s)
    try:
        with open_archive(src) as arc:
            if arc.info.kind == "cbr" and convert_cbr:
                result.converted_cbr_to_cbz = True

            def _is_extra(e):
                return strip_extras and (e.is_junk or e.is_other or e.is_empty)

            # Stable natural order, extras filtered, then process.
            keep = [e for e in arc.info.entries if not _is_extra(e)]
            keep.sort(key=lambda e: natural_key(e.name))

            removed = [e for e in arc.info.entries if _is_extra(e)]
            result.junk_files_removed = sum(1 for e in removed if e.is_junk)
            result.junk_bytes_removed = sum(e.compressed_size for e in removed if e.is_junk)
            result.unknown_files_removed = sum(
                1 for e in removed if e.is_other and not e.is_empty
            )
            result.empty_files_removed = sum(1 for e in removed if e.is_empty)

            with zipfile.ZipFile(tmp_path, "w") as zf:
                total = len(keep)
                for idx, entry in enumerate(keep, 1):
                    if progress is not None:
                        progress(idx, total, entry.name)
                    data = arc.read(entry.name)
                    name = entry.name
                    is_jpeg = name.lower().endswith((".jpg", ".jpeg"))
                    if entry.is_image and is_jpeg and do_jpegtran:
                        new_data = jpegtran_optimize(data)
                        if len(new_data) < len(data):
                            result.jpegs_optimized += 1
                            result.jpeg_bytes_saved += len(data) - len(new_data)
                        data = new_data
                    method = _best_zip_method(data)
                    if method == zipfile.ZIP_DEFLATED:
                        zf.writestr(name, data, compress_type=method, compresslevel=9)
                    else:
                        zf.writestr(name, data, compress_type=method)

        result.dst_size = tmp_path.stat().st_size
        # If the new archive is larger or identical-sized and no junk was stripped, surface that.
        if result.dst_size >= result.src_size and result.junk_files_removed == 0 \
                and result.jpegs_optimized == 0 and not result.converted_cbr_to_cbz:
            result.notes.append("No savings possible — output is the same size or larger")
        shutil.move(tmp_path, dst)
        return result
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
