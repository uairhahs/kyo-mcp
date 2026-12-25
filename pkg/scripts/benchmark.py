"""How Kyo's cost grows with the catalogue: 1,000 and 10,000 made-up notes.

    cd pkg && uv run python scripts/benchmark.py            # compare with the baseline
    cd pkg && uv run python scripts/benchmark.py --save     # record a new baseline

For each size it measures a cold rebuild of the index, a refresh and a
two searches with nothing changed, a refresh after one note was edited by hand,
and a move of a note that a tenth of the others link to. Each runs in its
own process, so peak memory is its own. Everything happens in a temporary
folder.

Times depend on the machine, so they are only shown. The counts don't:
`files` is how many notes were read from disk, `bodies` how many queries
fetched whole notes from the index. tests/test_refresh_cost.py checks them
on a small catalogue.
"""

import argparse
import json
import os
import platform
import random
import re
import statistics
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List

from kyo_mcp import __version__
from kyo_mcp import database as db
from kyo_mcp import store

BASELINE = Path(__file__).with_name("benchmark_baseline.json")
SIZES = (1_000, 10_000)
HUB = "kyo-hub"
BACKLINK_EVERY = 10
RARE_WORD, RARE_EVERY = "quokka", 100
WORDS = (
    "agent backup branch cache catalogue commit config database decision deploy "
    "device error file history host index lesson link merge note path project "
    "query refresh release review schema search server session sync tag test tool"
).split()
_WHOLE_NOTES = re.compile(r"SELECT (c\.)?\*.*\bknowledge_concepts\b", re.DOTALL)


def make_bundle(root: Path, notes: int) -> None:
    """The same `notes` notes every time, the first of them the hub."""
    rng = random.Random(notes)  # nosec B311 - filler text, not a secret
    types = ("concept", "decision", "lesson", "project")
    for kind in types:
        (root / kind).mkdir(parents=True, exist_ok=True)
    for n in range(notes):
        node_id = HUB if n == 0 else f"kyo-{n:06d}"
        kind = types[n % len(types)]
        links = f"\nSee [note](../{types[n // 2 % 4]}/note-{n // 2}.md).\n" if n else ""
        if n and n % BACKLINK_EVERY == 0:
            links += "\nBuilds on [the hub](../concept/note-0.md).\n"
        if n % RARE_EVERY == RARE_EVERY // 2:
            links += f"\nMentions a {RARE_WORD}.\n"
        paragraphs = "\n\n".join(
            " ".join(rng.choices(WORDS, k=60)).capitalize() + "." for _ in range(4)
        )
        (root / kind / f"note-{n}.md").write_text(
            f"---\ntype: {kind}\ntitle: Note {n} {rng.choice(WORDS)}\n"
            f"description: {' '.join(rng.choices(WORDS, k=12))}\n"
            f"tags: [{rng.choice(WORDS)}, {rng.choice(WORDS)}]\nstatus: stable\n"
            f"x-kyo-id: {node_id}\n---\n# Note {n}\n\n{paragraphs}\n{links}",
            encoding="utf-8",
        )


class Counter:
    """Counts notes read from disk and queries for whole notes, while on."""

    def __init__(self) -> None:
        self.on = False
        self.files = self.bodies = 0
        self.root = str(store.bundle_dir())
        sys.addaudithook(self._opened)  # can't be removed, only switched off
        db.get_connection().set_trace_callback(self._queried)

    def _opened(self, event: str, args: Any) -> None:
        if not self.on or event != "open" or "r" not in str(args[1]):
            return
        path = str(args[0])
        if path.startswith(self.root) and path.endswith(".md"):
            self.files += not path.endswith("index.md")

    def _queried(self, sql: str) -> None:
        self.bodies += self.on and bool(_WHOLE_NOTES.search(sql))

    def measure(self, action: Callable[[], object]) -> Dict[str, Any]:
        self.files = self.bodies = 0
        self.on = True
        start = time.perf_counter()
        try:
            action()
        finally:
            seconds = time.perf_counter() - start
            self.on = False
        return {"seconds": seconds, "files": self.files, "bodies": self.bodies}


def _refresh() -> None:
    report = store.refresh()
    if report["errors"] or report["warnings"]:
        raise RuntimeError(f"the made-up notes don't index cleanly: {report}")


def _search(words: str) -> None:
    """As search_knowledge does it, after its refresh."""
    found = db.query_catalog(
        search_term=words,
        include_snippets=True,
        include_body=False,
        include_partial=True,
    )
    if not found:
        raise RuntimeError("the search found nothing")


