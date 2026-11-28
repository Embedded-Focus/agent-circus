"""Unit tests for the doctor result model, formatters, and host checks."""

import socket
from pathlib import Path
from typing import cast

import pytest

import agent_circus.doctor as doctor_module
from agent_circus.config import AgentCircusConfig, parse_config
from agent_circus.doctor import (
    CHECK_ORDER,
    DoctorReport,
    DoctorResult,
    DoctorStatus,
    check_config_parse,
    check_config_paths,
    check_host_git,
    check_host_platform,
    check_msb_binary,
    check_msb_storage,
    check_msb_version,
    check_ports_forwarded,
    check_ports_proxy,
    check_workspace_skill_links,
    check_workspace_worktree,
    check_workspace_worktrees,
    collect_results,
    probe_proxy_port,
    sanitize_error,
    skill_link_inputs,
    skip_result,
)
from agent_circus.exceptions import AgentCircusError, MsbNotFoundError
from agent_circus.hostports import pick_free_port

PASS = DoctorStatus.PASS
WARN = DoctorStatus.WARN
FAIL = DoctorStatus.FAIL
SKIP = DoctorStatus.SKIP


def make_result(check_id: str, status: DoctorStatus) -> DoctorResult:
    """Build a minimal result for formatting tests."""
    return DoctorResult(check_id, status, f"{check_id} summary")


# --- Result model and report ------------------------------------------------


def test_doctor_report_ok_is_false_only_for_fail():
    report = DoctorReport(
        results=(
            make_result("a.pass", PASS),
            make_result("a.warn", WARN),
            make_result("a.skip", SKIP),
        )
    )
    assert report.ok is True
    assert DoctorReport(results=(make_result("a.fail", FAIL),)).ok is False


def test_doctor_report_summary_counts_every_status():
    report = DoctorReport(
        results=(
            make_result("a.p", PASS),
            make_result("b.p", PASS),
            make_result("c.w", WARN),
            make_result("d.f", FAIL),
            make_result("e.s", SKIP),
        )
    )
    assert report.summary == {"pass": 2, "warn": 1, "fail": 1, "skip": 1}


def test_report_to_json_has_versioned_schema():
    report = DoctorReport(
        results=(
            DoctorResult("config.parse", PASS, "Configuration is valid."),
            DoctorResult(
                "msb.storage",
                FAIL,
                "msb cannot read its sandbox storage.",
                detail="permission denied",
                remedy="Fix the permissions.",
            ),
        )
    )
    document: dict = report.to_json()
    assert document["schema_version"] == 1
    assert document["ok"] is False
    assert document["summary"] == {"pass": 1, "warn": 0, "fail": 1, "skip": 0}
    assert document["results"][0] == {
        "id": "config.parse",
        "status": "pass",
        "summary": "Configuration is valid.",
        "detail": None,
        "remedy": None,
    }
    assert document["results"][1]["detail"] == "permission denied"
    assert document["results"][1]["remedy"] == "Fix the permissions."


def test_report_to_json_preserves_result_order():
    report = DoctorReport(
        results=tuple(
            make_result(check_id, PASS)
            for check_id in ("msb.storage", "config.parse", "host.git")
        )
    )
    results = cast("list[dict]", report.to_json()["results"])
    assert [r["id"] for r in results] == [
        "msb.storage",
        "config.parse",
        "host.git",
    ]


