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
from update_templates import (
    BASE_IMAGE_DOCKERFILE,
    BASE_IMAGE_PINS,
    BUILTIN_HARNESS_DIR,
    HARNESS_PINS,
    NPM_LOCKFILE_ARGS,
    NPM_MISSING_MESSAGE,
    HarnessPin,
    PinResult,
    VersionPin,
    apply_changes,
    apply_harness_version,
    apply_version,
    build_report,
    ensure_npm_available,
    fetch_latest_docker_digest,
    fetch_latest_github_asset_sha256,
    fetch_latest_npm_version,
    fetch_latest_version,
    format_report,
    normalize_tag,
    read_current_harness_version,
    read_current_version,
    refresh_harness_lockfile,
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
    """One pin per [versions] key of every built-in harness, and each
    package name is a dependency in the harness package.json."""
    for folder in sorted(BUILTIN_HARNESS_DIR.iterdir()):
        if not folder.is_dir():
            continue
        harness_toml = tomllib.loads((folder / "harness.toml").read_text())
        package_json = json.loads((folder / "package.json").read_text())
        pins = [pin for pin in HARNESS_PINS if pin.harness == folder.name]
        assert {pin.version_key for pin in pins} == set(harness_toml["versions"])
        for pin in pins:
            assert pin.package in package_json["dependencies"]
            assert (
                package_json["dependencies"][pin.package]
                == harness_toml["versions"][pin.version_key]
            )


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


def test_apply_changes_updates_pin_and_collects_folder(tmp_path: Path) -> None:
    definition = _write_harness_definition(tmp_path, "1.0.0")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=definition,
    )
    result = _harness_result(pin, "1.0.0", "1.1.0")

    changed_files, changed_folders = apply_changes([result])

    assert read_current_harness_version(pin) == "1.1.0"
    assert changed_folders == [definition]
    assert len(changed_files) == 2


def test_apply_runs_npm_lockfile_update_once_per_changed_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
    # Give the second pin its own key line and dependency so both apply.
    (definition / "harness.toml").write_text(
        (definition / "harness.toml")
        .read_text()
        .replace("[commands]\n", 'other = "1.0.0"\n\n[commands]\n'),
        encoding="utf-8",
    )
    (definition / "package.json").write_text(
        (definition / "package.json")
        .read_text()
        .replace(
            '    "demo-pkg": "1.0.0"\n',
            '    "demo-pkg": "1.0.0",\n    "other-pkg": "1.0.0"\n',
        ),
        encoding="utf-8",
    )
    runs: list[list | None] = []

    def fake_run(argv, cwd=None, check=False):
        runs.append(cwd)
        return MagicMock(returncode=0)

    monkeypatch.setattr("update_templates.subprocess.run", fake_run)
    results = [
        _harness_result(first, "1.0.0", "1.1.0"),
        _harness_result(second, "1.0.0", "1.2.0"),
    ]

    changed_files, changed_folders = apply_changes(results)
    for folder in changed_folders:
        refresh_harness_lockfile(folder)

    assert changed_folders == [definition]
    assert len(changed_files) == 4
    assert runs == [definition]
    # The argv is the documented lockfile-only command: no package code runs.
    assert NPM_LOCKFILE_ARGS == (
        "npm",
        "install",
        "--package-lock-only",
        "--ignore-scripts",
        "--no-audit",
        "--no-fund",
    )


def test_refresh_harness_lockfile_reports_npm_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_run(argv, cwd=None, check=False):
        return MagicMock(returncode=1)

    monkeypatch.setattr("update_templates.subprocess.run", failing_run)

    with pytest.raises(ValueError, match="npm lockfile update failed"):
        refresh_harness_lockfile(tmp_path)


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
        raise AssertionError("apply_changes ran despite missing npm")

    monkeypatch.setattr("update_templates.apply_changes", fail_apply)

    with pytest.raises(typer.Exit) as excinfo:
        ensure_npm_available(results)
    assert excinfo.value.exit_code == 1


def test_npm_missing_message_names_the_sandbox() -> None:
    assert NPM_MISSING_MESSAGE == (
        "npm is not on PATH. Run this script in an agent-circus sandbox, which has npm."
    )


def test_ensure_npm_available_passes_without_outdated_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Base-only updates need no npm, even when npm is missing.
    monkeypatch.setattr("update_templates.shutil.which", lambda name: None)
    pin = VersionPin(
        name="base",
        repo="o/r",
        file=BASE_IMAGE_DOCKERFILE,
        pattern=re.compile(r"x"),
    )
    results = [PinResult(pin=pin, kind="base", current="1", latest="2")]
    ensure_npm_available(results)


def test_ensure_npm_available_passes_with_npm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("update_templates.shutil.which", lambda name: "/usr/bin/npm")
    pin = HarnessPin(
        harness="demo-harness",
        version_key="demo",
        package="demo-pkg",
        definition_dir=tmp_path,
    )
    ensure_npm_available([_harness_result(pin, "1.0.0", "1.1.0")])


def test_build_report_reads_real_pins_and_records_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report covers base and harness pins; a failed lookup is an
    error entry, not a crash."""
    gh = MagicMock()

    def npm_fail(package: str) -> str:
        raise urllib.error.URLError("offline")

    monkeypatch.setattr("update_templates.fetch_latest_npm_version", npm_fail)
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
