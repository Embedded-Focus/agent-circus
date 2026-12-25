"""Tests for the shared layer step (install_layers)."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from harness_helpers import FakeInvoker, builtin_selection
from oci_helpers import FakeRegistry, add_image_with_label, make_client

from agent_circus.base_image import StoredBase, ensure_stored_base
from agent_circus.exceptions import HarnessError
from agent_circus.harness_installer import install_layers
from agent_circus.layers import LayerCache
from agent_circus.msb import MsbInvoker
from agent_circus.oci.blobs import BlobCache
from agent_circus.oci.state import default_state_path


@pytest.fixture
def builtins(tmp_path: Path):
    return builtin_selection(tmp_path)


@pytest.fixture
def base(oci_registry: FakeRegistry, tmp_path: Path) -> tuple[BlobCache, StoredBase]:
    add_image_with_label(oci_registry, "1.0.0-rc.2")
    reference = f"{oci_registry.host}/test/app:1"
    blob_cache = BlobCache(tmp_path / "blobs")
    stored = ensure_stored_base(
        reference,
        blob_cache,
        default_state_path({"XDG_STATE_HOME": str(tmp_path / "state")}),
        platform="linux/amd64",
        client_factory=lambda ref: make_client(oci_registry),
    )
    return blob_cache, stored


def _write_incoming(
    cache: LayerCache, name: str, key: str, versions: dict[str, str]
) -> None:
    """Write the files of a finished install into .incoming (no accept)."""
    cache.incoming_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(cache.incoming_dir / f"{key}.tar", "w") as tar:
        data = b"layer"
        info = tarfile.TarInfo(f"opt/harnesses/{name}/bin/x")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    (cache.incoming_dir / f"{key}.versions.json").write_text(json.dumps(versions))


def _cache_layer(
    cache: LayerCache, name: str, key: str, versions: dict[str, str]
) -> None:
    """Write a finished layer into .incoming and accept it into the cache."""
    _write_incoming(cache, name, key, versions)
    cache.accept(key, name, versions, 1, "amd64", seconds=1.0)


def test_install_layers_all_cached_makes_no_msb_call(
    builtins, base, tmp_path: Path
) -> None:
    blob_cache, stored = base
    cache = LayerCache(tmp_path / "layers")
    harnesses = list(builtins.harnesses)
    for selected in harnesses:
        from agent_circus.layers import compute_layer_key

        key = compute_layer_key(
            selected.definition.path, selected.name, selected.versions, 1, "amd64"
        )
        _cache_layer(cache, selected.name, key, selected.versions)
    invoker = FakeInvoker([])
    progress: list[str] = []

    records = install_layers(
        cast(MsbInvoker, invoker),
        _config(tmp_path),
        harnesses,
        stored,
        cache,
        blob_cache,
        progress=progress.append,
        environ={"XDG_STATE_HOME": str(tmp_path / "state")},
    )

    assert invoker.calls == []
    assert sorted(records) == sorted(s.name for s in harnesses)
    assert any("cached (" in line for line in progress)


def test_install_layers_installs_missing_layers(builtins, base, tmp_path: Path) -> None:
    blob_cache, stored = base
    cache = LayerCache(tmp_path / "layers")
    harnesses = list(builtins.harnesses)
    # The fake answers `msb list` and the exec calls; the exec writes
    # the layer the host then accepts.
    invoker = FakeInvoker([])
    invoker.responses = [
        _completed([]),
        _completed([]),
        _fake_boot(),
        *[_fake_exec_writer(builtins, cache) for _ in builtins.harnesses],
        _fake_remove(),
    ]
    progress: list[str] = []

    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    with patch.object(
        installer_module,
        "create_gateway",
        lambda binary: CallsGateway(invoker.run),
    ):
        records = install_layers(
            cast(MsbInvoker, invoker),
            _config(tmp_path),
            harnesses,
            stored,
            cache,
            blob_cache,
            progress=progress.append,
            environ={"XDG_STATE_HOME": str(tmp_path / "state")},
        )

    assert sorted(records) == sorted(s.name for s in harnesses)
    assert any("installing ..." in line for line in progress)
    assert any("installed in" in line for line in progress)


def test_changed_setting_value_does_not_change_layer_key_or_install_env(
    builtins, base, tmp_path: Path
) -> None:
    from agent_circus.config import parse_config
    from agent_circus.harness_installer import build_install_script
    from agent_circus.layers import compute_layer_key

    blob_cache, stored = base
    cache = LayerCache(tmp_path / "layers")
    selected = builtins.get("pi")
    assert selected is not None
    key = compute_layer_key(
        selected.definition.path, "pi", selected.versions, 1, "amd64"
    )
    _cache_layer(cache, "pi", key, selected.versions)
    invoker = FakeInvoker([])
    for value in ("one", "two"):
        config = parse_config({"harnesses": {"pi": {"settings": {"model": value}}}})
        records = install_layers(
            cast(MsbInvoker, invoker),
            config,
            [selected],
            stored,
            cache,
            blob_cache,
            environ={"XDG_STATE_HOME": str(tmp_path / "state")},
        )
        assert records["pi"].key == key
    assert invoker.calls == []
    script = build_install_script(selected, key, "amd64")
    assert "HARNESS_SETTING_" not in script


def test_install_layers_refresh_reinstalls_cached(
    builtins, base, tmp_path: Path
) -> None:
    from agent_circus.layers import compute_layer_key

    blob_cache, stored = base
    cache = LayerCache(tmp_path / "layers")
    selected = builtins.get("pi")
    assert selected is not None
    key = compute_layer_key(
        selected.definition.path, "pi", selected.versions, 1, "amd64"
    )
    _cache_layer(cache, "pi", key, selected.versions)
    invoker = FakeInvoker(
        [
            _completed([]),
            _completed([]),
            _fake_boot(),
            _fake_exec_writer(builtins, cache),
            _fake_remove(),
        ]
    )

    from conftest import CallsGateway

    import agent_circus.harness_installer as installer_module

    with patch.object(
        installer_module,
        "create_gateway",
        lambda binary: CallsGateway(invoker.run),
    ):
        records = install_layers(
            cast(MsbInvoker, invoker),
            _config(tmp_path),
            [selected],
            stored,
            cache,
            blob_cache,
            refresh=True,
            environ={"XDG_STATE_HOME": str(tmp_path / "state")},
        )

    assert "pi" in records


def test_install_layers_rejects_unsupported_image_api_before_msb(
    builtins, base, tmp_path: Path
) -> None:
    blob_cache, stored = base
    cache = LayerCache(tmp_path / "layers")
    # A definition that needs a newer base than the stored one.
    from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

    from agent_circus.harness import HarnessSource, load_harness_definition

    folder = write_definition(
        tmp_path / "root",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample").replace(
            'image_api = "1"', 'image_api = "1.5"'
        ),
    )
    definition = load_harness_definition(folder, HarnessSource.PROJECT)
    from agent_circus.harness import SelectedHarness

    selected = SelectedHarness(
        definition=definition, versions=dict(definition.versions)
    )
    invoker = FakeInvoker([])

    with pytest.raises(HarnessError, match="needs base image-api"):
        install_layers(
            cast(MsbInvoker, invoker),
            _config(tmp_path),
            [selected],
            stored,
            cache,
            blob_cache,
            environ={"XDG_STATE_HOME": str(tmp_path / "state")},
        )
    assert invoker.calls == []


def _config(tmp_path: Path):
    from agent_circus.config import parse_config

    return parse_config({})


def _completed(args: list[str], code: int = 0) -> Any:
    import subprocess

    # stdout "[]" is a valid empty sandbox list, the answer several
    # callers parse from a default response.
    return subprocess.CompletedProcess(args, code, stdout="[]", stderr="")


def _fake_boot() -> Any:
    import subprocess

    return subprocess.CompletedProcess([], 0, stdout="", stderr="")


def _fake_remove() -> Any:
    import subprocess

    return subprocess.CompletedProcess([], 0, stdout="", stderr="")


def _fake_exec_writer(builtins, cache: LayerCache):
    import subprocess

    from agent_circus.layers import compute_layer_key

    def write(args: list[str]) -> Any:
        script = args[-1]
        for selected in builtins.harnesses:
            key = compute_layer_key(
                selected.definition.path,
                selected.name,
                selected.versions,
                1,
                "amd64",
            )
            if f"key={key}" in script:
                _write_incoming(cache, selected.name, key, selected.versions)
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected exec script: {script[:80]}")

    return write
