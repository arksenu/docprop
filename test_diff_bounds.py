"""Bounds on the comparisons a pull-request documentation check actually runs.

A check of a drifted mirror, a drifted section quote, or a stale linked
document must return without time that grows with the square of the document.
The same bound applies to the GitHub Action entry point, which runs that check
in a subprocess. These tests fail while that blow-up is present.

Run with Python 3.13 and doc-lattice 7.4.1 installed next to that interpreter:

    python -I -m pip install 'doc-lattice==7.4.1'
    python -B -m unittest -v test_diff_bounds
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

import docprop
import github_action as action

LATTICE = Path(shutil.which(docprop.default_lattice()) or docprop.default_lattice())
# Far above the measured quadratic cases, so a hang fails the test instead of
# waiting for a job-level limit. The assertion itself is the growth bound.
CHECK_TIMEOUT_SECONDS = 120


def distinct_body(pairs: int, marker: str) -> str:
    """Distinct lines, alternating shared and side-specific, so matching is fragmented."""
    rows: list[str] = []
    for index in range(pairs):
        rows.append(f"shared-{index:06d}")
        rows.append(f"{marker}-{index:06d}")
    return "\n".join(rows) + "\n"


def repeated_body(lines: int, marker: str) -> str:
    rows = ["same wording on every line"] * lines
    rows[lines // 2] = marker
    return "\n".join(rows) + "\n"


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True)


class ComparisonBounds(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()

    def snapshot(self) -> dict[str, bytes]:
        found: dict[str, bytes] = {}
        for path in self.repo.rglob("*"):
            if path.is_file() and ".git" not in path.parts:
                found[path.relative_to(self.repo).as_posix()] = path.read_bytes()
        return found

    def assert_repo_unchanged(self, before: dict[str, bytes]) -> None:
        self.assertEqual(self.snapshot(), before)

    def elapsed_check(self) -> float:
        started = time.perf_counter()
        try:
            subprocess.run(
                [sys.executable, "-B", str(Path(docprop.__file__).resolve()),
                 "check", "--repo", str(self.repo), "--format", "json"],
                cwd=self.repo, capture_output=True, text=True, timeout=CHECK_TIMEOUT_SECONDS,
                check=False)
        except subprocess.TimeoutExpired as exc:
            self.fail(f"docprop check did not return within {CHECK_TIMEOUT_SECONDS}s: {exc}")
        return time.perf_counter() - started

    def assert_bounded_growth(self, smaller: float, larger: float) -> None:
        """Doubling the pathological document must not multiply the check time by four."""
        if smaller < 0.25:
            self.assertLess(larger, 2.0, f"times {smaller:.3f}s then {larger:.3f}s")
        else:
            self.assertLess(larger, smaller * 3, f"times {smaller:.3f}s then {larger:.3f}s")

    def write_mirror(self, canonical: str, copy: str, *, section: bool) -> None:
        if section:
            config = (
                '[[mirror]]\ncanonical = "canonical.md"\ncopy = "copy.md"\n'
                'canonical_section = "source"\ncopy_section = "quote"\n'
            )
            (self.repo / "canonical.md").write_text(
                "# Canon\n\n## Source {#source}\n\n" + canonical + "\n## End\n\nTail.\n",
                encoding="utf-8")
            (self.repo / "copy.md").write_text(
                "# Copy\n\n## Quote {#quote}\n\n" + copy + "\n## End\n\nTail.\n",
                encoding="utf-8")
        else:
            config = '[[mirror]]\ncanonical = "canonical.md"\ncopy = "copy.md"\n'
            (self.repo / "canonical.md").write_text("# Canon\n\n" + canonical, encoding="utf-8")
            (self.repo / "copy.md").write_text("# Copy\n\n" + copy, encoding="utf-8")
        (self.repo / ".docprop.toml").write_text(config, encoding="utf-8")

    def grow_mirror(self, build, small: int, large: int, *, section: bool) -> None:
        self.write_mirror(build(small, "canon"), build(small, "copy"), section=section)
        before = self.snapshot()
        smaller = self.elapsed_check()
        self.assert_repo_unchanged(before)
        self.write_mirror(build(large, "canon"), build(large, "copy"), section=section)
        before = self.snapshot()
        larger = self.elapsed_check()
        self.assert_repo_unchanged(before)
        self.assert_bounded_growth(smaller, larger)

    def test_whole_file_mirror_distinct_lines_stay_bounded(self) -> None:
        self.grow_mirror(distinct_body, 2000, 4000, section=False)

    def test_section_mirror_distinct_lines_stay_bounded(self) -> None:
        self.grow_mirror(distinct_body, 2000, 4000, section=True)

    def test_whole_file_mirror_repeated_lines_stay_bounded(self) -> None:
        self.grow_mirror(repeated_body, 4000, 8000, section=False)

    @unittest.skipUnless(LATTICE.is_file(), "doc-lattice is not installed")
    def test_stale_link_distinct_lines_stay_bounded(self) -> None:
        smaller = self.elapsed_stale_link(4000)
        larger = self.elapsed_stale_link(8000)
        self.assert_bounded_growth(smaller, larger)

    def elapsed_stale_link(self, pairs: int) -> float:
        repo = self.repo
        for child in list(repo.iterdir()):
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        git(repo, "init", "-q")
        (repo / "docs").mkdir()
        (repo / ".doc-lattice.yml").write_text(
            "lattice_format: 2\ndocs_roots: [docs]\n", encoding="utf-8")
        (repo / "docs" / "faq.md").write_text(
            "---\nid: faq\nderives_from:\n  - ref: spec#pricing\n---\n# FAQ\n\nThe old plan remains.\n",
            encoding="utf-8")
        spec = repo / "docs" / "spec.md"
        spec.write_text(self.upstream("old", pairs), encoding="utf-8")
        subprocess.run([str(LATTICE), "reconcile", "--all"], cwd=repo, check=True,
                       capture_output=True, text=True)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "baseline")
        spec.write_text(self.upstream("new", pairs), encoding="utf-8")
        before = self.snapshot()
        elapsed = self.elapsed_check()
        self.assert_repo_unchanged(before)
        return elapsed

    def upstream(self, marker: str, pairs: int) -> str:
        return (
            "---\nid: spec\n---\n# Spec\n\n## Pricing {#pricing}\n\n"
            + distinct_body(pairs, marker)
        )


class ActionBounds(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "docs"
        self.repo.mkdir()
        self.env = {
            **os.environ,
            "RUNNER_TEMP": str(self.root),
            "GITHUB_OUTPUT": str(self.root / "output"),
            "GITHUB_STEP_SUMMARY": str(self.root / "job.md"),
        }

    def snapshot(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in self.repo.iterdir() if path.is_file()}

    def elapsed_action(self, pairs: int) -> float:
        (self.repo / ".docprop.toml").write_text(
            '[[mirror]]\ncanonical = "canonical.md"\ncopy = "copy.md"\n', encoding="utf-8")
        (self.repo / "canonical.md").write_text(
            "# Canon\n\n" + distinct_body(pairs, "canon"), encoding="utf-8")
        (self.repo / "copy.md").write_text(
            "# Copy\n\n" + distinct_body(pairs, "copy"), encoding="utf-8")
        before = self.snapshot()
        for name in ("output", "job.md"):
            path = self.root / name
            if path.exists():
                path.unlink()
        started = time.perf_counter()
        try:
            subprocess.run(
                [sys.executable, "-B", str(Path(action.__file__).resolve()), "check", str(self.repo)],
                cwd=self.root, env=self.env, capture_output=True, text=True,
                timeout=CHECK_TIMEOUT_SECONDS, check=False)
        except subprocess.TimeoutExpired as exc:
            self.fail(f"action check did not return within {CHECK_TIMEOUT_SECONDS}s: {exc}")
        self.assertEqual(self.snapshot(), before)
        return time.perf_counter() - started

    def test_action_check_distinct_lines_stay_bounded(self) -> None:
        smaller = self.elapsed_action(2000)
        larger = self.elapsed_action(4000)
        if smaller < 0.25:
            self.assertLess(larger, 2.0, f"times {smaller:.3f}s then {larger:.3f}s")
        else:
            self.assertLess(larger, smaller * 3, f"times {smaller:.3f}s then {larger:.3f}s")


if __name__ == "__main__":
    unittest.main()