def test_report_to_text_aligns_rows_and_counts():
    report = DoctorReport(
        results=(
            DoctorResult("config.parse", PASS, "Configuration is valid."),
            DoctorResult(
                "sandbox.mounts",
                WARN,
                "The sandbox uses an old mount layout.",
                remedy="Run agent-circus rm -f, then agent-circus up.",
            ),
            DoctorResult("sandbox.docker", SKIP, "Docker is not enabled."),
            DoctorResult("ports.forwarded", FAIL, "Host port 8080 is in use."),
        )
    )
    text = report.to_text()
    lines = text.splitlines()
    assert lines[0] == "Agent Circus Doctor"
    assert lines[1] == "PASS config.parse    Configuration is valid."
    assert lines[2] == "WARN sandbox.mounts  The sandbox uses an old mount layout."
    assert lines[3].endswith("Remedy: Run agent-circus rm -f, then agent-circus up.")
    # Remedy aligns under the summary column of its row.
    assert lines[3].index("Remedy:") == lines[2].index("The sandbox")
    assert lines[4] == "SKIP sandbox.docker  Docker is not enabled."
    assert lines[5] == "FAIL ports.forwarded Host port 8080 is in use."
    assert lines[6] == "1 passed, 1 warning, 1 failed, 1 skipped"


def test_report_to_text_omits_empty_count_segments():
    report = DoctorReport(results=(make_result("a.p", PASS),))
    assert report.to_text().splitlines()[-1] == "1 passed"


def test_report_to_text_indents_multiline_detail():
    report = DoctorReport(
        results=(
            DoctorResult(
                "msb.storage",
                FAIL,
                "msb cannot read its sandbox storage.",
                detail="line one\nline two",
            ),
        )
    )
    lines = report.to_text().splitlines()
    assert lines[2].endswith("Detail: line one")
    assert lines[3].endswith("line two")
    assert lines[3].index("line two") > lines[2].index("Detail:")


def test_check_ids_are_stable_and_not_derived_from_display_text():
    for check_id in CHECK_ORDER:
        assert check_id == check_id.lower()
        assert " " not in check_id


# --- Error sanitizing --------------------------------------------------------


def test_sanitize_error_flattens_and_truncates():
    error = AgentCircusError("line one\nline two\n" + "x" * 500)
    text = sanitize_error(error, limit=50)
    assert "\n" not in text
    assert len(text) <= 50
    assert text.endswith("…")


def test_sanitize_error_keeps_short_message():
    assert sanitize_error(AgentCircusError("boom")) == "boom"


# --- Individual checks -------------------------------------------------------


def test_check_host_platform_reports_context():
    result = check_host_platform()
    assert result.status is PASS
    assert result.check_id == "host.platform"
    assert "agent-circus" in result.summary


def test_check_host_git_passes_with_version():
    result = check_host_git(runner=lambda: "git version 2.47.0")
    assert result.status is PASS
    assert result.summary == "git version 2.47.0"


def test_check_host_git_warns_when_missing():
    result = check_host_git(runner=lambda: None)
    assert result.status is WARN
    assert result.remedy is not None


def test_check_config_parse_passes_and_fails():
    assert check_config_parse(AgentCircusConfig(), None).status is PASS
    failed = check_config_parse(None, "Invalid TOML in config.toml")
    assert failed.status is FAIL
    assert failed.detail == "Invalid TOML in config.toml"
    assert failed.remedy is not None
    assert "config.toml" in failed.remedy


def test_check_msb_binary_passes_with_verbose_path():
    result = check_msb_binary(Path("/usr/bin/msb"), None, verbose=True)
    assert result.status is PASS
    assert result.detail == "Resolved msb binary: /usr/bin/msb"


def test_check_msb_binary_hides_path_without_verbose():
    result = check_msb_binary(Path("/usr/bin/msb"), None, verbose=False)
    assert result.detail is None


def test_check_msb_binary_fails_with_remedy():
    result = check_msb_binary(None, "No msb binary found", verbose=False)
    assert result.status is FAIL
    assert result.remedy is not None
    assert "microsandbox" in result.remedy


def test_check_msb_version_fails_when_unreadable(tmp_path):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'nothing useful'\n")
    fake.chmod(0o755)
    result = check_msb_version(fake)
    assert result.status is FAIL


def test_check_msb_version_warns_on_drift(tmp_path, monkeypatch):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'msb 0.1.0'\n")
    fake.chmod(0o755)
    monkeypatch.setattr(
        doctor_module, "expected_msb_version", lambda: "9.9.9", raising=False
    )
    result = check_msb_version(fake)
    assert result.status is WARN
    assert "0.1.0" in result.summary and "9.9.9" in result.summary


