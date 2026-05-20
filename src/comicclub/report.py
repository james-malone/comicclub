"""Render scan results into a single-file HTML report."""
from __future__ import annotations

import datetime
import json
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from .analyze import ComicReport
from .audit import audit


def _embed_json(obj) -> Markup:
    """Encode JSON safely for embedding inside a <script> tag.

    Encode `<`, `>`, `&` as \\uXXXX so the browser parser never sees the
    `</script>` end tag inside our data, then mark safe so Jinja's HTML
    autoescape doesn't double-encode the JSON quotes.
    """
    s = json.dumps(obj)
    s = s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return Markup(s)


def _human_bytes(n: int) -> str:
    if n is None:
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    i, v = 0, float(n)
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    return f"{v:.1f} {units[i]}" if v < 10 else f"{v:.0f} {units[i]}"


def render_html(reports: list[ComicReport], *, root: Path, title: str, out: Path) -> None:
    env = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=select_autoescape(["html", "j2"]),
    )
    tpl = env.get_template("report.html.j2")

    # Attach flags to each report (computed fresh from cached metrics).
    data = []
    severity_counts = {"error": 0, "warning": 0, "info": 0, "optimize": 0}
    for r in reports:
        d = r.to_dict()
        flags = [{"code": f.code, "severity": f.severity, "message": f.message}
                 for f in audit(r)]
        d["flags"] = flags
        data.append(d)
        worst = {f["severity"] for f in flags}
        for s in severity_counts:
            if s in worst:
                severity_counts[s] += 1

    total_size = sum(r.file_size for r in reports)
    total_pages = sum(r.page_count for r in reports)

    html = tpl.render(
        title=title,
        root=str(root.resolve()),
        generated=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        comics=data,  # kept for potential server-side use; JS reads data_json
        data_json=_embed_json({"root": str(root.resolve()), "comics": data}),
        total_size_h=_human_bytes(total_size),
        total_pages=total_pages,
        severity_counts=severity_counts,
    )
    out.write_text(html, encoding="utf-8")
