# kyo-mcp

An MCP server that keeps a knowledge graph as an
[Open Knowledge Format](https://github.com/open-knowledge-format/open-knowledge-format)
(OKF) v0.3 bundle: a folder of markdown files with YAML frontmatter, one
per concept. Agents create, link, search and review knowledge through MCP
tools; you can edit the same files with any editor, git or sync tool.
SQLite indexes them for full-text search and graph queries, and Kyo can
sync them to Hindsight (semantic recall) and Mnemosyne (spaced
repetition).

```bash
export KYO_BUNDLE_DIR=~/knowledge
uvx --from "git+https://github.com/uairhahs/kyo-mcp#subdirectory=pkg" kyo-mcp   # MCP server, stdio
uvx --from "git+https://github.com/uairhahs/kyo-mcp#subdirectory=pkg" kyo-cli search_concepts "query"
```

From a clone: `uv run kyo-mcp`, `uv run kyo-cli`, `uv run pytest`.

The [project README](https://github.com/uairhahs/kyo-mcp#readme) covers the
tools, the CLI, configuration and safety, and
[docs/OKF.md](https://github.com/uairhahs/kyo-mcp/blob/main/docs/OKF.md)
how Kyo implements OKF v0.3.

License: [MPL-2.0](https://github.com/uairhahs/kyo-mcp/blob/main/LICENSE).
