"""Tests for the update_templates maintainer script.

The base image pin tests read the real ``images/base/Dockerfile`` (no
network); the harness tests work on real files below ``tmp_path``. All
network lookups and ``subprocess.run`` calls are monkeypatched.
"""

import json
import re
import tomllib
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import typer
from github.GithubException import GithubException
from update_templates import (
    BASE_IMAGE_DOCKERFILE,
    BASE_IMAGE_PINS,
    BUILTIN_HARNESS_DIR,
    HARNESS_PINS,
    NPM_LOCKFILE_ARGS,
    NPM_MISSING_MESSAGE,
    UV_LOCKFILE_ARGS,
    UV_MISSING_MESSAGE,
    HarnessPin,
    PinResult,
    VersionPin,
    apply_and_refresh,
    apply_harness_folder,
    apply_harness_version,
    apply_version,
    build_report,
    ensure_lockfile_tools_available,
    fetch_latest_docker_digest,
    fetch_latest_github_asset_sha256,
    fetch_latest_github_checksums,
    fetch_latest_github_release,
    fetch_latest_harness_version,
    fetch_latest_npm_version,
    fetch_latest_pypi_version,
    fetch_latest_version,
    format_report,
    normalize_tag,
    outdated_harness_folders,
    read_current_harness_version,
    read_current_version,
    refresh_harness_lockfile,
    restore_harness_folder,
    snapshot_harness_folder,
)


@pytest.mark.parametrize(
    ("tag_name", "strip_prefix", "expected"),
    [
        ("0.22.0", "", "0.22.0"),
        ("v0.58.1", "v", "0.58.1"),
        ("rust-v0.144.1", "rust-v", "0.144.1"),
        ("v4.53.3", "", "v4.53.3"),
    ],
)
def test_normalize_tag(tag_name: str, strip_prefix: str, expected: str) -> None:
    assert normalize_tag(tag_name, strip_prefix) == expected


@pytest.mark.parametrize(
    "pin", BASE_IMAGE_PINS, ids=[pin.name for pin in BASE_IMAGE_PINS]
)
def test_read_current_version_matches_real_dockerfile(pin: VersionPin) -> None:
    content = pin.file.read_text()
    version = read_current_version(content, pin)
    assert version


def _bump(version: str) -> str:
    """Return a version string that differs from *version* but keeps its shape.

    For dotted numeric versions (optionally ``v``-prefixed, optionally with a
    suffix such as ``-dind@sha256:...``) the last numeric component is
    incremented. For digest-shaped versions the last hex digit is flipped, so
    the result still satisfies the pin's pattern.
    """
    match = re.match(r"^(v?\d+(?:\.\d+)*)", version)
    if match is None:
        assert version[-1] in "0123456789abcdef"
        flipped = "0" if version[-1] != "0" else "1"
        return version[:-1] + flipped
    numeric = match.group(1)
    prefix = "v" if numeric.startswith("v") else ""
    parts = numeric[len(prefix) :].split(".")
    parts[-1] = str(int(parts[-1]) + 1)
    return prefix + ".".join(parts) + version[len(numeric) :]


def test_bump_handles_suffix_and_digest_versions() -> None:
    assert _bump("1.2.3") == "1.2.4"
    assert _bump("v1.2.3") == "v1.2.4"
    assert _bump("27.5.1-dind@sha256:" + "a" * 64) == "27.5.2-dind@sha256:" + "a" * 64
    assert _bump("sha256:" + "a" * 63 + "f") == "sha256:" + "a" * 63 + "0"


def _outside_version_spans(text: str, matches: list[re.Match[str]]) -> str:
    """Return *text* with all captured version spans removed.

    :param text: Full text the matches were found in.
    :param matches: Matches whose group 1 spans are cut out.
    :returns: Remaining text between the spans, joined.
    """
    pieces: list[str] = []
    pos = 0
    for match in matches:
        start = match.start(0) + (match.start(1) - match.start(0))
        end = match.start(0) + (match.end(1) - match.start(0))
        pieces.append(text[pos:start])
        pos = end
    pieces.append(text[pos:])
    return "".join(pieces)


@pytest.mark.parametrize(
    "pin", BASE_IMAGE_PINS, ids=[pin.name for pin in BASE_IMAGE_PINS]
)
def test_apply_version_round_trips_without_other_changes(pin: VersionPin) -> None:
    content = pin.file.read_text()
    current = read_current_version(content, pin)
    new_version = _bump(current)

    updated = apply_version(content, pin, new_version)

    # Every occurrence of the pin's pattern is bumped (the Dockerfile
    # references some images more than once), and the version count is
    # unchanged.
    matches = list(pin.pattern.finditer(content))
    updated_matches = list(pin.pattern.finditer(updated))
    assert len(updated_matches) == len(matches) > 0
    assert [match.group(1) for match in updated_matches] == [new_version] * len(matches)
    # Everything outside the captured version spans is untouched.
    assert _outside_version_spans(content, matches) == _outside_version_spans(
        updated, updated_matches
    )


def test_apply_version_raises_when_pattern_missing() -> None:
    pin = BASE_IMAGE_PINS[0]
    with pytest.raises(ValueError, match="node"):
        apply_version("no version here", pin, "1.0.0")


def test_base_pins_point_at_base_dockerfile_only() -> None:
    """Every base pin targets images/base/Dockerfile, and its pattern
    matches the real file, so the pins cannot drift from the Dockerfile."""
    assert BASE_IMAGE_DOCKERFILE.name == "Dockerfile"
    assert BASE_IMAGE_DOCKERFILE.parent.name == "base"
    assert {pin.name for pin in BASE_IMAGE_PINS} == {
        "node",
        "uv",
        "docker",
        "skills",
        "s6-overlay",
        "s6-overlay noarch sha256",
        "s6-overlay x86_64 sha256",
        "s6-overlay aarch64 sha256",
    }
    for pin in BASE_IMAGE_PINS:
        assert pin.file == BASE_IMAGE_DOCKERFILE
        assert read_current_version(pin.file.read_text(), pin)


def test_docker_pin_covers_both_copy_from_lines() -> None:
    # The base Dockerfile copies from the dind image twice; both
    # tag@digest references must be rewritten together.
    pin = next(pin for pin in BASE_IMAGE_PINS if pin.name == "docker")
    content = pin.file.read_text()
    assert len(list(pin.pattern.finditer(content))) == 2

    new_version = _bump(read_current_version(content, pin))
    updated = apply_version(content, pin, new_version)

    assert updated.count(new_version) == 2


def test_s6_overlay_version_pin_matches_all_three_add_urls() -> None:
    # The tag appears once per ADD URL; apply_version must rewrite all of
    # them together, or the sha256sum -c build check breaks.
    pin = next(pin for pin in BASE_IMAGE_PINS if pin.name == "s6-overlay")
    assert pin.source == "github"
    content = pin.file.read_text()
    assert len(list(pin.pattern.finditer(content))) == 3


def test_fetch_latest_docker_digest_returns_hub_api_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = (
        b'{"digest": "sha256:' + b"a" * 64 + b'", "tag": "26-slim"}'
    )
    urlopen = MagicMock(return_value=response)
    monkeypatch.setattr("update_templates.urllib.request.urlopen", urlopen)

    digest = fetch_latest_docker_digest("docker.io/library/node", "26-slim")

    assert digest == "sha256:" + "a" * 64
    url = urlopen.call_args.args[0]
    assert url == "https://hub.docker.com/v2/repositories/library/node/tags/26-slim"


