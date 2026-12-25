"""Tests for shadow mounts: configuration parsing, mask resolution,
launch-argument emission, and drift comparison.

The unit tests cover the config-to-boot path without msb. The VM
behavior itself (an empty, read-only file at the covered guest path)
needs a host with microsandbox; see tasks/shadow-mounts-todo.md.
"""

import logging
import tomllib
from pathlib import Path
from typing import cast

import pytest
from conftest import CallsGateway

from agent_circus.cli import _ensure_shadow_masks, _verify_shadow_masks
from agent_circus.config import (
    ensure_shadow_source_file,
    mask_guest_targets,
    parse_config,
    parse_shadow_paths,
    resolve_shadow_masks,
    shadow_source_file,
)
from agent_circus.drift import shadow_mask_problems
from agent_circus.exceptions import ConfigurationError
from agent_circus.msb import MsbInvoker
from agent_circus.msb_sdk import ExecOutcome, MsbGateway
from agent_circus.sandbox import (
    build_inspect_args,
    build_run_args,
    parse_inspect_mask_mounts,
)


class GatewayFromInvoker(CallsGateway):
    """Gateway fake that serves the saved config from a scripted invoker.

    The shadow check reads the saved config through the gateway and the
    live config (running sandbox) through the invoker; this adapter
    keeps both answers on the scripted invoker document.
    """

    def __init__(self, invoker: MsbInvoker) -> None:
        super().__init__(invoker.run)

    async def saved_config(self, name: str) -> str:
        return self._run(["inspect", name, "--format", "json"]).stdout

    async def exec(self, name, command, **kwargs):
        return ExecOutcome(exit_code=0, stdout="", stderr="")

    async def list_sandboxes(self, *, running_only: bool = False):
        return []


def _gateway(invoker: MsbInvoker) -> MsbGateway:
    """Return the gateway fake for a scripted invoker."""
    return cast(MsbGateway, GatewayFromInvoker(invoker))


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