def test_check_msb_version_passes_on_match(tmp_path, monkeypatch):
    fake = tmp_path / "msb"
    fake.write_text("#!/bin/sh\necho 'msb 1.2.3'\n")
    fake.chmod(0o755)
    monkeypatch.setattr(
        doctor_module, "expected_msb_version", lambda: "1.2.3", raising=False
    )
    result = check_msb_version(fake)
    assert result.status is PASS


def test_check_msb_storage_passes_after_successful_list():
    result = check_msb_storage([], None)
    assert result.status is PASS


def test_check_msb_storage_fails_with_list_error():
    result = check_msb_storage(None, "msb list failed: permission denied")
    assert result.status is FAIL
    assert result.detail is not None
    assert "permission denied" in result.detail
    assert result.remedy is not None


# --- Orchestration -----------------------------------------------------------


class FailingInvoker:
    """Invoker whose every command fails like a missing binary."""

    def __init__(self, binary: Path) -> None:
        self.binary = binary

    def run(self, args, **kwargs):
        raise AgentCircusError("msb list failed")


@pytest.fixture
def isolated_doctor(monkeypatch, tmp_path):
    """Isolate doctor from the host: fake msb, temp config home."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    return tmp_path


def test_collect_results_runs_host_checks_without_msb(isolated_doctor, monkeypatch):
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(isolated_doctor)
    results = collect_results(context)
    by_id = {r.check_id: r for r in results}
    assert [r.check_id for r in results] == list(CHECK_ORDER)
    assert by_id["host.platform"].status is PASS
    assert by_id["config.parse"].status is PASS
    assert by_id["msb.binary"].status is FAIL
    assert by_id["msb.version"].status is SKIP
    assert by_id["msb.storage"].status is SKIP
    assert DoctorReport(results=results).ok is False


def test_collect_results_survives_config_failure(
    isolated_doctor, monkeypatch, tmp_path
):
    bad = tmp_path / "badws"
    bad.mkdir()
    (bad / ".agent-circus").mkdir()
    (bad / ".agent-circus" / "config.toml").write_text("not [ valid toml")
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(bad)
    results = collect_results(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["config.parse"].status is FAIL
    assert by_id["msb.binary"].status is FAIL
    assert by_id["host.platform"].status is PASS


def test_collect_results_skips_storage_when_list_fails(isolated_doctor, monkeypatch):
    monkeypatch.setattr(
        doctor_module, "resolve_msb_binary", lambda _binary: Path("/fake")
    )
    monkeypatch.setattr(
        doctor_module,
        "MsbInvoker",
        FailingInvoker,
    )
    context = doctor_module.build_context(isolated_doctor)
    results = collect_results(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["msb.binary"].status is PASS
    assert by_id["msb.storage"].status is FAIL
    assert by_id["msb.version"].status is not SKIP


def test_skip_result_carries_reason():
    result = skip_result("msb.version", "Skipped: no msb binary.")
    assert result.status is SKIP
    assert result.summary == "Skipped: no msb binary."


def test_collect_results_order_is_stable(isolated_doctor):
    context = doctor_module.build_context(isolated_doctor)
    first = [r.check_id for r in collect_results(context)]
    second = [r.check_id for r in collect_results(context)]
    assert first == second


# --- Workspace and port checks (commit 2) ------------------------------------


def test_check_config_paths_passes_when_all_present(tmp_path):
    config = parse_config(
        {
            "msb": {"mounts": {".": "/workspace"}},
            "additional_dirs": [{"path": str(tmp_path / "extra"), "name": "extra"}],
        }
    )
    (tmp_path / "extra").mkdir()
    result = check_config_paths(config, tmp_path)
    assert result.status is PASS


def test_check_config_paths_fails_on_missing_mount_source(tmp_path):
    config = parse_config(
        {"msb": {"mounts": {".": "/workspace", str(tmp_path / "gone"): "/data"}}}
    )
    result = check_config_paths(config, tmp_path)
    assert result.status is FAIL
    assert result.detail is not None
    assert str(tmp_path / "gone") in result.detail


def test_check_config_paths_fails_on_non_directory_source(tmp_path):
    source = tmp_path / "file"
    source.write_text("x")
    config = parse_config(
        {"msb": {"mounts": {".": "/workspace", str(source): "/data"}}}
    )
    result = check_config_paths(config, tmp_path)
    assert result.status is FAIL
    assert "not a directory" in (result.detail or "")


def test_check_config_paths_warns_on_missing_agent_config_dir(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    config = parse_config({"msb": {"mounts": {".": "/workspace"}}})
    result = check_config_paths(config, tmp_path)
    assert result.status is WARN
    assert result.remedy is not None
    assert "rm -f" in result.remedy


def test_check_workspace_worktree_passes_in_main_checkout(tmp_path):
    (tmp_path / ".git").mkdir()
    assert check_workspace_worktree(tmp_path).status is PASS


def test_check_workspace_worktree_fails_in_linked_worktree(tmp_path):
    main = tmp_path / "main"
    main.mkdir()
    (main / ".git").mkdir()
    (main / ".git" / "worktrees").mkdir()
    link = tmp_path / "linked"
    link.mkdir()
    git_dir = tmp_path / "meta"
    git_dir.mkdir()
    (git_dir / "commondir").write_text(
        str((main / ".git").resolve()) + "\n", encoding="utf-8"
    )
    (link / ".git").write_text(f"gitdir: {git_dir}\n", encoding="utf-8")
    result = check_workspace_worktree(link)
    assert result.status is FAIL
    assert result.remedy is not None


def test_check_workspace_worktrees_warns_on_missing_worktree(tmp_path):
    (tmp_path / ".git" / "worktrees" / "gone").mkdir(parents=True)
    (tmp_path / ".git" / "worktrees" / "gone" / "gitdir").write_text(
        str(tmp_path / "nowhere" / ".git") + "\n", encoding="utf-8"
    )
    result = check_workspace_worktrees(tmp_path)
    assert result.status is WARN
    assert result.detail is not None
    assert "nowhere" in result.detail


def test_check_workspace_worktrees_passes_without_git(tmp_path):
    assert check_workspace_worktrees(tmp_path).status is PASS


def test_check_workspace_skill_links_warns_on_broken_link(tmp_path):
    skills = tmp_path / ".agents" / "skills"
    skills.mkdir(parents=True)
    (skills / "broken").symlink_to("missing-target")
    config = parse_config({"msb": {"mounts": {".": "/workspace"}}})
    result = check_workspace_skill_links(config, tmp_path)
    assert result.status is WARN
    assert result.detail is not None
    assert "broken" in result.detail


def test_check_workspace_skill_links_passes_without_links(tmp_path):
    config = parse_config({"msb": {"mounts": {".": "/workspace"}}})
    assert check_workspace_skill_links(config, tmp_path).status is PASS


def test_skill_link_inputs_match_mount_order(tmp_path):
    config = parse_config({"msb": {"mounts": {".": "/workspace"}}})
    skill_dirs, mounts = skill_link_inputs(config, tmp_path)
    assert (str(tmp_path), "/workspace") in mounts
    assert tmp_path / ".agents" / "skills" in skill_dirs


def _tcp_server(response: bytes | None):
    """Serve one canned response on an ephemeral localhost port."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def serve_once() -> None:
        conn, _ = server.accept()
        try:
            conn.recv(1024)
            if response is not None:
                conn.sendall(response)
        except OSError:
            pass
        finally:
            conn.close()

    return server, port, serve_once