def test_fetch_latest_docker_digest_raises_without_hub_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = b'{"tag": "26-slim"}'
    urlopen = MagicMock(return_value=response)
    monkeypatch.setattr("update_templates.urllib.request.urlopen", urlopen)

    with pytest.raises(ValueError, match="no digest"):
        fetch_latest_docker_digest("docker.io/library/node", "26-slim")


def test_fetch_ghcr_digest_returns_multiarch_content_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_response = MagicMock()
    token_response.__enter__.return_value = token_response
    token_response.read.return_value = b'{"token": "tok-123"}'
    manifest_response = MagicMock()
    manifest_response.__enter__.return_value = manifest_response
    manifest_response.headers.get.return_value = "sha256:" + "a" * 64
    urlopen = MagicMock(side_effect=[token_response, manifest_response])
    monkeypatch.setattr("update_templates.urllib.request.urlopen", urlopen)

    digest = fetch_latest_docker_digest("ghcr.io/astral-sh/uv", "0.13.6")

    assert digest == "sha256:" + "a" * 64
    token_url = urlopen.call_args_list[0].args[0]
    assert token_url.startswith("https://ghcr.io/token?")
    assert "repository%3Aastral-sh%2Fuv%3Apull" in token_url
    manifest_request = urlopen.call_args_list[1].args[0]
    assert (
        manifest_request.full_url == "https://ghcr.io/v2/astral-sh/uv/manifests/0.13.6"
    )
    assert manifest_request.headers["Authorization"] == "Bearer tok-123"
    assert (
        "application/vnd.docker.distribution.manifest.list.v2+json"
        in manifest_request.headers["Accept"]
    )


def test_fetch_latest_docker_digest_rejects_unsupported_registry() -> None:
    with pytest.raises(ValueError, match="Unsupported registry"):
        fetch_latest_docker_digest("example.registry/x/y", "1")


def test_fetch_latest_npm_version_reads_latest_dist_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = b'{"dist-tags": {"latest": "1.2.3"}}'
    urlopen = MagicMock(return_value=response)
    monkeypatch.setattr("update_templates.urllib.request.urlopen", urlopen)

    version = fetch_latest_npm_version("@anthropic-ai/claude-code")

    assert version == "1.2.3"
    url = urlopen.call_args.args[0]
    assert url == "https://registry.npmjs.org/@anthropic-ai/claude-code"


def test_fetch_latest_github_asset_sha256_reads_sha256sum_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v1.0.0"
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = (b"abc123  s6-overlay-noarch.tar.xz\n").replace(
        b"abc123", b"a" * 64
    )
    urlopen = MagicMock(return_value=response)
    monkeypatch.setattr("update_templates.urllib.request.urlopen", urlopen)

    digest = fetch_latest_github_asset_sha256(
        gh, "just-containers/s6-overlay", "s6-overlay-noarch.tar.xz.sha256"
    )

    assert digest == "a" * 64
    url = urlopen.call_args.args[0]
    assert url.endswith("/s6-overlay-noarch.tar.xz.sha256")


def test_fetch_latest_version_dispatches_by_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v1.2.3"
    monkeypatch.setattr(
        "update_templates.fetch_latest_npm_version", lambda package: "2.0.0"
    )
    monkeypatch.setattr(
        "update_templates.fetch_latest_docker_digest",
        lambda image, tag: "sha256:" + "b" * 64,
    )

    npm_pin = VersionPin(
        name="npm thing",
        repo="pkg",
        file=Path("x"),
        pattern=re.compile(r"x"),
        source="npm",
    )
    github_pin = VersionPin(
        name="gh thing", repo="o/r", file=Path("x"), pattern=re.compile(r"x")
    )

    assert fetch_latest_version(gh, npm_pin) == "2.0.0"
    # Without a strip_prefix, the raw tag name is kept.
    assert fetch_latest_version(gh, github_pin) == "v1.2.3"


# --- Harness pins ------------------------------------------------------------


def test_harness_pins_cover_every_builtin_version_key() -> None:
    """One pin per [versions] key of every built-in harness. Each npm or
    PyPI package name is a dependency in the harness manifest, and each
    GitHub pin has a matching commit file."""
    for folder in sorted(BUILTIN_HARNESS_DIR.iterdir()):
        if not folder.is_dir():
            continue
        harness_toml = tomllib.loads((folder / "harness.toml").read_text())
        pins = [pin for pin in HARNESS_PINS if pin.harness == folder.name]
        assert {pin.version_key for pin in pins} == set(harness_toml["versions"])
        for pin in pins:
            version = harness_toml["versions"][pin.version_key]
            if pin.registry == "github":
                commit_lines = (folder / "commit").read_text().splitlines()
                assert len(commit_lines) == 1
                commit_version, commit_sha = commit_lines[0].split()
                assert commit_version == version
                assert re.fullmatch(r"[0-9a-f]{40}", commit_sha)
                continue
            if pin.registry == "github-release":
                lines = (folder / "sha256sums.txt").read_text().splitlines()
                assert len(lines) == len(pin.assets)
                names: list[str] = []
                for line in lines:
                    match = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line)
                    assert match is not None, line
                    names.append(match.group(2))
                assert sorted(names) == sorted(
                    template.format(version=version) for template in pin.assets
                )
                continue
            if pin.registry == "pypi":
                pyproject = tomllib.loads((folder / "pyproject.toml").read_text())
                dependencies = pyproject["project"]["dependencies"]
                assert f"{pin.package}=={version}" in dependencies
                continue
            package_json = json.loads((folder / "package.json").read_text())
            assert pin.package in package_json["dependencies"]
            assert package_json["dependencies"][pin.package] == version


def test_harness_pins_include_hermes() -> None:
    pin = next(pin for pin in HARNESS_PINS if pin.harness == "hermes")
    assert pin.name == "hermes: hermes"
    assert pin.registry == "github"
    assert pin.package == "NousResearch/hermes-agent"


def _write_harness_definition(
    tmp_path: Path, version: str, package_version: str | None = None
) -> Path:
    """Write a minimal harness definition folder; returns its path.

    The definition deliberately repeats a version key in ``[commands]``
    and carries comments, so the tests can check that the line edit
    touches the ``[versions]`` table only.
    """
    definition = tmp_path / "demo-harness"
    definition.mkdir()
    (definition / "harness.toml").write_text(
        "# Demo harness.\n"
        'name = "demo-harness"\n'
        "\n"
        "# Default versions. Keep them equal to the dependencies in package.json.\n"
        "[versions]\n"
        f'demo = "{version}"\n'
        "\n"
        "[commands]\n"
        'demo = "node_modules/.bin/demo"\n',
        encoding="utf-8",
    )
    (definition / "package.json").write_text(
        "{\n"
        '  "name": "agent-circus-harness-demo",\n'
        '  "private": true,\n'
        '  "dependencies": {\n'
        f'    "demo-pkg": "{package_version or version}"\n'
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    return definition


def _write_github_harness_definition(
    tmp_path: Path, version: str, commit: str = "a" * 40
) -> Path:
    """Write a minimal GitHub harness definition folder for *tmp_path*.

    :param tmp_path: Test folder that receives ``demo-harness/``.
    :param version: Version pinned in ``harness.toml`` and ``commit``.
    :param commit: Commit hash recorded in ``commit``.
    :returns: The definition folder.
    """
    definition = tmp_path / "demo-harness"
    definition.mkdir()
    (definition / "harness.toml").write_text(
        f'name = "demo-harness"\n# Default versions.\n[versions]\ndemo = "{version}"\n',
        encoding="utf-8",
    )
    (definition / "commit").write_text(f"{version} {commit}\n", encoding="utf-8")
    return definition


def _github_pin(definition: Path) -> HarnessPin:
    """Build a GitHub harness pin for *definition*."""
    return HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="NousResearch/hermes-agent",
        registry="github",
        definition_dir=definition,
    )


