"""Tests for the ACP stream pump and the exec command."""

import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from conftest import CallsGateway
from fake_gateway import FakeGateway
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.config import sandbox_name_for_workspace
from agent_circus.envs import parse_env_assignments
from agent_circus.exceptions import ConfigurationError, MsbCommandError

runner = CliRunner()


def _stderr_stream_handlers() -> list[logging.StreamHandler]:
    """Return root logger StreamHandlers that are not FileHandlers."""
    return [
        handler
        for handler in logging.root.handlers
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
    ]


def _file_handlers() -> list[logging.FileHandler]:
    """Return root logger FileHandlers."""
    return [h for h in logging.root.handlers if isinstance(h, logging.FileHandler)]


@pytest.fixture(autouse=True)
def _clean_root_handlers():
    """Keep the root logger pristine around each test."""
    handlers = logging.root.handlers[:]
    level = logging.root.level
    logging.root.handlers.clear()
    yield
    logging.root.handlers[:] = handlers
    logging.root.setLevel(level)


class FakeInvoker:
    """Records invocations; scripted list/inspect output."""

    behavior: ClassVar[dict] = {}

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        self.behavior.setdefault("calls", []).append(args)
        if args[:2] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=self.behavior.get("inspect_rc", 0),
                stdout="",
                stderr="",
            )
        if args[0] == "inspect":
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("inspect_json", ""),
                stderr="",
            )
        if args[0] == "list":
            return SimpleNamespace(
                returncode=0,
                stdout=self.behavior.get("list_output", "[]"),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")


@pytest.fixture
def fake_msb(monkeypatch, tmp_path):
    """Patch the CLI invoker (no host subprocess, no ACP pump).

    The default ``inspect_json`` classifies as the workspace's own
    project, so listed existing sandboxes pass the ownership check.
    """
    FakeInvoker.behavior = {}
    FakeInvoker.behavior["inspect_rc"] = 0
    FakeInvoker.behavior["list_output"] = "[]"
    FakeInvoker.behavior["inspect_json"] = json.dumps(
        {
            "config": {
                "spec": {
                    "mounts": [
                        {
                            "type": "Bind",
                            "host": str(tmp_path),
                            "guest": "/workspace",
                        }
                    ]
                }
            }
        }
    )
    recorded: dict = {}

    class RecordingGateway(CallsGateway):
        """Record the attach/piped/ACP commands the exec path runs."""

        async def attach(self, name, command, **kwargs) -> int:
            recorded["interactive_argv"] = ["exec", "--tty", "--", *command]
            recorded["interactive_env"] = dict(kwargs.get("env") or {})
            recorded["gateway_workdir"] = kwargs.get("workdir")
            return recorded.get("interactive_rc", 0)

        async def exec_piped(self, name, command, **kwargs) -> int:
            recorded["interactive_argv"] = ["exec", "--", *command]
            recorded["interactive_env"] = dict(kwargs.get("env") or {})
            recorded["gateway_workdir"] = kwargs.get("workdir")
            return recorded.get("interactive_rc", 0)

        async def acp_stream(self, name, command, **kwargs) -> int:
            recorded["acp_argv"] = list(command)
            recorded["acp_kwargs"] = kwargs
            return recorded.get("acp_returncode", 0)

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "probe_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    monkeypatch.setattr(cli_module, "DOCKERD_PROBE_ATTEMPTS", 1)
    fake_gateway = RecordingGateway(
        FakeInvoker(Path("/fake")).run, FakeInvoker.behavior
    )
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: fake_gateway)
    return recorded


def echo_agent() -> list[str]:
    """Agent script that echoes stdin to stdout byte-for-byte."""
    return [
        sys.executable,
        "-c",
        (
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); "
            "sys.stdout.buffer.flush()"
        ),
    ]


def test_parse_env_assignments():
    assert parse_env_assignments(["A=1", "B=x=y"]) == {"A": "1", "B": "x=y"}
    with pytest.raises(ConfigurationError, match="expected KEY=VALUE"):
        parse_env_assignments(["NOEQUALS"])
    with pytest.raises(ConfigurationError, match="key must not be empty"):
        parse_env_assignments(["=value"])


