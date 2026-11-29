"""Tests for the agent-circus ps command and sandbox list parsing."""

import json
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

import agent_circus.cli as cli_module
from agent_circus.cli import app
from agent_circus.config import sandbox_name_for_workspace
from agent_circus.exceptions import ConfigurationError
from agent_circus.ps import ProjectStatus, format_created, human_duration
from agent_circus.sandbox import parse_sandbox_list_output

runner = CliRunner()


def inspect_output(tmp_path: Path, **network: object) -> str:
    """Build an inspect payload with the workspace project-root mount.

    :param tmp_path: Workspace directory the mount records.
    :param network: Extra keys below ``config.network`` (e.g. ``ports``).
    :returns: JSON document in msb's inspect shape.
    """
    config: dict = {
        "spec": {
            "mounts": [{"type": "Bind", "host": str(tmp_path), "guest": "/workspace"}]
        }
    }
    if network:
        config["network"] = network
    return json.dumps({"config": config})


def test_parse_empty_list():
    assert parse_sandbox_list_output("[]") == []


def test_parse_entries_with_status_and_extras():
    output = json.dumps(
        [
            {
                "name": "agents-demo",
                "status": "Running",
                "id": "abc123",
                "created_at": 1730000000,
                "updated_at": 1730000100,
                "unknown_future_field": 1,
            },
            {"name": "agents-other", "state": "Stopped"},
        ]
    )
    sandboxes = parse_sandbox_list_output(output)
    assert len(sandboxes) == 2
    assert sandboxes[0].name == "agents-demo"
    assert sandboxes[0].status == "Running"
    assert sandboxes[0].id == "abc123"
    assert sandboxes[0].created_at == 1730000000
    assert sandboxes[0].raw["unknown_future_field"] == 1
    # 'state' is accepted as a status fallback.
    assert sandboxes[1].status == "Stopped"


def test_parse_paginated_envelope():
    output = json.dumps({"sandboxes": [{"name": "agents-x"}], "next_cursor": None})
    sandboxes = parse_sandbox_list_output(output)
    assert [s.name for s in sandboxes] == ["agents-x"]


def test_parse_rfc3339_created_at():
    """Current msb emits created_at as an RFC 3339 string, not epoch."""
    output = json.dumps(
        [
            {
                "name": "agents-demo",
                "status": "Running",
                "created_at": "2026-11-06T23:41:00+00:00",
            }
        ]
    )
    sandboxes = parse_sandbox_list_output(output)
    assert sandboxes[0].created_at == pytest.approx(1794008460.0)


def test_parse_rfc3339_created_at_with_z_suffix_and_naive():
    output = json.dumps(
        [
            {"name": "a", "created_at": "2026-11-06T23:41:00Z"},
            {"name": "b", "created_at": "2026-11-06T23:41:00"},
        ]
    )
    sandboxes = parse_sandbox_list_output(output)
    assert sandboxes[0].created_at == sandboxes[1].created_at
    assert sandboxes[0].created_at == pytest.approx(1794008460.0)


def test_parse_unparseable_timestamp_yields_none():
    output = json.dumps([{"name": "a", "created_at": "yesterday"}])
    sandboxes = parse_sandbox_list_output(output)
    assert sandboxes[0].created_at is None


@pytest.mark.parametrize(
    "output",
    [
        "not json",
        '{"unexpected": "object"}',
        '[{"no_name": true}]',
        "[42]",
    ],
)
def test_parse_rejects_malformed_output(output):
    with pytest.raises(ConfigurationError):
        parse_sandbox_list_output(output)


