"""Textual-based interactive browser for the comic collection.

Layout:
   ┌────────────┬──────────────────────────────────┐
   │  Dir Tree  │  Comic Table                     │
   │            ├──────────────────────────────────┤
   │            │  Detail panel                    │
   └────────────┴──────────────────────────────────┘

Keys are listed in the footer. Backed by the same analyze/audit/repack core
as the CLI, so cache + scan results are shared between modes.
"""
from __future__ import annotations

from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (Button, DataTable, DirectoryTree, Footer, Header,
                             Label, ProgressBar, Static, Tree)

from .analyze import ComicReport, analyze_archive
from .archive import is_comic_archive, walk_comics
from .audit import audit
from .cache import ReportCache
from .repack import have_jpegtran, repack


# ---------- helpers ---------------------------------------------------------

_LOSSY_FORMATS = {"JPEG", "WEBP", "JPEG 2000", "JPEG2000"}


def _human_bytes(n: int | None) -> str:
    if n is None:
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    i, v = 0, float(n)
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{v:.1f} {units[i]}" if v < 10 else f"{v:.0f} {units[i]}"


def _bpp_text(bpp: float | None, dominant_lossy: bool) -> Text:
    if bpp is None:
        return Text("—")
    s = f"{bpp:.2f}"
    if not dominant_lossy:
        return Text(s)
    if bpp < 0.3:
        return Text(s, style="bold red")
    if bpp < 0.5:
        return Text(s, style="bold yellow")
    return Text(s)


def _dominant_lossy(rep: ComicReport) -> bool:
    total = sum(rep.formats.values()) or 1
    lossy = sum(v for k, v in rep.formats.items() if k in _LOSSY_FORMATS)
    return lossy > total / 2


def _worst_severity(rep: ComicReport) -> str | None:
    sevs = [f.severity for f in audit(rep)]
    for s in ("error", "warning", "optimize", "info"):
        if s in sevs:
            return s
    return None


_SEV_STYLE = {
    "error": "bold red",
    "warning": "bold yellow",
    "optimize": "bold green",
    "info": "bold cyan",
}


def _flags_text(rep: ComicReport) -> Text:
    parts = []
    for f in audit(rep):
        parts.append(Text(f.code, style=_SEV_STYLE.get(f.severity, "")))
        parts.append(Text(" "))
    if not parts:
        return Text("clean", style="dim")
    parts.pop()
    return Text("").join(parts)


# ---------- dir-only tree ---------------------------------------------------


class DirsOnly(DirectoryTree):
    """Directory tree that hides non-directory entries to reduce clutter."""

    def filter_paths(self, paths):
        return [p for p in paths if p.is_dir() and not p.name.startswith(".")]


# ---------- inspect modal ---------------------------------------------------


class InspectScreen(ModalScreen):
    """Full-screen detail view for a single comic — same data as `inspect`."""

    BINDINGS = [Binding("escape,q", "dismiss", "Close")]

    DEFAULT_CSS = """
    InspectScreen { align: center middle; }
    InspectScreen > Vertical {
        width: 95%; height: 95%;
        border: thick $primary; background: $surface;
    }
    InspectScreen Label.title { text-style: bold; padding: 0 1; }
    InspectScreen Static.summary { padding: 0 1; height: auto; }
    InspectScreen DataTable { height: 1fr; }
    """

    def __init__(self, report: ComicReport):
        super().__init__()
        self.report = report

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self.report.path, classes="title")
            yield Static(self._summary_text(), classes="summary")
            yield DataTable(id="pages")

    def _summary_text(self) -> Text:
        r = self.report
        lines = [
            f"{r.kind.upper()}  {_human_bytes(r.file_size)}   {r.page_count} pages   "
            f"width {r.width_min}–{r.width_max} (med {r.width_median})   "
            f"bpp {r.bpp_median:.2f}  JPEG Q {r.jpeg_quality_min}/{r.jpeg_quality_median}/{r.jpeg_quality_max}"
            if r.bpp_median is not None and r.jpeg_quality_median is not None else
            f"{r.kind.upper()}  {_human_bytes(r.file_size)}   {r.page_count} pages",
            "",
            "Flags:",
        ]
        out = Text("\n".join(lines) + "\n")
        for f in audit(r):
            out.append(f.code, style=_SEV_STYLE.get(f.severity, ""))
            out.append(f"  {f.message}\n")
        if r.other_entries:
            out.append("\nOther files:\n")
            for e in r.other_entries:
                wasted = e["kind"] == "sidecar" and e["compression"] == "stored"
                line = f"  {e['name']}  ({e['kind']}, {_human_bytes(e['bytes'])}, {e['compression']})"
                out.append(line + ("  DEFLATE ME\n" if wasted else "\n"),
                           style="green" if wasted else "")
        return out

    def on_mount(self) -> None:
        table = self.query_one("#pages", DataTable)
        table.add_columns("#", "Name", "Fmt", "W×H", "Mode", "Bytes", "b/px", "Q", "Sub", "ZIP")
        dominant_lossy = _dominant_lossy(self.report)
        for i, p in enumerate(self.report.pages, 1):
            wh = f"{p['width']}×{p['height']}" if p["width"] else "—"
            table.add_row(
                str(i),
                p["name"].rsplit("/", 1)[-1],
                p["format"] or "—",
                wh,
                p["mode"] or "—",
                _human_bytes(p["bytes"]),
                _bpp_text(p["bpp"], (p["format"] in _LOSSY_FORMATS)),
                str(p["jpeg_quality"]) if p["jpeg_quality"] is not None else "—",
                p["jpeg_subsampling"] or "—",
                p.get("compression", "—"),
            )

    def action_dismiss(self) -> None:
        self.app.pop_screen()