def test_exec_warns_when_harness_folder_is_missing(tmp_path, fake_msb, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # no ~/.claude in the fake home
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "claude"])
    assert result.exit_code == 0
    # The warning goes through logging (stderr), not typer.echo, so ACP
    # mode never writes it to stdout; CliRunner captures stderr too.
    assert "Host config directory" in result.output
    assert ".claude" in result.output
    assert "claude-code" in result.output


def test_exec_defaults_to_configured_agent_command(tmp_path, fake_msb):
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    argv = fake_msb["interactive_argv"]
    assert argv[0] == "exec"
    assert argv[-1] == "pi"


def test_exec_uses_host_path_workdir_with_mirror(tmp_path, fake_msb):
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b"[git]\nworktree_mirror = true\n")
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert fake_msb["gateway_workdir"] == str(tmp_path)


def test_exec_acp_uses_stream_quiet_without_tty(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(
        app,
        ["exec", "--workspace", str(tmp_path), "--acp", "--", "opencode", "acp"],
    )
    assert result.exit_code == 0
    # The ACP session goes through the gateway stream; the command list
    # carries the agent command, not the msb transport flags.
    argv = fake_msb["acp_argv"]
    assert name not in argv
    assert argv == ["opencode", "acp"]


def test_exec_acp_trace_connects_stream_observer(tmp_path, fake_msb, monkeypatch):
    class FakeTrace:
        directory = tmp_path / ".agent-circus" / "traces" / "trace-id"

        def record_stream(self, direction, data):
            pass

        def start_collectors(self, binary, name):
            pass

        def finish(self, returncode):
            fake_msb["trace_returncode"] = returncode

    trace = FakeTrace()
    created: dict = {}
    collectors: list[tuple[str, str]] = []

    def create_trace(**kwargs):
        created.update(kwargs)
        return trace

    def start_collectors(binary, name):
        collectors.append((str(binary), name))

    trace.start_collectors = start_collectors
    created["collectors"] = collectors

    monkeypatch.setattr(cli_module.TraceSession, "create", create_trace)
    result = runner.invoke(
        app,
        [
            "exec",
            "--workspace",
            str(tmp_path),
            "--acp",
            "--trace",
            "--trace-dir",
            "diagnostics",
            "--",
            "pi-acp",
        ],
    )

    assert result.exit_code == 0
    assert created["root"] == tmp_path / "diagnostics"
    assert created["tracing"].enabled is True
    assert fake_msb["acp_kwargs"]["observer"] == trace.record_stream
    # The collectors started before the session ran.
    assert created["collectors"]
    assert fake_msb["trace_returncode"] == 0


def test_exec_passes_env_and_overrides(tmp_path, fake_msb):
    result = runner.invoke(
        app,
        [
            "exec",
            "--workspace",
            str(tmp_path),
            "-e",
            "OPENAI_API_KEY=sk-test",
            "-e",
            "EXTRA=1",
            "--",
            "pi",
        ],
    )
    assert result.exit_code == 0
    env = fake_msb["interactive_env"]
    assert env.get("OPENAI_API_KEY") == "sk-test"
    assert env.get("EXTRA") == "1"


def test_exec_fails_fast_on_missing_required_passthrough(tmp_path, fake_msb):
    from agent_circus.config import CONFIG_DIR_NAME, CONFIG_FILE_NAME

    (tmp_path / CONFIG_DIR_NAME).mkdir()
    (tmp_path / CONFIG_DIR_NAME / CONFIG_FILE_NAME).write_bytes(
        b'env_passthrough = ["MISSING_KEY"]\n'
    )
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "pi"])
    assert result.exit_code == 1
    assert "MISSING_KEY" in result.output
    assert "calls" not in FakeInvoker.behavior or not [
        c for c in FakeInvoker.behavior["calls"] if c[0] == "exec"
    ]


def test_exec_rejects_malformed_env_assignment(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["exec", "--workspace", str(tmp_path), "-e", "MALFORMED", "--", "pi"]
    )
    assert result.exit_code == 1
    assert "expected KEY=VALUE" in result.output


def test_exec_boots_sandbox_when_not_running(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "pi"])
    assert result.exit_code == 0
    run_calls = [c for c in FakeInvoker.behavior["calls"] if c[0] == "run"]
    assert len(run_calls) == 1
    assert run_calls[0][run_calls[0].index("--name") + 1] == name