def test_resolve_shadow_masks_covers_mirror(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    raw = shadow_config(git={"worktree_mirror": True})
    masks = resolve_shadow_masks(parse_config(raw), tmp_path)
    source = str(shadow_source_file())
    assert set(masks) == {
        (source, "/workspace/.env"),
        (source, f"{tmp_path}/.env"),
    }


def test_resolve_shadow_masks_covers_custom_subdirectory_mount(
    tmp_path: Path,
) -> None:
    """A mount of a workspace subdirectory cannot bypass the mask."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".env").write_text("SECRET=1", encoding="utf-8")
    raw = shadow_config(
        shadow=["sub/.env"],
        msb={"mounts": {".": "/workspace", str(tmp_path / "sub"): "/alias"}},
    )
    masks = resolve_shadow_masks(parse_config(raw), tmp_path)
    source = str(shadow_source_file())
    assert set(masks) == {
        (source, "/workspace/sub/.env"),
        (source, "/alias/.env"),
    }


def test_mask_guest_targets_maps_through_containing_shares(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    file = tmp_path / "sub" / ".env"
    file.write_text("x", encoding="utf-8")
    shares = [
        (str(tmp_path), "/workspace"),
        (str(tmp_path / "sub"), "/alias"),
        ("/elsewhere", "/other"),
    ]
    assert mask_guest_targets(file, shares) == ["/workspace/sub/.env", "/alias/.env"]


def test_resolve_shadow_masks_requires_file_below_project_root(
    tmp_path: Path,
) -> None:
    """A file that exists only in an additional directory is not shadowable."""
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "secret.key").write_text("k", encoding="utf-8")
    raw = shadow_config(
        shadow=["secret.key"],
        additional_dirs=[{"path": str(extra), "name": "extra", "readonly": True}],
    )
    with pytest.raises(ConfigurationError, match="below the project root"):
        resolve_shadow_masks(parse_config(raw), tmp_path)


def test_resolve_shadow_masks_rejects_source_inside_share(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    state = tmp_path / "state"
    raw = shadow_config(
        additional_dirs=[{"path": str(state), "name": "state"}],
    )
    config = parse_config(raw)
    import agent_circus.config as config_module

    monkey_source = state / "agent-circus" / "shadow-masks" / "empty"
    monkeypatch.setattr(
        config_module, "shadow_source_file", lambda environ=None: monkey_source
    )
    with pytest.raises(ConfigurationError, match="inside the mounted share"):
        resolve_shadow_masks(config, tmp_path)


def test_resolve_shadow_masks_sees_harness_config_mounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mask source must stay outside the automatic mounts too."""
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    import agent_circus.harness as harness_module
    from agent_circus.harness import select_harnesses

    # XDG_STATE_HOME under ~/.codex: the launch path shares that
    # directory with the guest, so the source would be exposed.
    home = tmp_path / "home"
    state = home / ".codex" / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setattr(
        harness_module,
        "resolve_agent_config_mounts",
        lambda *_args, **_kwargs: [(str(home / ".codex"), "/root/.codex")],
    )
    config = parse_config(shadow_config())
    harnesses = select_harnesses(config.harnesses, tmp_path)
    with pytest.raises(ConfigurationError, match="inside the mounted share"):
        resolve_shadow_masks(
            config,
            tmp_path,
            shares=harness_module.collect_sandbox_mounts(
                config, tmp_path, harnesses, create=False
            ),
        )


def test_collect_sandbox_mounts_combines_all_shares(tmp_path: Path) -> None:
    import agent_circus.harness as harness_module
    from agent_circus.harness import select_harnesses

    config = parse_config({"git": {"worktree_mirror": False}})
    harnesses = select_harnesses(config.harnesses, tmp_path)
    mounts = harness_module.collect_sandbox_mounts(
        config, tmp_path, harnesses, create=False
    )
    assert (str(tmp_path), "/workspace") in mounts
    # The harness and skill resolvers contribute nothing in the test
    # environment; every entry must still be a (host, guest-spec) pair.
    assert all(len(pair) == 2 for pair in mounts)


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


# --- Inspect parsing ----------------------------------------------------------

INSPECT_SAVED = """{
    "config": {
        "mounts": [
            {"type": "Bind", "host": "/ws", "guest": "/workspace"},
            {"type": "Bind", "host": "%s", "guest": "%s",
             "options": {"readonly": true}}
        ]
    }
}"""

INSPECT_ACTIVE_DIFFERS = """{
    "config": {
        "mounts": [
            {"type": "Bind", "host": "%s", "guest": "%s"}
        ]
    },
    "active_config": {
        "mounts": [
            {"type": "Bind", "host": "%s", "guest": "%s",
             "options": {"readonly": true}}
        ]
    }
}"""


def test_parse_inspect_mask_mounts_reads_saved_mounts_by_default() -> None:
    mounts = parse_inspect_mask_mounts(INSPECT_SAVED % ("/src", "/tgt"))
    assert mounts == [("/ws", "/workspace", False), ("/src", "/tgt", True)]


def test_parse_inspect_mask_mounts_prefers_active_document() -> None:
    output = INSPECT_ACTIVE_DIFFERS % ("/writable", "/tgt", "/src", "/tgt")
    saved = parse_inspect_mask_mounts(output)
    active = parse_inspect_mask_mounts(output, active=True)
    assert saved == [("/writable", "/tgt", False)]
    assert active == [("/src", "/tgt", True)]


def test_parse_inspect_mask_mounts_requires_config_for_stopped() -> None:
    """A stopped sandbox must be judged by its saved mounts, not live ones."""
    active_only = (
        '{"active_config": {"mounts": ['
        '{"type": "Bind", "host": "/src", "guest": "/tgt", '
        '"options": {"readonly": true}}]}}'
    )
    with pytest.raises(ConfigurationError, match="no 'config' object for a stopped"):
        parse_inspect_mask_mounts(active_only)


def test_parse_inspect_mask_mounts_requires_active_for_running() -> None:
    """A running sandbox must be judged by its live mounts, not saved ones."""
    with pytest.raises(ConfigurationError, match="no 'active_config' object for a"):
        parse_inspect_mask_mounts(INSPECT_SAVED % ("/src", "/tgt"), active=True)


def test_verify_shadow_masks_rejects_active_only_output_for_stopped(
    tmp_path: Path,
) -> None:
    """The pre-start check must read the mounts the next boot will use."""
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    active_only = (
        '{"active_config": {"mounts": ['
        '{"type": "Bind", "host": "/ws", "guest": "/workspace"}, '
        '{"type": "Bind", "host": "SOURCE_PLACEHOLDER", '
        '"guest": "/workspace/.env", "options": {"readonly": true}}]}}'
    ).replace("SOURCE_PLACEHOLDER", SOURCE)
    invoker = cast(MsbInvoker, FakeInspectInvoker(active_only))
    with pytest.raises(ConfigurationError, match="cannot verify the shadow masks"):
        _verify_shadow_masks(
            invoker,
            _gateway(invoker),
            parse_config(shadow_config()),
            "agents-x",
            tmp_path,
            running=False,
        )


def test_parse_inspect_mask_mounts_requires_boolean_true_readonly() -> None:
    document = (
        '{"active_config": {"mounts": ['
        '{"type": "Bind", "host": "/a", "guest": "/g", '
        '"options": {"readonly": "false"}}, '
        '{"type": "Bind", "host": "/b", "guest": "/h", '
        '"options": {"readonly": 1}}, '
        '{"type": "Bind", "host": "/c", "guest": "/i", '
        '"options": {"readonly": true}}]}}'
    )
    mounts = parse_inspect_mask_mounts(document, active=True)
    assert mounts == [("/a", "/g", False), ("/b", "/h", False), ("/c", "/i", True)]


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


def test_ensure_shadow_source_file_rejects_filled_file(tmp_path: Path) -> None:
    environ = {"XDG_STATE_HOME": str(tmp_path)}
    path = ensure_shadow_source_file(environ)
    path.write_text("SECRET=1", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="not empty"):
        ensure_shadow_source_file(environ)


def test_ensure_shadow_source_file_rejects_symlink(tmp_path: Path) -> None:
    environ = {"XDG_STATE_HOME": str(tmp_path)}
    secret = tmp_path / "secret"
    secret.write_text("SECRET=1", encoding="utf-8")
    path = tmp_path / "agent-circus" / "shadow-masks" / "empty"
    path.parent.mkdir(parents=True)
    path.symlink_to(secret)
    with pytest.raises(ConfigurationError, match="regular file"):
        ensure_shadow_source_file(environ)


def test_ensure_shadow_source_file_reports_unwritable_location(
    tmp_path: Path,
) -> None:
    block = tmp_path / "block"
    block.write_text("", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="shadow source file"):
        ensure_shadow_source_file({"XDG_STATE_HOME": str(block)})


# --- Drift comparison ---------------------------------------------------------

SOURCE = str(shadow_source_file())
WS = Path("/ws")


def mask_mount(host: str, guest: str, readonly: bool = True) -> tuple[str, str, bool]:
    return (host, guest, readonly)


MASKS = [(SOURCE, "/workspace/.env")]


def test_shadow_mask_problems_accepts_matching_mask() -> None:
    mounts = [("/ws", "/workspace", False), mask_mount(SOURCE, "/workspace/.env")]
    assert shadow_mask_problems(parse_config(shadow_config()), WS, MASKS, mounts) == (
        [],
        [],
    )


def test_shadow_mask_problems_reports_missing_mask() -> None:
    mounts = [("/ws", "/workspace", False)]
    missing, stale = shadow_mask_problems(
        parse_config(shadow_config()), WS, MASKS, mounts
    )
    assert missing == ["/workspace/.env"]
    assert stale == []


def test_shadow_mask_problems_rejects_writable_mask_mount() -> None:
    mounts = [
        ("/ws", "/workspace", False),
        mask_mount(SOURCE, "/workspace/.env", False),
    ]
    missing, _stale = shadow_mask_problems(
        parse_config(shadow_config()), WS, MASKS, mounts
    )
    assert missing == ["/workspace/.env"]


def test_shadow_mask_problems_reports_stale_mask() -> None:
    mounts = [
        ("/ws", "/workspace", False),
        mask_mount(SOURCE, "/workspace/.env"),
        mask_mount(SOURCE, "/old"),
    ]
    missing, stale = shadow_mask_problems(
        parse_config(shadow_config()), WS, MASKS, mounts
    )
    assert missing == []
    assert stale == ["/old"]


def test_shadow_mask_problems_detects_stale_mask_without_shadow_config() -> None:
    missing, stale = shadow_mask_problems(
        parse_config({"git": {"worktree_mirror": False}}),
        WS,
        [],
        [mask_mount(SOURCE, "/workspace/.env")],
    )
    assert missing == []
    assert stale == ["/workspace/.env"]


def test_shadow_mask_problems_ignores_unrelated_binds() -> None:
    mounts = [
        ("/ws", "/workspace", False),
        (SOURCE, "/workspace/.env:ro", True),
        ("/other", "/workspace/other", False),
    ]
    config = parse_config(shadow_config())
    assert shadow_mask_problems(config, WS, MASKS, mounts) == ([], [])
    assert shadow_mask_problems(
        parse_config({"git": {"worktree_mirror": False}}),
        WS,
        [],
        [("/ws", "/workspace", False)],
    ) == ([], [])


def test_shadow_mask_problems_requires_mask_for_dropped_sandbox_share() -> None:
    """A sandbox share that the config dropped still exposes the file."""
    mounts = [
        ("/ws", "/workspace", False),
        # Old sandbox still carries the mirror the config turned off.
        ("/ws", "/ws", False),
        mask_mount(SOURCE, "/workspace/.env"),
    ]
    missing, _stale = shadow_mask_problems(
        parse_config(shadow_config()), WS, MASKS, mounts
    )
    assert missing == ["/ws/.env"]


def test_shadow_mask_problems_accepts_mask_covering_dropped_share() -> None:
    mounts = [
        ("/ws", "/workspace", False),
        ("/ws", "/ws", False),
        mask_mount(SOURCE, "/workspace/.env"),
        mask_mount(SOURCE, "/ws/.env"),
    ]
    assert shadow_mask_problems(parse_config(shadow_config()), WS, MASKS, mounts) == (
        [],
        [],
    )


def test_shadow_mask_problems_rejects_direct_file_bind_of_masked_file() -> None:
    """A sandbox that binds the shadowed host file itself is a conflict."""
    mounts = [
        ("/ws", "/workspace", False),
        ("/ws/.env", "/alias", False),
        mask_mount(SOURCE, "/workspace/.env"),
    ]
    with pytest.raises(ConfigurationError, match="binds the shadowed file"):
        shadow_mask_problems(parse_config(shadow_config()), WS, MASKS, mounts)


def test_shadow_mask_problems_maps_symlinked_sandbox_share_root(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "real"
    workspace.mkdir()
    (workspace / ".env").write_text("SECRET=1", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(workspace)
    mounts = [
        (str(workspace), "/workspace", False),
        (str(link), "/extra", False),
        mask_mount(SOURCE, "/workspace/.env"),
    ]
    missing, _stale = shadow_mask_problems(
        parse_config(shadow_config()), workspace, MASKS, mounts
    )
    assert missing == ["/extra/.env"]


def test_shadow_mask_problems_rejects_source_inside_sandbox_share() -> None:
    share = str(Path(SOURCE).parents[2])
    mounts = [
        ("/ws", "/workspace", False),
        (share, "/state", False),
        mask_mount(SOURCE, "/workspace/.env"),
    ]
    with pytest.raises(ConfigurationError, match="source file"):
        shadow_mask_problems(parse_config(shadow_config()), WS, MASKS, mounts)


# --- Launch-path enforcement --------------------------------------------------


class FakeInspectInvoker:
    """Invoker double returning a canned inspect document."""

    def __init__(self, inspect_json: str) -> None:
        self.inspect_json = inspect_json

    def run(self, args, **kwargs):
        assert args == build_inspect_args("agents-x")
        from types import SimpleNamespace

        return SimpleNamespace(returncode=0, stdout=self.inspect_json, stderr="")


def invoker_with_masks(
    host: str, guest: str, readonly: bool = True
) -> FakeInspectInvoker:
    """Invoker double whose sandbox has one mask-shaped bind mount.

    The document carries the mount in both the saved ``config`` and the
    live ``active_config``, because the verifier reads the latter for a
    running sandbox.
    """
    option = '"options": {"readonly": true}' if readonly else '"options": {}'
    mount = f'{{"type": "Bind", "host": "{host}", "guest": "{guest}", {option}}}'
    workspace_mount = '{"type": "Bind", "host": "/ws", "guest": "/workspace"}'
    document = (
        f'{{"config": {{"mounts": [{workspace_mount}, {mount}]}}, '
        f'"active_config": {{"mounts": [{workspace_mount}, {mount}]}}}}'
    )
    return FakeInspectInvoker(document)


def test_ensure_shadow_masks_passes_when_mask_is_mounted(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    invoker = cast(
        MsbInvoker, invoker_with_masks(SOURCE, "/workspace/.env", readonly=True)
    )
    _ensure_shadow_masks(
        invoker,
        _gateway(invoker),
        parse_config(shadow_config()),
        "agents-x",
        tmp_path,
        running=True,
    )


def test_ensure_shadow_masks_fails_when_mask_is_missing(tmp_path: Path) -> None:
    import typer

    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    invoker = cast(MsbInvoker, invoker_with_masks("/ws", "/workspace"))
    with pytest.raises(typer.Exit):
        _ensure_shadow_masks(
            invoker,
            _gateway(invoker),
            parse_config(shadow_config()),
            "agents-x",
            tmp_path,
            running=True,
        )


def test_verify_shadow_masks_raises_configuration_error(tmp_path: Path) -> None:
    """The proxy shell path relies on the typed error, not on typer.Exit."""
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    invoker = cast(MsbInvoker, invoker_with_masks("/ws", "/workspace"))
    with pytest.raises(ConfigurationError, match="does not shadow"):
        _verify_shadow_masks(
            invoker,
            _gateway(invoker),
            parse_config(shadow_config()),
            "agents-x",
            tmp_path,
            running=True,
        )


def test_verify_shadow_masks_reads_active_mounts_when_running(
    tmp_path: Path,
) -> None:
    """A writable saved mask and a read-only active mask pass while running."""
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    document = INSPECT_ACTIVE_DIFFERS % (
        SOURCE,
        "/workspace/.env",
        SOURCE,
        "/workspace/.env",
    )
    invoker = cast(MsbInvoker, FakeInspectInvoker(document))
    _verify_shadow_masks(
        invoker,
        _gateway(invoker),
        parse_config(shadow_config()),
        "agents-x",
        tmp_path,
        running=True,
    )
    # The same document fails for a stopped sandbox: the saved mount is
    # writable, so it is not a mask.
    with pytest.raises(ConfigurationError, match="does not shadow"):
        _verify_shadow_masks(
            invoker,
            _gateway(invoker),
            parse_config(shadow_config()),
            "agents-x",
            tmp_path,
            running=False,
        )


def test_verify_shadow_masks_fails_when_inspect_is_unreadable_and_masking_requested(
    tmp_path: Path,
) -> None:
    class BrokenInvoker:
        def run(self, args, **kwargs):
            raise ConfigurationError("bad inspect output")

    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="cannot verify the shadow masks"):
        _verify_shadow_masks(
            cast(MsbInvoker, BrokenInvoker()),
            _gateway(cast(MsbInvoker, BrokenInvoker())),
            parse_config(shadow_config()),
            "agents-x",
            tmp_path,
            running=True,
        )


def test_verify_shadow_masks_skips_inspect_errors_without_shadow_config(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenInvoker:
        def run(self, args, **kwargs):
            raise ConfigurationError("bad inspect output")

    with caplog.at_level(logging.DEBUG, logger="agent_circus.cli"):
        _verify_shadow_masks(
            cast(MsbInvoker, BrokenInvoker()),
            _gateway(cast(MsbInvoker, BrokenInvoker())),
            parse_config({"git": {"worktree_mirror": False}}),
            "agents-x",
            tmp_path,
            running=True,
        )
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_verify_shadow_masks_warns_on_stale_mask(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    invoker = cast(
        MsbInvoker, invoker_with_masks(SOURCE, "/workspace/.old", readonly=True)
    )
    with caplog.at_level(logging.WARNING, logger="agent_circus.cli"):
        _verify_shadow_masks(
            invoker,
            _gateway(invoker),
            parse_config({"git": {"worktree_mirror": False}}),
            "agents-x",
            tmp_path,
            running=True,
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