# ---------- scan progress modal ---------------------------------------------


class ScanScreen(ModalScreen):
    """Scan a list of files with prominent progress feedback.

    Modal so the user can't miss it. Returns the list of updated reports
    to the App, which applies them to the in-memory comics list.
    """

    BINDINGS = [Binding("escape", "close", "Close")]

    DEFAULT_CSS = """
    ScanScreen { align: center middle; }
    ScanScreen > Vertical {
        width: 80%; max-height: 80%;
        border: thick $accent; background: $surface; padding: 1;
    }
    ScanScreen Label.title { text-style: bold; padding-bottom: 1; }
    ScanScreen Static#current { height: 1; padding: 0 1; color: $accent; }
    ScanScreen ProgressBar { margin-top: 1; }
    ScanScreen Static#log { height: 1fr; padding: 1 1 0 1; overflow-y: auto; }
    ScanScreen Horizontal#actions { dock: bottom; height: auto; padding-top: 1; }
    """

    def __init__(self, files: list[Path], cache: ReportCache):
        super().__init__()
        self.files = files
        self.cache = cache
        self.results: list[tuple[Path, ComicReport]] = []
        self._done = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"Scanning {len(self.files)} comic(s)…", classes="title")
            yield Static("Starting…", id="current")
            yield ProgressBar(id="prog", total=len(self.files), show_eta=True)
            yield Static("", id="log")
            with Horizontal(id="actions"):
                yield Button("Close", id="close", disabled=True)

    def on_mount(self) -> None:
        self.run_scan()

    @work(thread=True)
    def run_scan(self) -> None:
        log_lines: list[str] = []
        for i, f in enumerate(self.files, 1):
            self.app.call_from_thread(self._set_current,
                                      f"[{i}/{len(self.files)}] {f.name}")
            try:
                rep = analyze_archive(f)
                self.cache.put(f, rep)
                self.results.append((f, rep))
                flag_codes = [fl.code for fl in audit(rep)]
                tag = "✓" if not flag_codes else "!"
                log_lines.append(f"{tag} {f.name}  {', '.join(flag_codes) if flag_codes else 'clean'}")
            except Exception as e:
                log_lines.append(f"✗ {f.name}  ERROR: {type(e).__name__}: {e}")
            self.app.call_from_thread(self._advance, log_lines)
        self.app.call_from_thread(self._complete)

    def _set_current(self, text: str) -> None:
        self.query_one("#current", Static).update(text)

    def _advance(self, log_lines: list[str]) -> None:
        self.query_one("#prog", ProgressBar).advance(1)
        # Tail-show the last ~12 lines so the log doesn't push everything offscreen.
        self.query_one("#log", Static).update("\n".join(log_lines[-12:]))

    def _complete(self) -> None:
        self._done = True
        self.query_one("#current", Static).update(
            f"Done. {len(self.results)} comic(s) scanned."
        )
        self.query_one(Label).update("Scan complete")
        close = self.query_one("#close", Button)
        close.disabled = False
        close.variant = "primary"
        close.focus()

    def action_close(self) -> None:
        # Allow escape even mid-scan (worker has already cached completed files).
        self.dismiss({"results": self.results, "done": self._done})

    @on(Button.Pressed, "#close")
    def _on_close(self) -> None:
        self.action_close()


# ---------- repack confirm modal --------------------------------------------


