"""comicclub command-line interface."""
from __future__ import annotations

import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import click
from rich.console import Console
from rich.progress import (BarColumn, MofNCompleteColumn, Progress, TextColumn,
                           TimeElapsedColumn, TimeRemainingColumn)
from rich.table import Table

from .analyze import analyze_archive
from .archive import walk_comics
from .audit import audit
from .cache import ReportCache
from .repack import have_jpegtran, repack
from .report import render_html

console = Console()


def _default_cache() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "comicclub" / "cache.db"


def _human_bytes(n: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    i, v = 0, float(n)
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{v:.1f} {units[i]}" if v < 10 else f"{v:.0f} {units[i]}"


# Matches audit.py BPP_HEAVY_COMPRESSION and the HTML report.
_LOSSY_FORMATS = {"JPEG", "WEBP", "JPEG 2000", "JPEG2000"}


def _bpp_color(bpp: float | None, fmt: str | None) -> str | None:
    if bpp is None or fmt not in _LOSSY_FORMATS:
        return None
    if bpp < 0.3:
        return "red"
    if bpp < 0.5:
        return "yellow"
    return None


def _fmt_bpp(bpp: float | None, fmt: str | None) -> str:
    if bpp is None:
        return "—"
    color = _bpp_color(bpp, fmt)
    text = f"{bpp:.2f}"
    return f"[{color}]{text}[/{color}]" if color else text


def _resolve_targets(paths: tuple[Path, ...]) -> list[Path]:
    """Expand directories to comic files; leave files alone."""
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            out.extend(walk_comics(p))
        elif p.is_file():
            out.append(p)
        else:
            console.print(f"[yellow]Warning: skipping missing path {p}")
    return out


def _display_root(paths: tuple[Path, ...]) -> Path:
    """Common parent of the user-supplied paths, used as the HTML report root.

    For a single directory: the directory itself.
    For a single file: its parent.
    For many: os.path.commonpath of the resolved paths (or '/' as a last resort).
    """
    resolved = [p.resolve() for p in paths]
    if len(resolved) == 1:
        p = resolved[0]
        return p if p.is_dir() else p.parent
    try:
        return Path(os.path.commonpath([str(p) for p in resolved]))
    except ValueError:
        # Paths on different drives (Windows) — fall back to filesystem root.
        return Path("/")


@click.group()
@click.version_option(package_name="comicclub")
def cli():
    """Audit and losslessly optimize a CBZ/CBR comic collection."""


# ---------------------------------------------------------------------- scan
@cli.command()
@click.argument("paths", nargs=-1, required=True,
                type=click.Path(exists=True, path_type=Path))
@click.option("--cache", type=click.Path(path_type=Path), default=None,
              help="SQLite cache file (default: ~/.cache/comicclub/cache.db)")
@click.option("--jobs", "-j", type=int, default=4, show_default=True,
              help="Concurrent file scans (raise for fast local disk, keep low for NAS)")
@click.option("--force", is_flag=True, help="Ignore cache, re-scan everything")
@click.option("--prune", is_flag=True, help="Remove cache entries for files that no longer exist")
def scan(paths: tuple[Path, ...], cache: Path | None, jobs: int, force: bool, prune: bool):
    """Walk PATHS (files or directories — wildcards supported), analyze every
    CBZ/CBR, populate the cache.

    Prints a summary of severity counts at the end.
    """
    cache_path = cache or _default_cache()
    files = _resolve_targets(paths)
    if not files:
        console.print(f"[yellow]No comic archives found in the given paths")
        return

    with ReportCache(cache_path) as cc:
        if prune:
            removed = cc.prune_missing()
            console.print(f"Pruned {removed} stale cache entries")

        sev = {"error": 0, "warning": 0, "info": 0, "optimize": 0}
        cached = 0
        scanned = 0

        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(), MofNCompleteColumn(),
            TimeElapsedColumn(), TimeRemainingColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Scanning", total=len(files))

            def _process(p: Path):
                if not force:
                    hit = cc.get(p)
                    if hit is not None:
                        return p, hit, True
                rep = analyze_archive(p)
                return p, rep, False

            with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
                futures = [ex.submit(_process, p) for p in files]
                for fut in as_completed(futures):
                    p, rep, was_cached = fut.result()
                    if was_cached:
                        cached += 1
                    else:
                        scanned += 1
                        cc.put(p, rep)
                    worst = {f.severity for f in audit(rep)}
                    for s in sev:
                        if s in worst:
                            sev[s] += 1
                    prog.update(task, advance=1)

        console.print()
        console.print(f"Scanned {scanned}, cached hits {cached}, total {len(files)}")
        tbl = Table(show_header=True, header_style="bold")
        tbl.add_column("Severity")
        tbl.add_column("Comics", justify="right")
        tbl.add_row("[red]errors", str(sev["error"]))
        tbl.add_row("[yellow]warnings", str(sev["warning"]))
        tbl.add_row("[cyan]info", str(sev["info"]))
        tbl.add_row("[green]optimize", str(sev["optimize"]))
        console.print(tbl)


# -------------------------------------------------------------------- report
@cli.command()
@click.argument("paths", nargs=-1, required=True,
                type=click.Path(exists=True, path_type=Path))
@click.option("-o", "--out", type=click.Path(path_type=Path), default=Path("report.html"),
              show_default=True, help="Output HTML file")
@click.option("--cache", type=click.Path(path_type=Path), default=None)
@click.option("--jobs", "-j", type=int, default=4, show_default=True)
@click.option("--title", default="Comic collection audit", show_default=True)
@click.pass_context
def report(ctx: click.Context, paths: tuple[Path, ...], out: Path,
           cache: Path | None, jobs: int, title: str):
    """Scan PATHS (files or directories — wildcards supported) if needed,
    then render an HTML report to OUT.

    Reuses the cache, so re-runs are fast.
    """
    cache_path = cache or _default_cache()
    files = _resolve_targets(paths)
    if not files:
        console.print(f"[yellow]No comic archives found in the given paths")
        return
    display_root = _display_root(paths)

    with ReportCache(cache_path) as cc:
        reports = []
        with Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(), MofNCompleteColumn(),
            TimeElapsedColumn(), TimeRemainingColumn(),
            console=console,
        ) as prog:
            task = prog.add_task("Loading", total=len(files))

            def _get(p):
                rep, was_cached = cc.get_or_compute(p)
                return p, rep, was_cached

            with ThreadPoolExecutor(max_workers=max(1, jobs)) as ex:
                for fut in as_completed([ex.submit(_get, p) for p in files]):
                    p, rep, was_cached = fut.result()
                    if not was_cached:
                        cc.put(p, rep)
                    reports.append(rep)
                    prog.update(task, advance=1)

        reports.sort(key=lambda r: r.path)
        render_html(reports, root=display_root, title=title, out=out)
        console.print(f"\nWrote [green]{out}[/green]  ({len(reports)} comics)")