def _running_sandbox_list(behavior: dict, tmp_path) -> str:
    """Make the fake msb report the workspace sandbox as running."""
    name = sandbox_name_for_workspace(tmp_path)
    behavior["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    return name


def test_exec_sdk_backend_pipes_without_a_tty(tmp_path, fake_msb, monkeypatch):
    """Without a TTY the sdk exec runs as a piped stream, not attach.

    attach connects the host terminal to a guest PTY and waits for it;
    a script or a pipeline (no TTY on stdin or stdout) would hang.
    """
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    _running_sandbox_list(fake_msb, tmp_path)

    result = runner.invoke(
        app, ["exec", "--workspace", str(tmp_path), "--", "sh", "-c", "echo hi"]
    )

    assert result.exit_code == 0
    assert [c["command"] for c in gateway.exec_piped_calls] == [["sh", "-c", "echo hi"]]
    assert gateway.attach_calls == []


def test_exec_sdk_backend_attaches_with_a_tty(tmp_path, fake_msb, monkeypatch):
    """With a TTY on stdin and stdout the sdk exec runs attach (G13)."""
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    _running_sandbox_list(fake_msb, tmp_path)
    monkeypatch.setattr(cli_module, "_host_tty", lambda: True)

    result = runner.invoke(
        app, ["exec", "--workspace", str(tmp_path), "--", "sh", "-c", "echo hi"]
    )

    assert result.exit_code == 0
    assert [c["command"] for c in gateway.attach_calls] == [["sh", "-c", "echo hi"]]
    assert gateway.exec_piped_calls == []


@pytest.mark.parametrize(
    ("method", "options", "tty"),
    [
        ("exec_piped", [], False),
        ("attach", [], True),
        ("acp_stream", ["--acp"], False),
    ],
)
@pytest.mark.parametrize(
    ("sdk_text", "exit_code", "expected"),
    [
        (
            'exec failed: spawn "hermes": No such file or directory (os error 2)',
            127,
            "Error: cannot start 'hermes' in the sandbox",
        ),
        # The command ran, so the text about a file is not a missing command.
        ("exec session ended: No such file or directory", 1, "session ended"),
    ],
)
def test_exec_reports_msb_failure_without_traceback(
    tmp_path,
    fake_msb,
    monkeypatch,
    method,
    options,
    tty,
    sdk_text,
    exit_code,
    expected,
):
    gateway = FakeGateway()
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    monkeypatch.setattr(cli_module, "_host_tty", lambda: tty)
    _running_sandbox_list(fake_msb, tmp_path)

    async def fail(*args: object, **kwargs: object) -> int:
        raise MsbCommandError(
            f"msb exec failed: {sdk_text}", returncode=1, stderr=sdk_text
        )

    monkeypatch.setattr(gateway, method, fail)

    result = runner.invoke(
        app, ["exec", *options, "--workspace", str(tmp_path), "--", "hermes"]
    )

    # An error that escapes the command would be the MsbCommandError here.
    assert isinstance(result.exception, SystemExit)
    assert result.exit_code == exit_code
    assert expected in result.stderr
    assert result.stdout == ""


def test_build_write_trust_args_single_dir():
    from agent_circus.exec_ import build_write_trust_args

    args = build_write_trust_args("agents-proj", ["/workspace"])
    assert args[:3] == ["exec", "agents-proj", "--"]
    assert args[3:5] == ["sh", "-c"]
    script = args[5]
    assert 'mkdir -p "$HOME/.pi/agent"' in script
    assert 'cat > "$HOME/.pi/agent/trust.json"' in script
    assert "<<'AGENT_CIRCUS_EOF'" in script
    assert '{"/workspace": true}' in script


def test_build_write_trust_args_multiple_dirs_deduplicated():
    from agent_circus.exec_ import build_write_trust_args

    args = build_write_trust_args(
        "agents-proj", ["/workspace", "/workspaces/other", "/workspace"]
    )
    script = args[-1]
    assert '{"/workspace": true, "/workspaces/other": true}' in script


def test_build_write_trust_args_escapes_shell_metacharacters():
    from agent_circus.exec_ import build_write_trust_args

    args = build_write_trust_args("agents-proj", ["/tmp/a'b\"c $HOME dir"])
    script = args[-1]
    # The payload is embedded verbatim inside a quoted heredoc, so shell
    # metacharacters in the path need no escaping.
    assert '{"/tmp/a\'b\\"c $HOME dir": true}' in script


def test_build_write_trust_args_rejects_empty_dirs():
    from agent_circus.exec_ import build_write_trust_args

    with pytest.raises(ValueError, match="at least one directory"):
        build_write_trust_args("agents-proj", [])


def test_build_repair_codex_daemon_args_repairs_dangling_symlinks():
    from agent_circus.exec_ import build_repair_codex_daemon_args

    args = build_repair_codex_daemon_args("agents-proj")
    assert args[:3] == ["exec", "agents-proj", "--"]
    assert args[3:5] == ["sh", "-c"]
    script = args[5]

    # Simulate the guest state: an absolute, dangling daemon ``current``
    # symlink (host paths do not exist in the guest) and a stale absolute
    # control-socket symlink from another machine.
    with tempfile.TemporaryDirectory() as home:
        daemon_dir = Path(home) / ".codex/packages/app-server-daemon"
        (daemon_dir / "releases/0.157.1-x86_64-unknown-linux-musl/bin").mkdir(
            parents=True
        )
        (daemon_dir / "releases/0.157.1-x86_64-unknown-linux-musl/bin/codex").touch()
        (daemon_dir / "current").symlink_to(
            "/home/node/.codex/packages/app-server-daemon/releases/"
            "0.157.1-x86_64-unknown-linux-musl"
        )
        control_dir = Path(home) / ".codex/app-server-control"
        control_dir.mkdir(parents=True)
        (control_dir / "app-server-control.sock").symlink_to(
            "/tmp/codex-daemon-1000/some-hash"
        )

        env = {**os.environ, "HOME": home}
        subprocess.run(
            ["sh", "-c", script],
            env=env,
            check=True,
            capture_output=True,
        )

        current = daemon_dir / "current"
        assert current.is_symlink()
        assert os.readlink(current) == ("releases/0.157.1-x86_64-unknown-linux-musl")
        assert (current / "bin/codex").exists()
        assert not (control_dir / "app-server-control.sock").is_symlink()


def test_build_repair_codex_daemon_args_leaves_live_installs_alone():
    from agent_circus.exec_ import build_repair_codex_daemon_args

    args = build_repair_codex_daemon_args("agents-proj")
    script = args[5]

    with tempfile.TemporaryDirectory() as home:
        daemon_dir = Path(home) / ".codex/packages/app-server-daemon"
        (daemon_dir / "releases/0.157.1-x86_64-unknown-linux-musl").mkdir(parents=True)
        # A working relative symlink and a resolvable absolute one must be
        # preserved; a live socket file must not be removed.
        relative = daemon_dir / "current"
        relative.symlink_to("releases/0.157.1-x86_64-unknown-linux-musl")
        (daemon_dir / "other").symlink_to(
            str(daemon_dir / "releases/0.157.1-x86_64-unknown-linux-musl")
        )
        control_dir = Path(home) / ".codex/app-server-control"
        control_dir.mkdir(parents=True)
        socket = control_dir / "app-server-control.sock"
        socket.touch()

        env = {**os.environ, "HOME": home}
        subprocess.run(
            ["sh", "-c", script],
            env=env,
            check=True,
            capture_output=True,
        )

        assert os.readlink(relative) == "releases/0.157.1-x86_64-unknown-linux-musl"
        assert (daemon_dir / "other").is_symlink()
        assert socket.exists()


def test_build_repair_codex_daemon_args_is_noop_without_codex_home():
    from agent_circus.exec_ import build_repair_codex_daemon_args

    args = build_repair_codex_daemon_args("agents-proj")
    script = args[5]

    with tempfile.TemporaryDirectory() as home:
        env = {**os.environ, "HOME": home}
        subprocess.run(
            ["sh", "-c", script],
            env=env,
            check=True,
            capture_output=True,
        )
        assert not (Path(home) / ".codex").exists()


def test_exec_acp_routes_logs_to_given_file_only(tmp_path, fake_msb):
    log_file = tmp_path / "acp.log"
    result = runner.invoke(
        app,
        [
            "--log-file",
            str(log_file),
            "exec",
            "--acp",
            "--workspace",
            str(tmp_path),
            "--",
            "pi-acp",
        ],
    )
    assert result.exit_code == 0
    assert [h.baseFilename for h in _file_handlers()] == [str(log_file)]
    assert _stderr_stream_handlers() == []


def test_exec_acp_without_log_file_uses_default_file(tmp_path, fake_msb, monkeypatch):
    # The CLI callback resolves [logging] defaults from the working
    # directory; isolate the test from any config around the repository.
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app, ["exec", "--acp", "--workspace", str(tmp_path), "--", "pi-acp"]
    )
    assert result.exit_code == 0
    file_handlers = _file_handlers()
    assert len(file_handlers) == 1
    assert Path(file_handlers[0].baseFilename) == cli_module.DEFAULT_ACP_LOG_FILE
    assert _stderr_stream_handlers() == []


