"""Refresh the pinned versions of the base image and the built-in harnesses.

Covers ``images/base/Dockerfile`` (the published base image) and the
``[versions]`` tables of the built-in harness definitions in
``src/agent_circus/harnesses/``. Looks up the latest release for each
pinned component and rewrites the corresponding version string. Most
components are backed by GitHub releases; npm-packaged components are
resolved from the npm registry; PyPI-packaged components are resolved
from the PyPI JSON API; harnesses from GitHub release tags are resolved
from the release tag and its commit; container image pins are resolved
through the registry API, so a new tag is always accompanied by its
fresh multi-arch manifest-list digest.

For a harness, ``--apply`` updates the value in ``harness.toml``
``[versions]`` (a line edit that keeps comments and order). It then
updates the matching ``package.json`` ``dependencies`` entry (npm) or
``pyproject.toml`` ``dependencies`` entry (PyPI) and regenerates the
lockfile with ``npm install --package-lock-only --ignore-scripts
--no-audit --no-fund`` in the definition folder (npm) or ``uv lock``
(PyPI). Those commands run no package code. A GitHub harness pin instead
writes the version and commit to the ``commit`` file. The ``commit``
file holds one line:
``<version> <commit>``. A GitHub release pin writes the version and the
``sha256sums.txt`` file for the release assets in
:attr:`HarnessPin.assets`; the checksums come from the release's own
``sha256sums.txt``. GitHub and GitHub release pins have no lockfile.
Without ``npm`` or ``uv`` on ``PATH``, ``--apply`` stops before a harness
change that needs the missing tool. The updater applies
one harness folder at a time; a failed version edit or lockfile refresh
restores that folder's files and stops, so a retry applies the change
again and the folders after the failure are untouched. The restore also
covers file I/O errors such as a missing manifest.

A maintainer script, not part of the wheel: it edits the sources in a
repository checkout, so users never need it. Run it from the repository
root with ``uv run python scripts/update_templates.py`` (or
``make update-templates-dryrun`` / ``make update-templates``).

Shortcomings: the paths are derived from this script's location in the
checkout (``scripts/`` next to ``src/`` and ``images/``). The node base
image is digest-refreshed in place; its major tag (26-slim) is never
bumped automatically. s6-overlay is tracked as four pins (release tag
plus one sha256 per release asset); if the tag moves but an asset's
``.sha256`` lookup fails, ``--apply`` can leave the URLs ahead of the
hashes, and the base image build then fails loudly at ``sha256sum -c``
instead of silently trusting an unverified tarball. A harness version
pinned as ``latest`` on npm is compared against the npm latest version,
and ``--apply`` then writes the concrete version in place of ``latest``.
A GitHub version pin takes the latest release tag. That tag must look
like ``v1.2.3``; date tags such as ``v2026.9.24`` fail the pin.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import typer
from github import Auth, Github
from github.GithubException import GithubException

REPO_ROOT = Path(__file__).resolve().parent.parent

BASE_IMAGE_DOCKERFILE = REPO_ROOT / "images" / "base" / "Dockerfile"

#: Folder of the built-in harness definitions; each subfolder holds one
#: ``harness.toml`` with its ``[versions]`` pins.
BUILTIN_HARNESS_DIR = REPO_ROOT / "src" / "agent_circus" / "harnesses"

NPM_MISSING_MESSAGE = (
    "npm is not on PATH. Run this script in an agent-circus sandbox, which has npm."
)

UV_MISSING_MESSAGE = (
    "uv is not on PATH. Run this script in an agent-circus sandbox, which has uv."
)


@dataclass(frozen=True)
class VersionPin:
    """A single pinned version location tied to a GitHub repository.

    :param name: Human-readable component name.
    :param repo: GitHub repository as ``"owner/repo"``, or npm package name
        when :attr:`source` is ``"npm"``.
    :param file: File containing the pinned version.
    :param pattern: Regex whose first capture group spans exactly the
        version substring to read/replace.
    :param strip_prefix: Prefix removed from the release tag name before
        it is written into the file (e.g. ``"v"``, ``"rust-v"``). An empty
        string keeps the raw tag name.
    :param image: Full container image reference including registry host
        (e.g. ``docker.io/library/node``, ``ghcr.io/astral-sh/uv``); used by
        the digest-backed sources.
    :param tag: Fixed tag to resolve the digest for (source
        ``"registry-digest"`` only).
    :param tag_template: Tag built from the resolved version (source
        ``"github-image"`` only), e.g. ``"{version}-dind"``.
    :param asset: Release asset filename whose ``.sha256`` companion is
        fetched (source ``"github-asset-sha256"`` only).
    :param source: Version lookup backend.
    """

    name: str
    repo: str
    file: Path
    pattern: re.Pattern[str]
    strip_prefix: str = ""
    image: str = ""
    tag: str = ""
    tag_template: str = ""
    asset: str = ""
    source: Literal[
        "github", "npm", "github-image", "registry-digest", "github-asset-sha256"
    ] = "github"


@dataclass(frozen=True)
class HarnessPin:
    """One pinned version of a built-in harness and its package.

    :param harness: Harness name; also the name of the definition folder
        below :data:`BUILTIN_HARNESS_DIR`.
    :param version_key: Key in the ``[versions]`` table of the harness
        ``harness.toml``.
    :param package: Package name of the version key, in the harness
        ``package.json`` ``dependencies`` (npm) or ``pyproject.toml``
        ``dependencies`` (PyPI). For ``"github"`` and
        ``"github-release"`` this is the repository as ``"owner/repo"``.
    :param definition_dir: Folder that holds ``harness.toml``, the
        manifest files, and the lockfile.
    :param registry: Where the package is resolved: ``"npm"``, ``"pypi"``,
        ``"github"``, or ``"github-release"``.
    :param assets: Release asset file name templates for
        ``"github-release"``; each template can contain ``{version}``.
    """

    harness: str
    version_key: str
    package: str
    definition_dir: Path
    registry: Literal["npm", "pypi", "github", "github-release"] = "npm"
    assets: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        """Report name of the pin: ``<harness>: <version key>``."""
        return f"{self.harness}: {self.version_key}"


# Pins in the base image Dockerfile (images/base/). The base image ships
# no harnesses; harness versions are tracked separately (HARNESS_PINS).
BASE_IMAGE_PINS: list[VersionPin] = [
    # The node base image is digest-pinned only: the multi-arch manifest-list
    # digest is refreshed in place, but the node major tag (26-slim) itself is
    # never bumped automatically, because bumping a major is a deliberate
    # manual act.
    VersionPin(
        name="node",
        repo="",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"node:26-slim@(sha256:[0-9a-f]{64})"),
        source="registry-digest",
        image="docker.io/library/node",
        tag="26-slim",
    ),
    # Tag and digest move together: the latest uv release tag is resolved from
    # GitHub, then its multi-arch digest from GHCR, so the tag@digest pair
    # stays consistent.
    VersionPin(
        name="uv",
        repo="astral-sh/uv",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"ghcr\.io/astral-sh/uv:([0-9][0-9.]*@sha256:[0-9a-f]{64})"),
        source="github-image",
        image="ghcr.io/astral-sh/uv",
        tag_template="{version}",
    ),
    # Latest moby release drives the tag ({version}-dind), then the matching
    # docker.io official image tag is resolved to its multi-arch digest. If
    # the official image lags the moby release, the digest lookup fails and
    # the pin is reported with an error rather than half-updated.
    VersionPin(
        name="docker",
        repo="moby/moby",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(
            r"docker\.io/library/docker:([0-9][0-9.]*-dind@sha256:[0-9a-f]{64})"
        ),
        strip_prefix="docker-v",
        source="github-image",
        image="docker.io/library/docker",
        tag_template="{version}-dind",
    ),
    VersionPin(
        name="skills",
        repo="skills",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"\sskills@([0-9][0-9.]*)"),
        source="npm",
    ),
    # s6-overlay is pinned by version and sha256 (the Dockerfile verifies the
    # tarballs with sha256sum -c). The tag appears in all three ADD URLs and
    # is rewritten together by apply_version; each tarball's hash comes from
    # the release's own .sha256 asset, so hashes and URLs move in lockstep.
    VersionPin(
        name="s6-overlay",
        repo="just-containers/s6-overlay",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"s6-overlay/releases/download/(v[0-9][0-9.]*)/s6-overlay-"),
    ),
    VersionPin(
        name="s6-overlay noarch sha256",
        repo="just-containers/s6-overlay",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"'([0-9a-f]{64})  s6-overlay-noarch\.tar\.xz'"),
        asset="s6-overlay-noarch.tar.xz.sha256",
        source="github-asset-sha256",
    ),
    VersionPin(
        name="s6-overlay x86_64 sha256",
        repo="just-containers/s6-overlay",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"'([0-9a-f]{64})  s6-overlay-x86_64\.tar\.xz'"),
        asset="s6-overlay-x86_64.tar.xz.sha256",
        source="github-asset-sha256",
    ),
    VersionPin(
        name="s6-overlay aarch64 sha256",
        repo="just-containers/s6-overlay",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"'([0-9a-f]{64})  s6-overlay-aarch64\.tar\.xz'"),
        asset="s6-overlay-aarch64.tar.xz.sha256",
        source="github-asset-sha256",
    ),
]

# One pin per [versions] key of each built-in harness. The package names
# mirror the dependencies in the harness manifests (npm package.json or
# PyPI pyproject.toml); a test keeps the two from drifting apart. npm
# pins resolve through the npm registry, PyPI pins through the PyPI JSON
# API, and GitHub pins resolve through a GitHub release tag and commit.
HARNESS_PINS: list[HarnessPin] = [
    HarnessPin(
        harness="claude-code",
        version_key="claude-code",
        package="@anthropic-ai/claude-code",
        definition_dir=BUILTIN_HARNESS_DIR / "claude-code",
    ),
    HarnessPin(
        harness="claude-code",
        version_key="claude-agent-acp",
        package="@agentclientprotocol/claude-agent-acp",
        definition_dir=BUILTIN_HARNESS_DIR / "claude-code",
    ),
    HarnessPin(
        harness="codex",
        version_key="codex",
        package="@openai/codex",
        definition_dir=BUILTIN_HARNESS_DIR / "codex",
    ),
    HarnessPin(
        harness="codex",
        version_key="codex-acp",
        package="@agentclientprotocol/codex-acp",
        definition_dir=BUILTIN_HARNESS_DIR / "codex",
    ),
    HarnessPin(
        harness="hermes",
        version_key="hermes",
        package="NousResearch/hermes-agent",
        registry="github",
        definition_dir=BUILTIN_HARNESS_DIR / "hermes",
    ),
    HarnessPin(
        harness="maki",
        version_key="maki",
        package="tontinton/maki",
        registry="github-release",
        assets=(
            "maki-v{version}-aarch64-unknown-linux-musl.tar.gz",
            "maki-v{version}-x86_64-unknown-linux-musl.tar.gz",
        ),
        definition_dir=BUILTIN_HARNESS_DIR / "maki",
    ),
    HarnessPin(
        harness="mistral-vibe",
        version_key="mistral-vibe",
        package="mistral-vibe",
        registry="pypi",
        definition_dir=BUILTIN_HARNESS_DIR / "mistral-vibe",
    ),
    HarnessPin(
        harness="opencode",
        version_key="opencode",
        package="@opencode/cli",
        definition_dir=BUILTIN_HARNESS_DIR / "opencode",
    ),
    HarnessPin(
        harness="pi",
        version_key="pi",
        package="@earendil-works/pi-coding-agent",
        definition_dir=BUILTIN_HARNESS_DIR / "pi",
    ),
    HarnessPin(
        harness="pi",
        version_key="pi-acp",
        package="pi-acp",
        definition_dir=BUILTIN_HARNESS_DIR / "pi",
    ),
]

#: Argv that regenerates a harness ``package-lock.json``. Lockfile-only
#: mode runs no package code and no lifecycle scripts.
NPM_LOCKFILE_ARGS = (
    "npm",
    "install",
    "--package-lock-only",
    "--ignore-scripts",
    "--no-audit",
    "--no-fund",
)

#: Argv that regenerates a harness ``uv.lock``. Like the npm form, this
#: resolves and writes the lockfile without running package code. The
#: resolution needs a Python interpreter for the marker evaluation; the
#: base image and any uv-equipped host have one.
UV_LOCKFILE_ARGS = ("uv", "lock")


def normalize_tag(tag_name: str, strip_prefix: str) -> str:
    """Strip a known prefix from a GitHub release tag name.

    :param tag_name: Raw tag name as returned by the GitHub API.
    :param strip_prefix: Prefix to remove, or ``""`` to keep the tag as-is.
    :returns: Normalized version string.
    """
    if not strip_prefix:
        return tag_name
    return tag_name.removeprefix(strip_prefix)


def read_current_version(content: str, pin: VersionPin) -> str:
    """Extract the currently pinned version from file content.

    :param content: Full text of :attr:`VersionPin.file`.
    :param pin: Pin whose pattern locates the version.
    :returns: Currently pinned version string.
    :raises ValueError: If the pattern does not match *content*.
    """
    match = pin.pattern.search(content)
    if match is None:
        raise ValueError(
            f"Could not locate current version for {pin.name!r} in {pin.file}"
        )
    return match.group(1)


def apply_version(content: str, pin: VersionPin, new_version: str) -> str:
    """Return *content* with every occurrence of the pinned version replaced.

    Some Dockerfiles reference the same image more than once (e.g. two
    ``COPY --from`` lines sharing one digest-pinned source image), so *all*
    matches of the pin's pattern are rewritten, not just the first.

    :param content: Full text of :attr:`VersionPin.file`.
    :param pin: Pin whose pattern locates the version.
    :param new_version: Replacement version string.
    :returns: Updated file content.
    :raises ValueError: If the pattern does not match *content*.
    """
    if pin.pattern.search(content) is None:
        raise ValueError(
            f"Could not locate current version for {pin.name!r} in {pin.file}"
        )

    def _replace(match: re.Match[str]) -> str:
        start, end = match.span(1)
        return (
            match.group(0)[: start - match.start()]
            + new_version
            + match.group(0)[end - match.start() :]
        )

    return pin.pattern.sub(_replace, content)


def read_current_harness_version(pin: HarnessPin) -> str:
    """Return the version a harness pins for its version key.

    :param pin: Harness pin to read.
    :returns: The ``[versions]`` value of the harness ``harness.toml``.
    :raises ValueError: If the key is missing or empty.
    """
    text = (pin.definition_dir / "harness.toml").read_text(encoding="utf-8")
    versions = tomllib.loads(text).get("versions", {})
    value = versions.get(pin.version_key)
    if not isinstance(value, str) or not value:
        raise ValueError(
            f"Could not locate version key {pin.version_key!r} of harness "
            f"{pin.harness!r} in {pin.definition_dir / 'harness.toml'}"
        )
    return value


def _set_versions_table_value(text: str, key: str, new_version: str) -> str:
    """Replace one value in a ``[versions]`` table, keeping the file shape.

    The edit is a line replacement inside the ``[versions]`` table only,
    so comments, order, and other tables (whose keys may repeat a
    version key) stay untouched.

    :param text: Full text of the ``harness.toml`` file.
    :param key: Version key whose value line is replaced.
    :param new_version: Replacement version string.
    :returns: Updated file content.
    :raises ValueError: If the table or the key line is missing.
    """
    lines = text.splitlines(keepends=True)
    in_versions = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "[versions]":
            in_versions = True
            continue
        if in_versions and stripped.startswith("["):
            break
        if in_versions and re.fullmatch(rf"{re.escape(key)}\s*=.*", stripped):
            lines[index] = f'{key} = "{new_version}"\n'
            return "".join(lines)
    raise ValueError(f"Could not locate version key {key!r} in a [versions] table")


def _set_package_json_dependency(text: str, package: str, new_version: str) -> str:
    """Replace one dependency version, keeping the JSON formatting.

    Only the version substring inside the quotes is replaced, so the
    existing indentation, key order, and trailing newline survive.

    :param text: Full text of the ``package.json`` file.
    :param package: npm package name whose version is replaced.
    :param new_version: Replacement version string.
    :returns: Updated file content.
    :raises ValueError: If the package has no dependency entry.
    """
    pattern = re.compile(rf'("{re.escape(package)}"\s*:\s*")[^"]*(")')
    if pattern.search(text) is None:
        raise ValueError(f"Could not locate dependency {package!r} in package.json")
    return pattern.sub(lambda m: f"{m.group(1)}{new_version}{m.group(2)}", text)


def _set_pyproject_dependency(text: str, package: str, new_version: str) -> str:
    """Replace one pinned dependency version, keeping the TOML formatting.

    Only the version substring inside the quotes is replaced, so the
    existing indentation, key order, and comments survive. The dependency
    must be pinned as ``"<package>==<version>"``.

    :param text: Full text of the ``pyproject.toml`` file.
    :param package: PyPI package whose version is replaced.
    :param new_version: Replacement version string.
    :returns: Updated file content.
    :raises ValueError: If the file has no such pinned dependency.
    """
    pattern = re.compile(rf'("{re.escape(package)}==)[^"]*(")')
    if pattern.search(text) is None:
        raise ValueError(f"Could not locate dependency {package!r} in pyproject.toml")
    return pattern.sub(lambda m: f"{m.group(1)}{new_version}{m.group(2)}", text)


def apply_harness_version(
    pin: HarnessPin,
    new_version: str,
    commit: str | None = None,
    checksums: str | None = None,
) -> list[Path]:
    """Write a new harness version to ``harness.toml`` and its manifest.

    The lockfile is not touched here; :func:`refresh_harness_lockfile`
    regenerates it after all file edits. The second file is
    ``package.json`` for an npm harness, ``pyproject.toml`` for a PyPI
    harness, ``commit`` for a GitHub harness, and ``sha256sums.txt`` for
    a GitHub release harness. A GitHub pin writes one line to ``commit``:
    the version, a space, and the commit. A GitHub release pin writes
    *checksums* to ``sha256sums.txt``.

    :param pin: Harness pin to update.
    :param new_version: Replacement version string.
    :param commit: Commit SHA for a GitHub pin; ignored for npm, PyPI,
        and GitHub release pins.
    :param checksums: ``sha256sums.txt`` text for a GitHub release pin;
        ignored for npm, PyPI, and GitHub pins.
    :returns: The two changed file paths.
    :raises ValueError: If a file or key is missing, a GitHub pin has no
        commit, or a GitHub release pin has no checksums.
    """
    if pin.registry == "github" and not commit:
        raise ValueError(f"GitHub pin {pin.name!r} needs a commit")
    if pin.registry == "github-release" and not checksums:
        raise ValueError(f"GitHub release pin {pin.name!r} needs checksums")
    toml_path = pin.definition_dir / "harness.toml"
    toml_path.write_text(
        _set_versions_table_value(
            toml_path.read_text(encoding="utf-8"), pin.version_key, new_version
        ),
        encoding="utf-8",
    )
    if pin.registry == "github":
        assert commit is not None
        commit_path = pin.definition_dir / "commit"
        commit_path.write_text(f"{new_version} {commit}\n", encoding="utf-8")
        return [toml_path, commit_path]
    if pin.registry == "github-release":
        assert checksums is not None
        sums_path = pin.definition_dir / "sha256sums.txt"
        sums_path.write_text(checksums, encoding="utf-8")
        return [toml_path, sums_path]
    if pin.registry == "pypi":
        manifest_path = pin.definition_dir / "pyproject.toml"
        manifest_path.write_text(
            _set_pyproject_dependency(
                manifest_path.read_text(encoding="utf-8"), pin.package, new_version
            ),
            encoding="utf-8",
        )
        return [toml_path, manifest_path]
    json_path = pin.definition_dir / "package.json"
    json_path.write_text(
        _set_package_json_dependency(
            json_path.read_text(encoding="utf-8"), pin.package, new_version
        ),
        encoding="utf-8",
    )
    return [toml_path, json_path]


#: Files of a harness definition folder that ``--apply`` touches, per
#: registry: the version file, the manifest, and the lockfile. A GitHub
#: harness has the ``commit`` file instead of a manifest and a lockfile.
#: A GitHub release harness has the ``sha256sums.txt`` file instead.
#: The updater snapshots and restores them, so a failed edit or refresh
#: leaves the folder as it was.
HARNESS_FOLDER_FILES: dict[str, tuple[str, ...]] = {
    "npm": ("harness.toml", "package.json", "package-lock.json"),
    "pypi": ("harness.toml", "pyproject.toml", "uv.lock"),
    "github": ("harness.toml", "commit"),
    "github-release": ("harness.toml", "sha256sums.txt"),
}


def refresh_harness_lockfile(definition_dir: Path, registry: str = "npm") -> None:
    """Regenerate a harness lockfile with npm or uv.

    Runs :data:`NPM_LOCKFILE_ARGS` (npm) or :data:`UV_LOCKFILE_ARGS`
    (PyPI) in *definition_dir*. Both commands run no package code
    (lockfile-only; scripts and builds ignored).

    :param definition_dir: Harness definition folder with an updated
        manifest.
    :param registry: ``"npm"`` (default) or ``"pypi"``.
    :raises ValueError: If the command exits non-zero.
    """
    argv = NPM_LOCKFILE_ARGS if registry != "pypi" else UV_LOCKFILE_ARGS
    result = subprocess.run(argv, cwd=definition_dir, check=False)
    if result.returncode != 0:
        tool = "npm" if registry != "pypi" else "uv"
        raise ValueError(
            f"{tool} lockfile update failed in {definition_dir} "
            f"(exit code {result.returncode})"
        )


def snapshot_harness_folder(folder: Path, registry: str) -> dict[Path, bytes | None]:
    """Capture the contents of a definition folder's editable files.

    Call this before the first edit of *folder*. A missing file counts
    as ``None``, so a restore can remove a lockfile that npm or uv
    created during a failed run. The capture is byte-level, so a
    restore brings back the original line endings and encoding
    untouched.

    :param folder: Definition folder.
    :param registry: ``"npm"``, ``"pypi"``, ``"github"``, or
        ``"github-release"``.
    :returns: File path -> content, or ``None`` for a missing file.
    """
    snapshot: dict[Path, bytes | None] = {}
    for name in HARNESS_FOLDER_FILES[registry]:
        path = folder / name
        snapshot[path] = path.read_bytes() if path.is_file() else None
    return snapshot


def restore_harness_folder(snapshot: dict[Path, bytes | None]) -> None:
    """Write a :func:`snapshot_harness_folder` capture back.

    Files captured as ``None`` are removed, so the folder ends in the
    state it had before the run.

    :param snapshot: Capture returned by :func:`snapshot_harness_folder`.
    """
    for path, content in snapshot.items():
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(content)


def apply_and_refresh_folder(
    results: list[PinResult], folder: Path, registry: str
) -> list[Path]:
    """Apply one folder's versions, then refresh its lockfile.

    Snapshots the folder's files before the first edit and restores them
    when either the version edit or the lockfile refresh fails, so the
    next run still sees a version that needs updating instead of a
    half-edited folder whose lockfile no longer matches its manifest.
    The restore covers file I/O errors too: a missing or unreadable
    manifest raises :class:`OSError` mid-edit, after ``harness.toml``
    was already rewritten. A GitHub or GitHub release folder has no
    lockfile, so the refresh is skipped.

    :param results: Report produced by :func:`build_report`.
    :param folder: Definition folder.
    :param registry: ``"npm"``, ``"pypi"``, ``"github"``, or
        ``"github-release"``.
    :returns: The changed file paths; empty when the folder failed and
        was restored.
    :raises ValueError: If a version edit or a lockfile refresh fails,
        after the folder was restored.
    :raises OSError: If a file operation fails, after the folder was
        restored.
    """
    snapshot = snapshot_harness_folder(folder, registry)
    try:
        changed_files = apply_harness_folder(results, folder)
        if registry not in ("github", "github-release"):
            refresh_harness_lockfile(folder, registry)
    except (ValueError, OSError):
        restore_harness_folder(snapshot)
        raise
    return changed_files


def fetch_latest_tag(gh: Github, repo: str) -> str:
    """Return the tag name of the latest GitHub release for *repo*.

    :param gh: Authenticated or anonymous GitHub client.
    :param repo: Repository as ``"owner/repo"``.
    :returns: Latest release's raw tag name.
    :raises GithubException: If the repository or its latest release
        cannot be resolved.
    """
    return gh.get_repo(repo).get_latest_release().tag_name


def _fetch_latest_version_tag(gh: Github, repo: str) -> str:
    """Return the latest release tag after checking its version shape.

    :param gh: Authenticated or anonymous GitHub client.
    :param repo: Repository as ``"owner/repo"``.
    :returns: Latest release tag, for example ``v1.1.1``.
    :raises ValueError: If the latest release tag is not a version tag.
    :raises GithubException: If the repository or its latest release
        cannot be resolved.
    """
    tag = fetch_latest_tag(gh, repo)
    if not isinstance(tag, str) or re.fullmatch(r"v\d{1,3}\.\d+\.\d+", tag) is None:
        raise ValueError(f"The latest release {tag!r} of {repo} is not a version tag")
    return tag


def fetch_latest_github_release(gh: Github, repo: str) -> tuple[str, str]:
    """Return the latest GitHub release version and commit for *repo*.

    The release tag must be a version tag such as ``v1.1.1``. Date tags
    such as ``v2026.9.24`` are rejected.

    :param gh: Authenticated or anonymous GitHub client.
    :param repo: Repository as ``"owner/repo"``.
    :returns: A tuple ``(version, commit)``. The version has no ``v``
        prefix; the commit is the full SHA of the release tag.
    :raises ValueError: If the latest release tag is not a version tag.
    :raises GithubException: If the repository, its latest release, or
        the tag commit cannot be resolved.
    """
    tag = _fetch_latest_version_tag(gh, repo)
    commit = gh.get_repo(repo).get_commit(tag).sha
    return normalize_tag(tag, "v"), commit


def fetch_latest_github_checksums(gh: Github, pin: HarnessPin) -> tuple[str, str]:
    """Return the latest release version and ``sha256sums.txt`` for *pin*.

    Reads the release tag, downloads the release's ``sha256sums.txt``,
    and keeps one line for each asset of *pin*. Each asset template is
    formatted with the version. The returned lines are sorted by file
    name and use the sha256sum format (``<64 hex digits>  <file name>``).

    :param gh: Authenticated or anonymous GitHub client.
    :param pin: GitHub release harness pin to resolve.
    :returns: A tuple ``(version, checksums)``. The version has no ``v``
        prefix; *checksums* ends with a newline.
    :raises ValueError: If the latest release tag is not a version tag,
        or an asset has no checksum line in the release file.
    :raises urllib.error.URLError: If the checksum download fails.
    :raises GithubException: If the repository or its latest release
        cannot be resolved.
    """
    tag = _fetch_latest_version_tag(gh, pin.package)
    version = normalize_tag(tag, "v")
    url = (
        f"https://github.com/{pin.package}/releases/download/"
        f"{urllib.parse.quote(tag)}/sha256sums.txt"
    )
    with urllib.request.urlopen(url, timeout=30) as response:
        text = response.read().decode("utf-8")
    sums: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})\s+(.+)", line.strip())
        if match is not None:
            sums[match.group(2)] = match.group(1)
    entries: list[tuple[str, str]] = []
    for template in pin.assets:
        name = template.format(version=version)
        digest = sums.get(name)
        if digest is None:
            raise ValueError(
                f"The release {tag!r} of {pin.package} has no checksum for {name}"
            )
        entries.append((name, digest))
    entries.sort(key=lambda entry: entry[0])
    checksums = "".join(f"{digest}  {name}\n" for name, digest in entries)
    return version, checksums


# Registry endpoint and anonymous token issuer for GHCR, keyed by registry
# host. docker.io is handled via the public Docker Hub REST API instead (see
# :func:`_fetch_docker_hub_digest`).
_GHCR_API = "https://ghcr.io"
_GHCR_TOKEN_URL = "https://ghcr.io/token"

# Manifest media types requested in preference order; the first two are
# multi-arch manifest lists/indices, so the returned Docker-Content-Digest is
# the multi-arch digest suitable for digest-pinned FROM/COPY --from lines.
_MANIFEST_MEDIA_TYPES = (
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
)


def _fetch_docker_hub_digest(repo: str, tag: str) -> str:
    """Resolve the digest of a Docker Hub image tag via the public Hub API.

    Used for ``docker.io`` images instead of the registry token dance: the
    Hub REST API is anonymous and returns the tag's multi-arch manifest-list
    digest directly.

    :param repo: Hub repository path (``library/node``).
    :param tag: Tag to resolve.
    :returns: Digest string (``sha256:...``).
    :raises ValueError: If the API response carries no digest.
    :raises urllib.error.URLError: If the request fails (including HTTP
        errors such as a tag that does not exist).
    """
    url = f"https://hub.docker.com/v2/repositories/{repo}/tags/{tag}"
    with urllib.request.urlopen(url, timeout=30) as response:
        data = json.loads(response.read())
    digest = data.get("digest")
    if not isinstance(digest, str) or not digest:
        raise ValueError(f"Docker Hub returned no digest for {repo}:{tag}")
    return digest


def _fetch_ghcr_digest(repo: str, tag: str) -> str:
    """Resolve the digest of a GHCR image tag via the registry API.

    Performs an anonymous pull-scoped token exchange and requests the tag's
    manifest with manifest-list/OCI-index media types so the returned
    ``Docker-Content-Digest`` header is the multi-arch manifest-list digest.

    :param repo: GHCR repository path (``astral-sh/uv``).
    :param tag: Tag to resolve.
    :returns: Digest string (``sha256:...``).
    :raises ValueError: If the registry response carries no digest header.
    :raises urllib.error.URLError: If a registry request fails (including
        HTTP errors such as a tag that does not exist).
    """
    scope = urllib.parse.urlencode({"scope": f"repository:{repo}:pull"})
    with urllib.request.urlopen(f"{_GHCR_TOKEN_URL}?{scope}", timeout=30) as response:
        token = json.loads(response.read())["token"]

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": ", ".join(_MANIFEST_MEDIA_TYPES),
    }
    request = urllib.request.Request(
        f"{_GHCR_API}/v2/{repo}/manifests/{tag}", headers=headers
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        digest = response.headers.get("Docker-Content-Digest")
    if not digest:
        raise ValueError(f"GHCR returned no digest for {repo}:{tag}")
    return digest


def fetch_latest_docker_digest(image: str, tag: str) -> str:
    """Resolve the multi-arch digest of *image:tag* from its registry.

    :param image: Full image reference including registry host
        (``docker.io/library/node``, ``ghcr.io/astral-sh/uv``).
    :param tag: Tag to resolve.
    :returns: Digest string (``sha256:...``).
    :raises ValueError: If the registry is unsupported or the response
        carries no digest.
    :raises urllib.error.URLError: If a registry request fails (including
        HTTP errors such as a tag that does not exist).
    """
    registry_host, _, repo = image.partition("/")
    if registry_host == "docker.io":
        return _fetch_docker_hub_digest(repo, tag)
    if registry_host == "ghcr.io":
        return _fetch_ghcr_digest(repo, tag)
    raise ValueError(f"Unsupported registry for image {image!r}")


def fetch_latest_npm_version(package: str) -> str:
    """Return the npm registry ``latest`` dist-tag for *package*.

    :param package: npm package name.
    :returns: Latest published version string.
    :raises ValueError: If the registry response does not contain a latest tag.
    :raises urllib.error.URLError: If the registry request fails.
    """
    url = f"https://registry.npmjs.org/{urllib.parse.quote(package, safe='@/')}"
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read()
    metadata = json.loads(data)
    latest = metadata.get("dist-tags", {}).get("latest")
    if not isinstance(latest, str) or not latest:
        raise ValueError(f"Could not locate npm latest dist-tag for {package!r}")
    return latest


def fetch_latest_pypi_version(package: str) -> str:
    """Return the latest version of *package* from the PyPI JSON API.

    :param package: PyPI package name.
    :returns: Latest published version string.
    :raises ValueError: If the API response does not contain a version.
    :raises urllib.error.URLError: If the API request fails.
    """
    url = f"https://pypi.org/pypi/{urllib.parse.quote(package)}/json"
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read()
    metadata = json.loads(data)
    latest = metadata.get("info", {}).get("version")
    if not isinstance(latest, str) or not latest:
        raise ValueError(f"Could not locate the latest PyPI version for {package!r}")
    return latest


def fetch_latest_harness_version(pin: HarnessPin) -> str:
    """Return the latest version of a harness pin's package.

    This lookup covers npm and PyPI pins. A GitHub pin has no registry
    version lookup here; use :func:`fetch_latest_github_release` for it.
    A GitHub release pin uses :func:`fetch_latest_github_checksums`.

    :param pin: Harness pin; :attr:`HarnessPin.registry` picks the lookup.
    :returns: Latest published version string.
    :raises ValueError: If the pin uses the ``"github"`` or
        ``"github-release"`` registry, or the registry response does not
        contain a version.
    :raises urllib.error.URLError: If the registry request fails.
    """
    if pin.registry == "github":
        raise ValueError(
            f"Harness pin {pin.name!r} uses the GitHub registry; use "
            "fetch_latest_github_release instead"
        )
    if pin.registry == "github-release":
        raise ValueError(
            f"Harness pin {pin.name!r} uses the github-release registry; use "
            "fetch_latest_github_checksums instead"
        )
    if pin.registry == "pypi":
        return fetch_latest_pypi_version(pin.package)
    return fetch_latest_npm_version(pin.package)


def fetch_latest_github_asset_sha256(gh: Github, repo: str, asset: str) -> str:
    """Return the sha256 recorded in a GitHub release's ``.sha256`` asset.

    Resolves the repository's latest release tag and downloads
    ``<asset>`` from it (e.g. ``s6-overlay-noarch.tar.xz.sha256``). The
    asset content follows the sha256sum text format
    (``<64 hex digits>  <filename>``); only the hash is returned.

    :param gh: Authenticated or anonymous GitHub client.
    :param repo: Repository as ``"owner/repo"``.
    :param asset: Release asset filename of the ``.sha256`` file.
    :returns: The 64-digit lowercase hex digest.
    :raises ValueError: If the asset content is not a sha256sum line.
    :raises urllib.error.URLError: If the download fails.
    :raises GithubException: If the latest release cannot be resolved.
    """
    tag = fetch_latest_tag(gh, repo)
    url = (
        f"https://github.com/{repo}/releases/download/{urllib.parse.quote(tag)}"
        f"/{urllib.parse.quote(asset)}"
    )
    with urllib.request.urlopen(url, timeout=30) as response:
        text = response.read().decode("utf-8")
    match = re.search(r"^([0-9a-f]{64})\s+\S", text, re.MULTILINE)
    if match is None:
        raise ValueError(f"Release asset {asset} of {repo} is not a sha256sum line")
    return match.group(1)


def fetch_latest_version(gh: Github, pin: VersionPin) -> str:
    """Return the latest normalized version for *pin*.

    :param gh: Authenticated or anonymous GitHub client.
    :param pin: Pin to check.
    :returns: Latest normalized version string. For digest-backed sources
        this is the tag@digest composite (or bare digest) to write into
        the Dockerfile.
    :raises ValueError: If the registry is unsupported.
    :raises urllib.error.URLError: If a registry request fails.
    :raises GithubException: If the GitHub lookup fails.
    """
    if pin.source == "npm":
        return fetch_latest_npm_version(pin.repo)
    if pin.source == "registry-digest":
        return fetch_latest_docker_digest(pin.image, pin.tag)
    if pin.source == "github-asset-sha256":
        return fetch_latest_github_asset_sha256(gh, pin.repo, pin.asset)
    if pin.source == "github-image":
        version = normalize_tag(fetch_latest_tag(gh, pin.repo), pin.strip_prefix)
        tag = pin.tag_template.format(version=version)
        digest = fetch_latest_docker_digest(pin.image, tag)
        return f"{tag}@{digest}"
    tag = fetch_latest_tag(gh, pin.repo)
    return normalize_tag(tag, pin.strip_prefix)


@dataclass
class PinResult:
    """Outcome of checking one pin against its version source.

    :param pin: The pin that was checked (a :class:`VersionPin` for a
        base image pin, a :class:`HarnessPin` for a harness pin).
    :param kind: ``"base"`` for a base image pin, ``"harness"`` for a
        harness pin.
    :param current: Version currently pinned in the file.
    :param latest: Latest version available, or ``None`` on lookup failure.
    :param error: Error message from a failed lookup, if any.
    :param commit: Latest commit SHA for a GitHub harness pin, or
        ``None``.
    :param checksums: ``sha256sums.txt`` text for a GitHub release
        harness pin, or ``None``.
    """

    pin: VersionPin | HarnessPin
    kind: Literal["base", "harness"]
    current: str
    latest: str | None = None
    error: str | None = None
    commit: str | None = None
    checksums: str | None = None

    @property
    def name(self) -> str:
        """Report name of the pin."""
        return self.pin.name

    @property
    def outdated(self) -> bool:
        """Whether a newer version is available.

        :returns: ``True`` if the lookup succeeded and differs from current.
        """
        return self.latest is not None and self.latest != self.current


def build_report(gh: Github) -> list[PinResult]:
    """Check every pin's current vs. latest version.

    Lookup failures for one pin do not prevent the others from being
    checked; they are recorded on the resulting :attr:`PinResult.error`.

    :param gh: Authenticated or anonymous GitHub client.
    :returns: One :class:`PinResult` per pin, base image pins first, then
        harness pins, each in definition order.
    """
    results: list[PinResult] = []
    for pin in BASE_IMAGE_PINS:
        content = pin.file.read_text()
        current = read_current_version(content, pin)
        try:
            latest = fetch_latest_version(gh, pin)
        except (GithubException, urllib.error.URLError, ValueError) as e:
            results.append(
                PinResult(pin=pin, kind="base", current=current, error=str(e))
            )
            continue
        results.append(PinResult(pin=pin, kind="base", current=current, latest=latest))
    for pin in HARNESS_PINS:
        current = read_current_harness_version(pin)
        commit: str | None = None
        checksums: str | None = None
        try:
            if pin.registry == "github":
                latest, commit = fetch_latest_github_release(gh, pin.package)
            elif pin.registry == "github-release":
                latest, checksums = fetch_latest_github_checksums(gh, pin)
            else:
                latest = fetch_latest_harness_version(pin)
        except (GithubException, urllib.error.URLError, ValueError) as e:
            results.append(
                PinResult(pin=pin, kind="harness", current=current, error=str(e))
            )
            continue
        results.append(
            PinResult(
                pin=pin,
                kind="harness",
                current=current,
                latest=latest,
                commit=commit,
                checksums=checksums,
            )
        )
    return results


def apply_base_changes(results: list[PinResult]) -> list[Path]:
    """Write outdated base pins' latest versions to their files.

    Each affected file is read once, has all of its outdated pins
    applied in memory, and is written back once. Base pins need no
    lockfile, so a later harness failure cannot leave them stale.

    :param results: Report produced by :func:`build_report`.
    :returns: Paths of the changed files.
    :raises ValueError: If a pin's file cannot be located.
    """
    pins_by_file: dict[Path, list[tuple[VersionPin, str]]] = {}
    for result in (r for r in results if r.outdated and r.kind == "base"):
        pin = result.pin
        assert isinstance(pin, VersionPin)
        assert result.latest is not None
        pins_by_file.setdefault(pin.file, []).append((pin, result.latest))
    changed_files: list[Path] = []
    for file, updates in pins_by_file.items():
        content = file.read_text()
        for pin, latest in updates:
            content = apply_version(content, pin, latest)
        file.write_text(content)
        changed_files.append(file)
    return changed_files


def outdated_harness_folders(results: list[PinResult]) -> list[tuple[Path, str]]:
    """Return ``(definition folder, registry)`` pairs of outdated pins.

    The pairs are unique and follow report order, so ``--apply`` can
    process one harness folder at a time.

    :param results: Report produced by :func:`build_report`.
    :returns: One pair per folder that has an outdated harness pin.
    """
    folders: list[tuple[Path, str]] = []
    for result in (r for r in results if r.outdated and r.kind == "harness"):
        pin = result.pin
        assert isinstance(pin, HarnessPin)
        if (pin.definition_dir, pin.registry) not in folders:
            folders.append((pin.definition_dir, pin.registry))
    return folders


def apply_harness_folder(results: list[PinResult], folder: Path) -> list[Path]:
    """Write the outdated versions of one definition folder's pins.

    :param results: Report produced by :func:`build_report`.
    :param folder: Definition folder whose outdated pins are applied.
    :returns: The changed file paths.
    :raises ValueError: If a pin's file or key cannot be located.
    """
    changed_files: list[Path] = []
    for result in (r for r in results if r.outdated and r.kind == "harness"):
        pin = result.pin
        assert isinstance(pin, HarnessPin)
        assert result.latest is not None
        if pin.definition_dir == folder:
            changed_files.extend(
                apply_harness_version(
                    pin, result.latest, result.commit, result.checksums
                )
            )
    return changed_files


def apply_and_refresh(results: list[PinResult]) -> list[Path]:
    """Apply the outdated pins one harness folder at a time.

    Base pins go first; they need no lockfile. Every harness folder is
    applied and its lockfile refreshed before the next folder starts, so
    a failure leaves the later folders untouched and ready for a retry.
    The folder whose edit or refresh failed is restored to the state it
    had before the run, so its files do not count as updated.

    :param results: Report produced by :func:`build_report`.
    :returns: Paths of the changed files that survived.
    :raises ValueError: If a version edit or a lockfile refresh fails,
        after the failed folder was restored.
    :raises OSError: If a file operation fails, after the failed folder
        was restored.
    """
    changed_files = apply_base_changes(results)
    for folder, registry in outdated_harness_folders(results):
        changed_files += apply_and_refresh_folder(results, folder, registry)
    return changed_files


def format_report(results: list[PinResult]) -> str:
    """Render a plain-text table of current vs. latest versions.

    :param results: Report produced by :func:`build_report`.
    :returns: Aligned multi-line table.
    """
    name_width = max(len(r.name) for r in results)
    current_width = max(len(r.current) for r in results)
    lines = []
    for r in results:
        status = r.error or ("update available" if r.outdated else "up to date")
        latest = r.latest if r.latest is not None else "?"
        lines.append(
            f"{r.name:<{name_width}}  {r.current:<{current_width}}  "
            f"{latest:<{current_width}}  {status}"
        )
    return "\n".join(lines)


def ensure_lockfile_tools_available(results: list[PinResult]) -> None:
    """Stop before any change when a harness update needs npm or uv.

    Base image pins need neither tool. Only a harness update with a
    lockfile does, because it refreshes the harness lockfile: npm pins
    need npm, PyPI pins need uv. GitHub and GitHub release pins need
    neither tool.

    :param results: Report produced by :func:`build_report`.
    :raises typer.Exit: With code 1 when a needed tool is missing and at
        least one outdated harness pin needs it.
    """
    outdated = [
        result for result in results if result.outdated and result.kind == "harness"
    ]
    if not outdated:
        return
    registries = set()
    for result in outdated:
        pin = result.pin
        assert isinstance(pin, HarnessPin)
        registries.add(pin.registry)
    if "npm" in registries and shutil.which("npm") is None:
        typer.echo(NPM_MISSING_MESSAGE, err=True)
        raise typer.Exit(code=1)
    if "pypi" in registries and shutil.which("uv") is None:
        typer.echo(UV_MISSING_MESSAGE, err=True)
        raise typer.Exit(code=1)


def main(
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Write the latest versions to the files and refresh the "
            "changed harness lockfiles. Without this flag, only a report "
            "is printed.",
        ),
    ] = False,
) -> None:
    """Check and optionally update the pinned versions of the base image
    and the built-in harnesses."""
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    auth = Auth.Token(token) if token else None
    # PyGithub's default retry policy backs off and blocks for minutes on a
    # rate-limited response; this is a manually-run report/apply tool, so
    # surfacing the failure immediately (via GithubException, per pin) beats
    # hanging.
    gh = Github(auth=auth, retry=0)

    results = build_report(gh)
    typer.echo(format_report(results))

    if apply:
        ensure_lockfile_tools_available(results)
        try:
            changed_files = apply_and_refresh(results)
        except ValueError as e:
            typer.echo(f"Error: {e}", err=True)
            typer.echo(
                "The failed folder was restored to its previous state, and "
                "the folders after it are untouched, so the next run "
                "applies them again.",
                err=True,
            )
            raise typer.Exit(code=1) from e
        typer.echo(f"\nUpdated {len(changed_files)} file(s).")

    if any(r.error for r in results):
        raise typer.Exit(code=1)


def run() -> None:
    """Run the updater as a script."""
    typer.run(main)


if __name__ == "__main__":
    run()
