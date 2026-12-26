r"""Draw the README graphics (banner.svg, trust.svg and how.svg) from one set
of parts, so their type, page icon, arrows and seal stay the same.

    uv run --no-project --with fonttools --with uharfbuzz \
        python docs/assets/build_graphics.py FONT_DIR

FONT_DIR holds texgyrepagella-regular.otf and texgyrepagella-italic.otf, from
https://www.gust.org.pl/projects/e-foundry/tex-gyre/pagella (GUST Font
License). An SVG shown through <img>, as GitHub shows README images, can't
load a font or another file, so the text is drawn as outlines and the emblem
(kyo.svg) is copied into the banner.

The gold thread is trusted knowledge, after 経, the warp thread. Green is only
for a human review.
"""

import math
import pathlib
import sys

import uharfbuzz as hb
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

OUT = pathlib.Path(__file__).parent
EMBLEM = OUT / "kyo.svg"
FONTS = pathlib.Path(sys.argv[1])
INK, SOFT, GOLD, DEEP = "#2e2b27", "#4a443b", "#b08a2e", "#6b4a14"
THREAD, CARD, GREEN, PAPER = "#b3a68a", "#fdfaf4", "#5f7f4f", "#f8f3e8"
W, M = 1280, 72


class Face:
    def __init__(self, name):
        p = FONTS / name
        self.tt = TTFont(p)
        self.gs = self.tt.getGlyphSet()
        self.order = self.tt.getGlyphOrder()
        self.hb = hb.Font(hb.Face(hb.Blob.from_file_path(str(p))))
        self.upm = self.tt["head"].unitsPerEm

    def shape(self, s):
        b = hb.Buffer()
        b.add_str(s)
        b.guess_segment_properties()
        hb.shape(self.hb, b, {"kern": True, "liga": True})
        return list(zip(b.glyph_infos, b.glyph_positions, strict=True))

    def width(self, s, size):
        return sum(p.x_advance for _, p in self.shape(s)) * size / self.upm


R, ITALIC = Face("texgyrepagella-regular.otf"), Face("texgyrepagella-italic.otf")
report = []


def text(s, x, y, size, face=R, fill=INK, anchor="start"):
    w = face.width(s, size)
    x0 = x - {"start": 0, "middle": w / 2, "end": w}[anchor]
    report.append((s, round(x0), round(x0 + w), y))
    k = size / face.upm
    pen = SVGPathPen(face.gs, ntos=lambda v: f"{v:.1f}".rstrip("0").rstrip("."))
    cx = x0
    for g, p in face.shape(s):
        face.gs[face.order[g.codepoint]].draw(
            TransformPen(pen, (k, 0, 0, -k, cx + p.x_offset * k, y))
        )
        cx += p.x_advance * k
    return f'<path fill="{fill}" d="{pen.getCommands()}"/>'


def page(cx, cy, s=1.0, faint=False, lines=(38, 52, 44, 50), seal=None, gold=True):
    """A sheet with a folded corner, 84 by 108 at scale 1, around (cx, cy)."""
    ink, fill = ("#a0957f", "#f3ecdd") if faint else (INK, CARD)
    o = [
        f'<g transform="translate({cx},{cy}) scale({s})">',
        f'<path d="M-37,-54H22L42,-34V49a5,5 0 0 1 -5,5H-37a5,5 0 0 1 -5,-5V-49a5,5 0 0 1 5,-5Z" fill="{fill}" stroke="{ink}" stroke-width="{2.4/s:.2f}" stroke-linejoin="round"/>',
        f'<path d="M22,-54V-39a5,5 0 0 0 5,5H42Z" fill="#eadfc8" stroke="{ink}" stroke-width="{2.4/s:.2f}" stroke-linejoin="round"/>',
    ]
    for n, w in enumerate(lines):
        c = GOLD if n == 0 and gold and not faint else "#c4b899"
        o.append(
            f'<path d="M-27,{-24+n*17}h{w if n else 34}" stroke="{c}" stroke-width="{4 if n==0 else 3.2}" stroke-linecap="round"/>'
        )
    if seal:
        o.append(mark(34, 42, seal == "history"))
    return "".join(o) + "</g>"