def _harness_result(pin: HarnessPin, current: str, latest: str) -> PinResult:
    """Build an outdated harness pin result for *pin*."""
    return PinResult(pin=pin, kind="harness", current=current, latest=latest)


def test_apply_updates_harness_toml_and_package_json(tmp_path: Path) -> None:
    definition = _write_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=definition,
    )
    assert read_current_harness_version(pin) == "1.0.0"

    changed = apply_harness_version(pin, "1.1.0")

    toml_text = (definition / "harness.toml").read_text()
    versions = tomllib.loads(toml_text)["versions"]
    assert versions["demo"] == "1.1.0"
    # Comments, order, and the [commands] table are untouched.
    assert "# Default versions." in toml_text
    assert toml_text.index("[versions]") < toml_text.index("[commands]")
    assert 'demo = "node_modules/.bin/demo"' in toml_text
    package_text = (definition / "package.json").read_text()
    assert package_text == (
        "{\n"
        '  "name": "agent-circus-harness-demo",\n'
        '  "private": true,\n'
        '  "dependencies": {\n'
        '    "demo-pkg": "1.1.0"\n'
        "  }\n"
        "}\n"
    )
    assert sorted(changed) == sorted(
        [definition / "harness.toml", definition / "package.json"]
    )


def test_apply_harness_folder_updates_one_folder(tmp_path: Path) -> None:
    definition = _write_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=definition,
    )
    result = _harness_result(pin, "1.0.0", "1.1.0")

    changed_files = apply_harness_folder([result], definition)

    assert read_current_harness_version(pin) == "1.1.0"
    assert len(changed_files) == 2


def test_apply_harness_folder_skips_other_folders(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first_definition = _write_harness_definition(tmp_path / "a", "1.0.0")
    second_definition = _write_harness_definition(tmp_path / "b", "1.0.0")
    first = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=first_definition,
    )
    second = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=second_definition,
    )
    results = [
        _harness_result(first, "1.0.0", "1.1.0"),
        _harness_result(second, "1.0.0", "1.1.0"),
    ]

    changed_files = apply_harness_folder(results, first_definition)

    assert read_current_harness_version(first) == "1.1.0"
    assert read_current_harness_version(second) == "1.0.0"
    assert len(changed_files) == 2


def test_outdated_harness_folders_deduplicates_a_folder(tmp_path: Path) -> None:
    definition = _write_harness_definition(tmp_path, "1.0.0")
    first = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=definition,
    )
    second = HarnessPin(
        harness="demo-harness",
        version_key="other",
        package="other-pkg",
        definition_dir=definition,
    )
    results = [
        _harness_result(first, "1.0.0", "1.1.0"),
        _harness_result(second, "1.0.0", "1.2.0"),
    ]

    assert outdated_harness_folders(results) == [(definition, "npm")]


def test_outdated_harness_folders_skips_other_results(tmp_path: Path) -> None:
    definition = _write_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        registry="pypi",
        definition_dir=definition,
    )
    base_pin = VersionPin(
        name="base",
        repo="o/r",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"x"),
    )
    results = [
        PinResult(pin=base_pin, kind="base", current="1", latest="2"),
        _harness_result(pin, "1.0.0", "1.1.0"),
        _harness_result(pin, "1.1.0", "1.1.0"),  # not outdated
    ]

    assert outdated_harness_folders(results) == [(definition, "pypi")]


def test_refresh_harness_lockfile_reports_npm_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[list] = []

    def failing_run(argv, cwd=None, check=False):
        runs.append(argv)
        return MagicMock(returncode=1)

    monkeypatch.setattr("update_templates.subprocess.run", failing_run)

    with pytest.raises(ValueError, match="npm lockfile update failed"):
        refresh_harness_lockfile(tmp_path)
    assert runs == [NPM_LOCKFILE_ARGS]
    assert NPM_LOCKFILE_ARGS == (
        "npm",
        "install",
        "--package-lock-only",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
    )


def test_refresh_harness_lockfile_reports_uv_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs: list[list] = []

    def failing_run(argv, cwd=None, check=False):
        runs.append(argv)
        return MagicMock(returncode=1)

    monkeypatch.setattr("update_templates.subprocess.run", failing_run)

    with pytest.raises(ValueError, match="uv lockfile update failed"):
        refresh_harness_lockfile(tmp_path, "pypi")
    # The argv is the documented lockfile-only command: no package code runs.
    assert runs == [UV_LOCKFILE_ARGS]
    assert UV_LOCKFILE_ARGS == ("uv", "lock")


ORIGINAL_LOCKFILE = '{"lockfileVersion": 3, "packages": {}}\n'
UPDATER_LOCKFILE = '{"lockfileVersion": 3, "packages": {"demo-pkg": {}}}\n'


def _outdated_harness_results(
    tmp_path: Path, registry: str, *, applied: bool = True
) -> tuple[Path, list[PinResult]]:
    """Write a demo harness at 1.0.0 and return it with outdated pins.

    The result set pins the harness at 1.0.0 with 1.1.0 available. With
    ``applied`` (the default) the definition files already carry the
    1.1.0 versions, as the old all-at-once apply left them before the
    lockfile refresh; with ``applied=False`` the files still hold 1.0.0,
    the state before an ``--apply`` run.

    :param tmp_path: Test folder that receives ``demo-harness/``.
    :param registry: ``"npm"`` or ``"pypi"``.
    :param applied: Write the 1.1.0 versions into the files.
    :returns: The definition folder and the result list.
    """
    assert registry in ("npm", "pypi")
    if registry == "pypi":
        definition = _write_pypi_harness_definition(tmp_path, "1.0.0")
    else:
        definition = _write_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        registry=registry,
        definition_dir=definition,
    )
    if applied:
        apply_harness_version(pin, "1.1.0")
    return definition, [_harness_result(pin, "1.0.0", "1.1.0")]


