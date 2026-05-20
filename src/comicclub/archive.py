"""Unified read interface over CBZ (zip) and CBR (rar) comic archives."""
from __future__ import annotations

import re
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import rarfile

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".jxl", ".avif", ".jp2"}
SIDECAR_SUFFIXES = {".xml", ".txt", ".nfo", ".json"}
JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}
JUNK_PREFIXES = ("__macosx/",)


@dataclass
class Entry:
    """One file inside an archive."""
    name: str
    size: int               # uncompressed size in bytes
    compressed_size: int    # compressed size in bytes
    is_image: bool
    is_sidecar: bool
    is_junk: bool
    compression: str        # "stored", "deflate", "rar", "unknown"

    @property
    def is_other(self) -> bool:
        """True for entries that aren't image, sidecar, or known junk —
        e.g. random PDFs, HTML ads, mp3s, files with no extension."""
        return not (self.is_image or self.is_sidecar or self.is_junk)

    @property
    def is_empty(self) -> bool:
        return self.size == 0


@dataclass
class ArchiveInfo:
    path: Path
    kind: str               # "cbz" or "cbr"
    file_size: int
    entries: list[Entry] = field(default_factory=list)

    @property
    def images(self) -> list[Entry]:
        return [e for e in self.entries if e.is_image]

    @property
    def junk(self) -> list[Entry]:
        return [e for e in self.entries if e.is_junk]


class Archive(Protocol):
    info: ArchiveInfo

    def read(self, name: str) -> bytes: ...
    def close(self) -> None: ...


def _classify(name: str) -> tuple[bool, bool, bool]:
    """Return (is_image, is_sidecar, is_junk) for an archive entry name."""
    lower = name.lower()
    base = lower.rsplit("/", 1)[-1]
    if not base or lower.endswith("/"):
        return False, False, False
    if any(lower.startswith(p) for p in JUNK_PREFIXES) or base in JUNK_NAMES:
        return False, False, True
    suffix = "." + base.rsplit(".", 1)[-1] if "." in base else ""
    if suffix in IMAGE_SUFFIXES:
        return True, False, False
    if suffix in SIDECAR_SUFFIXES:
        return False, True, False
    return False, False, False


_NATURAL_RE = re.compile(r"(\d+)")


def natural_key(s: str) -> list:
    """Sort key that treats digit runs as integers ('p2' < 'p10')."""
    return [int(p) if p.isdigit() else p.lower() for p in _NATURAL_RE.split(s)]


_ZIP_COMPRESSION_NAMES = {
    zipfile.ZIP_STORED: "stored",
    zipfile.ZIP_DEFLATED: "deflate",
    zipfile.ZIP_BZIP2: "bzip2",
    zipfile.ZIP_LZMA: "lzma",
}


class ZipArchive:
    def __init__(self, path: Path):
        self._zf = zipfile.ZipFile(path, "r")
        entries = []
        for zi in self._zf.infolist():
            if zi.is_dir():
                continue
            is_image, is_sidecar, is_junk = _classify(zi.filename)
            entries.append(Entry(
                name=zi.filename,
                size=zi.file_size,
                compressed_size=zi.compress_size,
                is_image=is_image,
                is_sidecar=is_sidecar,
                is_junk=is_junk,
                compression=_ZIP_COMPRESSION_NAMES.get(zi.compress_type, "unknown"),
            ))
        entries.sort(key=lambda e: natural_key(e.name))
        self.info = ArchiveInfo(
            path=path, kind="cbz", file_size=path.stat().st_size, entries=entries,
        )

    def read(self, name: str) -> bytes:
        return self._zf.read(name)

    def close(self) -> None:
        self._zf.close()


class RarArchive:
    def __init__(self, path: Path):
        self._rf = rarfile.RarFile(path, "r")
        entries = []
        for ri in self._rf.infolist():
            if ri.is_dir():
                continue
            is_image, is_sidecar, is_junk = _classify(ri.filename)
            entries.append(Entry(
                name=ri.filename,
                size=ri.file_size,
                compressed_size=ri.compress_size,
                is_image=is_image,
                is_sidecar=is_sidecar,
                is_junk=is_junk,
                compression="rar",
            ))
        entries.sort(key=lambda e: natural_key(e.name))
        self.info = ArchiveInfo(
            path=path, kind="cbr", file_size=path.stat().st_size, entries=entries,
        )

    def read(self, name: str) -> bytes:
        return self._rf.read(name)

    def close(self) -> None:
        self._rf.close()


def is_comic_archive(path: Path) -> bool:
    """Detect by extension; cheap pre-filter for directory walks."""
    return path.suffix.lower() in {".cbz", ".cbr", ".zip", ".rar"}


@contextmanager
def open_archive(path: Path) -> Iterator[Archive]:
    """Open a CBZ or CBR. Sniffs the magic bytes, falls back on extension."""
    suffix = path.suffix.lower()
    with open(path, "rb") as f:
        magic = f.read(4)
    is_zip = magic[:2] == b"PK"
    is_rar = magic[:4] in (b"Rar!", b"\x52\x61\x72\x21")

    archive: Archive
    if is_zip:
        archive = ZipArchive(path)
    elif is_rar:
        archive = RarArchive(path)
    elif suffix in (".cbz", ".zip"):
        archive = ZipArchive(path)
    elif suffix in (".cbr", ".rar"):
        archive = RarArchive(path)
    else:
        raise ValueError(f"Not a recognized comic archive: {path}")
    try:
        yield archive
    finally:
        archive.close()


def walk_comics(root: Path) -> Iterator[Path]:
    """Yield every .cbz/.cbr file under root, sorted naturally."""
    paths = [p for p in root.rglob("*") if p.is_file() and is_comic_archive(p)]
    paths.sort(key=lambda p: natural_key(str(p)))
    yield from paths
