"""Tests for the host platform mapping."""

from __future__ import annotations

import pytest

from agent_circus.exceptions import OciError
from agent_circus.oci.platform import host_platform


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("x86_64", "linux/amd64"),
        ("amd64", "linux/amd64"),
        ("AMD64", "linux/amd64"),
        ("aarch64", "linux/arm64"),
        ("arm64", "linux/arm64"),
    ],
)
def test_host_platform_maps_known_machines(machine: str, expected: str) -> None:
    assert host_platform(machine) == expected


@pytest.mark.parametrize("machine", ["i386", "riscv64", "", "armv7l"])
def test_host_platform_rejects_unknown_machine(machine: str) -> None:
    with pytest.raises(OciError, match="Unsupported CPU architecture"):
        host_platform(machine)