def test_apply_and_refresh_restores_a_failed_npm_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed refresh leaves the old versions and the old lockfile."""
    definition, results = _outdated_harness_results(tmp_path, "npm", applied=False)
    lockfile = definition / "package-lock.json"
    lockfile.write_text(ORIGINAL_LOCKFILE, encoding="utf-8")

    def npm_writes_then_fails(argv, cwd=None, check=False):
        # npm can rewrite the lockfile before it exits non-zero.
        lockfile.write_text(UPDATER_LOCKFILE, encoding="utf-8")
        return MagicMock(returncode=1)

    monkeypatch.setattr("update_templates.subprocess.run", npm_writes_then_fails)

    with pytest.raises(ValueError, match="npm lockfile update failed"):
        apply_and_refresh(results)

    pin = results[0].pin
    assert isinstance(pin, HarnessPin)
    assert read_current_harness_version(pin) == "1.0.0"
    assert (
        json.loads((definition / "package.json").read_text())["dependencies"][
            "demo-pkg"
        ]
        == "1.0.0"
    )
    assert lockfile.read_text(encoding="utf-8") == ORIGINAL_LOCKFILE


def test_apply_and_refresh_restores_a_failed_uv_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PyPI path restores ``pyproject.toml`` and ``uv.lock``."""
    definition, results = _outdated_harness_results(tmp_path, "pypi", applied=False)
    lockfile = definition / "uv.lock"
    lockfile.write_text(ORIGINAL_LOCKFILE, encoding="utf-8")

    def uv_writes_then_fails(argv, cwd=None, check=False):
        lockfile.write_text(UPDATER_LOCKFILE, encoding="utf-8")
        return MagicMock(returncode=1)

    monkeypatch.setattr("update_templates.subprocess.run", uv_writes_then_fails)

    with pytest.raises(ValueError, match="uv lockfile update failed"):
        apply_and_refresh(results)

    pin = results[0].pin
    assert isinstance(pin, HarnessPin)
    assert read_current_harness_version(pin) == "1.0.0"
    pyproject = tomllib.loads((definition / "pyproject.toml").read_text())
    assert pyproject["project"]["dependencies"] == ["demo-pkg==1.0.0"]
    assert lockfile.read_text(encoding="utf-8") == ORIGINAL_LOCKFILE


def test_apply_and_refresh_restores_a_failed_manifest_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken manifest is restored before the refresh starts.

    The manifest edit runs after the ``harness.toml`` edit, so a
    manifest without the dependency entry leaves a half-edited folder.
    The snapshot taken before the first edit brings both files back,
    and a retry after the repair updates the folder again.
    """
    definition, results = _outdated_harness_results(tmp_path, "pypi", applied=False)
    lockfile = definition / "uv.lock"
    lockfile.write_text(ORIGINAL_LOCKFILE, encoding="utf-8")
    # Drop the dependency entry: _set_pyproject_dependency then fails.
    (definition / "pyproject.toml").write_text(
        '[project]\nname = "agent-circus-harness-demo"\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    runs: list[list] = []

    def must_not_run(argv, cwd=None, check=False):  # pragma: no cover
        runs.append(argv)
        return MagicMock(returncode=0)

    monkeypatch.setattr("update_templates.subprocess.run", must_not_run)

    with pytest.raises(ValueError, match="demo-pkg"):
        apply_and_refresh(results)

    # No lockfile refresh ran, and both files are back at 1.0.0.
    assert runs == []
    pin = results[0].pin
    assert isinstance(pin, HarnessPin)
    assert read_current_harness_version(pin) == "1.0.0"
    assert lockfile.read_text(encoding="utf-8") == ORIGINAL_LOCKFILE

    # After the repair, a retry applies the folder again.
    (definition / "pyproject.toml").write_text(
        "[project]\n"
        'name = "agent-circus-harness-demo"\n'
        'requires-python = ">=3.12"\n'
        'dependencies = ["demo-pkg==1.0.0"]\n',
        encoding="utf-8",
    )
    changed_files = apply_and_refresh(results)

    assert read_current_harness_version(pin) == "1.1.0"
    pyproject = tomllib.loads((definition / "pyproject.toml").read_text())
    assert pyproject["project"]["dependencies"] == ["demo-pkg==1.1.0"]
    assert len(changed_files) == 2


def test_apply_and_refresh_restores_a_missing_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file I/O error mid-edit restores the folder too.

    With the manifest missing, the ``harness.toml`` edit succeeds and
    the manifest edit then raises ``FileNotFoundError``. The snapshot
    brings ``harness.toml`` back, and a retry after the repair updates
    the folder again instead of skipping it.
    """
    definition, results = _outdated_harness_results(tmp_path, "pypi", applied=False)
    lockfile = definition / "uv.lock"
    lockfile.write_text(ORIGINAL_LOCKFILE, encoding="utf-8")
    manifest = definition / "pyproject.toml"
    manifest.unlink()
    runs: list[list] = []

    def must_not_run(argv, cwd=None, check=False):  # pragma: no cover
        runs.append(argv)
        return MagicMock(returncode=0)

    monkeypatch.setattr("update_templates.subprocess.run", must_not_run)

    with pytest.raises(FileNotFoundError):
        apply_and_refresh(results)

    # No lockfile refresh ran, and the version file is back at 1.0.0.
    assert runs == []
    pin = results[0].pin
    assert isinstance(pin, HarnessPin)
    assert read_current_harness_version(pin) == "1.0.0"
    assert lockfile.read_text(encoding="utf-8") == ORIGINAL_LOCKFILE

    # After the repair, a retry applies the folder again.
    manifest.write_text(
        "[project]\n"
        'name = "agent-circus-harness-demo"\n'
        'requires-python = ">=3.12"\n'
        'dependencies = ["demo-pkg==1.0.0"]\n',
        encoding="utf-8",
    )
    changed_files = apply_and_refresh(results)

    assert read_current_harness_version(pin) == "1.1.0"
    pyproject = tomllib.loads(manifest.read_text())
    assert pyproject["project"]["dependencies"] == ["demo-pkg==1.1.0"]
    assert len(changed_files) == 2


def test_restore_harness_folder_preserves_line_endings(tmp_path: Path) -> None:
    """The restore writes the captured bytes back unchanged.

    Text-mode I/O would convert CRLF line endings to LF and leave a
    restored file that differs from what was on disk before the run.
    """
    definition = _write_pypi_harness_definition(tmp_path, "1.0.0")
    original = (
        b"[project]\r\n"
        b'name = "agent-circus-harness-demo"\r\n'
        b'requires-python = ">=3.12"\r\n'
        b'dependencies = ["demo-pkg==1.0.0"]\r\n'
    )
    manifest = definition / "pyproject.toml"
    manifest.write_bytes(original)
    snapshot = snapshot_harness_folder(definition, "pypi")

    # The edits run in text mode and normalize the file to LF.
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        registry="pypi",
        definition_dir=definition,
    )
    apply_harness_version(pin, "1.1.0")
    assert manifest.read_bytes() != original

    restore_harness_folder(snapshot)

    assert manifest.read_bytes() == original


