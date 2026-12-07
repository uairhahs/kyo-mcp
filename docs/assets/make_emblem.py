"""Generate Kyo's emblem (docs/assets/kyo.svg): a golden brush ensō around a
golden 経, on a disc of ink, after the Isshin emblem.

    make_emblem.py YujiBoku-Regular.ttf kyo.svg

The font is Yuji Boku (SIL Open Font License 1.1), from
https://github.com/google/fonts/tree/main/ofl/yujiboku. Only the outline of
one glyph ends up in the SVG, so the emblem needs no font to display. The
ensō is drawn here: a brush stroke that starts heavy, thins, and frays into
dry-brush bristles. Needs fontTools. After changing the emblem, paste its
<defs> and drawing into the <svg> nested in banner.svg.
"""

import math
import random
import sys

from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

FONT, OUT = sys.argv[1], sys.argv[2]
C = 256.0
random.seed(11)


def glyph_path(char: str, box: float, cy_shift: float = 0.0) -> str:
    font = TTFont(FONT)
    name = font.getBestCmap()[ord(char)]
    glyphs = font.getGlyphSet()
    bounds = BoundsPen(glyphs)
    glyphs[name].draw(bounds)
    x0, y0, x1, y1 = bounds.bounds
    scale = box / max(x1 - x0, y1 - y0)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    pen = SVGPathPen(glyphs, ntos=lambda v: f"{v:.1f}")
    # Flip y and centre on the disc.
    transform = (scale, 0, 0, -scale, C - cx * scale, C + cy * scale + cy_shift)
    glyphs[name].draw(TransformPen(pen, transform))
    return pen.getCommands()


def point(angle: float, radius: float):
    return C + radius * math.cos(angle), C + radius * math.sin(angle)


def ribbon(a0, a1, radius_of, width_of, steps=240):
    """A closed polygon along an arc, centred on radius_of(t), width_of(t)."""
    outer, inner = [], []
    for i in range(steps + 1):
        t = i / steps
        a = a0 + (a1 - a0) * t
        r, w = radius_of(t), width_of(t)
        outer.append(point(a, r + w / 2))
        inner.append(point(a, r - w / 2))
    pts = outer + inner[::-1]
    return "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts) + " Z"


# The stroke starts heavy at the lower left and runs clockwise (in screen
# terms, increasing angle) for about 320 degrees.
START = math.radians(128)
SPAN = math.radians(318)
R = 192.0


def body_width(t: float) -> float:
    # A pressed start, a full belly, then lifting off.
    press = 0.9 + 0.1 * (1 - math.exp(-t * 20))
    return 58 * press * (1 - 0.5 * t) * (1 + 0.06 * math.sin(t * 9))


def body_radius(t: float) -> float:
    return R + 6 * math.sin(t * math.pi * 1.3) - 4 * t


def smoothstep(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


paths = []
body_end = 0.80
fade_from = 0.60  # the body thins out from here, under the bristles
paths.append(
    ribbon(
        START,
        START + SPAN * body_end,
        lambda t: body_radius(t * body_end),
        lambda t: body_width(t * body_end)
        * (1 - 0.92 * smoothstep((t * body_end - fade_from) / (body_end - fade_from))),
    )
)
# The heavy start, where the brush first pressed down: a round end.
bx, by = point(START, body_radius(0))
br = body_width(0) / 2
blob = f"M{bx - br:.1f},{by:.1f} a{br:.1f},{br:.1f} 0 1,0 {2 * br:.1f},0 a{br:.1f},{br:.1f} 0 1,0 {-2 * br:.1f},0 Z"

# Dry-brush tail: bristles that split off as the body thins, and run out
# at different places.
strands = []
band = body_width(fade_from)
count = 15
for k in range(count):
    offset = (k / (count - 1) - 0.5) * band * 0.92
    t0 = fade_from + random.uniform(-0.02, 0.06)
    t1 = body_end + random.uniform(0.04, 0.22)
    w0 = random.uniform(1.4, 4.2)

    def radius_of(t, offset=offset, t0=t0, t1=t1):
        tt = t0 + (t1 - t0) * t
        return body_radius(tt) + offset * (1 - 0.4 * t)

    def width_of(t, w0=w0):
        return w0 * (1 - t) ** 1.3 + 0.12

    strands.append(
        ribbon(START + SPAN * t0, START + SPAN * t1, radius_of, width_of, 160)
    )

glyph = glyph_path("経", 226, cy_shift=2)

svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512" width="512" height="512">
  <title>Kyo</title>
  <!-- Kyo (経): a golden brush ensō around 経, on a disc of ink. The glyph is
       from Yuji Boku (SIL Open Font License 1.1), converted to outlines. -->
  <defs>
    <linearGradient id="gold" gradientUnits="userSpaceOnUse" x1="90" y1="430" x2="430" y2="80">
      <stop offset="0" stop-color="#8a5a12"/>
      <stop offset="0.35" stop-color="#c98a1c"/>
      <stop offset="0.65" stop-color="#f2c14e"/>
      <stop offset="0.85" stop-color="#ffe7a3"/>
      <stop offset="1" stop-color="#f6cf6a"/>
    </linearGradient>
    <linearGradient id="gold-glyph" gradientUnits="userSpaceOnUse" x1="150" y1="390" x2="370" y2="120">
      <stop offset="0" stop-color="#b07a1a"/>
      <stop offset="0.5" stop-color="#f2c14e"/>
      <stop offset="1" stop-color="#fff0c2"/>
    </linearGradient>
    <radialGradient id="disc" cx="0.4" cy="0.35" r="0.75">
      <stop offset="0" stop-color="#1f2033"/>
      <stop offset="0.7" stop-color="#11111b"/>
      <stop offset="1" stop-color="#0b0b10"/>
    </radialGradient>
    <filter id="lift" x="-10%" y="-10%" width="120%" height="120%">
      <feDropShadow dx="0" dy="3" stdDeviation="4" flood-color="#000000" flood-opacity="0.55"/>
    </filter>
    <filter id="rough" x="-5%" y="-5%" width="110%" height="110%">
      <feTurbulence type="fractalNoise" baseFrequency="0.02" numOctaves="2" seed="7"/>
      <feDisplacementMap in="SourceGraphic" scale="2.5"/>
    </filter>
  </defs>

  <!-- disc: the ensō's opposite tone, for contrast on any background -->
  <circle cx="256" cy="256" r="238" fill="url(#disc)"/>
  <circle cx="256" cy="256" r="236" fill="none" stroke="#f2c14e" stroke-opacity="0.18" stroke-width="2"/>

  <!-- ensō -->
  <g fill="url(#gold)" filter="url(#rough)">
    <path d="{paths[0]}"/>
    <path d="{blob}"/>
{chr(10).join(f'    <path d="{s}"/>' for s in strands)}
  </g>

  <!-- 経 (kyō): a thread through the loom; scripture; to pass through -->
  <path fill="url(#gold-glyph)" filter="url(#lift)" d="{glyph}"/>
</svg>
"""
open(OUT, "w").write(svg)
print(len(svg))
