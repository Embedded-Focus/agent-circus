"""Tests for docker-archive reading and writing."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from agent_circus.exceptions import OciError
from agent_circus.oci.archive import (
    KnownLayer,
    read_docker_archive,
    write_docker_archive,
)

CONFIG: dict[str, Any] = {
    "architecture": "amd64",
    "os": "linux",
    "config": {"Labels": {"io.agent-circus.image-api": "1.0.0"}},
    "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "aa" * 32]},
}


def _make_layer(tmp_path: Path, name: str, content: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


def _member_names(tar_path: Path) -> list[str]:
    with tarfile.open(tar_path) as tar:
        return tar.getnames()


def test_write_then_read_round_trips_config_layers_and_tag(tmp_path: Path) -> None:
    first = _make_layer(tmp_path, "l1.tar", b"layer-one")
    second = _make_layer(tmp_path, "l2.tar", b"layer-two")
    out = tmp_path / "out.tar"
    write_docker_archive(out, CONFIG, [first, second], "localhost/app:1")
    workdir = tmp_path / "work"
    archive = read_docker_archive(out, workdir)
    assert archive.config == CONFIG
    assert archive.repo_tags == ("localhost/app:1",)
    assert [layer.name for layer in archive.layers] == [
        f"000_{hashlib.sha256(b'layer-one').hexdigest()}.tar",
        f"001_{hashlib.sha256(b'layer-two').hexdigest()}.tar",
    ]
    assert [layer.source.read_bytes() for layer in archive.layers] == [
        b"layer-one",
        b"layer-two",
    ]


def test_write_is_deterministic(tmp_path: Path) -> None:
    layer = _make_layer(tmp_path, "l.tar", b"layer-bytes")
    first = tmp_path / "first.tar"
    second = tmp_path / "second.tar"
    write_docker_archive(first, CONFIG, [layer], "localhost/app:1")
    write_docker_archive(second, CONFIG, [layer], "localhost/app:1")
    assert first.read_bytes() == second.read_bytes()


def test_write_uses_fixed_member_metadata(tmp_path: Path) -> None:
    layer = _make_layer(tmp_path, "l.tar", b"layer-bytes")
    out = tmp_path / "out.tar"
    write_docker_archive(out, CONFIG, [layer], "localhost/app:1")
    with tarfile.open(out) as tar:
        for member in tar.getmembers():
            assert member.mtime == 0
            assert member.uid == 0
            assert member.gid == 0
            assert member.uname == ""
            assert member.gname == ""
            assert member.mode == 0o644


def test_write_stores_duplicate_layer_once(tmp_path: Path) -> None:
    layer = _make_layer(tmp_path, "l.tar", b"layer-bytes")
    out = tmp_path / "out.tar"
    write_docker_archive(out, CONFIG, [layer, layer], "localhost/app:1")
    name = f"{hashlib.sha256(b'layer-bytes').hexdigest()}.tar"
    assert _member_names(out).count(name) == 1


def test_write_leaves_no_partial_file_on_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing.tar"
    out = tmp_path / "out.tar"
    with pytest.raises(OciError, match="Cannot write"):
        write_docker_archive(out, CONFIG, [missing], "localhost/app:1")
    assert not out.exists()
    assert not (tmp_path / "out.tar.partial").exists()
    assert list(tmp_path.glob("*.partial")) == []


def test_read_rejects_unsafe_member_names(tmp_path: Path) -> None:
    out = tmp_path / "evil.tar"
    config_name = f"{hashlib.sha256(json.dumps(CONFIG).encode()).hexdigest()}.json"
    manifest = json.dumps(
        [{"Config": config_name, "RepoTags": [], "Layers": ["../evil.tar"]}]
    ).encode()
    with tarfile.open(out, "w") as tar:
        for name, data in (
            (config_name, json.dumps(CONFIG).encode()),
            ("manifest.json", manifest),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(OciError, match="Unsafe member name"):
        read_docker_archive(out, tmp_path / "work")


@pytest.mark.parametrize(
    "layer_name",
    [
        "/etc/passwd",
        "../evil.tar",
        "a/../../b.tar",
        "a//b.tar",
        "./a.tar",
        "a/./b.tar",
        "back\\slash.tar",
        "",
    ],
)
def test_read_rejects_unsafe_layer_names(tmp_path: Path, layer_name: str) -> None:
    out = tmp_path / "evil.tar"
    config_name = f"{hashlib.sha256(json.dumps(CONFIG).encode()).hexdigest()}.json"
    manifest = json.dumps(
        [{"Config": config_name, "RepoTags": [], "Layers": [layer_name]}]
    ).encode()
    with tarfile.open(out, "w") as tar:
        for name, data in (
            (config_name, json.dumps(CONFIG).encode()),
            ("manifest.json", manifest),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(OciError, match="Unsafe member name"):
        read_docker_archive(out, tmp_path / "work")


def test_read_accepts_docker_save_layouts(tmp_path: Path) -> None:
    """Docker 25 lists layers as blobs/sha256/<hex>, older ones as
    <id>/layer.tar; both must be readable."""
    config_name = f"{hashlib.sha256(json.dumps(CONFIG).encode()).hexdigest()}.json"
    layer_bytes = b"docker-layer"
    layer_hex = hashlib.sha256(layer_bytes).hexdigest()
    for index, (name, member) in enumerate(
        (
            ("docker25.tar", f"blobs/sha256/{layer_hex}"),
            ("docker-old.tar", "abc123def456/layer.tar"),
        )
    ):
        out = tmp_path / name
        manifest = json.dumps(
            [{"Config": config_name, "RepoTags": [], "Layers": [member]}]
        ).encode()
        with tarfile.open(out, "w") as tar:
            for member_name, data in (
                (config_name, json.dumps(CONFIG).encode()),
                ("manifest.json", manifest),
                (member, layer_bytes),
            ):
                info = tarfile.TarInfo(member_name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        archive = read_docker_archive(out, tmp_path / f"work{index}")
        assert len(archive.layers) == 1
        assert archive.layers[0].source.read_bytes() == layer_bytes
        assert "/" not in archive.layers[0].name


def _make_docker_archive(tmp_path: Path, name: str, members: list[str]) -> Path:
    """Write a docker-archive with the given layer member names."""
    out = tmp_path / name
    config_name = f"{hashlib.sha256(json.dumps(CONFIG).encode()).hexdigest()}.json"
    manifest = json.dumps(
        [{"Config": config_name, "RepoTags": [], "Layers": members}]
    ).encode()
    with tarfile.open(out, "w") as tar:
        for member_name, data in (
            (config_name, json.dumps(CONFIG).encode()),
            ("manifest.json", manifest),
            *[(member, member.encode()) for member in members],
        ):
            info = tarfile.TarInfo(member_name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out


def test_read_keeps_layers_apart_when_flat_names_collide(tmp_path: Path) -> None:
    """The flat names of a/b and a_b are equal; the members must not
    overwrite each other in the working directory."""
    archive_path = _make_docker_archive(tmp_path, "collide.tar", ["a/b", "a_b"])
    archive = read_docker_archive(archive_path, tmp_path / "work")
    first, second = archive.layers
    assert first.source != second.source
    assert first.source.read_bytes() == b"a/b"
    assert second.source.read_bytes() == b"a_b"
    assert [layer.name for layer in archive.layers] == [
        "000_a_b",
        "001_a_b",
    ]


def test_read_copies_repeated_layer_once(tmp_path: Path) -> None:
    """A member listed twice in the manifest is copied once, and both
    entries point to the same working file."""
    archive_path = _make_docker_archive(tmp_path, "repeat.tar", ["a/b", "a/b"])
    archive = read_docker_archive(archive_path, tmp_path / "work")
    assert len(archive.layers) == 2
    assert archive.layers[0].source == archive.layers[1].source
    assert archive.layers[0].source.read_bytes() == b"a/b"
    assert [path.name for path in (tmp_path / "work").iterdir()] == ["000_a_b"]


def test_write_uses_known_digest_without_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A KnownLayer is written under its digest name; the layer file is
    not hashed again."""
    content = b"known-layer"
    path = _make_layer(tmp_path, "l.tar", content)
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    out = tmp_path / "out.tar"

    def fail(*args: object, **kwargs: object) -> str:
        pytest.fail("_layer_name was called for a KnownLayer")

    monkeypatch.setattr("agent_circus.oci.archive._layer_name", fail)
    write_docker_archive(out, CONFIG, [KnownLayer(path, digest)], "localhost/app:1")
    assert _member_names(out) == [
        f"{hashlib.sha256(json.dumps(CONFIG, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}.json",
        "manifest.json",
        f"{digest.removeprefix('sha256:')}.tar",
    ]