def test_probe_proxy_port_identifies_agent_circus_proxy():
    import threading

    response = b"HTTP/1.1 421 Misdirected Request\r\nContent-Length: 0\r\n\r\n"
    server, port, serve_once = _tcp_server(response)
    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    assert probe_proxy_port(port) == "agent-circus"
    thread.join(timeout=5)
    server.close()


def test_probe_proxy_port_reports_other_listener():
    import threading

    server, port, serve_once = _tcp_server(b"HTTP/1.1 200 OK\r\n\r\nhi")
    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    assert probe_proxy_port(port) == "other"
    thread.join(timeout=5)
    server.close()


def test_probe_proxy_port_reports_free_port():
    free = pick_free_port()
    assert probe_proxy_port(free) == "free"


def test_check_ports_proxy_passes_for_agent_circus_proxy():
    result = check_ports_proxy(7700, probe=lambda _port: "agent-circus")
    assert result.status is PASS
    assert "7700" in result.summary


def test_check_ports_proxy_warns_on_foreign_listener():
    result = check_ports_proxy(7700, probe=lambda _port: "other")
    assert result.status is WARN
    assert result.remedy is not None


def test_check_ports_proxy_warns_when_not_running():
    result = check_ports_proxy(7700, probe=lambda _port: "free")
    assert result.status is WARN
    assert "agent-circus proxy" in (result.remedy or "")