# ------------------------------------------------------------------- inspect
@cli.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def inspect(path: Path):
    """Detailed per-page analysis of a single comic."""
    rep = analyze_archive(path)
    flags = audit(rep)
    if rep.error:
        console.print(f"[red]Error: {rep.error}")
        sys.exit(1)

    console.print()
    console.print(f"[bold]{path.name}[/bold]  ({rep.kind.upper()}, {_human_bytes(rep.file_size)})")
    console.print(f"  {rep.page_count} pages, {_human_bytes(rep.total_image_bytes)} of images")
    if rep.width_median is not None:
        console.print(f"  width  min/med/max: {rep.width_min} / {rep.width_median} / {rep.width_max}")
        console.print(f"  height min/med/max: {rep.height_min} / {rep.height_median} / {rep.height_max}")
    if rep.bpp_median is not None:
        # Rate the median bpp using the dominant format
        total = sum(rep.formats.values()) or 1
        lossy = sum(v for k, v in rep.formats.items() if k in _LOSSY_FORMATS)
        dominant = "JPEG" if lossy > total / 2 else None
        console.print(f"  median bits/pixel: {_fmt_bpp(rep.bpp_median, dominant)}")
    if rep.jpeg_quality_median is not None:
        console.print(f"  JPEG quality min/med/max: "
                      f"{rep.jpeg_quality_min} / {rep.jpeg_quality_median} / {rep.jpeg_quality_max}")
    if rep.formats:
        console.print(f"  formats: {dict(rep.formats)}")
    if rep.jpeg_subsamplings:
        console.print(f"  JPEG subsampling: {dict(rep.jpeg_subsamplings)}")
    if rep.icc_bytes_total or rep.exif_bytes_total:
        console.print(f"  metadata: ICC {_human_bytes(rep.icc_bytes_total)}, "
                      f"EXIF {_human_bytes(rep.exif_bytes_total)}")
    if rep.junk_file_count:
        console.print(f"  [yellow]junk files: {rep.junk_file_count} "
                      f"({_human_bytes(rep.junk_bytes)})")
    if rep.image_compression:
        console.print(f"  image compression: {dict(rep.image_compression)}")
    if rep.sidecar_compression:
        console.print(f"  sidecar compression: {dict(rep.sidecar_compression)}")

    if flags:
        console.print("\n[bold]Flags[/bold]")
        for f in flags:
            colors = {"error": "red", "warning": "yellow", "info": "cyan", "optimize": "green"}
            console.print(f"  [{colors[f.severity]}]{f.code}[/{colors[f.severity]}]  {f.message}")
    else:
        console.print("\n[green]No flags — this comic looks fine.[/green]")

    console.print(f"\n[bold]Pages ({rep.page_count})[/bold]")
    t = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    t.add_column("#", justify="right")
    t.add_column("name")
    t.add_column("fmt")
    t.add_column("WxH", justify="right")
    t.add_column("mode")
    t.add_column("bytes", justify="right")
    t.add_column("b/px", justify="right")
    t.add_column("Q", justify="right")
    t.add_column("sub")
    t.add_column("zip")
    for i, p in enumerate(rep.pages, 1):
        t.add_row(
            str(i),
            (p["name"].rsplit("/", 1)[-1])[:40],
            p["format"] or "—",
            f"{p['width']}×{p['height']}" if p["width"] else "—",
            p["mode"] or "—",
            _human_bytes(p["bytes"]),
            _fmt_bpp(p["bpp"], p["format"]),
            str(p["jpeg_quality"]) if p["jpeg_quality"] is not None else "—",
            p["jpeg_subsampling"] or "—",
            p.get("compression", "—"),
        )
    console.print(t)

    if rep.other_entries:
        console.print(f"\n[bold]Other files ({len(rep.other_entries)})[/bold]")
        t2 = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
        t2.add_column("name")
        t2.add_column("kind")
        t2.add_column("bytes", justify="right")
        t2.add_column("zip")
        t2.add_column("note")
        for e in rep.other_entries:
            wasted = e["kind"] == "sidecar" and e["compression"] == "stored"
            t2.add_row(
                e["name"],
                e["kind"],
                _human_bytes(e["bytes"]),
                e["compression"],
                "[green]deflate me[/green]" if wasted else "",
            )
        console.print(t2)


