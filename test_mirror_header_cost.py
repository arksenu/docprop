"""Mirror checks must finish when a copy is a long run of leading HTML comments.

The GitHub Action runs ``docprop.py check`` on the checked-out pull request.
For a whole-file mirror, that comparison splits leading HTML comments from the
body. A pull request can declare such a mirror and fill the copy with repeated
short comments. The check has to finish in about the same time as a same-sized
file that is not a comment run, and it still has to report that the bodies
differ (or reject the input). A check that is still running past that bound is
the stall.

Run: python -B -m unittest -v test_mirror_header_cost
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

COMMENT_LINE = "<!--x-->\n"
COMMENT_COUNT = 400_000
# A same-sized file with no leading comments finishes well under a second.
# Copying the unread remainder once per comment does not; walking an index
# through the original string does.
SLOWDOWN_LIMIT = 12
FLOOR_SECONDS = 2.0


def write_repo(root: Path, copy_text: str) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    (repo / ".docprop.toml").write_text(
        '[[mirror]]\ncanonical = "source.md"\ncopy = "copy.md"\n', encoding="utf-8")
    (repo / "source.md").write_text("# Title\n\nCanonical body.\n", encoding="utf-8")
    (repo / "copy.md").write_text(copy_text, encoding="utf-8")
    return repo


def snapshot(repo: Path) -> dict[str, bytes]:
    return {path.relative_to(repo).as_posix(): path.read_bytes()
            for path in repo.rglob("*") if path.is_file()}


def run_action_check(repo: Path, runner_temp: Path, timeout: float):
    """Run the action's check step. Return None when it does not finish in time."""
    runner_temp.mkdir(parents=True)
    output = runner_temp / "output"
    env = os.environ.copy()
    env.update({
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(runner_temp / "summary.md"),
    })
    proc = subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).with_name("github_action.py")),
         "check", str(repo)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True)
    started = time.perf_counter()
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return None
    elapsed = time.perf_counter() - started
    recorded = {}
    if output.is_file():
        recorded = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
    return elapsed, proc.returncode, stdout, stderr, recorded


class LeadingCommentMirrorCostTests(unittest.TestCase):
    def test_repeated_leading_comments_do_not_stall_the_mirror_check(self) -> None:
        comment_text = COMMENT_LINE * COMMENT_COUNT + "# Title\n\nCopy body.\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain = write_repo(root / "plain", "x" * len(comment_text))
            plain_result = run_action_check(plain, root / "plain-runner", timeout=30)
            self.assertIsNotNone(plain_result, "same-sized file with no leading comments did not finish")
            plain_elapsed, plain_rc, _, plain_err, plain_out = plain_result
            self.assertEqual(plain_rc, 0, plain_err)
            self.assertEqual(plain_out.get("exit-code"), "1", plain_out)

            attack = write_repo(root / "attack", comment_text)
            before = snapshot(attack)
            budget = max(FLOOR_SECONDS, plain_elapsed * SLOWDOWN_LIMIT)
            attack_result = run_action_check(attack, root / "attack-runner", timeout=budget)
            self.assertEqual(snapshot(attack), before)
            self.assertIsNotNone(
                attack_result,
                f"whole-file mirror check was still running after {budget:.2f}s "
                f"on {COMMENT_COUNT} leading comments "
                f"(a same-sized file finished in {plain_elapsed:.2f}s)")
            elapsed, rc, _stdout, stderr, outputs = attack_result
            self.assertEqual(rc, 0, stderr)
            self.assertIn(outputs.get("exit-code"), {"1", "2"}, outputs)
            if outputs.get("exit-code") == "1":
                report_path = outputs.get("report-path")
                self.assertTrue(report_path and Path(report_path).is_file(), outputs)
                report = json.loads(Path(report_path).read_text(encoding="utf-8"))
                self.assertNotEqual(report["mirrors"][0]["state"], "IN_SYNC")
            self.assertLess(elapsed, budget)


if __name__ == "__main__":
    unittest.main()
