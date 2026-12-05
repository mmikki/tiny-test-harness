"""Inline SVG charts for the report pages. Colors come from the page's tokens."""

from __future__ import annotations

import math
import statistics
from html import escape

from . import _page


def nice_step(maximum: float, ticks: int = 5) -> float:
    raw = maximum / ticks
    power = 10 ** math.floor(math.log10(raw))
    return next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)


def bar(x: float, y: float, w: float, h: float, fill: str, last: bool) -> str:
    """A bar segment. The last one in a row gets a rounded data end."""
    if w <= 0:
        return ""
    if not last or w < 5:
        return f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="{h}" style="fill:var({fill})"/>'
    r = 4
    return (
        f'<path d="M{x:.1f},{y} h{w - r:.1f} a{r},{r} 0 0 1 {r},{r} v{h - 2 * r} '
        f'a{r},{r} 0 0 1 -{r},{r} h-{w - r:.1f} z" style="fill:var({fill})"/>'
    )


def strip_chart(rows: list[dict], label_w: int = 420) -> str:
    """One row per entry: a dot per value on a log time axis, and the median.

    Each row is {"group": str, "label": str, "values": [seconds], "tip": str}.
    The group is shown once, when it changes.
    """
    plot_w, row_h, top = 470, 26, 30
    lo, hi = -4, 1  # 0.1 ms to 10 s

    def px(v: float) -> float:
        return label_w + (math.log10(max(v, 10**lo)) - lo) / (hi - lo) * plot_w

    width, height = label_w + plot_w + 24, top + len(rows) * row_h + 8
    out = [f'<svg viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
           f'aria-label="Times per row, log scale">']  # fmt: skip
    for e in range(lo, hi + 1):
        x = px(10**e)
        label = {-4: "0.1 ms", -3: "1 ms", -2: "10 ms", -1: "100 ms", 0: "1 s", 1: "10 s"}[e]
        out.append(f'<line x1="{x:.1f}" y1="{top - 6}" x2="{x:.1f}" y2="{height - 4}" style="stroke:var(--grid)"/>')
        out.append(f'<text x="{x:.1f}" y="{top - 12}" class="axis" text-anchor="middle">{label}</text>')
    previous = None
    for i, r in enumerate(rows):
        y = top + i * row_h
        cy = y + row_h / 2
        values = r["values"]
        out.append(f'<g data-tip="{escape(r["tip"])}" tabindex="0">')
        out.append(f'<rect class="hit" x="0" y="{y}" width="{width}" height="{row_h}"/>')
        if r["group"] != previous:
            out.append(f'<text x="8" y="{cy + 4}" font-size="12" font-weight="600">{escape(r["group"])}</text>')
            previous = r["group"]
        label = r["label"] if len(r["label"]) <= 58 else r["label"][:57] + "…"
        out.append(f'<text x="{label_w - 12}" y="{cy + 4}" text-anchor="end" font-size="12">{escape(label)}</text>')
        for v in values:
            out.append(f'<circle cx="{px(v):.1f}" cy="{cy}" r="4" style="fill:var(--s1);stroke:var(--panel)" '
                       f'stroke-width="2" fill-opacity="0.75"/>')  # fmt: skip
        m = px(statistics.median(values))
        out.append(
            f'<line x1="{m:.1f}" y1="{cy - 8}" x2="{m:.1f}" y2="{cy + 8}" style="stroke:var(--ink)" stroke-width="2"/>'
        )
        out.append("</g>")
    out.append("</svg>")
    return "".join(out)


def spread_tip(title: str, values: list[float]) -> str:
    return (f"{title}\nn={len(values)} · min {_page.seconds(min(values))} · median "
            f"{_page.seconds(statistics.median(values))} · max {_page.seconds(max(values))}")  # fmt: skip