# -------------------------------------------------------------------- repack
@cli.command(name="repack")
@click.argument("paths", nargs=-1, required=True,
                type=click.Path(exists=True, path_type=Path))
@click.option("--dry-run", is_flag=True, help="Show projected savings, don't write")
@click.option("--in-place", is_flag=True,
              help="Replace the original (.orig backup kept unless --no-backup)")
@click.option("--no-backup", is_flag=True, help="With --in-place, don't keep .orig backup")
@click.option("--no-jpeg", is_flag=True, help="Skip jpegtran optimization")
@click.option("--no-strip-extras", "--no-junk-strip", "no_strip_extras", is_flag=True,
              help="Keep junk files (__MACOSX, .DS_Store, etc.), unknown files "
                   "(.pdf, .html, .mp3, etc.), and zero-byte files")
def repack_cmd(paths, dry_run, in_place, no_backup, no_jpeg, no_strip_extras):
    """Lossless re-pack of one or more comics (CBR→CBZ, strip extras, jpegtran).

    Image pixel data is never altered. The output is at worst identical to input.
    """
    targets = _resolve_targets(paths)
    if not targets:
        console.print("[yellow]No archives to repack")
        return
    if not have_jpegtran() and not no_jpeg:
        console.print("[yellow]jpegtran not installed — install with `brew install jpeg-turbo`")

    t = Table(show_header=True, header_style="bold")
    t.add_column("File")
    t.add_column("Before", justify="right")
    t.add_column("After", justify="right")
    t.add_column("Saved", justify="right")
    t.add_column("Notes")

    total_before = total_after = 0

    def _process_one(src: Path):
        if dry_run:
            tmp = src.with_name(src.stem + ".__dryrun__.cbz")
            try:
                return repack(src, dst=tmp,
                              optimize_jpegs=not no_jpeg,
                              strip_extras=not no_strip_extras)
            finally:
                tmp.unlink(missing_ok=True)
        if in_place:
            tmp_dst = src.with_name(src.stem + ".__repack__.cbz")
            r = repack(src, dst=tmp_dst,
                       optimize_jpegs=not no_jpeg,
                       strip_extras=not no_strip_extras)
            if r.dst_size < r.src_size or r.converted_cbr_to_cbz:
                final = src.with_suffix(".cbz")
                if not no_backup:
                    backup = src.with_suffix(src.suffix + ".orig")
                    if backup.exists():
                        backup.unlink()
                    src.rename(backup)
                elif src != final:
                    src.unlink()
                tmp_dst.rename(final)
                r.dst = final
            else:
                tmp_dst.unlink(missing_ok=True)
                r.notes.append("Original kept (no savings)")
            return r
        return repack(src, dst=src.with_suffix(".opt.cbz"),
                      optimize_jpegs=not no_jpeg,
                      strip_extras=not no_strip_extras)

    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(), MofNCompleteColumn(),
        TimeElapsedColumn(), TimeRemainingColumn(),
        console=console, transient=False,
    ) as prog:
        # Two-line view: a counter plus a "current file" line whose description
        # we mutate as we go.
        task = prog.add_task("Repacking", total=len(targets))
        current = prog.add_task("", total=None)
        for src in targets:
            prog.update(current, description=f"[dim]{src.name}")
            r = _process_one(src)
            notes = []
            if r.converted_cbr_to_cbz: notes.append("CBR→CBZ")
            if r.junk_files_removed:    notes.append(f"−{r.junk_files_removed} junk")
            if r.unknown_files_removed: notes.append(f"−{r.unknown_files_removed} unknown")
            if r.empty_files_removed:   notes.append(f"−{r.empty_files_removed} empty")
            if r.jpegs_optimized:       notes.append(f"jpegtran ×{r.jpegs_optimized}")
            notes.extend(r.notes)
            t.add_row(
                src.name,
                _human_bytes(r.src_size),
                _human_bytes(r.dst_size),
                f"{_human_bytes(r.bytes_saved)} ({r.pct_saved:.1f}%)",
                ", ".join(notes) or "—",
            )
            total_before += r.src_size
            total_after += r.dst_size
            prog.update(task, advance=1)
        prog.remove_task(current)

    console.print(t)
    saved = total_before - total_after
    pct = (saved / total_before * 100) if total_before else 0
    console.print(f"\nTotal: {_human_bytes(total_before)} → {_human_bytes(total_after)}  "
                  f"saved {_human_bytes(saved)} ({pct:.1f}%)"
                  + ("  [dim](dry run — no files written)[/dim]" if dry_run else ""))


# ---------------------------------------------------------------------- tui
@cli.command()
@click.argument("path", type=click.Path(exists=True, file_okay=False, path_type=Path),
                default=Path.cwd())
@click.option("--cache", type=click.Path(path_type=Path), default=None,
              help="SQLite cache file (default: ~/.cache/comicclub/cache.db)")
def tui(path: Path, cache: Path | None):
    """Interactive browser. Navigate the dir tree, scan, inspect, repack."""
    from .tui import ComicClubApp
    cache_path = cache or _default_cache()
    ComicClubApp(root=path, cache_path=cache_path).run()


if __name__ == "__main__":
    cli()