def test_apply_and_refresh_removes_a_created_lockfile_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lockfile that npm created during a failed run is removed.

    The folder had no lockfile before the run; the restore must not
    leave the created one behind, or the next run would trust a
    lockfile that no longer matches the restored manifest.
    """
    definition, results = _outdated_harness_results(tmp_path, "npm", applied=False)
    lockfile = definition / "package-lock.json"
    assert not lockfile.exists()

    def npm_creates_then_fails(argv, cwd=None, check=False):
        lockfile.write_text(UPDATER_LOCKFILE, encoding="utf-8")
        return MagicMock(returncode=1)

    monkeypatch.setattr("update_templates.subprocess.run", npm_creates_then_fails)

    with pytest.raises(ValueError, match="npm lockfile update failed"):
        apply_and_refresh(results)

    assert not lockfile.exists()


def test_snapshot_and_restore_round_trips_a_folder(tmp_path: Path) -> None:
    """Restore writes the captured contents back and removes new files."""
    definition = _write_pypi_harness_definition(tmp_path, "1.0.0")
    lockfile = definition / "uv.lock"
    lockfile.write_text(ORIGINAL_LOCKFILE, encoding="utf-8")
    snapshot = snapshot_harness_folder(definition, "pypi")

    (definition / "harness.toml").write_text('name = "demo"\n', encoding="utf-8")
    lockfile.unlink()

    restore_harness_folder(snapshot)

    assert (
        read_current_harness_version(
            HarnessPin(
                harness="demo-harness",
                version_key="demo",
                package="demo-pkg",
                registry="pypi",
                definition_dir=definition,
            )
        )
        == "1.0.0"
    )
    assert lockfile.read_text(encoding="utf-8") == ORIGINAL_LOCKFILE


def test_snapshot_harness_folder_captures_missing_files(tmp_path: Path) -> None:
    """A file that does not exist is captured as ``None``."""
    definition = _write_harness_definition(tmp_path, "1.0.0")

    snapshot = snapshot_harness_folder(definition, "npm")

    assert snapshot[definition / "harness.toml"] is not None
    assert snapshot[definition / "package.json"] is not None
    assert snapshot[definition / "package-lock.json"] is None


def test_apply_and_refresh_updates_every_folder_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without failures, every folder is applied and refreshed."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first, first_results = _outdated_harness_results(
        tmp_path / "a", "npm", applied=False
    )
    second, second_results = _outdated_harness_results(
        tmp_path / "b", "pypi", applied=False
    )
    results = first_results + second_results

    def tracking_run(argv, cwd=None, check=False):
        assert cwd in (first, second)
        return MagicMock(returncode=0)

    monkeypatch.setattr("update_templates.subprocess.run", tracking_run)

    changed_files = apply_and_refresh(results)

    first_pin = first_results[0].pin
    second_pin = second_results[0].pin
    assert isinstance(first_pin, HarnessPin)
    assert isinstance(second_pin, HarnessPin)
    assert read_current_harness_version(first_pin) == "1.1.0"
    assert read_current_harness_version(second_pin) == "1.1.0"
    assert len(changed_files) == 4


def test_apply_and_refresh_leaves_later_folders_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure in the middle stops before the later folders.

    The updater applies and refreshes one folder at a time, so the
    third folder keeps its old manifest and old lockfile. The next run
    still reports it as outdated and refreshes it.
    """
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "c").mkdir()
    _first, first_results = _outdated_harness_results(
        tmp_path / "a", "npm", applied=False
    )
    middle, middle_results = _outdated_harness_results(
        tmp_path / "b", "npm", applied=False
    )
    _last, last_results = _outdated_harness_results(
        tmp_path / "c", "npm", applied=False
    )
    results = first_results + middle_results + last_results

    def npm_fails_for_middle(argv, cwd=None, check=False):
        if cwd == middle:
            return MagicMock(returncode=1)
        return MagicMock(returncode=0)

    monkeypatch.setattr("update_templates.subprocess.run", npm_fails_for_middle)

    with pytest.raises(ValueError, match="npm lockfile update failed"):
        apply_and_refresh(results)

    first_pin = first_results[0].pin
    middle_pin = middle_results[0].pin
    last_pin = last_results[0].pin
    assert isinstance(first_pin, HarnessPin)
    assert isinstance(middle_pin, HarnessPin)
    assert isinstance(last_pin, HarnessPin)
    # The first folder is done, the middle one was rolled back, and the
    # last one was never touched: all are ready for a retry.
    assert read_current_harness_version(first_pin) == "1.1.0"
    assert read_current_harness_version(middle_pin) == "1.0.0"
    assert read_current_harness_version(last_pin) == "1.0.0"


