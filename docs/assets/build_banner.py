"""Write docs/assets/banner.svg from banner.template.svg, with the emblem
(kyo.svg) inlined. An SVG shown through <img>, as GitHub shows README
images, can't load other files, so the emblem has to be copied in.

    python3 docs/assets/build_banner.py
"""

from pathlib import Path

HERE = Path(__file__).parent
emblem = (HERE / "kyo.svg").read_text(encoding="utf-8")
inner = emblem[emblem.index("<defs>") : emblem.rindex("</svg>")].rstrip()
template = (HERE / "banner.template.svg").read_text(encoding="utf-8")
marker = "<!-- EMBLEM -->"
assert template.count(marker) == 1
banner = template.replace(marker, inner).replace(
    "<!-- emblem: docs/assets/kyo.svg, inlined by build_banner.py -->",
    "<!-- emblem: generated from banner.template.svg and kyo.svg by build_banner.py -->",
)
(HERE / "banner.svg").write_text(banner, encoding="utf-8")
