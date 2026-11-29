"""Tiny SVG diagram toolkit used to draw the documentation figures.

Text is measured with the Inter font so boxes are sized to their labels.
Run ``python docs/diagrams/build.py`` to regenerate every SVG and PNG.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from dataclasses import dataclass
from html import escape
from pathlib import Path

from PIL import ImageFont

HERE = Path(__file__).resolve().parent
FONT_DIR = Path("/usr/share/fonts/opentype/inter")
FONT = "Inter, 'Helvetica Neue', Arial, sans-serif"
_fonts: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}


def text_width(s: str, size: float, bold: bool = False) -> float:
    key = (int(size * 10), bold)
    if key not in _fonts:
        f = FONT_DIR / ("Inter-SemiBold.otf" if bold else "Inter-Regular.otf")
        _fonts[key] = ImageFont.truetype(str(f), int(round(size * 10)))
    return _fonts[key].getlength(s) / 10.0


def wrap(s: str, size: float, width: float, bold: bool = False) -> list[str]:
    lines: list[str] = []
    for para in s.split("\n"):
        cur = ""
        for word in para.split(" "):
            trial = (cur + " " + word).strip()
            if text_width(trial, size, bold) <= width or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    return lines


# fill, stroke, title colour, subtitle colour
STYLES = {
    "neutral": ("#F5F4F0", "#A3A199", "#26251F", "#5F5E57"),
    "req":     ("#EAF2FC", "#4A8FD9", "#0B355F", "#3B628C"),
    "part":    ("#F0EEFD", "#7F77DD", "#2C2775", "#59539F"),
    "problem": ("#FDEFE9", "#E0714A", "#6F2A12", "#9A4C2C"),
    "good":    ("#E4F6EF", "#1D9E75", "#0A4A3A", "#2C7560"),
    "decide":  ("#FDF4E2", "#D08A1F", "#563505", "#85591A"),
    "costly":  ("#FDEDED", "#DD4F4F", "#6E1A1A", "#9E3B3B"),
    "dark1":   ("#0E4077", "#0E4077", "#FFFFFF", "#CFE1F5"),
    "dark2":   ("#1D5FA8", "#1D5FA8", "#FFFFFF", "#D6E6F7"),
    "dark3":   ("#4A8FD9", "#3B7EC8", "#FFFFFF", "#EAF2FC"),
    "light4":  ("#CFE2F7", "#4A8FD9", "#0B355F", "#3B628C"),
}
PANEL = {
    "req": ("#F6FAFE", "#9CC3EC", "#2D5C8E"),
    "part": ("#F8F7FE", "#B7B2EE", "#4A4499"),
    "neutral": ("#FAFAF8", "#C9C7C0", "#5F5E57"),
    "good": ("#F2FBF7", "#8DD3BB", "#1F6B53"),
    "decide": ("#FFF9EE", "#E8C27E", "#7A4F12"),
}
ARROW = "#5B6573"
INK = "#26251F"
MUTED = "#5F5E57"


@dataclass
class Box:
    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def top(self) -> tuple[float, float]:
        return (self.cx, self.y)

    @property
    def bottom(self) -> tuple[float, float]:
        return (self.cx, self.y + self.h)

    @property
    def left(self) -> tuple[float, float]:
        return (self.x, self.cy)

    @property
    def right(self) -> tuple[float, float]:
        return (self.x + self.w, self.cy)


class Diagram:
    PAD = 14

    def __init__(self, name: str, w: int, h: int, alt: str) -> None:
        self.name, self.w, self.h, self.alt = name, w, h, alt
        self.back: list[str] = []
        self.mid: list[str] = []
        self.front: list[str] = []
        self.warnings: list[str] = []

    # ---- primitives -----------------------------------------------------
    def text(self, x: float, y: float, s: str, size: float = 12.5, color: str = MUTED, anchor: str = "start",
             bold: bool = False, layer: str = "front", italic: bool = False) -> None:
        weight = 600 if bold else 400
        style = ' font-style="italic"' if italic else ""
        getattr(self, layer).append(
            f'<text x="{x:.1f}" y="{y:.1f}" font-family="{FONT}" font-size="{size}" font-weight="{weight}" '
            f'fill="{color}" text-anchor="{anchor}" dominant-baseline="central"{style}>{escape(s)}</text>')

    def rect(self, x: float, y: float, w: float, h: float, fill: str, stroke: str, r: float = 10, dashed: bool = False,
             width: float = 1.2, layer: str = "mid") -> None:
        dash = ' stroke-dasharray="5 4"' if dashed else ""
        getattr(self, layer).append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{r}" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="{width}"{dash}/>')

    # ---- components -----------------------------------------------------
    def box(self, x: float, y: float, w: float, h: float, title: str, sub: str | None = None, style: str = "neutral",
            dashed: bool = False, title_size: float = 14, sub_size: float = 12, eyebrow: str | None = None) -> Box:
        fill, stroke, tcol, scol = STYLES[style]
        self.rect(x, y, w, h, fill, stroke, dashed=dashed)
        inner = w - 2 * self.PAD
        tl = wrap(title, title_size, inner, bold=True)
        sl = wrap(sub, sub_size, inner) if sub else []
        lh_t, lh_s = title_size * 1.3, sub_size * 1.35
        eb = 14 if eyebrow else 0
        total = eb + len(tl) * lh_t + (6 + len(sl) * lh_s if sl else 0)
        if total > h - 10:
            self.warnings.append(f"{self.name}: text overflows box '{title}' ({total:.0f} > {h - 10})")
        for line in tl + sl:
            wid = text_width(line, title_size if line in tl else sub_size, line in tl)
            if wid > inner + 0.5:
                self.warnings.append(f"{self.name}: line too wide in '{title}': {line!r}")
        yy = y + (h - total) / 2
        if eyebrow:
            self.text(x + w / 2, yy + 6, eyebrow, 10.5, scol, "middle", bold=True)
            yy += eb
        for line in tl:
            self.text(x + w / 2, yy + lh_t / 2, line, title_size, tcol, "middle", bold=True)
            yy += lh_t
        if sl:
            yy += 6
            for line in sl:
                self.text(x + w / 2, yy + lh_s / 2, line, sub_size, scol, "middle")
                yy += lh_s
        return Box(x, y, w, h)

    def panel(self, x: float, y: float, w: float, h: float, label: str, style: str = "neutral") -> Box:
        fill, stroke, col = PANEL[style]
        self.rect(x, y, w, h, fill, stroke, r=14, dashed=True, layer="back")
        self.text(x + 16, y + 18, label, 12.5, col, bold=True, layer="back")
        return Box(x, y, w, h)

    def badge(self, cx: float, cy: float, label: str, fill: str = "#26251F", fg: str = "#FFFFFF", r: float = 10) -> None:
        self.front.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r}" fill="{fill}"/>')
        self.text(cx, cy + 1.2, label, 10.5, fg, "middle", bold=True)

    def label(self, x: float, y: float, s: str, color: str = MUTED, size: float = 11.5, anchor: str = "middle",
              bg: str = "#FFFFFF", bold: bool = False, italic: bool = False) -> None:
        w = text_width(s, size, bold) + 12
        x0 = x - w / 2 if anchor == "middle" else (x if anchor == "start" else x - w)
        self.front.append(f'<rect x="{x0:.1f}" y="{y - 10:.1f}" width="{w:.1f}" height="20" rx="10" fill="{bg}"/>')
        tx = x if anchor == "middle" else (x0 + 6 if anchor == "start" else x - 6)
        self.text(tx, y, s, size, color, anchor, bold=bold, italic=italic)

    def arrow(self, pts: list[tuple[float, float]], label: str | None = None, label_pos: tuple[float, float] | None = None,
              color: str = ARROW, dashed: bool = False, width: float = 1.5, head: bool = True, both: bool = False,
              label_color: str | None = None) -> None:
        d = "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in pts)
        dash = ' stroke-dasharray="5 4"' if dashed else ""
        self.mid.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}" '
                        f'stroke-linejoin="round" stroke-linecap="round"{dash}/>')
        if head:
            self._head(pts[-2], pts[-1], color)
        if both:
            self._head(pts[1], pts[0], color)
        if label:
            if label_pos is None:
                (x1, y1), (x2, y2) = pts[len(pts) // 2 - 1], pts[len(pts) // 2]
                label_pos = ((x1 + x2) / 2, (y1 + y2) / 2)
            self.label(label_pos[0], label_pos[1], label, label_color or color)

    def _head(self, a: tuple[float, float], b: tuple[float, float], color: str) -> None:
        ang = math.atan2(b[1] - a[1], b[0] - a[0])
        L, W = 9.0, 4.5
        p1 = (b[0] - L * math.cos(ang) + W * math.sin(ang), b[1] - L * math.sin(ang) - W * math.cos(ang))
        p2 = (b[0] - L * math.cos(ang) - W * math.sin(ang), b[1] - L * math.sin(ang) + W * math.cos(ang))
        self.front.append(f'<path d="M {b[0]:.1f} {b[1]:.1f} L {p1[0]:.1f} {p1[1]:.1f} L {p2[0]:.1f} {p2[1]:.1f} Z" '
                          f'fill="{color}"/>')

    # ---- sequence-diagram helpers ---------------------------------------
    def participants(self, items: list[tuple[str, float, str]], top: float = 24, bottom: float | None = None,
                     w: float = 170) -> dict[str, float]:
        bottom = bottom or self.h - 20
        xs = {}
        for name, cx, style in items:
            self.box(cx - w / 2, top, w, 44, name, style=style)
            self.back.append(f'<line x1="{cx}" y1="{top + 44}" x2="{cx}" y2="{bottom}" stroke="#B9B7AF" '
                             f'stroke-width="1.2" stroke-dasharray="4 4"/>')
            xs[name] = cx
        return xs

    def msg(self, y: float, x1: float, x2: float, s: str, n: int | None = None, ret: bool = False,
            color: str = ARROW, bg: str = "#FFFFFF") -> None:
        gap = 4 if x2 > x1 else -4
        self.arrow([(x1, y), (x2 - gap, y)], dashed=ret, color=color)
        self.label((x1 + x2) / 2, y - 13, s, INK, 12, bg=bg)
        if n is not None:
            self.badge(x1 + (12 if x2 > x1 else -12), y, str(n))

    def self_msg(self, y: float, x: float, s: str, n: int | None = None, color: str = ARROW) -> None:
        self.arrow([(x + 4, y), (x + 42, y), (x + 42, y + 22), (x + 6, y + 22)], color=color)
        self.label(x + 50, y + 11, s, INK, 12, anchor="start")
        if n is not None:
            self.badge(x - 12, y, str(n))

    def frame(self, x: float, y: float, w: float, h: float, label: str, dividers: list[tuple[float, str]] = (),
              color: str = "#9A988F") -> None:
        self.back.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="none" stroke="{color}" '
                         f'stroke-width="1.1" stroke-dasharray="3 3"/>')
        tw_ = text_width(label, 11.5, True) + 16
        self.back.append(f'<path d="M {x} {y + 8} Q {x} {y} {x + 8} {y} L {x + tw_} {y} L {x + tw_} {y + 14} '
                         f'L {x + tw_ - 8} {y + 22} L {x} {y + 22} Z" fill="#F1F0EC" stroke="{color}" stroke-width="1.1"/>')
        self.text(x + 8, y + 11, label, 11.5, INK, bold=True)
        for dy, dl in dividers:
            self.back.append(f'<line x1="{x}" y1="{dy}" x2="{x + w}" y2="{dy}" stroke="{color}" stroke-width="1.1" '
                             f'stroke-dasharray="3 3"/>')
            self.label(x + 8, dy + 13, dl, MUTED, 11.5, anchor="start", italic=True)

    def band(self, x: float, y: float, w: float, h: float, fill: str) -> None:
        self.back.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="8" fill="{fill}"/>')

    # ---- output -------------------------------------------------------------
    def svg(self) -> str:
        body = "\n".join(self.back + self.mid + self.front)
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{self.w}" height="{self.h}" '
                f'viewBox="0 0 {self.w} {self.h}" role="img" aria-label="{escape(self.alt)}">\n'
                f'<title>{escape(self.alt)}</title>\n'
                f'<rect width="{self.w}" height="{self.h}" rx="16" fill="#FFFFFF"/>\n{body}\n</svg>\n')

    def save(self) -> list[str]:
        svg_path = HERE / "svg" / f"{self.name}.svg"
        png_path = HERE / "png" / f"{self.name}.png"
        svg_path.write_text(self.svg(), encoding="utf-8")
        if shutil.which("rsvg-convert"):
            subprocess.run(["rsvg-convert", "-z", "2", "-b", "white", "-o", str(png_path), str(svg_path)], check=True)
        return self.warnings