def _edit() -> None:
    file = store.concept_file("lesson/note-2")
    file.write_bytes(file.read_bytes() + b"\nOne more line.\n")


def scenario(name: str, repeat: int) -> Dict[str, Any]:
    """Run one scenario on the catalogue the environment names. Timed
    `repeat` times where that makes sense, for the median."""
    counter = Counter()
    runs: List[Dict[str, Any]] = []
    if name == "rebuild":
        runs.append(counter.measure(_refresh))
    else:
        store.refresh()
    for n in range(repeat if name != "rebuild" else 0):
        if name == "unchanged refresh":
            runs.append(counter.measure(_refresh))
        elif name in SEARCHES:
            runs.append(counter.measure(lambda: _search(SEARCHES[name])))
        elif name == "one edit":
            _edit()
            runs.append(counter.measure(_refresh))
        elif name == "move":
            move = partial(store.move_concept, HUB, f"moved/hub-{n}")
            runs.append(counter.measure(move))
        else:
            raise ValueError(f"Unknown scenario {name}")
    last = runs[-1]
    seconds = statistics.median(run["seconds"] for run in runs)
    return {**last, "seconds": round(seconds, 4)}


# The made-up notes share so few words that nearly all of them match common
# ones: the worst case.
SEARCHES = {"search, rare word": RARE_WORD, "search, most match": "release history"}
SCENARIOS = ("rebuild", "unchanged refresh", *SEARCHES, "one edit", "move")


def peak_mb() -> float:
    """This process's peak memory. On Linux from /proc, because getrusage
    there also counts the parent's memory from before the exec."""
    try:
        status = Path("/proc/self/status").read_text(encoding="ascii")
        return round(int(status.split("VmHWM:")[1].split()[0]) / 1024, 1)
    except (OSError, IndexError):
        pass
    try:
        import resource
    except ImportError:  # Windows
        return 0.0
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)


def run_size(notes: int, repeat: int) -> Dict[str, Any]:
    results: Dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="kyo-benchmark-") as tmp:
        make_bundle(Path(tmp, "bundle"), notes)
        env = {k: v for k, v in os.environ.items() if not k.startswith("KYO_")}
        env.update(
            KYO_DB_PATH=str(Path(tmp, "kyo.db")),
            KYO_BUNDLE_DIR=str(Path(tmp, "bundle")),
            KYO_SYNC_AUTO="0",
        )
        for name in SCENARIOS:
            done = subprocess.run(
                [sys.executable, __file__, "--one", name, "--repeat", str(repeat)],
                env=env,
                check=True,
                stdout=subprocess.PIPE,
            )
            results[name] = json.loads(done.stdout)
    return results


def show(results: Dict[str, Any], baseline: Dict[str, Any]) -> None:
    print(
        f"{'notes':>7}  {'scenario':<20}{'time':>10}{'files':>8}{'bodies':>8}"
        f"{'peak':>9}   baseline"
    )
    for notes, scenarios in results.items():
        for name, now in scenarios.items():
            then = baseline.get(notes, {}).get(name)
            note = "none"
            if then:
                note = f"{then['seconds'] * 1000:.1f} ms"
                for count in ("files", "bodies"):
                    if then[count] != now[count]:
                        note += f", {count} was {then[count]}"
            print(
                f"{notes:>7}  {name:<20}{now['seconds'] * 1000:>7.1f} ms"
                f"{now['files']:>8}{now['bodies']:>8}{now['peak_mb']:>6.0f} MB   {note}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure how Kyo's cost grows")
    parser.add_argument("--sizes", type=int, nargs="+", default=list(SIZES))
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--save", action="store_true", help="Record the baseline")
    parser.add_argument("--one", choices=SCENARIOS, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.one:
        result = scenario(args.one, args.repeat)
        print(json.dumps({**result, "peak_mb": peak_mb()}))
        return
    results = {str(size): run_size(size, args.repeat) for size in args.sizes}
    saved = json.loads(BASELINE.read_text("utf-8")) if BASELINE.exists() else {}
    show(results, saved.get("results", {}))
    if args.save:
        about = {
            "kyo": __version__,
            "python": platform.python_version(),
            "system": platform.system(),
        }
        text = json.dumps({**about, "results": results}, indent=2)
        BASELINE.write_text(text + "\n", encoding="utf-8")
        print(f"Saved to {BASELINE.name}")


if __name__ == "__main__":
    main()
