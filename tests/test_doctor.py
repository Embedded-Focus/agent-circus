"""Unit tests for the doctor result model, formatters, and host checks."""

from pathlib import Path
from typing import cast

import pytest

import agent_circus.doctor as doctor_module
from agent_circus.config import AgentCircusConfig
from agent_circus.doctor import (
    CHECK_ORDER,
    DoctorReport,
    DoctorResult,
    DoctorStatus,
    check_config_parse,
    check_host_git,
    check_host_platform,
    check_msb_binary,
    check_msb_storage,
    check_msb_version,
    collect_results,
    sanitize_error,
    skip_result,
)
from agent_circus.exceptions import AgentCircusError, MsbNotFoundError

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