class RepackScreen(ModalScreen):
    """Repack confirm + live execution. The modal stays up the entire time so
    the user always sees what's happening — no "did anything happen?" moment.

    Phases:
      1. previewing : background dry-run computes projected savings
      2. ready      : preview done; Go/Cancel/backup-toggle buttons enabled
      3. running    : Go pressed; preview replaced with progress bar + log
      4. done       : worker finished; only Close button remains
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "go", "Confirm"),
        Binding("b", "toggle_backup", "Toggle backup"),
        Binding("f", "toggle_filter", "Toggle filter"),
    ]

    DEFAULT_CSS = """
    RepackScreen { align: center middle; }
    RepackScreen > Vertical {
        width: 80%; max-height: 80%;
        border: thick $accent; background: $surface; padding: 1;
    }
    RepackScreen Label.title { text-style: bold; padding-bottom: 1; }
    RepackScreen Static#preview { height: 1fr; overflow-y: auto; }
    RepackScreen ProgressBar#prog { height: 1; margin-top: 1; display: none; }
    RepackScreen Static#current { height: 1; padding: 0 1; color: $accent; }
    RepackScreen Horizontal#actions { dock: bottom; height: auto; padding-top: 1; }
    RepackScreen Button { margin-right: 2; }
    """

    def __init__(self, targets: list[Path], cache: ReportCache):
        super().__init__()
        self._all_targets = list(targets)
        self.targets: list[Path] = list(targets)  # active subset after filter
        self.cache = cache
        # Defaults chosen for bulk operation on a NAS collection:
        #  - filter on:  skip files where repack can't actually help (quality issues,
        #                already-optimized) to avoid wasting reads
        #  - backup off: bulk runs would otherwise duplicate gigabytes per session
        self.filter_optimize_only = True
        self.keep_backup = False
        self._phase = "previewing"
        self._replacements: list[tuple[Path, Path, ComicReport]] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self._title_text(), classes="title")
            yield Static("", id="current")
            yield Static("Running dry-run preview…", id="preview")
            yield ProgressBar(id="prog", total=max(1, len(self.targets)), show_eta=False)
            with Horizontal(id="actions"):
                yield Button("Go", id="go", variant="primary", disabled=True)
                yield Button("Cancel", id="cancel")
                yield Button(self._filter_label(), id="filter")
                yield Button(self._backup_label(), id="backup")

    def _title_text(self) -> str:
        n_active = len(self.targets)
        n_total = len(self._all_targets)
        if self.filter_optimize_only and n_active < n_total:
            return f"Repack {n_active} of {n_total} comic(s) in-place  (filter: optimize only)"
        return f"Repack {n_active} comic(s) in-place"

    def _backup_label(self) -> str:
        mark = "■" if self.keep_backup else "□"
        return f"{mark}  Make .orig backup  (b)"

    def _filter_label(self) -> str:
        mark = "■" if self.filter_optimize_only else "□"
        return f"{mark}  Skip non-optimizable  (f)"

    def _apply_toggle_variant(self, button_id: str, on: bool) -> None:
        btn = self.query_one(f"#{button_id}", Button)
        btn.variant = "success" if on else "default"

    def on_mount(self) -> None:
        # Reflect default toggle states visually before the user touches anything.
        self._apply_toggle_variant("filter", self.filter_optimize_only)
        self._apply_toggle_variant("backup", self.keep_backup)
        self._recompute_active()
        self._rerun_preview()

    def _recompute_active(self) -> None:
        """Apply filter to _all_targets, populating self.targets."""
        if not self.filter_optimize_only:
            self.targets = list(self._all_targets)
            return
        filtered: list[Path] = []
        for p in self._all_targets:
            rep = self.cache.get(p) if hasattr(self, "cache") else None
            # If we have no audit info, include — let the dry-run reveal whether
            # repack helps. Better to over-include than silently skip.
            if rep is None:
                filtered.append(p)
                continue
            flags = audit(rep)
            if any(f.severity == "optimize" for f in flags):
                filtered.append(p)
        self.targets = filtered

    def _rerun_preview(self) -> None:
        """Cancel current preview state and start a fresh dry-run for the active list."""
        self._phase = "previewing"
        self.query_one("#go", Button).disabled = True
        self.query_one(Label).update(self._title_text())
        prog = self.query_one("#prog", ProgressBar)
        prog.update(total=max(1, len(self.targets)), progress=0)
        prog.display = False
        if not self.targets:
            self.query_one("#preview", Static).update(
                "No files to repack with current filter.\n"
                "Press [b]f[/b] to include non-optimizable files."
            )
            self.query_one("#current", Static).update("")
            return
        self.query_one("#preview", Static).update("Running dry-run preview…")
        self.run_dry_run()

    # ---------- phase 1: dry-run preview ----------
    @work(thread=True)
    def run_dry_run(self) -> None:
        snapshot = list(self.targets)   # capture so a toggle mid-run is safe
        lines: list[str] = []
        total_before = total_after = 0
        for i, src in enumerate(snapshot, 1):
            self.app.call_from_thread(
                self._set_current, f"Previewing {i}/{len(snapshot)}: {src.name}"
            )
            tmp = src.with_name(src.stem + ".__dryrun__.cbz")
            try:
                r = repack(src, dst=tmp,
                           optimize_jpegs=have_jpegtran(),
                           strip_extras=True)
                lines.append(
                    f"{src.name}: {_human_bytes(r.src_size)} → {_human_bytes(r.dst_size)}  "
                    f"({r.pct_saved:+.1f}%)"
                )
                total_before += r.src_size
                total_after += r.dst_size
            except Exception as e:
                lines.append(f"{src.name}: [error] {e}")
            finally:
                tmp.unlink(missing_ok=True)
        saved = total_before - total_after
        pct = (saved / total_before * 100) if total_before else 0
        lines.append(f"\nTotal: {_human_bytes(total_before)} → {_human_bytes(total_after)}  "
                     f"saved {_human_bytes(saved)} ({pct:+.1f}%)")
        # If the active list changed while we ran, ignore this result.
        if snapshot != self.targets:
            return
        self.app.call_from_thread(self._preview_ready, "\n".join(lines))

    def _preview_ready(self, text: str) -> None:
        self._phase = "ready"
        self.query_one("#preview", Static).update(text)
        if self.targets:
            self.query_one("#current", Static).update("Press Enter to repack, Esc to cancel.")
            go = self.query_one("#go", Button)
            go.disabled = False
            go.focus()
        else:
            self.query_one("#current", Static).update(
                "Nothing to repack with current filter."
            )

    # ---------- phase 3: running ----------
    @work(thread=True)
    def run_repack(self) -> None:
        snapshot = list(self.targets)
        total = len(snapshot)
        log_lines: list[str] = []
        for i, src in enumerate(snapshot, 1):
            def page_progress(idx: int, total_pages: int, name: str, _src=src, _i=i):
                short = name.rsplit("/", 1)[-1]
                self.app.call_from_thread(
                    self._set_current,
                    f"[{_i}/{total}] {_src.name}  •  {idx}/{total_pages}  {short}",
                )
            try:
                tmp_dst = src.with_name(src.stem + ".__repack__.cbz")
                r = repack(src, dst=tmp_dst,
                           optimize_jpegs=have_jpegtran(),
                           strip_extras=True,
                           progress=page_progress)
                if r.dst_size < r.src_size or r.converted_cbr_to_cbz:
                    final = src.with_suffix(".cbz")
                    if self.keep_backup:
                        backup = src.with_suffix(src.suffix + ".orig")
                        if backup.exists():
                            backup.unlink()
                        src.rename(backup)
                    elif src != final:
                        src.unlink()
                    tmp_dst.rename(final)
                    new_rep = analyze_archive(final)
                    self.app.cache.put(final, new_rep)
                    self._replacements.append((src, final, new_rep))
                    log_lines.append(
                        f"✓ {src.name} → {final.name}  "
                        f"({_human_bytes(r.src_size)} → {_human_bytes(r.dst_size)}, {r.pct_saved:+.1f}%)"
                    )
                else:
                    tmp_dst.unlink(missing_ok=True)
                    log_lines.append(f"= {src.name}  (no savings; kept original)")
            except Exception as e:
                log_lines.append(f"✗ {src.name}  ERROR: {e}")
            self.app.call_from_thread(self._advance, "\n".join(log_lines))
        self.app.call_from_thread(self._repack_complete, "\n".join(log_lines))

    def _enter_running(self) -> None:
        self._phase = "running"
        self.query_one("#preview", Static).update("")
        prog = self.query_one("#prog", ProgressBar)
        prog.update(total=len(self.targets), progress=0)
        prog.display = True
        self.query_one("#go", Button).disabled = True
        self.query_one("#backup", Button).disabled = True
        self.query_one("#filter", Button).disabled = True
        cancel_btn = self.query_one("#cancel", Button)
        cancel_btn.disabled = True   # in-flight cancel mid-page would corrupt state
        cancel_btn.label = "Working…"
        self.query_one(Label).update(f"Repacking {len(self.targets)} comic(s)…")
        self.query_one("#current", Static).update("Starting…")

    def _advance(self, log_text: str) -> None:
        self.query_one("#prog", ProgressBar).advance(1)
        self.query_one("#preview", Static).update(log_text)

    def _repack_complete(self, log_text: str) -> None:
        self._phase = "done"
        self.query_one("#current", Static).update(
            f"Done. {len(self._replacements)} file(s) updated."
        )
        self.query_one(Label).update("Repack complete")
        cancel_btn = self.query_one("#cancel", Button)
        cancel_btn.disabled = False
        cancel_btn.label = "Close"
        cancel_btn.variant = "primary"

    # ---------- actions ----------
    def action_toggle_backup(self) -> None:
        if self._phase != "ready":
            return
        self.keep_backup = not self.keep_backup
        self.query_one("#backup", Button).label = self._backup_label()
        self._apply_toggle_variant("backup", self.keep_backup)

    def action_toggle_filter(self) -> None:
        if self._phase not in ("ready", "previewing"):
            return
        self.filter_optimize_only = not self.filter_optimize_only
        self.query_one("#filter", Button).label = self._filter_label()
        self._apply_toggle_variant("filter", self.filter_optimize_only)
        self._recompute_active()
        self._rerun_preview()

    def action_go(self) -> None:
        if self._phase != "ready":
            return
        self._enter_running()
        self.run_repack()

    def action_cancel(self) -> None:
        if self._phase == "running":
            return   # button is disabled during execution
        self.dismiss({"replacements": self._replacements})

    def _set_current(self, text: str) -> None:
        self.query_one("#current", Static).update(text)

    @on(Button.Pressed, "#go")
    def _on_go(self) -> None:
        self.action_go()

    @on(Button.Pressed, "#cancel")
    def _on_cancel(self) -> None:
        self.action_cancel()

    @on(Button.Pressed, "#backup")
    def _on_backup(self) -> None:
        self.action_toggle_backup()

    @on(Button.Pressed, "#filter")
    def _on_filter(self) -> None:
        self.action_toggle_filter()


# ---------- main app --------------------------------------------------------


class ComicClubApp(App):
    """Interactive comic collection browser."""

    CSS = """
    Screen { layout: vertical; }
    #body { height: 1fr; }
    #tree-pane { width: 35%; min-width: 24; border-right: solid $primary 50%; }
    #right-pane { width: 1fr; }
    #table { height: 1fr; }
    #detail { height: 12; border-top: solid $primary 50%; padding: 0 1; }
    #status-row { dock: bottom; height: 1; background: $boost; color: $text; }
    #status { width: 1fr; padding: 0 1; text-style: bold; }
    #progress { width: 50; padding: 0 1; }
    #progress > Bar > .bar--bar { color: $success; }
    #progress > Bar > .bar--complete { color: $success; }
    DataTable > .datatable--cursor { background: $accent; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit", priority=True),
        Binding("s", "scan", "Scan dir", priority=True),
        Binding("i", "inspect", "Inspect", priority=True),
        Binding("r", "repack", "Repack", priority=True),
        Binding("space", "toggle_select", "Select", priority=True),
        Binding("a", "select_all", "Select all", priority=True),
        Binding("o", "toggle_auto_open", "Auto-open", priority=True),
        Binding("tab", "switch_focus", "Focus", show=False),
    ]

    def __init__(self, root: Path, cache_path: Path):
        super().__init__()
        self.root = root.resolve()
        self.cache_path = cache_path
        self.cache = ReportCache(cache_path)
        # Per-directory comic state, keyed by absolute dir path.
        self.current_dir: Path | None = None
        self.comics: list[ComicReport] = []          # comics in current_dir
        self.selected: set[str] = set()              # absolute file paths (table)
        self.folder_selection: set[str] = set()      # absolute dir paths (tree)
        # When on, moving the cursor through the tree auto-loads each folder's
        # comics into the table — no need to press Enter to drill in. Toggle: o.
        self.auto_open = True

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Horizontal(id="body"):
            yield DirsOnly(str(self.root), id="tree-pane")
            with Vertical(id="right-pane"):
                yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
                yield Static("", id="detail")
        with Horizontal(id="status-row"):
            yield Static("Ready.", id="status")
            yield ProgressBar(id="progress", total=100, show_eta=False)
        yield Footer()

    def on_mount(self) -> None:
        self.title = "comicclub"
        self.sub_title = str(self.root)
        table = self.query_one("#table", DataTable)
        table.add_columns("Sel", "File", "Size", "Pgs", "Width", "B/PX", "JPEG Q", "Flags")
        # Hide the progress bar until a scan/repack starts.
        self.query_one("#progress", ProgressBar).display = False
        self._load_dir(self.root)

    # ----- tree -----
    @on(DirectoryTree.DirectorySelected)
    def _on_dir_selected(self, event: DirectoryTree.DirectorySelected) -> None:
        # Enter on a tree node: always load (regardless of auto_open).
        self._load_dir(Path(str(event.path)))

    @on(Tree.NodeHighlighted)
    def _on_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        """In auto-open mode, just moving the cursor loads the folder's comics."""
        if not self.auto_open:
            return
        path = self._node_path(event.node)
        if path is None or not path.is_dir():
            return
        # Skip if it's the same folder we're already showing (avoids redundant
        # reloads as the user navigates within the same dir's children).
        if self.current_dir is not None and self.current_dir == path.resolve():
            return
        self._load_dir(path)

    @on(Tree.NodeExpanded)
    def _on_node_expanded(self, event: Tree.NodeExpanded) -> None:
        """Re-apply selection marks to newly-loaded children."""
        if not self.folder_selection:
            return
        for child in event.node.children:
            self._restyle_node(child)

    # ----- table cursor / selection -----
    @on(DataTable.RowHighlighted, "#table")
    def _on_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._refresh_detail()

    # ----- status / progress -----
    def _status(self, text: str) -> None:
        self.query_one("#status", Static).update(text)

    def _progress_show(self, total: int) -> None:
        bar = self.query_one("#progress", ProgressBar)
        bar.update(total=total, progress=0)
        bar.display = True

    def _progress_advance(self, n: int = 1) -> None:
        self.query_one("#progress", ProgressBar).advance(n)

    def _progress_hide(self) -> None:
        self.query_one("#progress", ProgressBar).display = False

    # ----- load comics for the current directory (cached only) -----
    def _load_dir(self, path: Path) -> None:
        self.current_dir = path.resolve()
        self.selected.clear()
        # Show cached results immediately; press `s` to scan if missing.
        self.comics = []
        for f in sorted(p for p in path.iterdir() if p.is_file() and is_comic_archive(p)):
            cached = self.cache.get(f)
            if cached is not None:
                self.comics.append(cached)
            else:
                # Placeholder report so the row shows up but is marked unscanned.
                self.comics.append(_unscanned_placeholder(f))
        self._refresh_table()
        unscanned = sum(1 for r in self.comics if _is_unscanned(r))
        total = len(self.comics)
        self._status(
            f"{total} comic(s) in {path.name}  "
            + (f"({unscanned} unscanned — press s)" if unscanned else "(all cached)")
            + ("  [no comics]" if total == 0 else "")
        )

    def _refresh_table(self) -> None:
        """Full rebuild — preserves cursor row if the row count is unchanged."""
        table = self.query_one("#table", DataTable)
        saved_cursor = table.cursor_row
        table.clear()
        for r in self.comics:
            table.add_row(*self._row_cells(r), key=r.path)
        # Restore cursor if still in range.
        if saved_cursor is not None and self.comics:
            table.move_cursor(row=min(saved_cursor, len(self.comics) - 1))
        self._refresh_detail()

    def _row_cells(self, r: ComicReport) -> tuple:
        sel = "■" if r.path in self.selected else ""
        name = Path(r.path).name
        sev = _worst_severity(r)
        file_text = Text(name, style=_SEV_STYLE.get(sev, "") if sev else "")
        flags = Text("unscanned", style="dim") if _is_unscanned(r) else _flags_text(r)
        bpp = _bpp_text(r.bpp_median, _dominant_lossy(r))
        return (
            sel, file_text,
            _human_bytes(r.file_size),
            str(r.page_count) if not _is_unscanned(r) else "—",
            str(r.width_median) if r.width_median else "—",
            bpp,
            str(r.jpeg_quality_median) if r.jpeg_quality_median is not None else "—",
            flags,
        )

    def _update_row_in_place(self, row_idx: int, r: ComicReport) -> None:
        """Update an existing row's cells without rebuilding the table."""
        table = self.query_one("#table", DataTable)
        for col, value in enumerate(self._row_cells(r)):
            table.update_cell_at((row_idx, col), value)

    def _refresh_detail(self) -> None:
        table = self.query_one("#table", DataTable)
        detail = self.query_one("#detail", Static)
        # Lead with selection summary when anything is selected — gives the
        # user a clear "this is what scan/repack will hit" signal.
        sel_lines: list[Text] = []
        if self.folder_selection or self.selected:
            header = Text()
            header.append(self._selection_summary() + "\n", style="bold green")
            if self.folder_selection:
                for d in sorted(self.folder_selection):
                    header.append(f"  ■ {Path(d).name}\n", style="green")
            sel_lines.append(header)
        if not self.comics or table.cursor_row is None or table.cursor_row >= len(self.comics):
            if sel_lines:
                detail.update(Text().join(sel_lines))
            else:
                detail.update("")
            return
        r = self.comics[table.cursor_row]
        text = Text()
        # Prepend selection summary so the user always sees what's queued for actions.
        for s in sel_lines:
            text.append_text(s)
            text.append("\n")
        if _is_unscanned(r):
            text.append("Unscanned — press s to scan this directory.", style="dim")
            detail.update(text)
            return
        text.append(f"{Path(r.path).name}\n", style="bold")
        text.append(f"{r.kind.upper()}  {_human_bytes(r.file_size)}   {r.page_count} pages")
        if r.width_median is not None:
            text.append(f"   width med {r.width_median}")
        if r.bpp_median is not None:
            text.append("   bpp ")
            text.append_text(_bpp_text(r.bpp_median, _dominant_lossy(r)))
        if r.jpeg_quality_median is not None:
            text.append(f"   JPEG Q {r.jpeg_quality_median}")
        text.append("\n\n")
        flags = audit(r)
        if not flags:
            text.append("No flags — this comic looks fine.\n", style="green")
        else:
            for f in flags:
                text.append(f"{f.code}  ", style=_SEV_STYLE.get(f.severity, ""))
                text.append(f"{f.message}\n")
        detail.update(text)

    # ----- actions -----
    def action_switch_focus(self) -> None:
        if self.focused is None or self.focused.id == "table":
            self.query_one("DirsOnly").focus()
        else:
            self.query_one("#table", DataTable).focus()

    def action_toggle_auto_open(self) -> None:
        self.auto_open = not self.auto_open
        state = "on" if self.auto_open else "off"
        self._status(f"Auto-open folders: {state}")

    def _tree_focused(self) -> bool:
        return self.focused is not None and isinstance(self.focused, DirectoryTree)

    def _node_path(self, node) -> Path | None:
        """Get the filesystem path of a DirectoryTree node (data shape varies)."""
        data = node.data
        if data is None:
            return None
        if isinstance(data, Path):
            return data
        return getattr(data, "path", None)

    def action_toggle_select(self) -> None:
        if self._tree_focused():
            self._tree_toggle_cursor()
        else:
            self._table_toggle_cursor()

    def _table_toggle_cursor(self) -> None:
        table = self.query_one("#table", DataTable)
        if not self.comics or table.cursor_row is None:
            return
        row_idx = table.cursor_row
        r = self.comics[row_idx]
        if r.path in self.selected:
            self.selected.discard(r.path)
            new_sel = ""
        else:
            self.selected.add(r.path)
            new_sel = "■"
        table.update_cell_at((row_idx, 0), new_sel)
        self._status(self._selection_summary())

    def _tree_toggle_cursor(self) -> None:
        tree = self.query_one(DirsOnly)
        node = tree.cursor_node
        if node is None:
            return
        path = self._node_path(node)
        if path is None or not path.is_dir():
            return
        key = str(path.resolve())
        if key in self.folder_selection:
            self.folder_selection.discard(key)
        else:
            self.folder_selection.add(key)
        self._restyle_node(node)
        self._status(self._selection_summary())
        self._refresh_detail()

    def action_select_all(self) -> None:
        if self._tree_focused():
            self._tree_select_all_siblings()
        else:
            self._table_select_all()

    def _table_select_all(self) -> None:
        if not self.comics:
            return
        table = self.query_one("#table", DataTable)
        all_paths = {r.path for r in self.comics}
        if all_paths.issubset(self.selected):
            self.selected -= all_paths
            new_sel = ""
        else:
            self.selected |= all_paths
            new_sel = "■"
        for i in range(len(self.comics)):
            table.update_cell_at((i, 0), new_sel)
        self._status(self._selection_summary())

    def _tree_select_all_siblings(self) -> None:
        """Toggle selection of every sibling at the cursor's depth (including self)."""
        tree = self.query_one(DirsOnly)
        node = tree.cursor_node
        if node is None or node.parent is None:
            return
        sibling_paths = []
        for sib in node.parent.children:
            p = self._node_path(sib)
            if p is not None and p.is_dir():
                sibling_paths.append((sib, str(p.resolve())))
        if not sibling_paths:
            return
        all_keys = {k for _, k in sibling_paths}
        if all_keys.issubset(self.folder_selection):
            self.folder_selection -= all_keys
        else:
            self.folder_selection |= all_keys
        for sib_node, _ in sibling_paths:
            self._restyle_node(sib_node)
        self._status(self._selection_summary())
        self._refresh_detail()

    def _restyle_node(self, node) -> None:
        """Prefix selected dir nodes with a marker so they're visually distinct."""
        path = self._node_path(node)
        if path is None:
            return
        name = path.name or str(path)
        if str(path.resolve()) in self.folder_selection:
            node.label = Text(f"■ {name}", style="bold green")
        else:
            node.label = Text(name)

    def _selection_summary(self) -> str:
        parts = []
        if self.folder_selection:
            parts.append(f"{len(self.folder_selection)} folder(s)")
        if self.selected:
            parts.append(f"{len(self.selected)} comic(s)")
        return "Selected: " + ", ".join(parts) if parts else "Ready."

    def _gather_targets(self) -> list[Path]:
        """Files to act on, in priority order:
           1. Every comic under each tree-selected folder (recursive)
           2. Every table-multi-selected comic
           3. Fallback: every comic in the current folder (the table contents)
        """
        seen: set[str] = set()
        out: list[Path] = []
        for d in sorted(self.folder_selection):
            folder = Path(d)
            if folder.is_dir():
                for f in walk_comics(folder):
                    k = str(f.resolve())
                    if k not in seen:
                        out.append(f)
                        seen.add(k)
        for p_str in self.selected:
            k = str(Path(p_str).resolve())
            if k not in seen and Path(p_str).exists():
                out.append(Path(p_str))
                seen.add(k)
        if not out:
            for r in self.comics:
                k = str(Path(r.path).resolve())
                if k not in seen and Path(r.path).exists():
                    out.append(Path(r.path))
                    seen.add(k)
        return out

    def action_inspect(self) -> None:
        table = self.query_one("#table", DataTable)
        if not self.comics or table.cursor_row is None:
            return
        r = self.comics[table.cursor_row]
        if _is_unscanned(r):
            self._status("Unscanned — press s to scan first.")
            return
        self.push_screen(InspectScreen(r))

    def action_scan(self) -> None:
        files = self._gather_targets()
        if not files:
            self._status("No comics to scan. Select folders in the tree or comics in the table.")
            return
        self.push_screen(ScanScreen(files, self.cache), self._after_scan_done)

    def _after_scan_done(self, result) -> None:
        if not result:
            return
        for path, rep in result.get("results", []):
            for i, r in enumerate(self.comics):
                if r.path == str(path.resolve()) or r.path == str(path):
                    self.comics[i] = rep
                    self._update_row_in_place(i, rep)
                    break
        n = len(result.get("results", []))
        self._status(f"Scan complete: {n} file(s) updated.")
        self._refresh_detail()

    def action_repack(self) -> None:
        paths = self._gather_targets()
        if not paths:
            self._status("Nothing to repack. Select folders in the tree or comics in the table.")
            return
        self.push_screen(RepackScreen(paths, self.cache), self._after_repack_done)

    def _after_repack_done(self, result) -> None:
        """Modal dismissed — apply any replacements it produced."""
        if not result:
            self._status("Repack cancelled.")
            return
        replacements = result.get("replacements", [])
        if not replacements:
            self._status("Repack: nothing changed.")
            return
        for old, new, rep in replacements:
            self._replace_row(old, new, rep)
        self.selected.clear()
        self._status(f"Repack complete: {len(replacements)} file(s) updated.")
        if self.current_dir:
            # Filenames may have changed (.cbr → .cbz); reload to pick them up.
            self._load_dir(self.current_dir)

    def _replace_row(self, old: Path, new: Path, rep: ComicReport) -> None:
        for i, r in enumerate(self.comics):
            if r.path == str(old.resolve()) or r.path == str(old):
                self.comics[i] = rep
                self._update_row_in_place(i, rep)
                break

# ---------- placeholder helpers ---------------------------------------------


def _unscanned_placeholder(path: Path) -> ComicReport:
    """Lightweight placeholder for files we haven't analysed yet."""
    return ComicReport(
        path=str(path.resolve()),
        kind=path.suffix.lower().lstrip("."),
        file_size=path.stat().st_size,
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
        error="__unscanned__",
    )


def _is_unscanned(rep: ComicReport) -> bool:
    return rep.error == "__unscanned__"
