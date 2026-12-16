"""Mirror checks must stay cheap when many regions differ.

The GitHub Action runs ``docprop.py check --format json`` on the files in a
pull request. A declared mirror whose copy and canonical text differ in many
separate regions, and whose canonical body has no heading above those regions,
must not make that check's running time grow with the square of the region
count. A pull request can otherwise hold the runner until the job timeout.

Run: python -B -m unittest -v test_mirror_hunk_cost
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path

import docprop

# Quadrupling the regions multiplies a quadratic scan by about 16 and a linear
# scan by about 4. The limit sits between those, so a fix that removes the
# repeated work passes and the current scan fails.
_SMALL_REGIONS = 500
_LARGE_REGIONS = 2000
_GROWTH = _LARGE_REGIONS // _SMALL_REGIONS
_MAX_GROWTH = _GROWTH * 2


def _region_lines(regions: int) -> tuple[list[str], list[str]]:
    canonical: list[str] = []
    copy: list[str] = []
    for index in range(regions):
        shared = f"shared {index}"
        canonical.append(shared)
        copy.append(shared)
        canonical.append(f"canonical {index}")
        copy.append(f"copy {index}")
    return canonical, copy


def _write_mirror(repo: Path, regions: int, section: bool) -> None:
    canonical, copy = _region_lines(regions)
    if section:
        canonical = [f"# Source {{#src}}", *canonical, "# Later {#later}", "Outside the quote."]
        copy = [f"# Quote {{#dst}}", *copy, "# Later quote {#later-dst}", "Outside the quote."]
        config = (
            "[[mirror]]\n"
            'canonical = "canonical.md"\n'
            'copy = "copy.md"\n'
            'canonical_section = "src"\n'
            'copy_section = "dst"\n'
        )
    else:
        config = "[[mirror]]\ncanonical = \"canonical.md\"\ncopy = \"copy.md\"\n"
    (repo / "canonical.md").write_text("\n".join(canonical) + "\n", encoding="utf-8")
    (repo / "copy.md").write_text("\n".join(copy) + "\n", encoding="utf-8")
    (repo / ".docprop.toml").write_text(config, encoding="utf-8")


class MirrorRegionCostTests(unittest.TestCase):
    """The check the action runs, fed the mirror files a pull request can add."""

    def test_whole_file_mirror_does_not_scale_with_the_square_of_changed_regions(self) -> None:
        self._assert_subquadratic(section=False)

    def test_section_mirror_does_not_scale_with_the_square_of_changed_regions(self) -> None:
        self._assert_subquadratic(section=True)

    def _assert_subquadratic(self, section: bool) -> None:
        # A one-region check pays for imports (doc-lattice, on section mirrors).
        # Its time is not part of the ratio.
        self._check(1, section)
        small = self._check(_SMALL_REGIONS, section)
        large = self._check(_LARGE_REGIONS, section)
        growth = large["seconds"] / small["seconds"]
        self.assertLess(
            growth,
            _MAX_GROWTH,
            f"quadrupling changed regions slowed the mirror check by {growth:.1f}x "
            f"({small['seconds']:.3f}s to {large['seconds']:.3f}s)",
        )

    def _check(self, regions: int, section: bool) -> dict[str, float]:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write_mirror(repo, regions, section)
            stdout, stderr = io.StringIO(), io.StringIO()
            started = time.perf_counter()
            # github_action.check runs this command on the checked-out pull request.
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = docprop.main(["check", "--repo", str(repo), "--format", "json"])
            elapsed = time.perf_counter() - started
        self.assertEqual(code, docprop.EXIT_FINDINGS, stderr.getvalue())
        report = json.loads(stdout.getvalue())
        self.assertTrue(report["needs_review"])
        self.assertFalse(report["links"]["enabled"])
        [item] = report["mirrors"]
        self.assertEqual(item["state"], "DRIFTED")
        # Every region differs by one line. A check that stops after the first
        # few regions would report a smaller count.
        self.assertGreaterEqual(item["changed_lines"], regions)
        self.assertTrue(item["sections"])
        return {"seconds": elapsed}


if __name__ == "__main__":
    unittest.main()
