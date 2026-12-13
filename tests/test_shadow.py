"""Tests for shadow mounts: configuration parsing, mask resolution,
launch-argument emission, and drift comparison.

The unit tests cover the config-to-boot path without msb. The VM
behavior itself (an empty, read-only file at the covered guest path)
needs a host with microsandbox; see tasks/shadow-mounts-todo.md.
"""

import logging
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from agent_circus.cli import _ensure_shadow_masks
from agent_circus.config import (
    ensure_shadow_source_file,
    parse_config,
    parse_shadow_paths,
    resolve_shadow_masks,
    shadow_source_file,
)
from agent_circus.drift import shadow_mask_problems
from agent_circus.exceptions import ConfigurationError
from agent_circus.msb import MsbInvoker
from agent_circus.sandbox import build_inspect_args, build_run_args


def shadow_config(**overrides) -> dict:
    """Return a raw configuration with a shadow list and no mirror.

    The git worktree mirror is off so each test states exactly which
    shares exist.
    """
    raw = {"git": {"worktree_mirror": False}, "shadow": [".env"]}
    raw.update(overrides)
    return raw


# --- Configuration parsing ----------------------------------------------------


def test_parse_shadow_paths_normalizes_and_deduplicates() -> None:
    assert parse_shadow_paths([".env", "./sub/.env", "sub/../sub/.env", ".env"]) == (
        ".env",
        "sub/.env",
    )


def test_parse_shadow_paths_accepts_none_and_empty() -> None:
    assert parse_shadow_paths(None) == ()
    assert parse_shadow_paths([]) == ()


@pytest.mark.parametrize(
    "raw",
    [
        [""],
        [".env", 3],
        "shadow-as-string",
        ["/abs/.env"],
        ["../outside"],
        ["sub/../../outside"],
        ["."],
    ],
)
def test_parse_shadow_paths_rejects_unsafe_entries(raw) -> None:
    with pytest.raises(ConfigurationError):
        parse_shadow_paths(raw)


def test_parse_config_supports_top_level_shadow_without_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="agent_circus.config"):
        config = parse_config({"shadow": [".env"]})
    assert config.shadow == (".env",)
    assert not [r for r in caplog.records if "shadow" in r.getMessage()]


def test_project_config_replaces_user_shadow_list(tmp_path: Path) -> None:
    from agent_circus.config import get_project_config_path, read_config_layers

    user_dir = tmp_path / "user"
    user_dir.mkdir()
    user_config = user_dir / "agent-circus" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text('shadow = ["a", "b"]\n', encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".agent-circus").mkdir()
    (get_project_config_path(workspace)).write_text(
        'shadow = ["c"]\n', encoding="utf-8"
    )
    import agent_circus.config as config_module

    config_module._WARNED_KEYS.clear()
    merged = read_config_layers(workspace, {"XDG_CONFIG_HOME": str(user_dir)})
    assert parse_config(merged).shadow == ("c",)


# --- Mask resolution ----------------------------------------------------------


def test_resolve_shadow_masks_covers_workspace_mount_only(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    config = parse_config(shadow_config())
    masks = resolve_shadow_masks(config, tmp_path)
    source = str(shadow_source_file())
    assert masks == [(source, "/workspace/.env")]


def test_resolve_shadow_masks_covers_mirror_and_additional_dirs(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / ".env").write_text("SECRET=2", encoding="utf-8")
    raw = shadow_config(
        git={"worktree_mirror": True},
        additional_dirs=[{"path": str(extra), "name": "extra"}],
    )
    masks = resolve_shadow_masks(parse_config(raw), tmp_path)
    targets = {guest for _source, guest in masks}
    assert targets == {
        "/workspace/.env",
        f"{tmp_path}/.env",
        "/workspaces/extra/.env",
    }


def test_resolve_shadow_masks_readonly_additional_dir_is_covered(
    tmp_path: Path,
) -> None:
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "secret.key").write_text("k", encoding="utf-8")
    raw = shadow_config(
        shadow=["secret.key"],
        additional_dirs=[{"path": str(extra), "name": "extra", "readonly": True}],
    )
    masks = resolve_shadow_masks(parse_config(raw), tmp_path)
    assert masks == [(str(shadow_source_file()), "/workspaces/extra/secret.key")]


def test_resolve_shadow_masks_empty_list_adds_no_masks(tmp_path: Path) -> None:
    config = parse_config({"git": {"worktree_mirror": False}})
    assert resolve_shadow_masks(config, tmp_path) == []


def test_resolve_shadow_masks_rejects_missing_file(tmp_path: Path) -> None:
    config = parse_config(shadow_config())
    with pytest.raises(ConfigurationError, match=r"\.env.*not an existing file"):
        resolve_shadow_masks(config, tmp_path)


