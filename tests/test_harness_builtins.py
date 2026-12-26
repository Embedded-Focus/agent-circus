"""Tests for the built-in harness definitions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path

import pytest
from harness_helpers import builtin_selection

from agent_circus.config import (
    DEFAULT_HARNESSES,
    DaemonConfig,
    DataStoreConfig,
    HarnessesConfig,
)
from agent_circus.harness import (
    BUILTIN_HARNESS_DIR,
    HarnessSource,
    HostMapping,
    load_harness_definition,
    select_harnesses,
)

#: npm package of every ``[versions]`` key, per npm-based built-in harness.
BUILTIN_PACKAGES: dict[str, dict[str, str]] = {
    "claude-code": {
        "claude-code": "@anthropic-ai/claude-code",
        "claude-agent-acp": "@agentclientprotocol/claude-agent-acp",
    },
    "codex": {
        "codex": "@openai/codex",
        "codex-acp": "@agentclientprotocol/codex-acp",
    },
    "opencode": {"opencode": "@opencode/cli"},
    "pi": {
        "pi": "@earendil-works/pi-coding-agent",
        "pi-acp": "pi-acp",
    },
}

#: The one built-in harness that installs from PyPI with uv instead of
#: npm; it ships ``pyproject.toml`` and ``uv.lock`` instead of npm files.
UV_HARNESS = "mistral-vibe"
UV_PACKAGE = "mistral-vibe"

BUILTIN_NAMES = sorted(
    entry.name
    for entry in BUILTIN_HARNESS_DIR.iterdir()
    if entry.is_dir() and (entry / "harness.toml").is_file()
)

OPT_IN_HARNESSES: frozenset[str] = frozenset({"hermes", "maki"})

NPM_HARNESSES = sorted(set(DEFAULT_HARNESSES) - {UV_HARNESS})

HERMES_DIR = BUILTIN_HARNESS_DIR / "hermes"
MAKI_DIR = BUILTIN_HARNESS_DIR / "maki"


def _load(name: str):
    return load_harness_definition(BUILTIN_HARNESS_DIR / name, HarnessSource.BUILT_IN)


def _write_stub_git(bin_dir: Path, log: Path) -> None:
    """Write a git stub that answers the install script without network.

    :param bin_dir: Folder that goes first on ``PATH``.
    :param log: File that receives one line per git call.
    """
    script = f"""#!/bin/sh
printf '%s\\n' "$*" >> {shlex.quote(str(log))}
if [ "$1" = "-C" ]; then
    shift 2
fi
case "$1" in
    init) exit 0 ;;
    ls-remote) printf '%s\\n' "$STUB_GIT_LS_REMOTE"; exit 0 ;;
    fetch) exit 0 ;;
    rev-parse) printf '%s\\n' "$STUB_GIT_COMMIT"; exit 0 ;;
    archive) exit 1 ;;
    *) exit 1 ;;
