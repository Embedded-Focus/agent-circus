"""Tests for the path resolver in the Emacs samples.

A sandboxed agent chooses the paths that the resolver receives, and Emacs
reads and writes the result on the host. The resolver must therefore never
return a host path outside the project.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ("emacs/agent-shell-circus.el", "docs/agents.md")
EMACS = shutil.which("emacs")


def _resolver_source(sample: str) -> str:
    """Return the resolver definition from a sample file.

    :param sample: File path relative to the repository root.
    :returns: The Emacs Lisp source, up to the blank line that ends it.
    """
    text = (REPO_ROOT / sample).read_text(encoding="utf-8")
    start = text.index("(defun rpo/agent-shell-circus-resolve-path")
    # The docstring contains one blank line, so search after the body starts.
    body = text.index("  (let", start)
    return text[start : text.index("\n\n", body)]


def _resolve(tmp_path: Path, path: str, *, capabilities: bool = True) -> str | None:
    """Run the package resolver in Emacs with ``tmp_path/proj`` as project.

    :param tmp_path: Folder that contains the project folder ``proj``.
    :param path: Path to resolve.
    :param capabilities: Value of ``agent-shell-text-file-capabilities``.
    :returns: The path as Emacs would open it, or ``None`` if the resolver
        refused the path.
    """
    script = tmp_path / "resolve.el"
    script.write_text(
        f"""(require 'subr-x)
(defvar agent-shell-text-file-capabilities {"t" if capabilities else "nil"})
(defvar rpo/agent-shell-circus-workspace-path "/workspace/")
(defun agent-shell-cwd () "{tmp_path}/proj/")
{_resolver_source(SAMPLES[0])}
(princ (condition-case nil
           (concat "OK " (expand-file-name
                          (rpo/agent-shell-circus-resolve-path "{path}")))
         (error "REFUSED")))
""",
        encoding="utf-8",
    )
    assert EMACS is not None
    result = subprocess.run(
        [EMACS, "-Q", "--batch", "-l", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    if result.stdout == "REFUSED":
        return None
    assert result.stdout.startswith("OK "), result.stdout
    return result.stdout.removeprefix("OK ")


def test_resolver_is_identical_in_all_samples() -> None:
    """A fix in one sample must also reach the other one."""
    package, docs = (_resolver_source(sample) for sample in SAMPLES)
    assert package == docs


@pytest.mark.skipif(EMACS is None, reason="needs Emacs")
class TestResolver:
    @pytest.fixture(autouse=True)
    def _project(self, tmp_path: Path) -> None:
        (tmp_path / "proj").mkdir()

    @pytest.mark.parametrize("name", ["", "a.txt", "sub/new.txt"])
    def test_resolve_maps_project_paths_both_ways(
        self, tmp_path: Path, name: str
    ) -> None:
        local, guest = f"{tmp_path}/proj/{name}", f"/workspace/{name}"
        assert _resolve(tmp_path, local) == guest
        assert _resolve(tmp_path, guest) == local

    def test_resolve_accepts_project_root_without_slash(self, tmp_path: Path) -> None:
        assert _resolve(tmp_path, f"{tmp_path}/proj") == "/workspace/"

    @pytest.mark.parametrize(
        "path",
        [
            "{tmp}/proj/../.bashrc",
            "{tmp}/proj/sub/../../.bashrc",
            "/workspace/../.bashrc",
            "/workspace/../{tmp}/.bashrc",
            "{tmp}/proj-other/a.txt",
            "{tmp}/.bashrc",
            "~/.bashrc",
        ],
    )
    def test_resolve_refuses_paths_outside_project(
        self, tmp_path: Path, path: str
    ) -> None:
        assert _resolve(tmp_path, path.format(tmp=tmp_path)) is None

    def test_resolve_refuses_symlink_out_of_project(self, tmp_path: Path) -> None:
        (tmp_path / "proj" / "link").symlink_to(tmp_path)
        assert _resolve(tmp_path, "/workspace/link/.bashrc") is None

    @pytest.mark.parametrize("path", ["/workspace/a.txt", "{tmp}/proj/../.bashrc"])
    def test_resolve_refuses_local_paths_without_capabilities(
        self, tmp_path: Path, path: str
    ) -> None:
        resolved = _resolve(tmp_path, path.format(tmp=tmp_path), capabilities=False)
        assert resolved is None