def test_exec_without_acp_keeps_stderr_logging(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["exec", "--workspace", str(tmp_path), "--", "echo", "hi"]
    )
    assert result.exit_code == 0
    assert _stderr_stream_handlers()


def test_exec_acp_status_messages_go_to_log_file(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    FakeInvoker.behavior["list_output"] = json.dumps(
        [{"name": name, "status": "Running"}]
    )
    log_file = tmp_path / "acp.log"
    result = runner.invoke(
        app,
        [
            "--log-file",
            str(log_file),
            "exec",
            "--acp",
            "--workspace",
            str(tmp_path),
            "--",
            "pi-acp",
        ],
    )
    assert result.exit_code == 0
    for handler in _file_handlers():
        handler.flush()
    assert "reusing it" in log_file.read_text()


def test_exec_acp_config_warnings_go_to_log_file(tmp_path, fake_msb, monkeypatch):
    # Reproduces the reported failure mode: warnings about config keys
    # must not reach stderr in ACP mode (acp.el treats stderr as API
    # errors). They are logged, so request --log-file to observe the
    # message in the log file.
    from agent_circus.config import _WARNED_KEYS

    _WARNED_KEYS.clear()
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_bytes(b'runtime = "podman"\n')
    log_file = tmp_path / "acp.log"
    result = runner.invoke(
        app,
        [
            "--log-file",
            str(log_file),
            "--log-level",
            "debug",
            "exec",
            "--acp",
            "--workspace",
            str(tmp_path),
            "--",
            "pi-acp",
        ],
    )
    assert result.exit_code == 0
    for handler in _file_handlers():
        handler.flush()
    assert "Config key [runtime] is from agent-circus 1.x" in log_file.read_text()


# A fake msb that mimics the real binary's stdin behavior: every piped
# ``exec`` reads one chunk of host stdin (like the real run_piped /
# forward_stdin path) and forwards it to the guest command. Probe-style
# commands (``docker info``, the trust-write ``sh -c``) discard their stdin.
def test_exec_acp_survives_stdin_consuming_probes(tmp_path, monkeypatch, capsys):
    """The ACP stream must survive helper execs that read host stdin.

    Regression test: the pi trust write and the dockerd probe used to inherit
    the caller's stdin. Real msb always reads host stdin in its piped exec
    path, so those probes consumed the editor's initialize request before the
    ACP pump could forward it — the agent never responded and the session
    hung silently. On the SDK path the isolation is structural: the gateway
    probes run with a disconnected stdin (Stdin.null), and only the ACP
    stream reads the host stdin.
    """
    import io as _io

    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text('[msb]\nbinary = "/fake/msb"\n')
    FakeInvoker.behavior = {}

    payload = (
        b'{"jsonrpc":"2.0","method":"initialize","id":1,"params":'
        b'{"clientInfo":{"name":"agent-shell"},"protocolVersion":1}}\n'
    )
    host_stdin = _io.BytesIO(payload)
    captured: dict = {}

    class ProbeGateway(CallsGateway):
        async def exec(self, name, command, **kwargs):
            captured["probe_stdin_bytes"] = kwargs.get("stdin_bytes")
            return await super().exec(name, command, **kwargs)

        async def acp_stream(
            self, name, command, *, stdin=None, stdout=None, stderr=None, **kwargs
        ) -> int:
            # The pump forwards the host stdin to the guest and echoes the
            # reply; a probe that had consumed stdin would find it empty.
            captured["acp_stdin"] = stdin.read() if stdin is not None else b""
            if captured["acp_stdin"] and stdout is not None:
                stdout.write(captured["acp_stdin"])
                stdout.flush()
            return 0

    gateway = ProbeGateway(FakeInvoker(Path("/fake")).run, FakeInvoker.behavior)
    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "probe_version", lambda binary: "0.7.12")
    monkeypatch.setattr(cli_module, "MsbInvoker", FakeInvoker)
    monkeypatch.setattr(cli_module, "kvm_access_problem", lambda: None)
    from agent_circus.composite import PreparedImage

    monkeypatch.setattr(
        cli_module,
        "prepare_composite_image",
        lambda *a, **k: PreparedImage(
            tag="localhost/agent-circus:aaaaaaaaaaaa",
            base_tag=None,
            loaded=False,
            installed=(),
        ),
    )
    monkeypatch.setattr(cli_module, "create_gateway", lambda b: gateway)
    monkeypatch.setattr(cli_module.sys, "stdin", host_stdin)
    monkeypatch.setattr(
        cli_module.sys, "stdout", type("W", (), {"buffer": _io.BytesIO()})()
    )

    result = runner.invoke(
        app,
        ["exec", "--workspace", str(tmp_path), "--acp", "--", "cat"],
        input=payload,
    )
    assert result.exit_code == 0
    # The ACP stream saw the whole editor request: no probe consumed it.
    assert captured["acp_stdin"] == payload
    # The probes ran with an isolated stdin (no bytes piped in).
    assert captured["probe_stdin_bytes"] is None