esac
"""
    path = bin_dir / "git"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _run_hermes_install(
    tmp_path: Path, version: str, commit: str, *, tags: str = ""
) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    """Run ``install.sh`` through the archive step with stub commands.

    :param tmp_path: Test folder for the stub, log, and prefix.
    :param version: Value of ``HARNESS_VERSION_HERMES``.
    :param commit: Commit that the stub ``git rev-parse`` answers.
    :param tags: Output that the stub ``git ls-remote`` answers.
    :returns: The completed process, the git stub log text, and the
        prefix path.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git_log = tmp_path / "git.log"
    _write_stub_git(bin_dir, git_log)
    prefix = tmp_path / "prefix"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
            "HARNESS_NAME": "hermes",
            "HARNESS_PREFIX": str(prefix),
            "HARNESS_ARCH": "amd64",
            "HARNESS_VERSION_HERMES": version,
            "STUB_GIT_COMMIT": commit,
            "STUB_GIT_LS_REMOTE": tags,
        }
    )
    result = subprocess.run(
        ["sh", str(HERMES_DIR / "install.sh")],
        cwd=HERMES_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    log_text = git_log.read_text(encoding="utf-8") if git_log.exists() else ""
    return result, log_text, prefix


def test_builtin_harness_names_cover_defaults_and_opt_ins() -> None:
    assert set(BUILTIN_NAMES) == set(DEFAULT_HARNESSES) | OPT_IN_HARNESSES
    assert set(DEFAULT_HARNESSES).isdisjoint(OPT_IN_HARNESSES)


@pytest.mark.parametrize("name", BUILTIN_NAMES)
def test_builtin_definitions_load(name: str) -> None:
    definition = _load(name)
    assert definition.name == name
    assert definition.source == HarnessSource.BUILT_IN
    assert definition.image_api.major == 1
    assert definition.install_file == "install.sh"


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_versions_match_package_json(name: str) -> None:
    definition = _load(name)
    with (BUILTIN_HARNESS_DIR / name / "package.json").open() as stream:
        dependencies = json.load(stream)["dependencies"]
    assert definition.versions.keys() == BUILTIN_PACKAGES[name].keys()
    for key, package in BUILTIN_PACKAGES[name].items():
        assert dependencies[package] == definition.versions[key]
    assert set(dependencies) == set(BUILTIN_PACKAGES[name].values())


def test_builtin_versions_match_pyproject() -> None:
    definition = _load(UV_HARNESS)
    with (BUILTIN_HARNESS_DIR / UV_HARNESS / "pyproject.toml").open("rb") as stream:
        dependencies = tomllib.load(stream)["project"]["dependencies"]
    assert definition.versions.keys() == {UV_HARNESS}
    assert dependencies == [f"{UV_PACKAGE}=={definition.versions[UV_HARNESS]}"]


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_lockfile_matches_package_json(name: str) -> None:
    with (BUILTIN_HARNESS_DIR / name / "package.json").open() as stream:
        dependencies = json.load(stream)["dependencies"]
    with (BUILTIN_HARNESS_DIR / name / "package-lock.json").open() as stream:
        packages = json.load(stream)["packages"]
    assert packages[""]["dependencies"] == dependencies
    for package, version in dependencies.items():
        assert packages[f"node_modules/{package}"]["version"] == version


def test_builtin_uv_lockfile_matches_pyproject() -> None:
    with (BUILTIN_HARNESS_DIR / UV_HARNESS / "pyproject.toml").open("rb") as stream:
        dependencies = tomllib.load(stream)["project"]["dependencies"]
    with (BUILTIN_HARNESS_DIR / UV_HARNESS / "uv.lock").open("rb") as stream:
        lock = tomllib.load(stream)
    packages = {package["name"]: package for package in lock["package"]}
    root = packages[f"agent-circus-harness-{UV_HARNESS}"]
    assert root["metadata"]["requires-dist"] == [
        {"name": UV_PACKAGE, "specifier": f"=={dependencies[0].split('==')[1]}"}
    ]
    assert packages[UV_PACKAGE]["version"] == dependencies[0].split("==")[1]


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_commands_exist_in_lockfile(name: str) -> None:
    definition = _load(name)
    with (BUILTIN_HARNESS_DIR / name / "package-lock.json").open() as stream:
        packages = json.load(stream)["packages"]
    assert definition.commands.keys()
    for link, target in definition.commands.items():
        assert target == f"node_modules/.bin/{link}"
        owners = [
            entry
            for entry, value in packages.items()
            if entry.startswith("node_modules/")
            and entry.count("node_modules/") == 1
            and link in (value.get("bin") or {})
        ]
        assert owners, f"no package in the lockfile provides the command {link!r}"


def test_builtin_commands_live_in_the_venv() -> None:
    definition = _load(UV_HARNESS)
    assert definition.commands.keys()
    for target in definition.commands.values():
        parts = target.split("/")
        assert parts[:2] == [".venv", "bin"], (
            f"the command target {target!r} does not point into the venv"
        )


@pytest.mark.parametrize("name", BUILTIN_NAMES)
def test_builtin_install_scripts_pass_sh_syntax_check(name: str) -> None:
    script = BUILTIN_HARNESS_DIR / name / "install.sh"
    subprocess.run(["sh", "-n", str(script)], check=True)


@pytest.mark.parametrize("name", BUILTIN_NAMES)
def test_builtin_install_scripts_use_every_version_variable(name: str) -> None:
    definition = _load(name)
    script = (BUILTIN_HARNESS_DIR / name / "install.sh").read_text()
    for key in definition.versions:
        variable = f"$HARNESS_VERSION_{key.upper().replace('-', '_')}"
        assert variable in script, f"install.sh does not use {variable}"


@pytest.mark.parametrize("name", NPM_HARNESSES)
def test_builtin_install_scripts_record_npm_packages(name: str) -> None:
    script = (BUILTIN_HARNESS_DIR / name / "install.sh").read_text()
    for key, package in BUILTIN_PACKAGES[name].items():
        pair = f"{key}={package}"
        assert pair in script, f"the versions.json block does not name {pair}"


def test_builtin_install_script_records_pypi_package() -> None:
    script = (BUILTIN_HARNESS_DIR / UV_HARNESS / "install.sh").read_text()
    assert f'"{UV_PACKAGE}": ' in script, (
        "the versions.json block does not name the PyPI package"
    )


def test_builtin_npmrc_allows_only_expected_scripts() -> None:
    expected = {
        "claude-code": "allow-scripts=@anthropic-ai/claude-code\n",
        "opencode": "allow-scripts=@opencode/cli\n",
    }
    for name, content in expected.items():
        npmrc = BUILTIN_HARNESS_DIR / name / ".npmrc"
        assert npmrc.read_text() == content
    for name in ("codex", "mistral-vibe", "pi"):
        assert not (BUILTIN_HARNESS_DIR / name / ".npmrc").exists()


def test_hermes_is_opt_in_not_default() -> None:
    assert "hermes" in OPT_IN_HARNESSES
    assert "hermes" not in DEFAULT_HARNESSES


def test_hermes_definition_declares_daemon_store_env_and_command() -> None:
    definition = _load("hermes")
    assert definition.daemons == (
        DaemonConfig(
            name="hermes",
            command=(
                "hermes",
                "gateway",
                "run",
                "--no-supervise",
                "--sessions-only",
                "--listen",
                "127.0.0.1:9120",
            ),
            port=9120,
        ),
    )
    assert definition.data_stores == (
        DataStoreConfig(
            name="hermes-home",
            mount_path="/var/lib/hermes",
            size="10G",
        ),
    )
    assert definition.env == {"HERMES_HOME": "/var/lib/hermes"}
    assert definition.commands == {"hermes": "libexec/hermes"}


def test_hermes_definition_declares_settings() -> None:
    definition = _load("hermes")
    assert [
        (setting.name, setting.required, setting.host_env)
        for setting in definition.settings
    ] == [
        ("model_base_url", True, None),
        ("model", True, None),
        ("model_api_key", False, "HERMES_MODEL_API_KEY"),
        ("public_url", False, None),
        ("webapp_password", True, "HERMES_WEBAPP_PASSWORD"),
    ]


def test_hermes_definition_has_no_host_mappings() -> None:
    definition = _load("hermes")
    assert definition.config_mounts == ()
    assert definition.config_copies == ()
    assert definition.skill_mounts == ()


def test_hermes_commit_file_matches_version() -> None:
    definition = _load("hermes")
    lines = (HERMES_DIR / "commit").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    version, commit = lines[0].split()
    assert version == definition.versions["hermes"]
    assert re.fullmatch(r"[0-9a-f]{40}", commit)


def test_maki_is_opt_in_not_default() -> None:
    assert "maki" in OPT_IN_HARNESSES
    assert "maki" not in DEFAULT_HARNESSES


def test_maki_definition_declares_command_mount_copies_and_skill_mount() -> None:
    definition = _load("maki")
    assert definition.commands == {"maki": "bin/maki"}
    assert definition.config_mounts == (
        HostMapping(
            "~/.local/state/maki/auth",
            "/root/.local/state/maki/auth",
        ),
    )
    assert definition.config_copies == (
        HostMapping("~/.config/maki/init.lua", "/root/.config/maki/init.lua"),
        HostMapping(
            "~/.config/maki/providers.toml", "/root/.config/maki/providers.toml"
        ),
        HostMapping(
            "~/.config/maki/permissions.toml", "/root/.config/maki/permissions.toml"
        ),
        HostMapping("~/.config/maki/mcp.toml", "/root/.config/maki/mcp.toml"),
    )
    assert definition.skill_mounts == (
        HostMapping("~/.config/maki/skills", "/root/.config/maki/skills"),
    )
    all_mappings = (
        *definition.config_mounts,
        *definition.config_copies,
        *definition.skill_mounts,
    )
    for mapping in all_mappings:
        assert mapping.host not in ("~/.config/maki", "~/.local/state/maki")


def test_maki_checksums_match_the_definition_version() -> None:
    definition = _load("maki")
    version = definition.versions["maki"]
    lines = (MAKI_DIR / "sha256sums.txt").read_text(encoding="utf-8").splitlines()

    assert len(lines) == 2
    names: list[str] = []
    for line in lines:
        match = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line)
        assert match is not None, line
        name = match.group(2)
        assert version in name
        names.append(name)
    assert sorted(names) == sorted(
        [
            f"maki-v{version}-aarch64-unknown-linux-musl.tar.gz",
            f"maki-v{version}-x86_64-unknown-linux-musl.tar.gz",
        ]
    )


