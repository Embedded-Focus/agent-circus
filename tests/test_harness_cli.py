"""Tests for the harness install, list, and new commands."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest
from harness_helpers import FakeInvoker, builtin_selection
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.base_image import StoredBase
from agent_circus.cli import app
from agent_circus.layers import LayerCache, compute_layer_key

runner = CliRunner()


def _environ(tmp_path: Path) -> dict[str, str]:
    """XDG environment below tmp_path, as the rules for every task say."""
    return {
        "HOME": str(tmp_path / "home"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }


def _selection(tmp_path: Path):
    return builtin_selection(tmp_path)


def _fake_base(tmp_path: Path, manifest_digest: str = "sha256:" + "ab" * 32):
    from agent_circus.oci.reference import parse_reference
    from agent_circus.oci.registry import PulledImage
    from agent_circus.oci.state import parse_image_api

    return StoredBase(
        image=PulledImage(
            reference=parse_reference("ghcr.io/embedded-focus/agent-circus-base:1"),
            manifest_digest=manifest_digest,
            platform="linux/amd64",
            config_digest="sha256:" + "cd" * 32,
            config={},
            layer_digests=(),
            layer_media_types=(),
        ),
        image_api=parse_image_api("1.0.0"),
        pulled=False,
    )


def _cache_layer_for(
    tmp_path: Path, name: str, key: str, versions: dict[str, str]
) -> None:
    """Write a finished layer for a harness into the cache."""
    cache = LayerCache(tmp_path / "cache" / "agent-circus" / "layers")
    cache.incoming_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(cache.incoming_dir / f"{key}.tar", "w") as tar:
        data = b"layer"
        info = tarfile.TarInfo(f"opt/harnesses/{name}/bin/x")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    (cache.incoming_dir / f"{key}.versions.json").write_text(json.dumps(versions))
    cache.accept(key, name, versions, 1, "amd64", seconds=1.0)


@pytest.fixture
def patched_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Patch the CLI collaborators for harness command tests.

    :returns: A dict with the recorded calls and configurable results.
    """
    calls: dict[str, Any] = {
        "installer_runs": 0,
        "base_loaded": 0,
        "installed": [],
    }
    state: dict[str, Any] = {
        "base": _fake_base(tmp_path),
        "base_error": None,
        "installer_error": None,
        "load_error": None,
        "key_error": None,
    }

    def fake_ensure_stored_base(*args: Any, **kwargs: Any):
        if state["base_error"] is not None:
            raise state["base_error"]
        return state["base"]

    def fake_ensure_base_loaded(*args: Any, **kwargs: Any):
        calls["base_loaded"] += 1
        if state["load_error"] is not None:
            raise state["load_error"]
        return state["base"].msb_tag

    def fake_run_harness_installer(
        invoker, config, base_tag, arch, image_api_major, jobs, cache, **kwargs: Any
    ):
        calls["installer_runs"] += 1
        if state["installer_error"] is not None:
            raise state["installer_error"]
        on_start = kwargs.get("on_start")
        for job in jobs:
            if on_start is not None:
                on_start(job)
            calls["installed"].append(job.harness.name)
        return []

    monkeypatch.setattr(
        cli_module,
        "_resolve_invoker",
        lambda workspace: (cli_module.load_config(workspace), FakeInvoker([])),
    )
    monkeypatch.setattr(cli_module, "ensure_stored_base", fake_ensure_stored_base)
    import agent_circus.harness_installer as installer_module

    monkeypatch.setattr(installer_module, "ensure_base_loaded", fake_ensure_base_loaded)
    monkeypatch.setattr(
        installer_module, "run_harness_installer", fake_run_harness_installer
    )

    original_compute = installer_module.compute_layer_key

    def fake_compute_layer_key(*args: Any, **kwargs: Any):
        if state["key_error"] is not None:
            raise state["key_error"]
        return original_compute(*args, **kwargs)

    monkeypatch.setattr(installer_module, "compute_layer_key", fake_compute_layer_key)
    return calls, state