def mark(x, y, history=False, s=1.0):
    f = (
        (
            f'fill="{PAPER}" stroke="#8f8574" stroke-width="2.2" stroke-dasharray="4 3.5"',
            "#8f8574",
        )
        if history
        else (f'fill="{GREEN}"', PAPER)
    )
    return (
        f'<g transform="translate({x},{y}) rotate(-6) scale({s})"><rect x="-19" y="-19" width="38" height="38" rx="6" {f[0]}/>'
        f'<path d="M-9,0.5l6,6.5l12,-13.5" stroke="{f[1]}" stroke-width="4" fill="none" stroke-linecap="round" stroke-linejoin="round"/></g>'
    )


def arrow(p0, p1, p2, p3, color=SOFT, w=2.6, both=False, head=True):
    """A cubic curve whose heads follow its own direction and end on the point."""

    def tip(at, frm, L=15, H=6.5):
        a = math.atan2(at[1] - frm[1], at[0] - frm[0])
        c, s = math.cos(a), math.sin(a)
        pts = [
            at,
            (at[0] - L * c + H * s, at[1] - L * s - H * c),
            (at[0] - L * 0.72 * c, at[1] - L * 0.72 * s),
            (at[0] - L * c - H * s, at[1] - L * s + H * c),
        ]
        return (
            f'<path fill="{color}" d="M'
            + "L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
            + 'Z"/>',
            pts[2],
        )

    h, a, b = "", p0, p3
    if head:
        t, b = tip(p3, p2)
        h += t
    if both:
        t, a = tip(p0, p1)
        h += t
    a1, c1, c2, b1 = (f"{p[0]:.1f},{p[1]:.1f}" for p in (a, p1, p2, b))
    return (
        f'<path d="M{a1}C{c1} {c2} {b1}" fill="none" stroke="{color}" stroke-width="{w}" stroke-linecap="round"/>'
        + h
    )