def test_apply_and_refresh_reports_early_base_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed base version edit stops before any harness refresh."""
    (tmp_path / "a").mkdir()
    _definition, results = _outdated_harness_results(tmp_path / "a", "npm")
    runs: list[list] = []

    def failing_run(argv, cwd=None, check=False):  # pragma: no cover - must not run
        runs.append(argv)
        return MagicMock(returncode=0)

    monkeypatch.setattr("update_templates.subprocess.run", failing_run)

    def failing_base(_results):
        raise ValueError("broken base pin")

    monkeypatch.setattr("update_templates.apply_base_changes", failing_base)

    with pytest.raises(ValueError, match="broken base pin"):
        apply_and_refresh(results)

    # No lockfile refresh ran for the harness folder.
    assert runs == []


def _write_pypi_harness_definition(tmp_path: Path, version: str) -> Path:
    """Write a minimal PyPI harness definition folder for *tmp_path*.

    :param tmp_path: Test folder that receives ``demo-harness/``.
    :param version: Version pinned in both ``harness.toml`` and
        ``pyproject.toml``.
    :returns: The definition folder.
    """
    definition = tmp_path / "demo-harness"
    definition.mkdir()
    (definition / "harness.toml").write_text(
        f'name = "demo-harness"\n# Default versions.\n[versions]\ndemo = "{version}"\n',
        encoding="utf-8",
    )
    (definition / "pyproject.toml").write_text(
        "[project]\n"
        'name = "agent-circus-harness-demo"\n'
        'requires-python = ">=3.12"\n'
        f'dependencies = ["demo-pkg=={version}"]\n',
        encoding="utf-8",
    )
    return definition


def test_apply_updates_harness_toml_and_pyproject(tmp_path: Path) -> None:
    definition = _write_pypi_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        registry="pypi",
        definition_dir=definition,
    )
    assert read_current_harness_version(pin) == "1.0.0"

    changed = apply_harness_version(pin, "1.1.0")

    toml_text = (definition / "harness.toml").read_text()
    versions = tomllib.loads(toml_text)["versions"]
    assert versions["demo"] == "1.1.0"
    # Comments and order are untouched.
    assert "# Default versions." in toml_text
    pyproject_text = (definition / "pyproject.toml").read_text()
    assert pyproject_text == (
        "[project]\n"
        'name = "agent-circus-harness-demo"\n'
        'requires-python = ">=3.12"\n'
        'dependencies = ["demo-pkg==1.1.0"]\n'
    )
    assert sorted(changed) == sorted(
        [definition / "harness.toml", definition / "pyproject.toml"]
    )


def test_apply_harness_folder_updates_a_pypi_folder(tmp_path: Path) -> None:
    definition = _write_pypi_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        registry="pypi",
        definition_dir=definition,
    )

    changed_files = apply_harness_folder(
        [_harness_result(pin, "1.0.0", "1.1.0")], definition
    )

    assert read_current_harness_version(pin) == "1.1.0"
    assert len(changed_files) == 2


def test_fetch_latest_pypi_version_reads_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({"info": {"version": "2.0.1"}}).encode()

    seen: list[str] = []

    def fake_urlopen(url, timeout=None):
        seen.append(url)
        return FakeResponse()

    monkeypatch.setattr("update_templates.urllib.request.urlopen", fake_urlopen)

    assert fetch_latest_pypi_version("mistral-vibe") == "2.0.1"
    assert seen == ["https://pypi.org/pypi/mistral-vibe/json"]


def test_fetch_latest_pypi_version_reports_missing_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return json.dumps({"info": {}}).encode()

    monkeypatch.setattr(
        "update_templates.urllib.request.urlopen",
        lambda url, timeout=None: FakeResponse(),
    )

    with pytest.raises(ValueError, match="latest PyPI version"):
        fetch_latest_pypi_version("mistral-vibe")


def test_fetch_latest_harness_version_dispatches_on_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "update_templates.fetch_latest_npm_version", lambda package: "1.2.3"
    )
    monkeypatch.setattr(
        "update_templates.fetch_latest_pypi_version", lambda package: "4.5.6"
    )
    definition = Path("/tmp/unused")
    npm_pin = HarnessPin(
        harness="demo", version_key="demo", package="demo", definition_dir=definition
    )
    pypi_pin = HarnessPin(
        harness="demo",
        version_key="demo",
        package="demo",
        registry="pypi",
        definition_dir=definition,
    )
    assert fetch_latest_harness_version(npm_pin) == "1.2.3"
    assert fetch_latest_harness_version(pypi_pin) == "4.5.6"


def test_apply_without_npm_stops_before_any_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _write_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=definition,
    )
    results = [_harness_result(pin, "1.0.0", "1.1.0")]
    monkeypatch.setattr("update_templates.shutil.which", lambda name: None)

    def fail_apply(results):  # pragma: no cover - must never run
        raise AssertionError("apply_and_refresh ran despite missing npm")

    monkeypatch.setattr("update_templates.apply_and_refresh", fail_apply)

    with pytest.raises(typer.Exit) as excinfo:
        ensure_lockfile_tools_available(results)
    assert excinfo.value.exit_code == 1


def test_apply_without_uv_stops_before_any_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _write_pypi_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        registry="pypi",
        definition_dir=definition,
    )
    results = [_harness_result(pin, "1.0.0", "1.1.0")]
    monkeypatch.setattr("update_templates.shutil.which", lambda name: None)

    def fail_apply(results):  # pragma: no cover - must never run
        raise AssertionError("apply_and_refresh ran despite missing uv")

    monkeypatch.setattr("update_templates.apply_and_refresh", fail_apply)

    with pytest.raises(typer.Exit) as excinfo:
        ensure_lockfile_tools_available(results)
    assert excinfo.value.exit_code == 1


def test_missing_message_names_the_sandbox() -> None:
    assert NPM_MISSING_MESSAGE == (
        "npm is not on PATH. Run this script in an agent-circus sandbox, which has npm."
    )
    assert UV_MISSING_MESSAGE == (
        "uv is not on PATH. Run this script in an agent-circus sandbox, which has uv."
    )


def test_ensure_lockfile_tools_available_passes_without_outdated_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Base-only updates need no npm or uv, even when both are missing.
    monkeypatch.setattr("update_templates.shutil.which", lambda name: None)
    pin = VersionPin(
        name="base",
        repo="o/r",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"x"),
    )
    results = [PinResult(pin=pin, kind="base", current="1", latest="2")]
    ensure_lockfile_tools_available(results)


def test_ensure_lockfile_tools_available_passes_with_tools(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "update_templates.shutil.which", lambda name: f"/usr/bin/{name}"
    )
    definition = Path(tmp_path)
    npm_pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=definition,
    )
    pypi_pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        registry="pypi",
        definition_dir=definition,
    )
    ensure_lockfile_tools_available(
        [
            _harness_result(npm_pin, "1.0.0", "1.1.0"),
            _harness_result(pypi_pin, "1.0.0", "1.1.0"),
        ]
    )


def test_build_report_reads_real_pins_and_records_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report covers base and harness pins; a failed lookup is an
    error entry, not a crash."""
    gh = MagicMock()

    def npm_fail(package: str) -> str:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("update_templates.fetch_latest_harness_version", npm_fail)
    monkeypatch.setattr(
        "update_templates.fetch_latest_version",
        lambda gh, pin: read_current_version(pin.file.read_text(), pin),
    )

    results = build_report(gh)

    assert [r.kind for r in results] == ["base"] * len(BASE_IMAGE_PINS) + [
        "harness"
    ] * len(HARNESS_PINS)
    base_results = results[: len(BASE_IMAGE_PINS)]
    assert all(not r.outdated and r.error is None for r in base_results)
    harness_results = results[len(BASE_IMAGE_PINS) :]
    assert all(r.error is not None and r.latest is None for r in harness_results)


def test_format_report_lists_harness_pins_by_harness_and_key() -> None:
    definition = Path("/tmp/unused")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=definition,
    )
    report = format_report([_harness_result(pin, "1.0.0", "1.1.0")])
    assert report.splitlines()[0].startswith("demo-harness: demo  ")
    assert "update available" in report


def test_fetch_latest_github_release_reads_the_tag_and_commit() -> None:
    gh = MagicMock()
    repo = gh.get_repo.return_value
    repo.get_latest_release.return_value.tag_name = "v1.1.1"
    repo.get_commit.return_value.sha = "a" * 40

    version, commit = fetch_latest_github_release(gh, "NousResearch/hermes-agent")

    assert version == "1.1.1"
    assert commit == "a" * 40
    repo.get_commit.assert_called_once_with("v1.1.1")


def test_fetch_latest_github_release_rejects_a_date_tag() -> None:
    gh = MagicMock()
    repo = gh.get_repo.return_value
    repo.get_latest_release.return_value.tag_name = "v2026.9.24"

    with pytest.raises(
        ValueError,
        match=re.escape(
            "The latest release 'v2026.9.24' of NousResearch/hermes-agent "
            "is not a version tag"
        ),
    ):
        fetch_latest_github_release(gh, "NousResearch/hermes-agent")

    repo.get_commit.assert_not_called()


def test_fetch_latest_harness_version_rejects_github_pins(tmp_path: Path) -> None:
    pin = _github_pin(tmp_path)
    with pytest.raises(ValueError, match="GitHub"):
        fetch_latest_harness_version(pin)


def test_apply_github_harness_version_updates_toml_and_commit(tmp_path: Path) -> None:
    definition = _write_github_harness_definition(tmp_path, "1.0.0")
    pin = _github_pin(definition)
    commit = "b" * 40

    changed = apply_harness_version(pin, "1.1.0", commit)

    assert read_current_harness_version(pin) == "1.1.0"
    assert (definition / "commit").read_text(encoding="utf-8") == f"1.1.0 {commit}\n"
    assert sorted(changed) == sorted(
        [definition / "harness.toml", definition / "commit"]
    )


def test_apply_github_harness_version_requires_commit(tmp_path: Path) -> None:
    definition = _write_github_harness_definition(tmp_path, "1.0.0")
    pin = _github_pin(definition)

    with pytest.raises(ValueError, match="commit"):
        apply_harness_version(pin, "1.1.0")

    assert read_current_harness_version(pin) == "1.0.0"
    assert (definition / "commit").read_text(encoding="utf-8") == (
        f"1.0.0 {'a' * 40}\n"
    )