def test_ps_reports_workspace_project(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps(
        [
            {"name": "agents-other-project", "status": "Running"},
            {"name": name, "status": "Running", "id": "deadbeef"},
        ]
    )
    fake_msb["inspect_stdout"] = inspect_output(tmp_path)
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    # docker compose ps-style table with a header row; the public
    # project name is the identity column.
    assert result.output.startswith("PROJECT")
    assert name.removeprefix("agents-") in result.output
    assert "Running" in result.output
    # The table has no ID column; the ID stays in the JSON output.
    assert "deadbeef" not in result.output
    assert "agents-other-project" not in result.output


def test_ps_reports_conflict_of_same_named_project(tmp_path, fake_msb):
    """A same-named sandbox from another workspace is an error, not a row."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_stdout"] = inspect_output(Path("/elsewhere/learning"))
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "belongs to workspace" in result.output
    assert "/elsewhere/learning" in result.output


def test_ps_reports_invalid_project_root_mount(tmp_path, fake_msb):
    """A same-named sandbox without a project-root mount fails closed."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_stdout"] = json.dumps(
        {
            "config": {
                "spec": {"mounts": [{"type": "Bind", "host": "/x", "guest": "/data"}]}
            }
        }
    )
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "not a valid agent-circus project" in result.output


def test_ps_all_flag_lists_valid_projects_only(tmp_path, fake_msb):
    fake_msb["stdout"] = json.dumps(
        [
            {"name": "agents-agent-circus", "status": "Running"},
            {"name": "scratch", "status": "Stopped"},
            {"name": "database-test", "status": "Stopped"},
            {"name": "agents-", "status": "Stopped"},
        ]
    )
    # agents-agent-circus classifies as a project; agents- has an
    # invalid name and is never inspected.
    fake_msb["inspect_stdout"] = inspect_output(Path("/somewhere/demo"))
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--all"])
    assert result.exit_code == 0
    assert "agent-circus" in result.output
    assert "scratch" not in result.output
    assert "database-test" not in result.output


def test_ps_all_hides_prefixed_vm_without_project_root_mount(tmp_path, fake_msb):
    fake_msb["stdout"] = json.dumps(
        [
            {"name": "agents-test", "status": "Stopped"},
            {"name": "agents-good", "status": "Running"},
        ]
    )
    fake_msb["inspect_outputs"] = {
        "agents-test": json.dumps(
            {
                "config": {
                    "spec": {
                        "mounts": [{"type": "Bind", "host": "/x", "guest": "/data"}]
                    }
                }
            }
        ),
        "agents-good": inspect_output(Path("/somewhere/good")),
    }
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--all"])
    assert result.exit_code == 0
    assert "good" in result.output
    assert "agents-test" not in result.output
    # Only prefixed candidates were inspected (one per sandbox).
    inspected = [args[1] for args in fake_msb["invocations"] if args[0] == "inspect"]
    assert inspected == ["agents-test", "agents-good"]


def test_ps_all_warns_and_excludes_on_inspection_failure(tmp_path, fake_msb):
    """Inspection failure never turns an unknown VM into a project."""
    fake_msb["stdout"] = json.dumps([{"name": "agents-broken", "status": "Stopped"}])
    fake_msb["inspect_stdout"] = "not json"
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--all"])
    assert result.exit_code == 0
    # Fail closed: a warning names the failed inspection and the table
    # keeps only the header row.
    assert "Warning: excluding sandbox agents-broken" in result.output
    assert result.output.rstrip().endswith("PROJECT  CREATED  STATUS  PORTS")


def test_ps_running_filter_passes_flag(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["ps", "--workspace", str(tmp_path), "--all", "--running"]
    )
    assert result.exit_code == 0
    assert fake_msb["args"][:2] == ["list", "--running"]