def card(name, h, title, desc, body):
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{h}" viewBox="0 0 {W} {h}" role="img" aria-labelledby="title desc">
<title id="title">{title}</title>
<desc id="desc">{desc}</desc>
<defs><radialGradient id="paper" cx=".5" cy=".4" r=".8"><stop offset="0" stop-color="#f8f3e8"/><stop offset="1" stop-color="#f2ebdc"/></radialGradient>
<clipPath id="card"><rect width="{W}" height="{h}" rx="20"/></clipPath></defs>
<rect width="{W}" height="{h}" rx="20" fill="url(#paper)"/>
<g clip-path="url(#card)">
{chr(10).join(body)}
</g>
<rect x="1" y="1" width="{W-2}" height="{h-2}" rx="19" fill="none" stroke="#c9bb9c" stroke-width="2"/>
</svg>
"""
    (OUT / f"{name}.svg").write_text(svg, encoding="utf-8")


# --- banner
e = EMBLEM.read_text(encoding="utf-8")
e = e[e.index("<defs>") : e.rindex("</svg>")]
A, B, C, D_ = (742, 236), (930, 128), (1010, 296), (1176, 176)
card(
    "banner",
    400,
    "Kyo",
    "Kyo: a knowledge graph for agents, kept as plain markdown files. A gold ensō emblem, and concept files linked into a graph by a gold thread, one of them sealed as human-reviewed.",
    [
        f'<svg x="44" y="78" width="244" height="244" viewBox="0 0 512 512">{e}</svg>',
        text("Kyo", 306, 190, 128),
        text("a knowledge graph for agents,", 311, 264, 29, ITALIC, SOFT),
        text("kept as plain markdown files", 311, 301, 29, ITALIC, SOFT),
        # the thread passes behind the sheets and on past the edge
        f'<path d="M{A[0]},{A[1]} C{A[0]+50},{A[1]-60} 860,128 {B[0]},{B[1]} S 1090,176 {D_[0]},{D_[1]} S 1250,150 1300,120" fill="none" stroke="{GOLD}" stroke-width="4.5" stroke-linecap="round"/>',
        arrow((A[0] + 50, A[1] + 22), (840, 290), (890, 304), (C[0] - 50, C[1])),
        arrow((B[0] + 22, B[1] + 62), (962, 206), (980, 214), (C[0] - 12, C[1] - 62)),
        arrow(
            (C[0] + 50, C[1] - 6), (1100, 286), (1140, 270), (D_[0] - 12, D_[1] + 62)
        ),
        page(*A),
        page(*B, seal="on"),
        page(*C, lines=(38, 44, 52)),
        page(*D_, lines=(38, 52, 40)),
    ],
)

# --- trust
cols = [72, 372, 672, 972]
ty = 214
steps = [
    ("an agent writes it", "unverified"),
    ("alice reviews it", "human-reviewed"),
    ("its tags change", "still human-reviewed"),
    ("an agent rewrites it", "unverified again"),
]
b = [
    text("A review lasts until the content changes", M, 84, 42),
    f'<path d="M114,{ty}H372M972,{ty}H1208" stroke="{THREAD}" stroke-width="4" stroke-linecap="round"/>',
    f'<path d="M372,{ty}H972" stroke="{GOLD}" stroke-width="6" stroke-linecap="round"/>',
]
for n, (x, (what, tier)) in enumerate(zip(cols, steps, strict=True)):
    b += [
        page(
            x + 42,
            ty,
            seal=[None, "on", "on", "history"][n],
            lines=(38, 40, 52, 30) if n == 3 else (38, 52, 44, 50),
        ),
        text(what, x, ty + 110, 29),
        text(tier, x, ty + 146, 27, ITALIC, DEEP if n in (1, 2) else SOFT),
    ]
card(
    "trust",
    400,
    "A review lasts until the content changes",
    "A timeline of one concept. An agent writes it: unverified. Alice reviews it: human-reviewed. Its tags change: still human-reviewed. An agent rewrites the text: unverified again, with alice's review kept as history.",
    b,
)

# --- how
ry = 206
F, X = 742, 1090
card(
    "how",
    440,
    "How Kyo works",
    "Agents, through MCP tools, and kyo-cli write through Kyo, which writes the files and then indexes them. You read and edit the same files directly. The files are the source of truth; the SQLite index is rebuilt from them.",
    [
        text("an agent", M, 146, 31),
        text("through MCP", M, 180, 26, ITALIC, SOFT),
        text("kyo-cli", M, 246, 31),
        text("from a shell", M, 280, 26, ITALIC, SOFT),
        text("you", M, 362, 31),
        text("any editor, git or sync tool", M, 396, 26, ITALIC, SOFT),
        arrow((238, 150), (300, 152), (330, 178), (384, 188)),
        arrow((238, 252), (300, 250), (330, 234), (384, 224)),
        f'<rect x="394" y="{ry-58}" width="176" height="116" rx="12" fill="{CARD}" stroke="{INK}" stroke-width="2.4"/>',
        text("Kyo", 482, ry + 17, 52, anchor="middle"),
        arrow((582, ry), (610, ry), (640, ry), (676, ry), GOLD, 4.5),
        text("writes", 627, ry - 18, 26, ITALIC, SOFT, "middle"),
        page(F - 14, ry - 12, lines=()),
        page(F, ry, lines=()),
        page(F + 14, ry + 12),
        text("the files", F, 78, 31, anchor="middle"),
        text("the source of truth", F, 112, 26, ITALIC, DEEP, "middle"),
        arrow((F + 74, ry), (870, ry), (940, ry), (X - 84, ry), GOLD, 4.5),
        text("indexed", (F + 74 + X - 84) / 2, ry - 18, 26, ITALIC, SOFT, "middle"),
        f'<path d="M{X-72},{ry-34}v68a72,18 0 0 0 144,0v-68" fill="#f1eadb" stroke="{INK}" stroke-width="2.4"/><ellipse cx="{X}" cy="{ry-34}" rx="72" ry="18" fill="{CARD}" stroke="{INK}" stroke-width="2.4"/>',
        text("SQLite", X, ry + 24, 29, anchor="middle"),
        text("the index", X, 78, 31, anchor="middle"),
        text("rebuilt from the files", X, 112, 26, ITALIC, SOFT, "middle"),
        arrow((410, 376), (600, 376), (F + 14, 372), (F + 14, ry + 78), both=True),
        text("read and edit directly", 420, 350, 26, ITALIC, SOFT),
    ],
)
for r in report:
    if r[1] < 60 or r[2] > W - 60:
        print("outside the margins:", r)