def _write_project_config(workspace: Path, text: str) -> None:
    config_dir = workspace / ".agent-circus"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.toml").write_text(text)


def test_harness_install_skips_cached_layers_without_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    calls, _state = patched_cli
    workspace = tmp_path / "ws"
    workspace.mkdir()
    for name in ("claude-code", "codex", "mistral-vibe", "opencode", "pi"):
        selection = _selection(tmp_path)
        selected = selection.get(name)
        assert selected is not None
        key = compute_layer_key(
            selected.definition.path, name, selected.versions, 1, "amd64"
        )
        _cache_layer_for(tmp_path, name, key, selected.versions)
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "-w", str(workspace)])

    assert result.exit_code == 0, result.output
    assert calls["base_loaded"] == 0
    assert calls["installer_runs"] == 0
    assert result.output.count("cached (") == 5


def test_harness_install_installs_missing_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    calls, _state = patched_cli
    workspace = tmp_path / "ws"
    workspace.mkdir()
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "-w", str(workspace)])

    assert result.exit_code == 0, result.output
    assert calls["base_loaded"] == 1
    assert calls["installer_runs"] == 1
    assert calls["installed"] == [
        "claude-code",
        "codex",
        "mistral-vibe",
        "opencode",
        "pi",
    ]
    assert "installing ..." in result.output


def test_harness_install_refresh_rebuilds_cached_layer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    calls, _state = patched_cli
    workspace = tmp_path / "ws"
    workspace.mkdir()
    selection = _selection(tmp_path)
    selected = selection.get("pi")
    assert selected is not None
    key = compute_layer_key(
        selected.definition.path, "pi", selected.versions, 1, "amd64"
    )
    _cache_layer_for(tmp_path, "pi", key, selected.versions)
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(
        app, ["harness", "install", "pi", "--refresh", "-w", str(workspace)]
    )

    assert result.exit_code == 0, result.output
    assert calls["installed"] == ["pi"]


def test_harness_install_rejects_name_not_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    calls, _state = patched_cli
    workspace = tmp_path / "ws"
    workspace.mkdir()
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "nope", "-w", str(workspace)])

    assert result.exit_code == 1
    assert "nope is not enabled" in result.output
    assert calls["installer_runs"] == 0


def test_harness_install_rejects_unsupported_image_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    calls, _state = patched_cli
    workspace = tmp_path / "ws"
    workspace.mkdir()
    definition_root = workspace / ".agent-circus" / "harnesses"
    from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

    write_definition(
        definition_root,
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample").replace(
            'image_api = "1"', 'image_api = "1.5"'
        ),
    )
    _write_project_config(workspace, '[harnesses]\nenabled = ["sample"]\n')
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "-w", str(workspace)])

    assert result.exit_code == 1
    assert "needs base image-api" in result.output
    assert calls["installer_runs"] == 0


def test_harness_install_prints_log_tail_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    from agent_circus.exceptions import HarnessInstallError

    _calls, state = patched_cli
    workspace = tmp_path / "ws"
    workspace.mkdir()
    log_path = tmp_path / "cache" / "agent-circus" / "layers" / "ff.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("this install fails\n")
    state["installer_error"] = HarnessInstallError(
        "Installing harness pi failed: install.sh failed.", log_path=log_path
    )
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "pi", "-w", str(workspace)])

    assert result.exit_code == 1
    assert "Error: Installing harness pi failed" in result.output
    assert f"Log: {log_path}" in result.output
    assert "this install fails" in result.output


def test_harness_install_reports_base_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    from agent_circus.exceptions import OciError

    calls, state = patched_cli
    state["base_error"] = OciError("The base image has no image-api label.")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "-w", str(workspace)])

    assert result.exit_code == 1
    assert "Error: The base image has no image-api label." in result.output
    assert calls["installer_runs"] == 0


