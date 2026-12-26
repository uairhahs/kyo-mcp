# Third-party material

Files copied unmodified from
[open-knowledge-format/open-knowledge-format](https://github.com/open-knowledge-format/open-knowledge-format)
at commit `527e81aff55992be21507e97004286789126f88c` (2026-11-18), licensed
under the Apache License 2.0 (copy:
[LICENSE.open-knowledge-format](LICENSE.open-knowledge-format)).

| Path in this repo                     | Upstream path                               |
| ------------------------------------- | ------------------------------------------- |
| `docs/SPEC.md`                        | `SPEC.md` (the OKF v0.3 specification)      |
| `pkg/kyo_mcp/vendor/okf_validate.py`  | `skills/okf-generate/scripts/validate.py`   |
| `pkg/tests/fixtures/okf/acme_retail/` | `bundles/acme_retail/` (without `viz.html`) |
| `pkg/tests/fixtures/okf/ga4/`         | `bundles/ga4/` (without `viz.html`)         |

The validator is the specification's own conformance checker. Kyo's
`validate_okf_bundle` tool and `kyo-cli validate_bundle` call it, so a
bundle Kyo calls conformant is one the specification's tooling does too.

The sample bundles are used as interoperability fixtures: Kyo's tests
import them, export them again, and check the result against the
originals, byte for byte. Every file listed here is excluded from linting
so it stays identical to upstream.

Kyo 0.2 vendored OKF v0.2 from
[GoogleCloudPlatform/knowledge-catalog](https://github.com/GoogleCloudPlatform/knowledge-catalog)
(`okf/SPEC.md` at `62432a0`), under the same license. OKF has since moved
to its own repository, where v0.3 was published.

The 経 in Kyo's emblem (`docs/assets/kyo.svg`, and inlined in
`docs/assets/banner.svg`) is the outline of one glyph of
[Yuji Boku](https://github.com/google/fonts/tree/main/ofl/yujiboku),
copyright 2021 The Yuji Project Authors, licensed under the SIL Open Font
License 1.1. `docs/assets/make_emblem.py` generates the emblem from the font.

The text in the README graphics (`docs/assets/banner.svg`, `trust.svg` and
`how.svg`) is drawn as outlines of
[TeX Gyre Pagella](https://www.gust.org.pl/projects/e-foundry/tex-gyre/pagella),
by the GUST e-foundry, licensed under the GUST Font License.
`docs/assets/build_graphics.py` generates the graphics from the font.