def _make_maki_archive(tmp_path: Path) -> tuple[Path, str]:
    """Write a small release archive with a ``maki`` file.

    :param tmp_path: Test folder that receives the archive.
    :returns: The archive path and its sha256 hex digest.
    """
    source = tmp_path / "archive-source"
    source.mkdir()
    maki = source / "maki"
    maki.write_text("#!/bin/sh\necho maki\n", encoding="utf-8")
    maki.chmod(0o755)
    archive = tmp_path / "stub-maki.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(maki, arcname="maki")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return archive, digest


def _write_curl_stub(bin_dir: Path) -> None:
    """Write a ``curl`` stub that answers latest, sums, and archive calls.

    :param bin_dir: Folder that goes first on ``PATH``.
    """
    script = """#!/bin/sh
out=""
url=""
prev=""
for arg in "$@"; do
    case "$prev" in
        -o) out="$arg" ;;
    esac
    case "$arg" in
        http*) url="$arg" ;;
    esac
    prev="$arg"
done
case "$url" in
    */latest) printf '%s\n' "$STUB_LATEST_URL" ;;
    */sha256sums.txt) printf '%s' "$STUB_RELEASE_SUMS" >"$out" ;;
    *.tar.gz) cp "$STUB_ARCHIVE_PATH" "$out" ;;
    *) echo "unexpected curl call: $*" >&2; exit 1 ;;
esac
"""
    path = bin_dir / "curl"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _run_maki_install(
    tmp_path: Path,
    *,
    version: str,
    checksums: str,
    archive: Path,
    digest: str,
    arch: str = "amd64",
    release_sums: str = "",
    latest_url: str = "https://github.com/tontinton/maki/releases/tag/v1.2.3",
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run Maki's ``install.sh`` with stub ``curl`` and no network.

    :param tmp_path: Test folder for the definition copy and prefix.
    :param version: Value of ``HARNESS_VERSION_MAKI``.
    :param checksums: Text of the local ``sha256sums.txt`` file.
    :param archive: Archive file that the stub ``curl`` writes.
    :param digest: sha256 digest used in *release_sums*.
    :param arch: Value of ``HARNESS_ARCH``.
    :param release_sums: Text of the release's ``sha256sums.txt``.
    :param latest_url: Effective URL that the stub returns for ``latest``.
    :returns: The completed process and the prefix path.
    """
    definition = tmp_path / "maki-definition"
    definition.mkdir()
    shutil.copy2(MAKI_DIR / "install.sh", definition / "install.sh")
    (definition / "sha256sums.txt").write_text(checksums, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_curl_stub(bin_dir)
    prefix = tmp_path / "prefix"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
            "HARNESS_NAME": "maki",
            "HARNESS_PREFIX": str(prefix),
            "HARNESS_ARCH": arch,
            "HARNESS_VERSION_MAKI": version,
            "STUB_ARCHIVE_PATH": str(archive),
            "STUB_DIGEST": digest,
            "STUB_RELEASE_SUMS": release_sums,
            "STUB_LATEST_URL": latest_url,
        }
    )
    result = subprocess.run(
        ["sh", str(definition / "install.sh")],
        cwd=definition,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, prefix


def test_maki_install_script_accepts_the_right_checksum(tmp_path: Path) -> None:
    archive, digest = _make_maki_archive(tmp_path)
    version = _load("maki").versions["maki"]
    asset = f"maki-v{version}-x86_64-unknown-linux-musl.tar.gz"

    result, prefix = _run_maki_install(
        tmp_path,
        version=version,
        checksums=f"{digest}  {asset}\n",
        archive=archive,
        digest=digest,
    )

    assert result.returncode == 0, result.stderr
    assert (prefix / "bin" / "maki").is_file()
    assert json.loads((prefix / ".harness" / "versions.json").read_text()) == {
        "maki": version
    }


def test_maki_install_script_rejects_a_wrong_checksum(tmp_path: Path) -> None:
    archive, digest = _make_maki_archive(tmp_path)
    version = _load("maki").versions["maki"]
    asset = f"maki-v{version}-x86_64-unknown-linux-musl.tar.gz"

    result, prefix = _run_maki_install(
        tmp_path,
        version=version,
        checksums=f"{'0' * 64}  {asset}\n",
        archive=archive,
        digest=digest,
    )

    assert result.returncode != 0
    assert not prefix.exists()


def test_maki_install_script_warns_and_uses_release_list_for_unknown_version(
    tmp_path: Path,
) -> None:
    archive, digest = _make_maki_archive(tmp_path)
    version = "9.9.9"
    asset = f"maki-v{version}-x86_64-unknown-linux-musl.tar.gz"

    result, prefix = _run_maki_install(
        tmp_path,
        version=version,
        checksums="",
        archive=archive,
        digest=digest,
        release_sums=f"{digest}  {asset}\n",
    )

    assert result.returncode == 0, result.stderr
    assert (
        f"warning: no known checksum for Maki {version}; using the list of the release"
    ) in result.stderr
    assert json.loads((prefix / ".harness" / "versions.json").read_text()) == {
        "maki": version
    }


def test_maki_install_script_latest_reads_the_redirected_version(
    tmp_path: Path,
) -> None:
    archive, digest = _make_maki_archive(tmp_path)
    asset = "maki-v1.2.3-x86_64-unknown-linux-musl.tar.gz"

    result, prefix = _run_maki_install(
        tmp_path,
        version="latest",
        checksums="",
        archive=archive,
        digest=digest,
        release_sums=f"{digest}  {asset}\n",
        latest_url="https://github.com/tontinton/maki/releases/tag/v1.2.3",
    )

    assert result.returncode == 0, result.stderr
    assert json.loads((prefix / ".harness" / "versions.json").read_text()) == {
        "maki": "1.2.3"
    }


def test_maki_install_script_rejects_unknown_architecture(tmp_path: Path) -> None:
    archive, digest = _make_maki_archive(tmp_path)

    result, prefix = _run_maki_install(
        tmp_path,
        version="0.8.2",
        checksums="",
        archive=archive,
        digest=digest,
        arch="riscv64",
    )

    assert result.returncode == 1
    assert "unsupported architecture: riscv64" in result.stderr
    assert not prefix.exists()


def test_builtin_harnesses_have_no_clash(tmp_path: Path) -> None:
    selection = select_harnesses(
        HarnessesConfig(enabled=tuple(BUILTIN_NAMES)),
        tmp_path / "workspace",
        {"XDG_CONFIG_HOME": str(tmp_path / "xdg")},
    )
    assert selection.names == tuple(BUILTIN_NAMES)


def test_hermes_install_script_rejects_another_commit_for_known_version(
    tmp_path: Path,
) -> None:
    known_version, known_commit = (
        (HERMES_DIR / "commit").read_text(encoding="utf-8").split()
    )
    other_commit = "b" * 40

    result, _log, prefix = _run_hermes_install(tmp_path, known_version, other_commit)

    assert result.returncode == 1
    assert known_commit in result.stderr
    assert other_commit in result.stderr
    assert not prefix.exists()


def test_hermes_install_script_warns_for_unknown_version(tmp_path: Path) -> None:
    version = "9.9.9"
    commit = "c" * 40

    result, log, _prefix = _run_hermes_install(tmp_path, version, commit)

    assert result.returncode != 0
    assert (
        f"warning: no known commit for Hermes {version}; the tag points to {commit}"
        in result.stderr
    )
    assert "archive" in log


def test_hermes_install_script_latest_skips_date_tags(tmp_path: Path) -> None:
    tags = (
        f"{'1' * 40}\trefs/tags/v1.0.9\n"
        f"{'2' * 40}\trefs/tags/v1.0.10\n"
        f"{'3' * 40}\trefs/tags/v2026.9.24\n"
    )

    _result, log, _prefix = _run_hermes_install(tmp_path, "latest", "d" * 40, tags=tags)

    assert "refs/tags/v1.0.10:refs/tags/pin" in log
    assert "refs/tags/v1.0.9:refs/tags/pin" not in log
    assert "refs/tags/v2026.9.24:refs/tags/pin" not in log


def test_builtin_selection_matches_2x_tables(tmp_path: Path) -> None:
    selection = builtin_selection(tmp_path)
    assert selection.names == DEFAULT_HARNESSES
    assert selection.command_owners() == {
        "claude": "claude-code",
        "claude-agent-acp": "claude-code",
        "codex": "codex",
        "codex-acp": "codex",
        "vibe": "mistral-vibe",
        "vibe-acp": "mistral-vibe",
        "opencode": "opencode",
        "pi": "pi",
        "pi-acp": "pi",
    }
    assert selection.config_mounts() == [
        ("claude-code", HostMapping("~/.claude", "/root/.claude")),
        ("codex", HostMapping("~/.codex", "/root/.codex")),
        ("mistral-vibe", HostMapping("~/.vibe", "/root/.vibe")),
    ]
    assert selection.config_copies() == [
        ("claude-code", HostMapping("~/.claude.json", "/root/.claude.json")),
        (
            "opencode",
            HostMapping(
                "~/.config/opencode/opencode.json",
                "/root/.config/opencode/opencode.json",
            ),
        ),
        (
            "pi",
            HostMapping("~/.pi/agent/settings.json", "/root/.pi/agent/settings.json"),
        ),
        (
            "pi",
            HostMapping("~/.pi/agent/models.json", "/root/.pi/agent/models.json"),
        ),
    ]
    assert selection.skill_mounts() == [
        (
            "mistral-vibe",
            HostMapping("~/.vibe/skills", "/root/.vibe/skills"),
        ),
        (
            "opencode",
            HostMapping("~/.config/opencode/skills", "/root/.config/opencode/skills"),
        ),
        (
            "opencode",
            HostMapping("~/.config/opencode/skill", "/root/.config/opencode/skill"),
        ),
        ("pi", HostMapping("~/.pi/agent/skills", "/root/.pi/agent/skills")),
    ]
    assert selection.env() == {"NODE_OPTIONS": "--max-old-space-size=4096"}
