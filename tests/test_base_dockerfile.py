"""Static checks for the base image Dockerfile (no Docker needed)."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
BASE_DOCKERFILE = REPO_ROOT / "images" / "base" / "Dockerfile"

# Harness npm packages that must never appear in the published base image.
HARNESS_PACKAGES = [
    "@anthropic-ai/claude-code",
    "@openai/codex",
    "@opencode/cli",
    "pi-coding-agent",
    "claude-agent-acp",
    "codex-acp",
    "pi-acp",
]


def test_base_dockerfile_has_no_harness_packages() -> None:
    """The base image ships without agent harnesses; they are layered on top."""
    content = BASE_DOCKERFILE.read_text()
    for package in HARNESS_PACKAGES:
        assert package not in content


def test_base_dockerfile_ends_with_init_and_empty_cmd() -> None:
    """s6-overlay is PID 1 and no CMD must become the sandbox's main program."""
    instructions = [
        line
        for line in BASE_DOCKERFILE.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert instructions[-2:] == ['ENTRYPOINT ["/init"]', "CMD []"]


def test_base_dockerfile_declares_version_args_after_last_run() -> None:
    """A changed ARG value is a cache miss for every later RUN; declaring the
    version args after the last RUN keeps the layer cache across releases."""
    lines = BASE_DOCKERFILE.read_text().splitlines()
    arg_line = next(
        i for i, line in enumerate(lines) if line.startswith("ARG BASE_VERSION")
    )
    run_lines_after = [line for line in lines[arg_line:] if line.startswith("RUN")]
    assert run_lines_after == []


def test_base_dockerfile_sets_version_labels_from_build_args() -> None:
    """The publish workflow feeds the release version in via build args."""
    content = BASE_DOCKERFILE.read_text()
    assert 'io.agent-circus.image-api="${BASE_VERSION}"' in content
    assert 'org.opencontainers.image.version="${BASE_VERSION}"' in content


def test_base_dockerfile_creates_harness_folder_and_package_list() -> None:
    """agent-circus adds one layer per harness below /opt/harnesses, and the
    Debian package list fulfils the GPL source duty."""
    content = BASE_DOCKERFILE.read_text()
    assert "mkdir -p /opt/harnesses" in content
    assert "dpkg-query -W" in content
    assert "/usr/share/doc/agent-circus-base/packages.tsv" in content


def test_base_dockerfile_installs_skills_cli() -> None:
    """The skills CLI ships in the base image, so every harness layer
    and the guest services can use it."""
    content = BASE_DOCKERFILE.read_text()
    assert re.search(r"skills@[0-9][0-9.]*", content) is not None
