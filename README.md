# comicclub

A tool for auditing and losslessly optimizing a CBZ/CBR comic book collection. Identifies low-quality files that are worth re-acquiring from better sources, and recovers space on the rest without touching pixel data.

## What it does (and doesn't)

**Can do:**

- **Audit** every comic for resolution, JPEG compression quality, mixed-source heuristics, and structural problems (junk files, unknown files, empty files, bloated metadata, CBR format)
- **Report** the findings as a sortable single-file HTML, or browse them interactively in a terminal UI
- **Repack losslessly:**
  - CBR → CBZ conversion (no decode/re-encode of images)
  - Strip extras: macOS / Windows junk (`__MACOSX/`, `.DS_Store`, `Thumbs.db`), unrecognized files (`.pdf`, `.html`, `.mp3`, etc.), and zero-byte entries — sidecars (`.xml`, `.json`, `.nfo`, `.txt`) and images are always preserved
  - Optimize JPEG entropy coding and strip embedded metadata via `jpegtran` (zero pixel changes)
  - Pick the smaller of STORED vs DEFLATE per zip entry

**Cannot do:**

You cannot recover quality that's already been lost to compression or downscaling. `comicclub` flags files that are *already* low-quality so you know which ones to replace from better sources; it does not upscale or re-master.

The repack pipeline is pixel-lossless. If you decode any page before and after a repack, every pixel value is identical. The single nuance is the `-copy none` flag passed to `jpegtran`, which strips embedded ICC color profiles — see [Repack: what's actually lossless](#repack-whats-actually-lossless).

## Install

Requires Python 3.11+ and [uv](https://github.com/astral-sh/uv).

```bash
git clone <this repo> comicclub
cd comicclub
uv sync
```

System dependencies (Homebrew on macOS):

```bash
brew install unrar         # required for reading CBR files
brew install jpeg-turbo    # provides jpegtran — required for JPEG optimization
```

`unrar` is required only if you have CBR files. `jpegtran` is required only if you want lossless JPEG optimization (`repack` skips it automatically when not installed and prints a notice).

Run any command via `uv run`:

```bash
uv run comicclub --help
```

## Quick start

```bash
# Browse interactively
uv run comicclub tui /Volumes/library/Fiction/Comics

# Or generate a static HTML report of the whole collection
uv run comicclub report /Volumes/library/Fiction/Comics -o comics-report.html
open comics-report.html

# Or look at a single file in the terminal
uv run comicclub inspect "/Volumes/library/Fiction/Comics/Star.Wars.Thrawn.(2018)/issue-001.cbr"

# Lossless conversion / cleanup, preview first
uv run comicclub repack --dry-run "/Volumes/library/.../Star.Wars.Thrawn.(2018)"
uv run comicclub repack --in-place --no-backup "/Volumes/library/.../Star.Wars.Thrawn.(2018)"
```

## CLI reference

All subcommands share these conventions:

- `PATHS...` arguments accept files, directories, or shell wildcards. Directories are walked recursively for `.cbz`/`.cbr` files. Wildcards (`/path/*`) work because the commands take multiple positional paths.
- `--cache PATH` overrides the SQLite cache location (default: `~/.cache/comicclub/cache.db`). See [Cache](#cache).
- `--jobs N` (`-j N`) controls parallel file reads. Default 4. Lower it on slow NAS to reduce contention; raise it on local SSD.

### `comicclub scan PATHS...`

Walk one or more paths, analyze every CBZ/CBR, populate the cache, and print a per-severity summary.

```
Options:
  --cache PATH      SQLite cache file (default: ~/.cache/comicclub/cache.db)
  -j, --jobs N      Concurrent file scans (default: 4)
  --force           Ignore cache, re-scan everything
  --prune           Remove cache entries for files that no longer exist
```

Examples:

```bash
uv run comicclub scan /Volumes/library/Fiction/Comics
uv run comicclub scan /Volumes/library/Fiction/Comics/Star.Wars.*
uv run comicclub scan --force --jobs 2 /Volumes/slow-nas/Comics    # refresh, gentler
```

The cache is invalidated automatically when a file's size or mtime changes, so `scan` is incremental by default — re-runs only touch new or modified files.

### `comicclub report PATHS... [-o FILE]`

Render an HTML report. Auto-scans anything not in the cache.

```
Options:
  -o, --out PATH    Output HTML file (default: report.html)
  --cache PATH      SQLite cache file
  -j, --jobs N      Concurrent file scans (default: 4)
  --title TEXT      Page title (default: "Comic collection audit")
```

The HTML is a single file with embedded CSS/JS (no external assets). Open in any browser.

```bash
uv run comicclub report ~/Comics -o comics.html
uv run comicclub report --title "My SW collection" /Volumes/lib/Comics/Star.Wars.*
```

**Report UI:**

- Top: collection stats (file count, total size, severity counts)
- Filter chips: click any flag code to filter the table to comics that have it
- Search box: substring match against file path
- Table: sortable by clicking column headers. `B/PX` is color-coded red/yellow for lossy formats below 0.3 / 0.5 bits per pixel
- Click any row to open a side drawer with per-comic overview, full flag list with messages, per-page detail (dimensions, format, bpp, JPEG quality, compression), and an "Other files" section showing sidecars, junk, unknown, and empty entries with a `DEFLATE ME` highlight on uncompressed sidecars

### `comicclub inspect FILE`

Per-page detail for a single comic, printed to the terminal.

```bash
uv run comicclub inspect "issue-001.cbz"
```

Prints overview, audit flags (color-coded by severity), and a per-page table with dimensions, format, bytes, b/px, JPEG quality estimate, subsampling, and ZIP compression method. Also lists non-image entries (sidecars, junk, unknown, empty) with their compression, marking `STORED` sidecars as `deflate me`.

### `comicclub repack PATHS... [options]`

Lossless re-pack of one or more comics. Pixel data is never altered.

```
Options:
  --dry-run            Show projected savings, don't write
  --in-place           Replace the original (.orig backup kept unless --no-backup)
  --no-backup          With --in-place, don't keep .orig backup
  --no-jpeg            Skip jpegtran optimization
  --no-strip-extras    Keep junk, unknown, and empty files
                       (legacy alias: --no-junk-strip)
```

**Default behavior:** Writes alongside the original as `<name>.opt.cbz` (safe, easy to compare and delete). Always converts CBR to CBZ. Strips extras: known junk (`__MACOSX/`, `.DS_Store`, `Thumbs.db`), unrecognized files (`.pdf`, `.html`, `.mp3`, files with no extension), and zero-byte entries of any classification. Sidecars and images are always preserved. Runs `jpegtran -optimize -progressive -copy none` on every JPEG. Picks STORED vs DEFLATE per zip entry, whichever is smaller.

**With `--in-place`:** Replaces the original. If the source was `.cbr`, the result is `.cbz`. By default keeps the original as `<name>.<ext>.orig`. With `--no-backup`, the original is deleted after the new file is in place.

Examples:

```bash
# Preview savings on a whole series, write nothing
uv run comicclub repack --dry-run /Volumes/lib/Comics/Star.Wars.Thrawn.\(2018\)

# Convert CBR collection in place, keep .orig as a safety net
uv run comicclub repack --in-place /Volumes/lib/Comics/Star.Wars.Thrawn.\(2018\)

# Same, no backup, after you've verified a few converted issues
uv run comicclub repack --in-place --no-backup /Volumes/lib/Comics/Star.Wars.Thrawn.\(2018\)
```

A progress bar shows during processing: file count plus the name of the file currently being repacked.

### `comicclub tui [PATH]`

Launch the interactive terminal UI. `PATH` defaults to the current working directory.

```
Options:
  --cache PATH      SQLite cache file
```

```bash
uv run comicclub tui /Volumes/library/Fiction/Comics
```

See the [TUI guide](#tui-guide) for navigation and keybindings.

## TUI guide

```
┌─ comicclub ─ /Volumes/library/Fiction/Comics ───────────────────────────────┐
│                                                                              │
│  Dir tree (left)        │  Comic table (right top)                          │
│                         │  Sel | File           | Size | Pgs | Width | ...  │
│  ■ Star.Wars.(2015)     │   ■  | issue-001.cbz  | 12MB | 22  | 1988  | ...  │
│    Star.Wars.(2018)     │      | issue-002.cbz  | ...                       │
│  ■ Star.Wars.Thrawn     │                                                   │
│                         │                                                   │
│                         ├───────────────────────────────────────────────────┤
│                         │  Detail panel: focused comic's flags + summary    │
│                         │                                                   │
└─────────────────────────┴───────────────────────────────────────────────────┘
 q Quit  s Scan  i Inspect  r Repack  space Select  a Select all  o Auto-open
```

### Layout

- **Directory tree (left):** Browse from the launch root downward. Subfolders load lazily on expand. Folder names show selection state — selected folders are prefixed with `■` in green.
- **Comic table (right top):** Comics in the currently-highlighted folder. Columns: Sel mark, file name (color-coded by worst severity), size, page count, median width, median bits/pixel (color-coded for lossy formats), median JPEG quality, flag chips. Unscanned files show `—` for unknown values and `unscanned` in the Flags column.
- **Detail panel (right bottom):** When anything is selected, leads with `Selected: N folder(s), M comic(s)` and lists the selected folder names. Then shows the focused comic's summary and full flag list.

### Keybindings

| Key | Context | Action |
|---|---|---|
| `q` | anywhere | Quit |
| `Tab` | anywhere | Switch focus tree ↔ table |
| `↑` / `↓` | anywhere | Navigate |
| `Enter` | tree | Drill into directory |
| `o` | anywhere | Toggle **auto-open** mode |
| `Space` | tree focused | Toggle folder selection |
| `Space` | table focused | Toggle comic selection |
| `a` | tree focused | Toggle selection of all sibling folders at the cursor's depth |
| `a` | table focused | Toggle selection of all comics in current folder |
| `s` | anywhere | Scan |
| `i` | anywhere | Inspect (modal) — focused comic |
| `r` | anywhere | Repack (modal) — see below |

**Auto-open mode** (default on): cursoring through directories in the tree automatically loads each one's comics into the table — no need to press `Enter`. Toggle off with `o` if you'd rather navigate without triggering loads (useful on slow NAS when you only want to scan a few specific folders). Status bar shows current state when toggled.

### What scan / repack act on

Both `s` and `r` consult a shared "target list," gathered in this priority:

1. Every comic recursively under each tree-selected folder
2. Every multi-selected comic in the table
3. Fallback: every comic in the current folder (whatever's in the table)

So `s` with no selection scans the visible folder; `r` with two folders selected in the tree repacks everything in both.

### Modals

**Inspect (`i`):** Full-screen detail view. Same data as `comicclub inspect`. Press `Esc` or `q` to close.

**Scan:** Modal pops up immediately when you press `s`. Shows a progress bar, the current file, ETA, and a tail log of completed files with their flag codes (`✓ clean` or `! FLAG_CODE`). Auto-enables the Close button when done; press `Enter` to dismiss. You can press `Esc` mid-scan to dismiss — already-completed files stay cached.

**Repack:** Two-phase modal that stays up the whole time.

- *Phase 1 — Preview:* dry-run computes projected savings per file. Title shows `Repack N of M comic(s) in-place  (filter: optimize only)`.
- *Phase 2 — Running:* progress bar plus current page (`[3/8] foo.cbr  •  12/22  page_012.jpg`) plus a live log of finished files.
- *Phase 3 — Done:* close button enables; press `Enter` to dismiss. The main table refreshes with the new files.

Toggle buttons (state shown as `■` solid green when on, `□` hollow gray when off — visible at a glance):

- `f` — **Skip non-optimizable** (default on): only repack files with at least one `optimize`-severity flag (`CBR_FORMAT`, `JUNK_FILES`, `UNKNOWN_FILES`, `EMPTY_FILES`, `BLOATED_METADATA`, `UNCOMPRESSED_SIDECARS`). Skips files whose only issues are quality-related — repack can't fix those losslessly.
- `b` — **Make .orig backup** (default off): if you want a safety copy of the original kept alongside.

Toggling `f` re-runs the preview. Toggling `b` is instant.

## Audit flag reference

Severities from worst to best: `error` → `warning` → `optimize` → `info`. Filenames are color-coded by the worst flag attached. `optimize` flags are special — they signal something repack can losslessly fix.

| Code | Severity | Trigger | What to do |
|---|---|---|---|
| `UNREADABLE` | error | Archive couldn't be opened | File may be corrupt |
| `NO_IMAGES` | error | Archive has no image files | Inspect manually |
| `VERY_LOW_RESOLUTION` | error | Median width < 1000px | Re-acquire from a better source |
| `LOW_RESOLUTION` | warning | Median width < 1500px | Consider re-acquiring; below comfortable reading quality on a 27" display |
| `VERY_LOW_JPEG_QUALITY` | error | Estimated median JPEG quality < 50 | Re-acquire — visible artifacts |
| `LOW_JPEG_QUALITY` | warning | Estimated median JPEG quality < 70 | Below typical 75–85 range |
| `HEAVY_COMPRESSION` | warning | Median bits/pixel < 0.5 (lossy formats only) | Heavy JPEG compression |
| `MIXED_DIMENSIONS` | info | Page widths vary by > 10% within the comic | Likely mixed sources / patched scan |
| `MIXED_QUALITY` | info | JPEG quality varies by ≥ 15 across pages | Likely mixed sources |
| `LEGACY_FORMAT` | warning | GIF or BMP pages present | Limited colors / wasteful encoding |
| `CBR_FORMAT` | optimize | Archive is CBR (RAR) | Repack will convert to CBZ |
| `JUNK_FILES` | optimize | `__MACOSX/`, `.DS_Store`, or `Thumbs.db` present | Repack strips them |
| `UNKNOWN_FILES` | optimize | One or more entries aren't recognized as image, sidecar, or known junk (e.g. `.pdf`, `.html`, `.mp3`, files with no extension) | Repack strips them |
| `EMPTY_FILES` | optimize | One or more zero-byte entries | Repack strips them |
| `BLOATED_METADATA` | optimize | Embedded EXIF+ICC > 5% of image bytes | Repack strips via `jpegtran -copy none` |
| `UNCOMPRESSED_SIDECARS` | optimize | One or more sidecar files (XML/JSON/NFO/TXT) stored uncompressed | Repack deflates them (typically 30–70% savings on text) |

### Thresholds

Defined in `src/comicclub/audit.py` — edit to taste:

```python
WIDTH_LOW = 1500
WIDTH_VERY_LOW = 1000
BPP_HEAVY_COMPRESSION = 0.5
JPEG_QUALITY_LOW = 70
JPEG_QUALITY_VERY_LOW = 50
WIDTH_CV_MIXED = 0.10
JPEG_QUALITY_SPREAD_MIXED = 15
METADATA_FRACTION_BLOATED = 0.05
```

If you change a threshold, bump `SCHEMA_VERSION` in `src/comicclub/cache.py` so the cache regenerates (audit flags themselves are not cached, but doing this is the cleanest way to force a refresh of the report view).

### JPEG quality estimation

JPEG quality is estimated from the quantization tables (no decode needed). The estimator is calibrated against libjpeg/Pillow's quantization table generation and is accurate to within ±2 for files encoded by libjpeg, Pillow, cjpeg, or anything else using the IJG/Annex K standard luminance table. Files encoded with custom quantization tables (some pro photo workflows, batch tools that ship a custom table) will produce a less reliable estimate — the heuristic still has value for relative comparisons within a collection.

## Repack: what's actually lossless

Every operation in the repack pipeline is mathematically lossless for image pixel data:

1. **CBR → CBZ:** Pure container swap. Extract from RAR, repack as ZIP. Image bytes copied verbatim.
2. **`jpegtran -optimize -progressive -copy none`:** Rebuilds Huffman tables for better entropy coding and reorganizes DCT coefficients into progressive scan order. The DCT coefficients themselves — the actual image data — are not touched. Decoded pixels are bit-identical before and after.
3. **Extras removal:** drops junk (`__MACOSX/`, `.DS_Store`, `Thumbs.db`, `desktop.ini`), unknown files (anything that isn't an image, sidecar, or known junk — `.pdf`, `.html`, `.mp3`, files with no extension), and zero-byte entries. Sidecars and images are never removed.
4. **STORED vs DEFLATE per entry:** Just zip's compression method. No effect on contents.

**One nuance — `-copy none` strips metadata:**

- EXIF, comments, XMP — comics rarely use these
- **ICC color profiles** — the only one with a visible effect. If a comic has a non-sRGB ICC profile (rare for mainstream digital releases, more common for high-end scans), readers will display it assuming sRGB after the strip, which can shift colors slightly. Check `ICC bytes` in `inspect` output if you care; pass `--no-jpeg` to skip the JPEG step entirely if you need to preserve embedded profiles.

## Cache

SQLite database, default location `~/.cache/comicclub/cache.db`. Override with `--cache PATH` on any command, or via `XDG_CACHE_HOME`.

Schema:

```
reports(path PRIMARY KEY, size, mtime_ns, schema_ver, report_json)
```

Keyed on absolute resolved path plus size plus mtime in nanoseconds. Any change to the underlying file invalidates the cache entry automatically; re-scans only re-read changed files. The schema version is bumped when the report dataclass changes — old entries are then ignored and lazily replaced.

Shared between CLI and TUI. A `comicclub scan` you ran yesterday populates the TUI today with no re-scan.

`comicclub scan --prune` removes cache entries for files that no longer exist on disk.

## Examples by intent

**"Just give me an overview of my collection."**

```bash
uv run comicclub report /Volumes/library/Fiction/Comics -o /tmp/comics.html
open /tmp/comics.html
```

**"Find the worst comics I should consider re-acquiring."**

Generate the report (above), then in the browser click the `VERY_LOW_RESOLUTION` and `VERY_LOW_JPEG_QUALITY` chips to filter.

**"Convert all my CBRs to CBZs without changing the images."**

```bash
uv run comicclub repack --in-place /Volumes/library/Fiction/Comics/SomeSeries.\(2018\)
# spot-check a couple, then clean up .orig
find /Volumes/library/Fiction/Comics/SomeSeries.\(2018\) -name '*.cbr.orig' -delete
```

**"Drop into a folder and do all the safe cleanup interactively."**

```bash
uv run comicclub tui /Volumes/library/Fiction/Comics
# Tab to tree → navigate to a series → space to select → r → Enter
```

**"Drop into multiple folders at once."**

In the TUI, select each folder with `Space` in the tree (you'll see green `■` marks). Then `r`. The repack modal shows everything queued and skips files where repack won't help.

## Project layout

```
comicclub/
├── pyproject.toml
├── README.md                          (this file)
├── src/comicclub/
│   ├── __init__.py
│   ├── archive.py                     CBZ + CBR reader, entry classification, natural sort
│   ├── image_info.py                  Per-image inspection, JPEG quality estimator
│   ├── analyze.py                     Per-comic aggregation (ComicReport dataclass)
│   ├── audit.py                       Rule-based flag generation, severity thresholds
│   ├── cache.py                       SQLite cache, path+size+mtime keyed
│   ├── repack.py                      Lossless re-pack pipeline, jpegtran wrapper
│   ├── report.py                      HTML report rendering
│   ├── cli.py                         Click entry points for all subcommands
│   ├── tui.py                         Textual TUI: tree, table, detail, modals
│   └── templates/
│       └── report.html.j2             Single-file HTML report template
└── tests/
    ├── make_fixtures.py               Generates synthetic CBZ fixtures
    └── fixtures/                      (gitignored — generated on demand)
```

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE) for the full text.

```
Copyright 2026 James Malone

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0
```