def test_check_ports_forwarded_passes_when_free(tmp_path):
    config = parse_config(
        {"port_forwards": [{"guest_port": 8000, "host_port": pick_free_port()}]}
    )
    assert check_ports_forwarded(config).status is PASS


def test_check_ports_forwarded_passes_without_forwards():
    config = parse_config({})
    assert check_ports_forwarded(config).status is PASS


def test_check_ports_forwarded_warns_on_occupied_port():
    import socket as _socket

    host_port = pick_free_port()
    blocker = _socket.socket()
    blocker.bind(("127.0.0.1", host_port))
    blocker.listen(1)
    try:
        config = parse_config(
            {"port_forwards": [{"guest_port": 8000, "host_port": host_port}]}
        )
        result = check_ports_forwarded(config)
        assert result.status is WARN
        assert result.detail is not None
        assert str(host_port) in result.detail
    finally:
        blocker.close()


def test_check_ports_forwarded_ignores_sandbox_owned_ports():
    import socket as _socket

    host_port = pick_free_port()
    blocker = _socket.socket()
    blocker.bind(("127.0.0.1", host_port))
    blocker.listen(1)
    try:
        config = parse_config(
            {"port_forwards": [{"guest_port": 8000, "host_port": host_port}]}
        )
        result = check_ports_forwarded(
            config, owned_ports=frozenset({("127.0.0.1", host_port, "tcp")})
        )
        assert result.status is PASS
    finally:
        blocker.close()


def test_collect_results_full_order_with_config_and_no_msb(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    results = collect_results(context)
    ids = [r.check_id for r in results]
    assert ids == list(CHECK_ORDER)
    by_id = {r.check_id: r for r in results}
    assert by_id["config.paths"].status is PASS
    assert by_id["workspace.worktree"].status is PASS
    assert by_id["workspace.worktrees"].status is PASS
    assert by_id["workspace.skill_links"].status is PASS
    assert by_id["ports.forwarded"].status is PASS
    assert by_id["ports.proxy"].status is not SKIP


def test_collect_results_skips_config_dependent_checks_on_bad_config(
    tmp_path, monkeypatch
):
    (tmp_path / ".agent-circus").mkdir()
    (tmp_path / ".agent-circus" / "config.toml").write_text("not [ valid toml")
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    results = collect_results(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["config.parse"].status is FAIL
    assert by_id["config.paths"].status is SKIP
    assert by_id["workspace.skill_links"].status is SKIP
    assert by_id["ports.forwarded"].status is SKIP
    # Independent checks still run.
    assert by_id["workspace.worktree"].status is PASS
    assert by_id["workspace.worktrees"].status is PASS
