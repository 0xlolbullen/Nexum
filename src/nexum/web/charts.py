"""Server-rendered SVG charts.

Follows the data-visualisation guidance used across the UI: thin marks, hairline grid,
categorical colours assigned to entities in a fixed order (never cycled), a one-hue
sequential ramp for magnitude, status colours only for status, selective direct labels
and native ``<title>`` tooltips. Every chart has a table twin in its template.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from html import escape

from markupsafe import Markup

CATEGORICAL: tuple[str, ...] = (
    "#257de0",
    "#f47230",
    "#00b894",
    "#f2a600",
    "#ee7fac",
    "#008a17",
    "#6a4ce2",
    "#ec4647",
)
OTHER = "#9c9c9c"
SEQUENTIAL: tuple[str, ...] = (
    "#cce3fd",
    "#9dc8f7",
    "#6aabf1",
    "#338ced",
    "#2370cd",
    "#1757ac",
    "#0e3d7e",
)
STATUS = {"good": "#0aac23", "warning": "#fbb315", "serious": "#f18a59", "critical": "#dc3c3d"}
INK = "#191919"
INK_SECONDARY = "#666666"
GRID = "#e7e7e7"
AXIS = "#c2c2c2"
SURFACE = "#ffffff"
FONT = "font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;"

Formatter = Callable[[float], str]


def slot_color(index: int) -> str:
    """Categorical slot by entity order; past the eighth slot everything is 'Other'."""
    return CATEGORICAL[index] if 0 <= index < len(CATEGORICAL) else OTHER


def sequential_color(value: float, maximum: float) -> str:
    """One-hue ramp, light -> dark; zero stays at the lightest step."""
    if maximum <= 0 or value <= 0:
        return SEQUENTIAL[0]
    share = min(value / maximum, 1.0)
    steps = len(SEQUENTIAL) - 1
    return SEQUENTIAL[min(math.ceil(share * steps), steps)]


def nice_ceiling(value: float) -> float:
    """Round up to 1, 2, 2.5 or 5 times a power of ten so axis ticks land on round numbers."""
    if value <= 0:
        return 1.0
    exponent = math.floor(math.log10(value))
    base = 10**exponent
    for step in (1, 2, 2.5, 5, 10):
        if value <= step * base:
            return float(step * base)
    return float(10 * base)


def default_format(value: float) -> str:
    if abs(value) >= 1000:
        return f"{value:,.0f}".replace(",", "\u00a0")
    return f"{value:g}"


def tick_format(value: float) -> str:
    """Axis ticks stay short: no decimals from 1000 up, thin-space thousands separators."""
    if abs(value) >= 1000:
        return f"{value:,.0f}".replace(",", "\u00a0")
    return f"{round(value, 2):g}"


def _text_width(text: str, size: int = 11) -> float:
    """Rough width of a label in px (tabular digits, system font), used to size margins."""
    return len(text) * size * 0.6


def _tick_count(maximum: float, values: Sequence[float]) -> int:
    """Four ticks unless the data are whole numbers and quarters would be fractions."""
    if all(float(v).is_integer() for v in values):
        for ticks in (4, 5, 2, 1):
            if (maximum / ticks).is_integer():
                return ticks
    return 4


@dataclass(frozen=True)
class Series:
    name: str
    color: str
    values: Sequence[float]


def _svg(width: int, height: int, aria_label: str, body: str) -> Markup:
    return Markup(
        f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" '
        f'aria-label="{escape(aria_label)}" class="chart">{body}</svg>'
    )


def _text(
    x: float,
    y: float,
    text: str,
    *,
    size: int = 11,
    color: str = INK_SECONDARY,
    anchor: str = "middle",
    weight: str = "normal",
) -> str:
    style = f"{FONT}font-variant-numeric: tabular-nums;"
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="{anchor}" font-size="{size}" '
        f'font-weight="{weight}" fill="{color}" style="{style}">{escape(text)}</text>'
    )


def _grid(
    left: float,
    right: float,
    top: float,
    bottom: float,
    maximum: float,
    fmt: Formatter,
    ticks: int = 4,
) -> str:
    parts = []
    for i in range(ticks + 1):
        value = maximum * i / ticks
        y = bottom - (bottom - top) * i / ticks
        color = AXIS if i == 0 else GRID
        parts.append(
            f'<line x1="{left:.1f}" x2="{right:.1f}" y1="{y:.1f}" y2="{y:.1f}" '
            f'stroke="{color}" stroke-width="1"/>'
        )
        parts.append(_text(left - 6, y + 4, fmt(value), anchor="end"))
    return "".join(parts)


def _rounded_top(x: float, y: float, w: float, h: float, r: float, fill: str, title: str) -> str:
    """A bar segment with rounded top corners and a flat base (the data end is rounded,
    the baseline side stays anchored)."""
    r = min(r, w / 2, h)
    path = (
        f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
        f"H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z"
    )
    return f'<path d="{path}" fill="{fill}"><title>{escape(title)}</title></path>'


def stacked_bars(
    categories: Sequence[str],
    series: Sequence[Series],
    *,
    width: int = 720,
    height: int = 260,
    fmt: Formatter = default_format,
    tick_fmt: Formatter = tick_format,
    show_totals: bool = True,
    aria_label: str = "Stacked bar chart",
) -> Markup:
    """Stacked columns per category; segments separated by a 2px surface gap, total above."""
    n = max(len(categories), 1)
    totals = [sum(s.values[i] for s in series if i < len(s.values)) for i in range(n)]
    maximum = nice_ceiling(max(totals, default=0.0))
    ticks = _tick_count(maximum, totals)
    left = 14.0 + max(_text_width(tick_fmt(maximum * i / ticks)) for i in range(ticks + 1))
    right, top, bottom = width - 12.0, 26.0, height - 30.0
    scale = (bottom - top) / maximum if maximum else 0.0
    slot = (right - left) / n
    bar_w = max(min(slot * 0.56, 48.0), 6.0)
    parts = [_grid(left, right, top, bottom, maximum, tick_fmt, ticks)]
    for i, label in enumerate(categories):
        x = left + slot * i + (slot - bar_w) / 2
        y_cursor = bottom
        visible = [(s, s.values[i]) for s in series if i < len(s.values) and s.values[i] > 0]
        for index, (s, value) in enumerate(visible):
            h = value * scale
            gap = 2.0 if index < len(visible) - 1 else 0.0
            seg_h = max(h - gap, 0.0)
            y = y_cursor - h
            title = f"{label} · {s.name}: {fmt(value)}"
            if index == len(visible) - 1:
                parts.append(_rounded_top(x, y, bar_w, seg_h, 4.0, s.color, title))
            else:
                parts.append(
                    f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{seg_h:.1f}" '
                    f'fill="{s.color}"><title>{escape(title)}</title></rect>'
                )
            y_cursor = y
        if show_totals and totals[i] > 0:
            parts.append(_text(x + bar_w / 2, y_cursor - 6, fmt(totals[i]), color=INK))
        parts.append(_text(x + bar_w / 2, bottom + 18, label))
    return _svg(width, height, aria_label, "".join(parts))


def line_chart(
    categories: Sequence[str],
    series: Sequence[Series],
    *,
    width: int = 720,
    height: int = 220,
    fmt: Formatter = default_format,
    tick_fmt: Formatter = tick_format,
    aria_label: str = "Line chart",
) -> Markup:
    """2px lines with 8px markers ringed in surface; each series is named at its end."""
    n = max(len(categories), 1)
    values = [v for s in series for v in s.values]
    maximum = nice_ceiling(max(values, default=0.0))
    ticks = _tick_count(maximum, values)
    left = 14.0 + max(_text_width(tick_fmt(maximum * i / ticks)) for i in range(ticks + 1))
    end_labels = [f"{s.name} {fmt(s.values[-1])}" for s in series if s.values]
    right = width - 16.0 - max((_text_width(t) for t in end_labels), default=0.0)
    top, bottom = 20.0, height - 30.0
    scale = (bottom - top) / maximum if maximum else 0.0
    step = (right - left) / max(n - 1, 1)
    parts = [_grid(left, right, top, bottom, maximum, tick_fmt, ticks)]
    for i, label in enumerate(categories):
        parts.append(_text(left + step * i, bottom + 18, label))
    label_slots: list[float] = []
    for s in series:
        points = [(left + step * i, bottom - v * scale) for i, v in enumerate(s.values[:n])]
        if not points:
            continue
        poly = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
        parts.append(
            f'<polyline points="{poly}" fill="none" stroke="{s.color}" stroke-width="2" '
            f'stroke-linejoin="round" stroke-linecap="round"/>'
        )
        for (x, y), value, label in zip(points, s.values, categories, strict=False):
            title = escape(f"{label} · {s.name}: {fmt(value)}")
            parts.append(
                f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{s.color}" '
                f'stroke="{SURFACE}" stroke-width="2"><title>{title}</title></circle>'
            )
        end_x, end_y = points[-1]
        # keep end labels from colliding: push down in 14px steps if another sits within 12px
        while any(abs(end_y - used) < 12 for used in label_slots):
            end_y += 14
        label_slots.append(end_y)
        parts.append(
            _text(end_x + 10, end_y + 4, f"{s.name} {fmt(s.values[-1])}", anchor="start", color=INK)
        )
    return _svg(width, height, aria_label, "".join(parts))


def legend(series: Sequence[Series]) -> Markup:
    """Legend for two or more series; a single series is named by its title instead."""
    if len(series) < 2:
        return Markup("")
    items = "".join(
        f'<span class="legend-item"><span class="swatch" style="background:{s.color}"></span>'
        f"{escape(s.name)}</span>"
        for s in series
    )
    return Markup(f'<div class="legend">{items}</div>')