def test_harness_install_reports_load_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    from agent_circus.exceptions import MsbCommandError

    _calls, state = patched_cli
    state["load_error"] = MsbCommandError("msb load failed", returncode=1)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "-w", str(workspace)])

    assert result.exit_code == 1
    assert "Error: msb load failed" in result.output


def test_harness_install_reports_key_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched_cli
) -> None:
    from agent_circus.exceptions import HarnessError

    calls, state = patched_cli
    state["key_error"] = HarnessError("the folder holds the symbolic link install.sh")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "install", "-w", str(workspace)])

    assert result.exit_code == 1
    assert "Error: the folder holds the symbolic link" in result.output
    assert calls["installer_runs"] == 0


def test_harness_list_shows_sources_and_layer_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    fake_base = _fake_base(tmp_path)
    monkeypatch.setattr(cli_module, "stored_base", lambda *args, **kwargs: fake_base)
    from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

    write_definition(
        workspace / ".agent-circus" / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample"),
    )
    write_definition(
        tmp_path / "config" / "agent-circus" / "harnesses",
        "user-harness",
        MINIMAL_HARNESS_TOML.format(name="user-harness"),
    )
    selection = _selection(tmp_path)
    selected = selection.get("pi")
    assert selected is not None
    key = compute_layer_key(
        selected.definition.path, "pi", selected.versions, 1, "amd64"
    )
    _cache_layer_for(tmp_path, "pi", key, selected.versions)
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "list", "-w", str(workspace)])

    assert result.exit_code == 0, result.output
    assert "sample" in result.output
    assert "project" in result.output
    assert "built-in" in result.output
    assert f"pi={selected.versions['pi']}" in result.output
    assert f"cached {key[:12]}" in result.output
    assert "missing" in result.output
    assert "user" in result.output


def test_harness_list_prints_settings_line(tmp_path, monkeypatch):
    from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

    workspace = tmp_path / "ws"
    workspace.mkdir()
    config_dir = workspace / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'[harnesses]\nenabled = ["sample"]\n')
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + """[settings.model]
description = "Model name on the server"
required = true

[settings.public_url]
description = "Address that browsers use"

[settings.webapp_password]
description = "Password of the web interface"
host_env = "SAMPLE_WEBAPP_PASSWORD"
required = true
""",
    )
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "list", "-w", str(workspace)])

    assert result.exit_code == 0, result.output
    assert (
        "Settings of sample: model (required), public_url, "
        "webapp_password (required, host variable SAMPLE_WEBAPP_PASSWORD)"
        in result.output
    )


def test_harness_list_omits_settings_line_when_selection_invalid(tmp_path, monkeypatch):
    from harness_helpers import MINIMAL_HARNESS_TOML, write_definition

    workspace = tmp_path / "ws"
    workspace.mkdir()
    config_dir = workspace / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(
        b'[harnesses]\nenabled = ["sample"]\n[harnesses.sample.settings]\nnope = "x"\n'
    )
    write_definition(
        config_dir / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[settings.model]\ndescription = "Model name"\n',
    )
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "list", "-w", str(workspace)])

    assert result.exit_code == 0, result.output
    assert "Warning: the harness selection is invalid" in result.output
    assert "not a setting of sample" in result.output
    assert "Settings of" not in result.output


def test_harness_list_shows_error_for_broken_definition_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    broken = workspace / ".agent-circus" / "harnesses" / "broken"
    broken.mkdir(parents=True)
    (broken / "harness.toml").write_bytes(b"name = ")
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)

    result = runner.invoke(app, ["harness", "list", "-w", str(workspace)])

    assert result.exit_code == 0
    assert "broken" in result.output
    assert "error:" in result.output


def test_harness_list_without_stored_base_shows_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    environ = _environ(tmp_path)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    # No stored base: stored_base returns None because no state file
    # exists under the XDG_STATE_HOME of the test environment.

    result = runner.invoke(app, ["harness", "list", "-w", str(workspace)])

    assert result.exit_code == 0, result.output
    assert "unknown" in result.output
    assert "No base image is stored yet." in result.output
