"""Security tests for baseline probes during documentation review.

A pull request can add derives_from links whose saved baselines match none of the
upstream file's recent commits. The check must still report those links, and it
must not start a doc-lattice process for every historical blob of every section
link. One hung probe must not hold the check open.

These tests fail while that fan-out is present. They pass once a check stays
inside a small probe budget and each doc-lattice process has a short deadline.

Run (doc-lattice 7.4.1 on PATH, Python 3.13):

    python -B -m unittest -v test_baseline_probe_budget
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

import docprop

REPO_ROOT = Path(__file__).resolve().parent
HISTORY = 16
SECTION_LINKS = 4
# A check that walks every blob, or repeats that walk per section, starts more
# doc-lattice processes than there are revisions of the file. Graph and check
# on the repository itself are not counted; only baseline probes are.
PROBE_LIMIT = HISTORY
HUNG_PROBE_SECONDS = 90
CHECK_DEADLINE_SECONDS = 20
UNMATCHED_SEEN = "not-a-real-baseline"

WRAPPER = textwrap.dedent(
    """\
    import os
    import sys
    import time
    from pathlib import Path

    watch = Path(os.environ["DOCPROP_WATCH_REPO"]).resolve()
    kind = "repo" if Path.cwd().resolve() == watch else "probe"
    with Path(os.environ["DOCPROP_PROBE_LOG"]).open("a", encoding="utf-8") as handle:
        handle.write(kind + "\\n")
        handle.flush()
    delay = os.environ.get("DOCPROP_PROBE_DELAY", "")
    if kind == "probe" and delay:
        time.sleep(float(delay))
    real = os.environ["DOCPROP_REAL_LATTICE"]
    os.execv(real, [real, *sys.argv[1:]])
    """
)


def lattice_binary() -> Path:
    found = shutil.which("doc-lattice")
    if not found:
        raise RuntimeError("doc-lattice is not installed; install doc-lattice==7.4.1")
    return Path(found)


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Docprop Test", "-c", "user.email=docprop-test@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    )


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def upstream_text(revision: int) -> str:
    sections = []
    for index in range(SECTION_LINKS):
        sections.append(
            f"## Section {index} {{#s{index}}}\n\n"
            f"Pricing clause {index} at revision {revision}.\n"
        )
    return "---\nid: spec\n---\n# Spec\n\n" + "\n".join(sections)


def downstream_text() -> str:
    links = "\n".join(
        f"  - ref: spec#s{index}\n    seen: {UNMATCHED_SEEN}" for index in range(SECTION_LINKS)
    )
    return f"---\nid: faq\nderives_from:\n{links}\n---\n# FAQ\n\nThe old pricing clause.\n"


def make_repo(root: Path, revisions: int, sections: int | None = None) -> Path:
    """Git repository whose spec has ``revisions`` distinct committed blobs.

    The faq file is the attacker-controlled pull request document: several section
    links, each storing a baseline that matches none of those blobs.
    """
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    write(repo / ".doc-lattice.yml", "lattice_format: 2\ndocs_roots: [docs]\n")
    spec = repo / "docs" / "spec.md"
    for revision in range(revisions):
        write(spec, upstream_text(revision))
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", f"spec revision {revision}")
    write(repo / "docs" / "faq.md", downstream_text() if sections is None else _downstream(sections))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "add stale section links")
    return repo


def _downstream(sections: int) -> str:
    links = "\n".join(
        f"  - ref: spec#s{index}\n    seen: {UNMATCHED_SEEN}" for index in range(sections)
    )
    return f"---\nid: faq\nderives_from:\n{links}\n---\n# FAQ\n\nThe old pricing clause.\n"


def install_wrapper(root: Path, repo: Path, log: Path, real: Path, delay: str) -> Path:
    path = root / "doc-lattice"
    path.write_text("#!" + sys.executable + "\n" + WRAPPER, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def wrapper_env(repo: Path, log: Path, real: Path, delay: str) -> dict[str, str]:
    env = os.environ.copy()
    env["DOCPROP_WATCH_REPO"] = str(repo)
    env["DOCPROP_PROBE_LOG"] = str(log)
    env["DOCPROP_REAL_LATTICE"] = str(real)
    if delay:
        env["DOCPROP_PROBE_DELAY"] = delay
    else:
        env.pop("DOCPROP_PROBE_DELAY", None)
    return env


def log_lines(log: Path) -> list[str]:
    if not log.is_file():
        return []
    return [line for line in log.read_text(encoding="utf-8").splitlines() if line]


def probe_count(log: Path) -> int:
    return sum(1 for line in log_lines(log) if line == "probe")


class BaselineProbeBudgetTests(unittest.TestCase):
    """The review entry points are the docprop CLI and the GitHub Action check."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.lattice = lattice_binary()

    def test_stale_section_links_do_not_probe_every_historical_blob(self) -> None:
        with tempfile.TemporaryDirectory(prefix="docprop-budget-") as tmp:
            root = Path(tmp)
            repo = make_repo(root, HISTORY)
            log = root / "lattice-starts.log"
            wrapper = install_wrapper(root, repo, log, self.lattice, delay="")
            env = wrapper_env(repo, log, self.lattice, delay="")
            started = time.monotonic()
            result = subprocess.run(
                [sys.executable, str(REPO_ROOT / "docprop.py"), "check",
                 "--repo", str(repo), "--format", "json", "--lattice-bin", str(wrapper)],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
            )
            elapsed = time.monotonic() - started
            self.assertTrue(log.is_file(), "baseline probe wrapper recorded no lattice starts")
            starts = len(log_lines(log))
            self.assertNotEqual(result.returncode, docprop.EXIT_ERROR, result.stderr)
            report = json.loads(result.stdout)
            self.assertTrue(report["needs_review"])
            stale = [item for item in report["links"]["items"] if item.get("state") == "STALE"]
            self.assertEqual(len(stale), SECTION_LINKS)
            # Repository graph/check plus a per-section walk of every blob starts
            # far more doc-lattice processes than the file has revisions.
            self.assertLess(
                starts, PROBE_LIMIT,
                f"{starts} doc-lattice processes ({probe_count(log)} baseline probes) for "
                f"{SECTION_LINKS} stale section links over {HISTORY} revisions in {elapsed:.1f}s",
            )

    def test_check_returns_while_a_baseline_probe_is_stuck(self) -> None:
        """Same command the GitHub Action runs: docprop.py check --repo --format json.

        The probe binary is selected with --lattice-bin so the deadline does not
        depend on which doc-lattice sits next to the interpreter.
        """
        with tempfile.TemporaryDirectory(prefix="docprop-hang-") as tmp:
            root = Path(tmp)
            repo = make_repo(root, revisions=3, sections=1)
            log = root / "lattice-starts.log"
            wrapper = install_wrapper(root, repo, log, self.lattice, delay=str(HUNG_PROBE_SECONDS))
            env = wrapper_env(repo, log, self.lattice, delay=str(HUNG_PROBE_SECONDS))
            proc = subprocess.Popen(
                [sys.executable, str(REPO_ROOT / "docprop.py"), "check",
                 "--repo", str(repo), "--format", "json", "--lattice-bin", str(wrapper)],
                cwd=REPO_ROOT, env=env, start_new_session=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                stdout, stderr = proc.communicate(timeout=CHECK_DEADLINE_SECONDS)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
                self.fail(
                    "docprop check was still running after "
                    f"{CHECK_DEADLINE_SECONDS}s while a baseline probe slept; "
                    f"lattice log: {log.read_text(encoding='utf-8') if log.is_file() else ''!r}"
                )
            self.assertNotEqual(proc.returncode, None)
            if probe_count(log) == 0 and proc.returncode == docprop.EXIT_ERROR:
                self.fail(f"check failed before any baseline probe: {stderr}")
            if probe_count(log) == 0 and proc.returncode != docprop.EXIT_FINDINGS:
                self.fail(
                    "check finished without probing and without reporting the stale link: "
                    f"exit={proc.returncode} stderr={stderr!r} stdout={stdout!r}"
                )


if __name__ == "__main__":
    unittest.main()