def test_resolve_shadow_masks_rejects_directory(tmp_path: Path) -> None:
    (tmp_path / ".env").mkdir()
    config = parse_config(shadow_config())
    with pytest.raises(ConfigurationError, match="not a regular file"):
        resolve_shadow_masks(config, tmp_path)


def test_resolve_shadow_masks_rejects_symlink_target(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_text("SECRET=1", encoding="utf-8")
    (tmp_path / ".env").symlink_to(outside)
    config = parse_config(shadow_config())
    with pytest.raises(ConfigurationError, match="symbolic link"):
        resolve_shadow_masks(config, tmp_path)


def test_resolve_shadow_masks_rejects_symlink_parent(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "secret.key").write_text("k", encoding="utf-8")
    (tmp_path / "link").symlink_to(real)
    config = parse_config(shadow_config(shadow=["link/secret.key"]))
    with pytest.raises(ConfigurationError, match="symbolic link"):
        resolve_shadow_masks(config, tmp_path)


def test_resolve_shadow_masks_rejects_directory_mount_target(
    tmp_path: Path,
) -> None:
    (tmp_path / "sub").write_text("f", encoding="utf-8")
    other = tmp_path / "other-dir"
    other.mkdir()
    raw = shadow_config(
        shadow=["sub"],
        msb={"mounts": {".": "/workspace", str(other): "/workspace/sub"}},
    )
    with pytest.raises(ConfigurationError, match="directory mount target"):
        resolve_shadow_masks(parse_config(raw), tmp_path)


def test_resolve_shadow_masks_deduplicates_identical_targets(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    config = parse_config(shadow_config(shadow=[".env", "./.env"]))
    masks = resolve_shadow_masks(config, tmp_path)
    assert masks == [(str(shadow_source_file()), "/workspace/.env")]


# --- Launch arguments ---------------------------------------------------------


def test_build_run_args_sends_file_mounts_as_mount_file() -> None:
    args = build_run_args(
        name="agents-x",
        image="img",
        file_mounts=[("/state/empty", "/workspace/.env:ro")],
    )
    assert args[args.index("--mount-file") + 1] == "/state/empty:/workspace/.env:ro"


def test_build_run_args_without_file_mounts_sends_no_mount_file() -> None:
    args = build_run_args(name="agents-x", image="img")
    assert "--mount-file" not in args


def test_build_run_args_keeps_file_mounts_separate_from_binds() -> None:
    args = build_run_args(
        name="agents-x",
        image="img",
        mounts=[("/ws", "/workspace")],
        file_mounts=[("/state/empty", "/workspace/.env:ro")],
    )
    assert args[args.index("--volume") + 1] == "/ws:/workspace"
    assert args[args.index("--mount-file") + 1] == "/state/empty:/workspace/.env:ro"


# --- Source file in private state --------------------------------------------


def test_shadow_source_file_uses_xdg_state_home() -> None:
    path = shadow_source_file({"XDG_STATE_HOME": "/tmp/state"})
    assert path == Path("/tmp/state/agent-circus/shadow-masks/empty")


def test_shadow_source_file_falls_back_to_home() -> None:
    path = shadow_source_file({"HOME": "/home/u"})
    assert path == Path("/home/u/.local/state/agent-circus/shadow-masks/empty")


def test_ensure_shadow_source_file_creates_empty_file(tmp_path: Path) -> None:
    environ = {"XDG_STATE_HOME": str(tmp_path)}
    path = ensure_shadow_source_file(environ)
    assert path.is_file()
    assert path.read_bytes() == b""
    # Idempotent: a second call reuses the file.
    assert ensure_shadow_source_file(environ) == path


def test_ensure_shadow_source_file_reports_unwritable_location(
    tmp_path: Path,
) -> None:
    block = tmp_path / "block"
    block.write_text("", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="shadow source file"):
        ensure_shadow_source_file({"XDG_STATE_HOME": str(block)})


# --- Drift comparison ---------------------------------------------------------

SOURCE = str(shadow_source_file())

INSPECT_TEMPLATE = """{
    "config": {
        "mounts": [
            {"type": "Bind", "host": "/ws", "guest": "/workspace"},
            {"type": "Bind", "host": "%s", "guest": "%s", "options": {"readonly": true}}
        ]
    }
}"""


class FakeInspectInvoker:
    """Invoker double returning a canned inspect document."""

    def __init__(self, host: str, guest: str) -> None:
        self.inspect_json = INSPECT_TEMPLATE % (host, guest)

    def run(self, args, **kwargs):
        assert args == build_inspect_args("agents-x")
        return SimpleNamespace(returncode=0, stdout=self.inspect_json, stderr="")


def fake_inspect_invoker(host: str, guest: str) -> FakeInspectInvoker:
    """Invoker double whose sandbox has one mask-shaped bind mount."""
    return FakeInspectInvoker(host, guest)


MASKS = [(SOURCE, "/workspace/.env")]


def test_shadow_mask_problems_accepts_matching_mask() -> None:
    binds = [("/ws", "/workspace"), (SOURCE, "/workspace/.env")]
    assert shadow_mask_problems(MASKS, binds) == ([], [])


def test_shadow_mask_problems_reports_missing_mask() -> None:
    binds = [("/ws", "/workspace")]
    missing, stale = shadow_mask_problems(MASKS, binds)
    assert missing == ["/workspace/.env"]
    assert stale == []


def test_shadow_mask_problems_reports_stale_mask() -> None:
    binds = [("/ws", "/workspace"), (SOURCE, "/workspace/.env"), (SOURCE, "/old")]
    missing, stale = shadow_mask_problems(MASKS, binds)
    assert missing == []
    assert stale == ["/old"]


def test_shadow_mask_problems_detects_stale_mask_without_shadow_config() -> None:
    missing, stale = shadow_mask_problems([], [(SOURCE, "/workspace/.env")])
    assert missing == []
    assert stale == ["/workspace/.env"]


def test_shadow_mask_problems_ignores_unrelated_binds() -> None:
    binds = [
        ("/ws", "/workspace"),
        (SOURCE, "/workspace/.env:ro"),
        ("/other", "/workspace/other"),
    ]
    assert shadow_mask_problems(MASKS, binds) == ([], [])
    assert shadow_mask_problems([], [("/ws", "/workspace")]) == ([], [])


# --- Launch-path enforcement --------------------------------------------------


def test_ensure_shadow_masks_passes_when_mask_is_mounted() -> None:
    invoker = cast("MsbInvoker", fake_inspect_invoker(SOURCE, "/workspace/.env"))
    _ensure_shadow_masks(invoker, parse_config(shadow_config()), "agents-x", MASKS)


def test_ensure_shadow_masks_fails_when_mask_is_missing() -> None:
    import typer

    invoker = cast("MsbInvoker", fake_inspect_invoker("/ws", "/workspace"))
    with pytest.raises(typer.Exit):
        _ensure_shadow_masks(invoker, parse_config(shadow_config()), "agents-x", MASKS)


def test_ensure_shadow_masks_fails_when_inspect_is_unreadable_and_masking_requested() -> (
    None
):
    import typer

    class BrokenInvoker:
        def run(self, args, **kwargs):
            raise ConfigurationError("bad inspect output")

    with pytest.raises(typer.Exit):
        _ensure_shadow_masks(
            cast("MsbInvoker", BrokenInvoker()),
            parse_config(shadow_config()),
            "agents-x",
            MASKS,
        )


def test_ensure_shadow_masks_skips_inspect_errors_without_shadow_config(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenInvoker:
        def run(self, args, **kwargs):
            raise ConfigurationError("bad inspect output")

    with caplog.at_level(logging.DEBUG, logger="agent_circus.cli"):
        _ensure_shadow_masks(
            cast("MsbInvoker", BrokenInvoker()),
            parse_config({"git": {"worktree_mirror": False}}),
            "agents-x",
            [],
        )
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_ensure_shadow_masks_warns_on_stale_mask(
    caplog: pytest.LogCaptureFixture,
) -> None:
    invoker = cast("MsbInvoker", fake_inspect_invoker(SOURCE, "/workspace/.old"))
    with caplog.at_level(logging.WARNING, logger="agent_circus.cli"):
        _ensure_shadow_masks(
            invoker,
            parse_config({"git": {"worktree_mirror": False}}),
            "agents-x",
            [],
        )
    assert any("stale" in r.getMessage() for r in caplog.records)


def test_inspect_args_and_run_args_round_trip_mask_mounts() -> None:
    """The mask survives the argv shapes of boot and inspect."""
    args = build_run_args(
        name="agents-x", image="img", file_mounts=[(SOURCE, "/workspace/.env:ro")]
    )
    assert "--mount-file" in args
    inspect_args = build_inspect_args("agents-x")
    assert inspect_args == ["inspect", "agents-x", "--format", "json"]


def test_starter_template_shadow_sample_parses() -> None:
    from agent_circus.project_init import render_project_config

    rendered = render_project_config("demo")
    parsed = parse_config(tomllib.loads(rendered))
    assert parsed.shadow == ()
