"""The shared page shell for multi-run reports: tokens, type, tables, tooltips."""

from __future__ import annotations

from collections.abc import Collection
from html import escape

FONTS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com">'
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500'
    '&family=IBM+Plex+Sans:wght@400;500;600&display=swap">'
)

_LIGHT = """
  --bg: #f4f6f7; --panel: #ffffff; --ink: #172026; --muted: #5a6872; --line: #d3dade; --grid: #e6eaec;
  --accent: #1d5d8a; --s1: #257de0; --s2: #f47230; --neutral: #b9c2c8;
  --good: #0aac23; --serious: #f18a59; --critical: #dc3c3d; --cell: #e8ecee;
"""
_DARK = """
  --bg: #11171b; --panel: #182026; --ink: #e2e8ec; --muted: #94a2ab; --line: #2e3a42; --grid: #222c33;
  --accent: #74b3e2; --s1: #338ced; --s2: #e76624; --neutral: #4b575f;
  --good: #0aac23; --serious: #f18a59; --critical: #dc3c3d; --cell: #26313a; color-scheme: dark;
"""

CSS = f"""
/* Layout: one column of cards; charts and wide tables scroll sideways inside their card. */
:root {{ {_LIGHT}
  --sans: "IBM Plex Sans", system-ui, -apple-system, "Segoe UI", sans-serif;
  --mono: "IBM Plex Mono", ui-monospace, "SFMono-Regular", Menlo, monospace; }}
@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{ {_DARK} }} }}
:root[data-theme="dark"] {{ {_DARK} }}
* {{ box-sizing: border-box; }}
body {{ background: var(--bg); color: var(--ink); font-family: var(--sans); font-size: 14px; line-height: 1.5; }}
.wrap {{ max-width: 1180px; margin: 0 auto; padding-block: 24px 48px;
  padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px));
  display: grid; gap: 20px; }}
header {{ display: grid; gap: 6px; }}
.eyebrow {{ font-family: var(--mono); font-size: 12px; color: var(--muted); letter-spacing: .04em; text-transform: uppercase; }}
h1 {{ font-size: 24px; line-height: 1.25; margin: 0; font-weight: 600; text-wrap: balance; }}
h2 {{ font-size: 17px; margin: 0; font-weight: 600; text-wrap: balance; }}
h3 {{ font-size: 14px; margin: 0; font-weight: 600; }}
p {{ margin: 0; max-width: 72ch; }}
.lede {{ color: var(--muted); max-width: 80ch; }}
.card {{ background: var(--panel); border: 1px solid var(--line); border-radius: 6px; padding: 16px 18px; display: grid; gap: 12px; min-width: 0; align-content: start; }}
.tiles {{ display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); }}
.tile {{ background: var(--panel); border: 1px solid var(--line); border-radius: 6px; padding: 12px 14px; display: grid; gap: 2px; }}
.tile .label {{ font-size: 12.5px; color: var(--muted); }}
.tile .value {{ font-size: 26px; font-weight: 600; font-variant-numeric: tabular-nums; }}
.tile .sub {{ font-size: 12px; color: var(--muted); }}
.scroll {{ overflow-x: auto; }}
.legend {{ display: flex; flex-wrap: wrap; gap: 4px 16px; font-size: 12.5px; color: var(--muted); }}
.legend span {{ display: inline-flex; gap: 6px; align-items: center; }}
.legend i {{ width: 12px; height: 12px; border-radius: 3px; display: inline-block; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; font-variant-numeric: tabular-nums; }}
th, td {{ text-align: left; padding: 5px 10px 5px 0; border-bottom: 1px solid var(--grid); vertical-align: top; }}
th {{ font-weight: 500; color: var(--muted); font-size: 12px; white-space: nowrap; }}
td.n, th.n {{ text-align: right; white-space: nowrap; }}
td.mono, .mono {{ font-family: var(--mono); font-size: 12px; }}
details > summary {{ cursor: pointer; color: var(--accent); font-size: 13px; }}
details[open] > summary {{ margin-bottom: 8px; }}
.notes {{ margin: 0; padding-left: 18px; display: grid; gap: 6px; max-width: 80ch; }}
.chip {{ display: inline-block; padding: 0 7px; border-radius: 999px; font-size: 11.5px; font-weight: 600; background: var(--cell); color: var(--muted); white-space: nowrap; }}
.chip.bad {{ background: var(--critical); color: #fff; }}
.chip.warn {{ background: var(--serious); color: #191919; }}
.chip.ok {{ background: var(--good); color: #fff; }}
svg text {{ font-family: var(--sans); fill: var(--ink); }}
svg .axis {{ fill: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }}
svg .hit {{ fill: transparent; }}
svg [data-tip]:hover .hit, svg [data-tip]:focus .hit {{ fill: var(--grid); }}
svg [data-tip] {{ cursor: default; outline: none; }}
#tip {{ position: fixed; z-index: 20; pointer-events: none; background: var(--ink); color: var(--panel); font-size: 12px;
  padding: 6px 9px; border-radius: 4px; max-width: 360px; white-space: pre-line; line-height: 1.4; }}
"""

TOOLTIP_JS = """
<div id="tip" hidden></div>
<script>
(() => {
  const tip = document.getElementById("tip");
  const show = (el, x, y) => {
    tip.textContent = el.dataset.tip; tip.hidden = false;
    const w = tip.offsetWidth, h = tip.offsetHeight;
    tip.style.left = Math.min(x + 14, innerWidth - w - 8) + "px";
    tip.style.top = (y + h + 20 > innerHeight ? y - h - 12 : y + 16) + "px";
  };
  document.addEventListener("pointermove", e => {
    const el = e.target.closest("[data-tip]");
    if (el) show(el, e.clientX, e.clientY); else tip.hidden = true;
  });
  document.addEventListener("focusin", e => {
    const el = e.target.closest("[data-tip]");
    if (!el) return;
    const r = el.getBoundingClientRect(); show(el, r.left, r.bottom - 8);
  });
  document.addEventListener("focusout", () => { tip.hidden = true; });
})();
</script>
"""


def page(title: str, eyebrow: str, heading: str, lede: str, body: str) -> str:
    return (
        f"<title>{escape(title)}</title>\n"
        '<meta name="claude:viewport-fit-sides" content="cover">\n'
        f"{FONTS}\n<style>{CSS}</style>\n"
        f'<div class="wrap">\n<header><div class="eyebrow">{escape(eyebrow)}</div>'
        f'<h1>{escape(heading)}</h1><p class="lede">{lede}</p></header>\n{body}\n</div>\n'
        f"{TOOLTIP_JS}"
    )


def table(headers: list[str], rows: list[list[str]], numeric: Collection[int] = ()) -> str:
    """An HTML table. Cells are already escaped HTML."""
    head = "".join(f'<th class="{"n" if i in numeric else ""}">{h}</th>' for i, h in enumerate(headers))
    body = "".join(
        "<tr>" + "".join(f'<td class="{"n" if i in numeric else ""}">{c}</td>' for i, c in enumerate(row)) + "</tr>"
        for row in rows
    )
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def seconds(value: float) -> str:
    if value >= 10:
        return f"{value:.1f} s"
    if value >= 1:
        return f"{value:.2f} s"
    return f"{value * 1000:.0f} ms" if value >= 0.01 else f"{value * 1000:.1f} ms"


def size(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f} MB"
    if n >= 10_000:
        return f"{n / 1000:.0f} kB"
    if n >= 1000:
        return f"{n / 1000:.1f} kB"
    return f"{n:.0f} B"
