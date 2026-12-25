"""Tests for the developer command ``python -m agent_circus.oci``."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from typing import Any

from oci_helpers import FakeRegistry, add_index_image

from agent_circus.oci.__main__ import main
from agent_circus.oci.archive import read_docker_archive


def _extra_layer(tmp_path: Path) -> Path:
    path = tmp_path / "extra.tar"
    with tarfile.open(path, "w") as tar:
        data = b"#!/bin/sh\necho demo\n"
        info = tarfile.TarInfo("opt/demo/bin/demo")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return path


def test_cli_pull_prints_digest_and_layer_count(
    oci_registry: FakeRegistry, tmp_path: Path, capsys: Any
) -> None:
    image = add_index_image(oci_registry)
    cache = tmp_path / "cache"
    code = main(
        [
            "pull",
            f"{oci_registry.host}/test/app:1",
            "--platform",
            "linux/amd64",
            "--cache",
            str(cache),
            "--scheme",
            "http",
        ]
    )
    assert code == 0
    output = capsys.readouterr().out
    assert image.manifests["amd64"] in output
    assert "linux/amd64" in output
    assert "Layers: 1" in output
    assert "Image API: none" in output


def test_cli_compose_writes_archive(
    oci_registry: FakeRegistry, tmp_path: Path, capsys: Any
) -> None:
    add_index_image(oci_registry)
    extra = _extra_layer(tmp_path)
    out = tmp_path / "out.tar"
    cache = tmp_path / "cache"
    code = main(
        [
            "compose",
            f"{oci_registry.host}/test/app:1",
            str(extra),
            "-o",
            str(out),
            "--tag",
            "localhost/oci-check:1",
            "--label",
            "io.agent-circus.image-api=1.0.0",
            "--platform",
            "linux/amd64",
            "--cache",
            str(cache),
            "--scheme",
            "http",
        ]
    )
    assert code == 0
    output = capsys.readouterr().out
    assert str(out) in output
    archive = read_docker_archive(out, tmp_path / "work")
    assert archive.repo_tags == ("localhost/oci-check:1",)
    assert len(archive.layers) == 2
    assert archive.config["config"]["Labels"]["io.agent-circus.image-api"] == "1.0.0"


def test_cli_reports_oci_error_with_exit_code_1(
    oci_registry: FakeRegistry, tmp_path: Path, capsys: Any
) -> None:
    add_index_image(oci_registry)
    code = main(
        [
            "pull",
            f"{oci_registry.host}/test/app:missing",
            "--platform",
            "linux/amd64",
            "--cache",
            str(tmp_path / "cache"),
            "--scheme",
            "http",
        ]
    )
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Error:")