def test_write_rejects_invalid_known_digest(tmp_path: Path) -> None:
    path = _make_layer(tmp_path, "l.tar", b"layer-bytes")
    out = tmp_path / "out.tar"
    with pytest.raises(OciError, match="not a valid sha256 digest"):
        write_docker_archive(
            out, CONFIG, [KnownLayer(path, "sha256:nothex")], "localhost/app:1"
        )
    assert not out.exists()
    assert list(tmp_path.glob("*.partial")) == []


def test_write_gives_same_bytes_for_path_and_known_layer(tmp_path: Path) -> None:
    content = b"layer-bytes"
    path = _make_layer(tmp_path, "l.tar", content)
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    from_path = tmp_path / "from-path.tar"
    from_known = tmp_path / "from-known.tar"
    write_docker_archive(from_path, CONFIG, [path], "localhost/app:1")
    write_docker_archive(
        from_known, CONFIG, [KnownLayer(path, digest)], "localhost/app:1"
    )
    assert from_path.read_bytes() == from_known.read_bytes()


def test_read_reports_missing_archive_file(tmp_path: Path) -> None:
    with pytest.raises(OciError, match="Cannot read the docker archive"):
        read_docker_archive(tmp_path / "missing.tar", tmp_path / "work")


def test_read_rejects_non_object_config(tmp_path: Path) -> None:
    out = tmp_path / "list-config.tar"
    manifest = json.dumps(
        [{"Config": "config.json", "RepoTags": [], "Layers": []}]
    ).encode()
    with tarfile.open(out, "w") as tar:
        for name, data in (
            ("config.json", b"[1, 2, 3]"),
            ("manifest.json", manifest),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(OciError, match="Unexpected config"):
        read_docker_archive(out, tmp_path / "work")


def test_read_rejects_archive_without_manifest(tmp_path: Path) -> None:
    out = tmp_path / "empty.tar"
    with tarfile.open(out, "w") as tar:
        data = b"not-a-manifest"
        info = tarfile.TarInfo("other.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(OciError, match="manifest"):
        read_docker_archive(out, tmp_path / "work")