def test_ps_json_format_is_parseable(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps(
        [
            {
                "name": name,
                "status": "Running",
                "id": "deadbeef",
                "created_at": 1730000000,
                "updated_at": 1730000100,
            }
        ]
    )
    fake_msb["inspect_stdout"] = inspect_output(tmp_path)
    result = runner.invoke(
        app, ["ps", "--workspace", str(tmp_path), "--format", "json"]
    )
    assert result.exit_code == 0
    entries = json.loads(result.output)
    assert entries == [
        {
            "project": name.removeprefix("agents-"),
            "sandbox_name": name,
            "workspace": str(tmp_path),
            "status": "Running",
            "id": "deadbeef",
            "created_at": 1730000000,
            "updated_at": 1730000100,
            "ports": [],
        }
    ]


def test_ps_json_distinguishes_public_and_internal_names(tmp_path, fake_msb):
    config = tmp_path / ".agent-circus"
    config.mkdir()
    (config / "config.toml").write_bytes(b'[project]\nname = "personal-learning"\n')
    fake_msb["stdout"] = json.dumps(
        [{"name": "agents-personal-learning", "status": "Running"}]
    )
    fake_msb["inspect_stdout"] = inspect_output(tmp_path)
    result = runner.invoke(
        app, ["ps", "--workspace", str(tmp_path), "--format", "json"]
    )
    assert result.exit_code == 0
    entry = json.loads(result.output)[0]
    assert entry["project"] == "personal-learning"
    assert entry["sandbox_name"] == "agents-personal-learning"


def test_ps_json_format_is_silent_without_project(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["ps", "--workspace", str(tmp_path), "--format", "json"]
    )
    assert result.exit_code == 0
    assert json.loads(result.output) == []


def test_format_port_entry_matches_podman_style():
    from agent_circus.ps import format_port_entry

    assert (
        format_port_entry("127.0.0.1", 8000, 8000, "tcp") == "127.0.0.1:8000->8000/tcp"
    )
    assert format_port_entry("0.0.0.0", 5353, 53, "udp") == "0.0.0.0:5353->53/udp"


def make_status(**overrides: object) -> ProjectStatus:
    """Build a ProjectStatus with test defaults.

    :param overrides: Field values replacing the defaults.
    :returns: The project status.
    """
    fields: dict = {
        "project_name": "demo",
        "sandbox_name": "agents-demo",
        "workspace": Path("/work/demo"),
        "status": "Running",
        "ports": (
            ("127.0.0.1", 8000, 8000, "tcp"),
            ("0.0.0.0", 5353, 53, "udp"),
        ),
    }
    fields.update(overrides)
    return ProjectStatus(**fields)


def test_format_project_table_hides_router_port():
    """The internal router forward (guest 7780/tcp) stays out of the table."""
    from agent_circus.ps import format_project_table

    table = format_project_table(
        [
            make_status(
                ports=(
                    ("127.0.0.1", 40177, 7780, "tcp"),
                    ("127.0.0.1", 8000, 8000, "tcp"),
                )
            )
        ],
        now=100,
    )
    assert "127.0.0.1:8000->8000/tcp" in table
    assert "7780" not in table


def test_format_project_json_marks_router_port_internal():
    """JSON keeps the router forward and marks it internal."""
    from agent_circus.ps import format_project_json

    entries = json.loads(
        format_project_json(
            [
                make_status(
                    ports=(
                        ("127.0.0.1", 40177, 7780, "tcp"),
                        ("127.0.0.1", 8000, 8000, "tcp"),
                    )
                )
            ]
        )
    )
    ports = {p["guest_port"]: p for p in entries[0]["ports"]}
    assert ports[7780]["internal"] is True
    assert ports[8000]["internal"] is False


def test_format_project_table_has_no_id_column():
    from agent_circus.ps import format_project_table

    header = format_project_table([make_status()], now=100).splitlines()[0]
    assert header.split() == ["PROJECT", "CREATED", "STATUS", "PORTS"]


def test_format_project_table_shows_udp_forward_to_router_port():
    """Only the TCP forward to guest 7780 is internal; a UDP one is a user port."""
    from agent_circus.ps import format_project_table

    table = format_project_table(
        [make_status(ports=(("127.0.0.1", 7780, 7780, "udp"),))], now=100
    )
    assert "127.0.0.1:7780->7780/udp" in table


def test_format_project_json_marks_udp_router_port_not_internal():
    from agent_circus.ps import format_project_json

    entries = json.loads(
        format_project_json([make_status(ports=(("127.0.0.1", 7780, 7780, "udp"),))])
    )
    assert entries[0]["ports"][0]["internal"] is False


def test_format_project_table_renders_ports_podman_style():
    from agent_circus.ps import format_project_table

    table = format_project_table(
        [make_status(), make_status(project_name="bare", ports=(), status="Stopped")],
        now=100,
    )
    lines = table.splitlines()
    assert lines[0].split() == ["PROJECT", "CREATED", "STATUS", "PORTS"]
    # Multiple ports are comma-joined; the project without ports keeps
    # an empty cell (podman parity, not the '-' placeholder).
    assert "127.0.0.1:8000->8000/tcp, 0.0.0.0:5353->53/udp" in lines[1]
    assert lines[2].rstrip().endswith("Stopped")


def test_ps_table_shows_ports_column(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_stdout"] = inspect_output(
        tmp_path,
        ports=[
            {
                "guest_port": 8000,
                "host_bind": "127.0.0.1",
                "host_port": 8000,
                "protocol": "tcp",
            },
            {
                "guest_port": 53,
                "host_bind": "0.0.0.0",
                "host_port": 5353,
                "protocol": "udp",
            },
        ],
    )
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "127.0.0.1:8000->8000/tcp, 0.0.0.0:5353->53/udp" in result.output


def test_ps_inspects_ports_in_msb_order(tmp_path, fake_msb):
    """Ports keep msb's inspect order (duplicates preserved)."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_stdout"] = inspect_output(
        tmp_path,
        ports=[
            {
                "guest_port": 9000,
                "host_bind": "127.0.0.1",
                "host_port": 9000,
                "protocol": "tcp",
            },
            {
                "guest_port": 8000,
                "host_bind": "127.0.0.1",
                "host_port": 8000,
                "protocol": "tcp",
            },
        ],
    )
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    ports_cell = result.output.splitlines()[1].split("  ")[-1]
    assert ports_cell == "127.0.0.1:9000->9000/tcp, 127.0.0.1:8000->8000/tcp"


def test_ps_inspect_failure_fails_closed(tmp_path, fake_msb):
    """Ownership cannot be verified without inspect output: error, not a row."""
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_stdout"] = "not json"
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "Cannot verify" in result.output


def test_ps_json_includes_typed_ports(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_stdout"] = inspect_output(
        tmp_path,
        ports=[
            {
                "guest_port": 53,
                "host_bind": "0.0.0.0",
                "host_port": 5353,
                "protocol": "udp",
            }
        ],
    )
    result = runner.invoke(
        app, ["ps", "--workspace", str(tmp_path), "--format", "json"]
    )
    assert result.exit_code == 0
    entries = json.loads(result.output)
    assert entries[0]["ports"] == [
        {
            "host": "0.0.0.0",
            "host_port": 5353,
            "guest_port": 53,
            "protocol": "udp",
            "internal": False,
        }
    ]


def test_ps_quiet_inspects_existing_sandbox_for_ownership(tmp_path, fake_msb):
    name = sandbox_name_for_workspace(tmp_path)
    fake_msb["stdout"] = json.dumps([{"name": name, "status": "Running"}])
    fake_msb["inspect_stdout"] = inspect_output(tmp_path)
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--quiet"])
    assert result.exit_code == 0
    assert [args[0] for args in fake_msb["invocations"]] == ["list", "inspect"]


def test_ps_without_existing_sandbox_makes_no_inspect_calls(tmp_path, fake_msb):
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--quiet"])
    assert result.exit_code == 0
    assert [args[0] for args in fake_msb["invocations"]] == ["list"]


def test_ps_all_makes_one_inspect_per_candidate(tmp_path, fake_msb):
    fake_msb["stdout"] = json.dumps(
        [
            {"name": "agents-a", "status": "Running"},
            {"name": "agents-b", "status": "Stopped"},
        ]
    )
    fake_msb["inspect_stdout"] = inspect_output(Path("/somewhere/x"))
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--all"])
    assert result.exit_code == 0
    inspected = [args[1] for args in fake_msb["invocations"] if args[0] == "inspect"]
    assert inspected == ["agents-a", "agents-b"]


def test_ps_json_format_rejects_unknown_format(tmp_path, fake_msb):
    result = runner.invoke(
        app, ["ps", "--workspace", str(tmp_path), "--format", "yaml"]
    )
    assert result.exit_code == 1
    assert "yaml" in result.output


def test_ps_quiet_prints_project_names_only(tmp_path, fake_msb):
    fake_msb["stdout"] = json.dumps(
        [
            {"name": "agents-demo", "status": "Running"},
            {"name": "scratch", "status": "Stopped"},
        ]
    )
    fake_msb["inspect_stdout"] = inspect_output(Path("/somewhere/demo"))
    result = runner.invoke(
        app, ["ps", "--workspace", str(tmp_path), "--all", "--quiet"]
    )
    assert result.exit_code == 0
    # Quiet output feeds `rm -f` without name translation: exact project
    # names, no internal sandbox names, no foreign VMs.
    assert result.output.splitlines() == ["demo"]


def test_ps_quiet_is_silent_without_project(tmp_path, fake_msb):
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--quiet"])
    assert result.exit_code == 0
    assert result.output == ""


def test_ps_empty_workspace_shows_header_only(tmp_path, fake_msb):
    """Empty selection mirrors docker compose ps: header row, no rows."""
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert result.output.startswith("PROJECT")
    assert result.output.strip() == "PROJECT  CREATED  STATUS  PORTS"


def test_ps_all_empty_shows_header_only(tmp_path, fake_msb):
    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path), "--all"])
    assert result.exit_code == 0
    assert result.output.strip() == "PROJECT  CREATED  STATUS  PORTS"


def test_human_duration_wording_matches_docker():
    assert human_duration(0) == "0 seconds"
    assert human_duration(1) == "1 second"
    assert human_duration(42) == "42 seconds"
    assert human_duration(60) == "About a minute"
    assert human_duration(120) == "2 minutes"
    assert human_duration(3600) == "About an hour"
    assert human_duration(7200) == "2 hours"
    assert human_duration(24 * 3600) == "24 hours"  # docker switches to days at 48h
    assert human_duration(3 * 86400) == "3 days"
    assert human_duration(20 * 86400) == "2 weeks"
    assert human_duration(70 * 86400) == "2 months"
    assert human_duration(800 * 86400) == "2 years"


def test_format_created_uses_relative_age_or_placeholder():
    now = time.time()
    assert format_created(None, now=now) == "-"
    assert format_created(now - 120, now=now) == "2 minutes ago"


def test_format_project_table_is_column_aligned():
    from agent_circus.ps import format_project_table

    table = format_project_table(
        [
            make_status(project_name="a", ports=()),
            make_status(
                project_name="much-longer-name",
                id="deadbeefdeadbeef",
                created_at=100,
            ),
        ],
        now=160,
    )
    lines = table.splitlines()
    assert lines[0].split() == ["PROJECT", "CREATED", "STATUS", "PORTS"]
    # Columns align across rows; the ID is not shown in the table.
    assert lines[1].split() == ["a", "-", "Running"]
    assert "deadbeef" not in table


def test_ps_fails_on_msb_error(tmp_path, monkeypatch):
    from agent_circus.exceptions import MsbCommandError

    class FailingInvoker:
        def __init__(self, binary: Path) -> None: ...

        def run(self, args, **kwargs):
            raise MsbCommandError("boom", returncode=1, stderr="boom")

    monkeypatch.setattr(cli_module, "resolve_msb_binary", lambda b: Path("/fake"))
    monkeypatch.setattr(cli_module, "check_version", lambda binary: None)
    monkeypatch.setattr(cli_module, "MsbInvoker", FailingInvoker)

    result = runner.invoke(app, ["ps", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "boom" in result.output
