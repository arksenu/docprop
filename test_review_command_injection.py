"""Pasted review commands must not start a second program under Command Prompt.

Run (doc-lattice 7.4.1, the version action.yml installs, on Python 3.13):

    python -B -m unittest -v test_review_command_injection

The suggestions under test are the ones a pull request author can influence: a
declared mirror copy path, a document id, and a derives_from ref. Command
Prompt's quoting rules are the ones in Wine 9.0 programs/cmd/wcmdmain.c
WCMD_ReadAndParseLine and WCMD_IsEndQuote: a double quote toggles quoting, a
single quote is an ordinary character, and an ampersand outside double quotes
starts another command.
"""

from __future__ import annotations

import contextlib
import html
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import docprop
import github_action


# Planted program name. It is not a documentation tool, so a suggested command
# that reaches it under Command Prompt rules has started an extra program.
MARKER = "docpropinj"
_TOOL_NAMES = frozenset({
    "python", "python3", "python.exe", "python3.exe",
    "docprop", "docprop.py", "doc-lattice", "doc-lattice.exe", "cd",
})


def _is_end_quote(line: str, index: int, quote_index: int) -> bool:
    """Wine 9.0 WCMD_IsEndQuote: only a real closing double quote ends a quote."""
    if quote_index == 0:
        return False
    quote_count = quote_index
    for character in line[index:]:
        if character == '"':
            quote_count += 1
        elif (quote_count % 2) == 0 and character in "<>|& ":
            break
    return quote_index >= (quote_count // 2)


def command_prompt_commands(line: str) -> list[str]:
    """Split one pasted line the way Command Prompt splits a command line.

    Double quotes suppress separators. Single quotes do not. An unquoted
    ampersand or pipe, including the doubled forms, ends one command and
    starts the next. A caret outside quotes escapes the following character.
    """
    commands: list[str] = []
    buffer: list[str] = []
    in_quotes = 0
    index = 0
    while index < len(line):
        character = line[index]
        if character == '"':
            if _is_end_quote(line, index, in_quotes):
                in_quotes -= 1
            else:
                in_quotes += 1
            buffer.append(character)
            index += 1
            continue
        if character == "^" and in_quotes == 0 and index + 1 < len(line):
            buffer.append(line[index + 1])
            index += 2
            continue
        if in_quotes == 0 and character in "&|":
            commands.append("".join(buffer))
            buffer = []
            if index + 1 < len(line) and line[index + 1] == character:
                index += 2
            else:
                index += 1
            continue
        buffer.append(character)
        index += 1
    if buffer:
        commands.append("".join(buffer))
    return commands


def command_name(segment: str) -> str:
    """First token of one Command Prompt command, with double quotes removed."""
    token: list[str] = []
    in_quotes = False
    for character in segment.strip():
        if character == '"':
            in_quotes = not in_quotes
            continue
        if character in " \t" and not in_quotes:
            break
        token.append(character)
    return "".join(token)


def _allowed(name: str) -> bool:
    base = Path(name).name.casefold()
    return base in _TOOL_NAMES


def extra_programs(line: str) -> list[str]:
    """Programs a tool suggestion would start besides the documentation tool.

    Lines that never invoke the documentation tool are review text, including a
    path printed on its own, and are not pasted command lines.
    """
    names = [command_name(segment) for segment in command_prompt_commands(line)]
    names = [name for name in names if name]
    if not any(_allowed(name) and Path(name).name.casefold() != "cd" for name in names):
        return []
    return [name for name in names if not _allowed(name)]


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, check=True, capture_output=True, text=True)