def test_apply_and_refresh_updates_github_pin_without_lockfile_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _write_github_harness_definition(tmp_path, "1.0.0")
    pin = _github_pin(definition)
    commit = "c" * 40
    result = PinResult(
        pin=pin, kind="harness", current="1.0.0", latest="1.1.0", commit=commit
    )
    monkeypatch.setattr("update_templates.shutil.which", lambda name: None)

    def must_not_run(argv, cwd=None, check=False):
        raise AssertionError("lockfile refresh ran for a GitHub pin")

    monkeypatch.setattr("update_templates.subprocess.run", must_not_run)

    ensure_lockfile_tools_available([result])
    changed = apply_and_refresh([result])

    assert read_current_harness_version(pin) == "1.1.0"
    assert (definition / "commit").read_text(encoding="utf-8") == f"1.1.0 {commit}\n"
    assert sorted(changed) == sorted(
        [definition / "harness.toml", definition / "commit"]
    )


def test_apply_and_refresh_restores_a_failed_github_edit(tmp_path: Path) -> None:
    original_commit = "d" * 40
    definition = _write_github_harness_definition(tmp_path, "1.0.0", original_commit)
    pin = _github_pin(definition)
    result = PinResult(
        pin=pin, kind="harness", current="1.0.0", latest="1.1.0", commit=None
    )

    with pytest.raises(ValueError, match="commit"):
        apply_and_refresh([result])

    assert read_current_harness_version(pin) == "1.0.0"
    assert (definition / "commit").read_text(encoding="utf-8") == (
        f"1.0.0 {original_commit}\n"
    )


def test_build_report_fills_the_github_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _write_github_harness_definition(tmp_path, "1.0.0")
    pin = _github_pin(definition)
    monkeypatch.setattr("update_templates.HARNESS_PINS", [pin])
    monkeypatch.setattr(
        "update_templates.fetch_latest_version",
        lambda gh, pin: read_current_version(pin.file.read_text(), pin),
    )
    gh = MagicMock()
    repo = gh.get_repo.return_value
    repo.get_latest_release.return_value.tag_name = "v1.1.1"
    repo.get_commit.return_value.sha = "e" * 40

    harness_results = build_report(gh)[len(BASE_IMAGE_PINS) :]

    assert len(harness_results) == 1
    assert harness_results[0].latest == "1.1.1"
    assert harness_results[0].commit == "e" * 40


def test_build_report_marks_a_date_tag_pin_failed_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "gh").mkdir()
    (tmp_path / "npm").mkdir()
    github_pin = _github_pin(_write_github_harness_definition(tmp_path / "gh", "1.0.0"))
    npm_pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=_write_harness_definition(tmp_path / "npm", "2.0.0"),
    )
    monkeypatch.setattr("update_templates.HARNESS_PINS", [github_pin, npm_pin])
    monkeypatch.setattr(
        "update_templates.fetch_latest_version",
        lambda gh, pin: read_current_version(pin.file.read_text(), pin),
    )
    monkeypatch.setattr(
        "update_templates.fetch_latest_harness_version", lambda pin: "2.1.0"
    )
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v2026.9.24"

    harness_results = build_report(gh)[len(BASE_IMAGE_PINS) :]

    assert len(harness_results) == 2
    assert harness_results[0].error == (
        "The latest release 'v2026.9.24' of NousResearch/hermes-agent "
        "is not a version tag"
    )
    assert harness_results[0].latest is None
    assert harness_results[1].error is None
    assert harness_results[1].latest == "2.1.0"


def test_build_report_catches_github_error_for_harness_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "gh").mkdir()
    (tmp_path / "npm").mkdir()
    github_pin = _github_pin(_write_github_harness_definition(tmp_path / "gh", "1.0.0"))
    npm_pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=_write_harness_definition(tmp_path / "npm", "2.0.0"),
    )
    monkeypatch.setattr("update_templates.HARNESS_PINS", [github_pin, npm_pin])
    monkeypatch.setattr(
        "update_templates.fetch_latest_version",
        lambda gh, pin: read_current_version(pin.file.read_text(), pin),
    )
    monkeypatch.setattr(
        "update_templates.fetch_latest_harness_version", lambda pin: "2.1.0"
    )
    gh = MagicMock()
    gh.get_repo.side_effect = GithubException(
        404, {"message": "Not Found"}, message="Not Found"
    )

    harness_results = build_report(gh)[len(BASE_IMAGE_PINS) :]

    assert len(harness_results) == 2
    assert harness_results[0].error is not None
    assert "Not Found" in harness_results[0].error
    assert harness_results[1].error is None
    assert harness_results[1].latest == "2.1.0"


def _write_github_release_harness_definition(
    tmp_path: Path, version: str, checksums: str = "0" * 64 + "  old.tar.gz\n"
) -> Path:
    """Write a minimal GitHub release harness definition for *tmp_path*.

    :param tmp_path: Test folder that receives ``demo-harness/``.
    :param version: Version pinned in ``harness.toml``.
    :param checksums: Initial text of ``sha256sums.txt``.
    :returns: The definition folder.
    """
    definition = tmp_path / "demo-harness"
    definition.mkdir()
    (definition / "harness.toml").write_text(
        f'name = "demo-harness"\n# Default versions.\n[versions]\ndemo = "{version}"\n',
        encoding="utf-8",
    )
    (definition / "sha256sums.txt").write_text(checksums, encoding="utf-8")
    return definition


def _github_release_pin(definition: Path) -> HarnessPin:
    """Build a GitHub release harness pin for *definition*."""
    return HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="tontinton/maki",
        registry="github-release",
        assets=(
            "maki-v{version}-x86_64-unknown-linux-musl.tar.gz",
            "maki-v{version}-aarch64-unknown-linux-musl.tar.gz",
        ),
        definition_dir=definition,
    )


def _checksum_response(monkeypatch: pytest.MonkeyPatch, text: str) -> MagicMock:
    """Patch ``urlopen`` to return *text*; returns the mock."""
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = text.encode("utf-8")
    urlopen = MagicMock(return_value=response)
    monkeypatch.setattr("update_templates.urllib.request.urlopen", urlopen)
    return urlopen


def test_fetch_latest_github_checksums_keeps_requested_assets_sorted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v1.2.3"
    pin = _github_release_pin(tmp_path)
    release_text = (
        f"{'b' * 64}  maki-v1.2.3-x86_64-unknown-linux-musl.tar.gz\n"
        f"{'c' * 64}  maki-v1.2.3-windows-x86_64.zip\n"
        f"{'d' * 64}  maki-v1.2.3-aarch64-unknown-linux-musl.tar.gz\n"
    )
    urlopen = _checksum_response(monkeypatch, release_text)

    version, checksums = fetch_latest_github_checksums(gh, pin)

    assert version == "1.2.3"
    assert checksums == (
        f"{'d' * 64}  maki-v1.2.3-aarch64-unknown-linux-musl.tar.gz\n"
        f"{'b' * 64}  maki-v1.2.3-x86_64-unknown-linux-musl.tar.gz\n"
    )
    assert urlopen.call_args.args[0] == (
        "https://github.com/tontinton/maki/releases/download/v1.2.3/sha256sums.txt"
    )