def test_exec_with_ssh_overrides_passthrough_auth_sock(tmp_path, fake_msb, monkeypatch):
    """A host SSH_AUTH_SOCK matched by env_passthrough must not leak into the guest."""
    import socket as _socket
    import tempfile as _tempfile

    sock_dir = _tempfile.mkdtemp(prefix="msbc-sock-")
    sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    sock.bind(f"{sock_dir}/agent.sock")
    monkeypatch.setenv("XDG_RUNTIME_DIR", _tempfile.mkdtemp(prefix="msbc-rt-"))
    monkeypatch.setenv("SSH_AUTH_SOCK", f"{sock_dir}/agent.sock")
    try:
        config_dir = tmp_path / ".agent-circus"
        config_dir.mkdir()
        (config_dir / "config.toml").write_bytes(
            b'env_passthrough = ["SSH_*"]\n[ssh]\n'
        )
        result = runner.invoke(app, ["exec", "--workspace", str(tmp_path), "--", "pi"])
        assert result.exit_code == 0
        env = fake_msb["interactive_env"]
        assert env.get("SSH_AUTH_SOCK") == "/run/ssh-agent.sock"
    finally:
        sock.close()


def test_exec_with_ssh_explicit_env_assignment_wins(tmp_path, fake_msb, monkeypatch):
    import socket as _socket
    import tempfile as _tempfile

    sock_dir = _tempfile.mkdtemp(prefix="msbc-sock-")
    sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    sock.bind(f"{sock_dir}/agent.sock")
    monkeypatch.setenv("XDG_RUNTIME_DIR", _tempfile.mkdtemp(prefix="msbc-rt-"))
    monkeypatch.setenv("SSH_AUTH_SOCK", f"{sock_dir}/agent.sock")
    try:
        config_dir = tmp_path / ".agent-circus"
        config_dir.mkdir()
        (config_dir / "config.toml").write_bytes(
            b'env_passthrough = ["SSH_*"]\n[ssh]\n'
        )
        result = runner.invoke(
            app,
            [
                "exec",
                "--workspace",
                str(tmp_path),
                "-e",
                "SSH_AUTH_SOCK=/custom.sock",
                "--",
                "pi",
            ],
        )
        assert result.exit_code == 0
        env = fake_msb["interactive_env"]
        assert env.get("SSH_AUTH_SOCK") == "/custom.sock"
    finally:
        sock.close()