class _CommentHandler(BaseHTTPRequestHandler):
    def _send(self, payload: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
        self._send(b"[]")

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
        length = int(self.headers.get("Content-Length", "0"))
        self.server.posted.append(self.rfile.read(length))  # type: ignore[attr-defined]
        self._send(b"{}")

    def log_message(self, format: str, *args: object) -> None:
        return


def commit_repo(repo: Path) -> None:
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Untrusted pull request contents")


def require_lattice() -> None:
    binary = docprop.default_lattice()
    if shutil.which(binary) is None and not Path(binary).is_file():
        raise AssertionError(f"doc-lattice is not installed ({binary})")


class ReviewCommandInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.sentinel = self.root / "sentinel"
        script = self.bin / MARKER
        script.write_text("#!/bin/sh\necho ran >> \"$DOC_PROP_INJ_SENTINEL\"\n", encoding="utf-8")
        script.chmod(0o755)

    def mirror_repo(self) -> Path:
        """Copy path with a command separator, and a section id that cannot resolve."""
        repo = self.root / "mirror"
        repo.mkdir()
        write(repo / "source.md", "# Source\n\nCanonical body.\n")
        write(repo / f"notes/pre&{MARKER}&post.md", "# Copy\n\nDifferent body.\n")
        write(repo / "copy.md", "## Quote {#price}\nOld.\n")
        write(repo / ".docprop.toml", f"""
            [[mirror]]
            canonical = "source.md"
            copy = "notes/pre&{MARKER}&post.md"

            [[mirror]]
            canonical = "source.md"
            copy = "copy.md"
            canonical_section = "price"
            copy_section = "pre&{MARKER}&post"
            """)
        commit_repo(repo)
        return repo

    def link_repo(self) -> Path:
        """Document id and derives_from ref with a command separator. Paths are ordinary."""
        require_lattice()
        repo = self.root / "links"
        repo.mkdir()
        write(repo / ".doc-lattice.yml", "lattice_format: 2\ndocs_roots: [docs]\n")
        write(repo / "docs/upstream.md", f"""
            ---
            id: "up&{MARKER}&ref"
            ---
            # Upstream

            Stable text.
            """)
        write(repo / "docs/down.md", f"""
            ---
            id: "down&{MARKER}&id"
            derives_from:
              - ref: "up&{MARKER}&ref"
            ---
            # Down

            Stable text.
            """)
        commit_repo(repo)
        return repo

    def _run_marker(self, name: str) -> None:
        if Path(name).name != MARKER:
            return
        subprocess.run(
            [str(self.bin / MARKER)],
            check=False,
            env={**os.environ, "DOC_PROP_INJ_SENTINEL": str(self.sentinel)})

    def pasted_extras(self, text: str) -> list[str]:
        launched: list[str] = []
        for line in text.splitlines():
            for name in extra_programs(line):
                self._run_marker(name)
                launched.append(name)
        return launched

    def assert_paste_starts_no_extra_program(self, text: str) -> None:
        self.sentinel.unlink(missing_ok=True)
        launched = self.pasted_extras(text)
        if launched:
            ran = self.sentinel.read_text(encoding="utf-8") if self.sentinel.exists() else ""
            self.fail(
                "Pasting the suggested command into Command Prompt starts "
                f"{launched}. Planted program output: {ran!r}")

    def _check_text(self, repo: Path, cwd: Path) -> str:
        # Both shapes of the local suggestion (with and without a leading cd)
        # come from command_in, depending on whether the repo is the cwd.
        # Refusing the input is a fix; the refusal text still has to be safe.
        previous = Path.cwd()
        os.chdir(cwd)
        try:
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                docprop.main(["check", "--repo", str(repo)])
        finally:
            os.chdir(previous)
        return stdout.getvalue() + stderr.getvalue()

    def test_command_prompt_double_quotes_hold_a_separator(self) -> None:
        line = f'python docprop.py sync "notes/pre&{MARKER}&post.md" --repo .'
        self.assertEqual(extra_programs(line), [])
        caret = f"python docprop.py sync notes/pre^&{MARKER}^&post.md --repo ."
        self.assertEqual(extra_programs(caret), [])

    def test_local_copy_path_does_not_start_a_pasted_program(self) -> None:
        repo = self.mirror_repo()
        for label, cwd in (("outside the repo", self.root), ("inside the repo", repo)):
            with self.subTest(cwd=label):
                self.assert_paste_starts_no_extra_program(self._check_text(repo, cwd))

    def test_local_document_id_does_not_start_a_pasted_program(self) -> None:
        repo = self.link_repo()
        for label, cwd in (("outside the repo", self.root), ("inside the repo", repo)):
            with self.subTest(cwd=label):
                self.assert_paste_starts_no_extra_program(self._check_text(repo, cwd))

    def test_unresolved_section_id_does_not_start_a_pasted_program(self) -> None:
        # A section id may contain a separator even though an explicit anchor
        # cannot. The review must not turn that id into a second program.
        repo = self.root / "section"
        repo.mkdir()
        write(repo / "source.md", "## Price {#price}\nCanonical.\n")
        write(repo / "copy.md", "## Quote {#price}\nOld.\n")
        write(repo / ".docprop.toml", f"""
            [[mirror]]
            canonical = "source.md"
            copy = "copy.md"
            canonical_section = "price"
            copy_section = "pre&{MARKER}&post"
            """)
        commit_repo(repo)
        self.assert_paste_starts_no_extra_program(self._check_text(repo, self.root))

    def _action_texts(self, repo: Path) -> tuple[str, str]:
        env = {
            "RUNNER_TEMP": str(self.root / "runner"),
            "GITHUB_OUTPUT": str(self.root / "output"),
            "GITHUB_STEP_SUMMARY": str(self.root / "job.md"),
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": str(self.root / "event.json"),
            "GITHUB_TOKEN": "placeholder-token",
        }
        (self.root / "runner").mkdir(exist_ok=True)
        for path in (Path(env["GITHUB_OUTPUT"]), Path(env["GITHUB_STEP_SUMMARY"])):
            path.unlink(missing_ok=True)
        event = {"repository": {"full_name": "owner/docs"}, "pull_request": {
            "number": 7, "head": {"repo": {"full_name": "owner/docs"}}}}
        Path(env["GITHUB_EVENT_PATH"]).write_text(json.dumps(event), encoding="utf-8")
        with patch_env(env), contextlib.redirect_stdout(io.StringIO()):
            github_action.check(str(repo))
        summary = Path(env["GITHUB_STEP_SUMMARY"]).read_text(encoding="utf-8")
        server = ThreadingHTTPServer(("127.0.0.1", 0), _CommentHandler)
        server.posted = []  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        outputs = dict(line.split("=", 1) for line in
                       Path(env["GITHUB_OUTPUT"]).read_text(encoding="utf-8").splitlines())
        with patch_env({**env, "GITHUB_API_URL": f"http://127.0.0.1:{server.server_port}"}), \
                contextlib.redirect_stdout(io.StringIO()):
            github_action.comment(outputs["summary-path"])
        if server.posted:
            body = json.loads(server.posted[0])["body"]
        else:
            body = ""
        # Rendered Markdown decodes the entities the summary file stores.
        return html.unescape(summary), html.unescape(body)

    def test_action_summary_and_comment_do_not_start_a_pasted_program(self) -> None:
        cases = (("copy path", self.mirror_repo()), ("document id", self.link_repo()))
        for label, repo in cases:
            summary, comment = self._action_texts(repo)
            with self.subTest(case=label, surface="job summary"):
                self.assert_paste_starts_no_extra_program(summary)
            with self.subTest(case=label, surface="pull request comment"):
                self.assert_paste_starts_no_extra_program(comment)


class patch_env(contextlib.AbstractContextManager):
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self._previous: dict[str, str | None] = {}

    def __enter__(self) -> None:
        for key, value in self.values.items():
            self._previous[key] = os.environ.get(key)
            os.environ[key] = value

    def __exit__(self, *exc: object) -> None:
        for key, value in self._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
