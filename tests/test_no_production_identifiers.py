"""The public repo must not contain production identifiers (prd/02).

This has been broken by hand four times in one day — always the same way: a
measured example pasted verbatim into a doc or a release note. The manual
`rg -i '…' .` step is skipped under time pressure, so the check becomes a test
instead: it fails the suite, it names the file and line, and it runs wherever the
suite runs.

The forbidden terms are assembled from parts so that this file does not contain
them itself. Add a term by adding its pieces; never paste the word.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Assembled, so this test cannot match itself. Keep each term in pieces.
TERMS = (
    "gr" + "ail",        # a project key prefix / tenant fragment
    "spec" + "tx",       # a repository slug
    "dt" + "-rnd",       # an organisation key
)
PATTERN = re.compile("|".join(re.escape(term) for term in TERMS), re.IGNORECASE)

#: Binary assets are not text; the icon PNGs are ours and carry none.
SKIP_SUFFIXES = {".png", ".ico", ".jpg", ".jpeg", ".gif", ".webp", ".duckdb",
                 ".tgz", ".bundle", ".whl", ".zip"}


def tracked_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True,
    ).stdout
    names = [name for name in out.decode().split("\0") if name]
    return [ROOT / name for name in names if Path(name).suffix.lower() not in SKIP_SUFFIXES]


class ProductionIdentifierTests(unittest.TestCase):
    def test_no_tracked_file_contains_a_production_identifier(self):
        offenders: list[str] = []
        for path in tracked_files():
            if path.resolve() == Path(__file__).resolve():
                continue                      # the assembled parts live here
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if PATTERN.search(line):
                    rel = path.relative_to(ROOT)
                    offenders.append(f"{rel}:{number}")
        self.assertEqual(
            offenders, [],
            "production identifier in the public repo (prd/02) — substitute DEMO-…, "
            "demo-tlla, DEMO/widget, acme: " + ", ".join(offenders),
        )

    def test_git_history_is_clean_too(self):
        """A file can be scrubbed while the commit that added it still leaks."""
        out = subprocess.run(
            ["git", "log", "--all", "-S" + TERMS[0], "--oneline"],
            cwd=ROOT, capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(
            out, "",
            "a commit in history still contains a production identifier; rewriting "
            "all refs is the authorised purge (AGENTS.md): " + out,
        )


if __name__ == "__main__":
    unittest.main()