def test_fetch_latest_github_checksums_rejects_a_missing_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v1.2.3"
    pin = _github_release_pin(tmp_path)
    _checksum_response(
        monkeypatch,
        f"{'b' * 64}  maki-v1.2.3-x86_64-unknown-linux-musl.tar.gz\n",
    )

    with pytest.raises(
        ValueError,
        match=re.escape("maki-v1.2.3-aarch64-unknown-linux-musl.tar.gz"),
    ) as excinfo:
        fetch_latest_github_checksums(gh, pin)
    assert "v1.2.3" in str(excinfo.value)


def test_fetch_latest_github_checksums_rejects_a_date_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v2026.9.24"
    pin = _github_release_pin(tmp_path)
    urlopen = MagicMock()
    monkeypatch.setattr("update_templates.urllib.request.urlopen", urlopen)

    with pytest.raises(
        ValueError,
        match=re.escape(
            "The latest release 'v2026.9.24' of tontinton/maki is not a version tag"
        ),
    ):
        fetch_latest_github_checksums(gh, pin)
    urlopen.assert_not_called()


def test_apply_github_release_harness_version_updates_toml_and_sha256sums(
    tmp_path: Path,
) -> None:
    definition = _write_github_release_harness_definition(tmp_path, "1.0.0")
    pin = _github_release_pin(definition)
    checksums = f"{'a' * 64}  asset.tar.gz\n"

    changed = apply_harness_version(pin, "1.1.0", checksums=checksums)

    assert read_current_harness_version(pin) == "1.1.0"
    assert (definition / "sha256sums.txt").read_text(encoding="utf-8") == checksums
    assert sorted(changed) == sorted(
        [definition / "harness.toml", definition / "sha256sums.txt"]
    )


def test_apply_github_release_harness_version_requires_checksums(
    tmp_path: Path,
) -> None:
    original = f"{'0' * 64}  old.tar.gz\n"
    definition = _write_github_release_harness_definition(tmp_path, "1.0.0", original)
    pin = _github_release_pin(definition)

    with pytest.raises(ValueError, match="checksums"):
        apply_harness_version(pin, "1.1.0")

    assert read_current_harness_version(pin) == "1.0.0"
    assert (definition / "sha256sums.txt").read_text(encoding="utf-8") == original


def test_apply_and_refresh_updates_github_release_pin_without_lockfile_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _write_github_release_harness_definition(tmp_path, "1.0.0")
    pin = _github_release_pin(definition)
    checksums = f"{'a' * 64}  asset.tar.gz\n"
    result = PinResult(
        pin=pin,
        kind="harness",
        current="1.0.0",
        latest="1.1.0",
        checksums=checksums,
    )
    monkeypatch.setattr("update_templates.shutil.which", lambda name: None)

    def must_not_run(argv, cwd=None, check=False):
        raise AssertionError("lockfile refresh ran for a GitHub release pin")

    monkeypatch.setattr("update_templates.subprocess.run", must_not_run)

    ensure_lockfile_tools_available([result])
    changed = apply_and_refresh([result])

    assert read_current_harness_version(pin) == "1.1.0"
    assert (definition / "sha256sums.txt").read_text(encoding="utf-8") == checksums
    assert sorted(changed) == sorted(
        [definition / "harness.toml", definition / "sha256sums.txt"]
    )


def test_apply_and_refresh_restores_a_failed_github_release_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = f"{'0' * 64}  old.tar.gz\n"
    definition = _write_github_release_harness_definition(tmp_path, "1.0.0", original)
    pin = _github_release_pin(definition)
    new_checksums = f"{'a' * 64}  asset.tar.gz\n"
    result = PinResult(
        pin=pin,
        kind="harness",
        current="1.0.0",
        latest="1.1.0",
        checksums=new_checksums,
    )
    original_write_text = Path.write_text

    def failing_write_text(self, data, *args, **kwargs):
        if self.name == "sha256sums.txt" and data == new_checksums:
            # Write the new checksums first, then fail, so the restore must
            # bring the file back from the snapshot.
            original_write_text(self, data, *args, **kwargs)
            raise OSError("disk full")
        return original_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", failing_write_text)

    with pytest.raises(OSError, match="disk full"):
        apply_and_refresh([result])

    assert read_current_harness_version(pin) == "1.0.0"
    assert (definition / "sha256sums.txt").read_text(encoding="utf-8") == original


def test_build_report_fills_the_github_release_checksums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = _write_github_release_harness_definition(tmp_path, "1.0.0")
    pin = _github_release_pin(definition)
    monkeypatch.setattr("update_templates.HARNESS_PINS", [pin])
    monkeypatch.setattr(
        "update_templates.fetch_latest_version",
        lambda gh, pin: read_current_version(pin.file.read_text(), pin),
    )
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v1.1.1"
    _checksum_response(
        monkeypatch,
        f"{'a' * 64}  maki-v1.1.1-aarch64-unknown-linux-musl.tar.gz\n"
        f"{'b' * 64}  maki-v1.1.1-x86_64-unknown-linux-musl.tar.gz\n",
    )

    harness_results = build_report(gh)[len(BASE_IMAGE_PINS) :]

    assert len(harness_results) == 1
    assert harness_results[0].latest == "1.1.1"
    assert harness_results[0].commit is None
    assert harness_results[0].checksums == (
        f"{'a' * 64}  maki-v1.1.1-aarch64-unknown-linux-musl.tar.gz\n"
        f"{'b' * 64}  maki-v1.1.1-x86_64-unknown-linux-musl.tar.gz\n"
    )


@pytest.mark.parametrize("failure", ["missing_asset", "download_error"])
def test_build_report_marks_a_failed_github_release_pin_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    (tmp_path / "gh").mkdir()
    (tmp_path / "npm").mkdir()
    release_pin = _github_release_pin(
        _write_github_release_harness_definition(tmp_path / "gh", "1.0.0")
    )
    npm_pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=_write_harness_definition(tmp_path / "npm", "2.0.0"),
    )
    monkeypatch.setattr("update_templates.HARNESS_PINS", [release_pin, npm_pin])
    monkeypatch.setattr(
        "update_templates.fetch_latest_version",
        lambda gh, pin: read_current_version(pin.file.read_text(), pin),
    )
    monkeypatch.setattr(
        "update_templates.fetch_latest_harness_version", lambda pin: "2.1.0"
    )
    gh = MagicMock()
    gh.get_repo.return_value.get_latest_release.return_value.tag_name = "v1.1.1"
    if failure == "download_error":

        def failing_urlopen(url, timeout=None):
            raise urllib.error.URLError("offline")

        monkeypatch.setattr("update_templates.urllib.request.urlopen", failing_urlopen)
    else:
        _checksum_response(
            monkeypatch,
            f"{'a' * 64}  maki-v1.1.1-x86_64-unknown-linux-musl.tar.gz\n",
        )

    harness_results = build_report(gh)[len(BASE_IMAGE_PINS) :]

    assert len(harness_results) == 2
    assert harness_results[0].error is not None
    assert harness_results[0].latest is None
    assert harness_results[1].error is None
    assert harness_results[1].latest == "2.1.0"


def test_fetch_latest_harness_version_rejects_github_release_pins(
    tmp_path: Path,
) -> None:
    pin = _github_release_pin(tmp_path)
    with pytest.raises(ValueError, match="github-release"):
        fetch_latest_harness_version(pin)
