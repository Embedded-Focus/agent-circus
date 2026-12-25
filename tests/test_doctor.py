"""Unit tests for the doctor result model, formatters, and host checks."""

import asyncio
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from harness_helpers import MINIMAL_HARNESS_TOML, builtin_selection, write_definition

import agent_circus.doctor as doctor_module
from agent_circus.base_image import StoredBase
from agent_circus.composite import CompositeStatus
from agent_circus.config import (
    ROUTER_GUEST_PORT,
    AgentCircusConfig,
    parse_config,
    sandbox_name_for_workspace,
)
from agent_circus.doctor import (
    CHECK_ORDER,
    DoctorReport,
    DoctorResult,
    DoctorStatus,
    check_config_parse,
    check_config_paths,
    check_harness_definitions,
    check_harness_settings,
    check_host_git,
    check_host_kvm,
    check_host_platform,
    check_image_base,
    check_image_composite,
    check_msb_binary,
    check_msb_runtime,
    check_msb_storage,
    check_msb_version,
    check_ports_forwarded,
    check_ports_proxy,
    check_sandbox_image,
    check_workspace_skill_links,
    check_workspace_worktree,
    check_workspace_worktrees,
    msb_binary_error_kind,
    probe_proxy_port,
    safe_error_detail,
    skill_link_inputs,
    skip_result,
)
from agent_circus.exceptions import (
    AgentCircusError,
    ConfigurationError,
    MsbNotFoundError,
    MsbPathConflictError,
    MsbPathNotFoundError,
)
from agent_circus.harness import select_harnesses
from agent_circus.hostports import pick_free_port
from agent_circus.msb import KvmProblem, MsbBinary, MsbCommandError
from agent_circus.msb_sdk import ExecOutcome
from agent_circus.oci.reference import parse_reference
from agent_circus.oci.registry import PulledImage
from agent_circus.oci.state import BaseImageState, parse_image_api
from agent_circus.sandbox import SandboxInfo, parse_sandbox_list_output

PASS = DoctorStatus.PASS
WARN = DoctorStatus.WARN
FAIL = DoctorStatus.FAIL
SKIP = DoctorStatus.SKIP


def collect_sandbox(context):
    """Run the runtime fetch and the sandbox-group collection for a test.

    Mirrors the production flow inside :func:`collect_results`: the
    runtime facts are fetched first, then the sandbox group runs.

    :param context: The doctor context.
    :returns: The sandbox group results.
    """

    async def run():
        await doctor_module._fetch_runtime_facts(context)
        return await doctor_module._collect_sandbox_results(context)

    return asyncio.run(run())


def collect(context):
    """Run the async result collection for a sync test.

    :param context: The doctor context.
    :returns: The collected results.
    """
    return asyncio.run(doctor_module.collect_results(context))


@pytest.fixture(autouse=True)
def free_proxy_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep doctor's proxy probe away from the host's real port 7700.

    ``collect()`` probes the resolved proxy port for real. On a
    host where the agent-circus proxy or another process uses 7700, the
    result would flip and break the tests. ``resolve_proxy_port()``
    reads ``AGENT_CIRCUS_PROXY_PORT``, so pointing it at a free port
    makes the probe deterministic.

    :param monkeypatch: Pytest environment patch helper.
    :returns: None.
    """
    monkeypatch.setenv("AGENT_CIRCUS_PROXY_PORT", str(pick_free_port()))


def field(result: DoctorResult, name: str) -> str:
    """Return a string field of a result, asserting that it is present.

    :param result: The result to read from.
    :param name: Field name (``summary``, ``detail``, or ``remedy``).
    :returns: The field value.
    """
    value = getattr(result, name)
    assert value is not None
    return value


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


# --- Safe error boundary ------------------------------------------------------


def test_safe_error_detail_never_carries_the_message():
    error = AgentCircusError("line one\nSECRET-TOKEN-1\n" + "x" * 500)
    text = safe_error_detail(error, limit=50)
    assert "SECRET-TOKEN-1" not in text
    assert len(text) <= 50


def test_safe_error_detail_for_msb_command_error_is_typed():
    error = MsbCommandError(
        "msb list failed with exit code 1: token MSG-SECRET",
        returncode=1,
        stderr="path substitution STDERR-SECRET",
    )
    text = safe_error_detail(error)
    assert "MSG-SECRET" not in text
    assert "STDERR-SECRET" not in text
    assert "exit code 1" in text


def test_safe_error_detail_keeps_known_msb_remediation_hint():
    error = MsbCommandError(
        "msb list failed",
        returncode=1,
        stderr="'/msb' is not owned by this account",
    )
    text = safe_error_detail(error)
    assert "owned by another account" in text
    assert "'/msb'" not in text
    # The hint ends with a period; the detail must not double it.
    assert not text.endswith("..")


def test_safe_error_detail_for_msb_not_found_is_static():
    text = safe_error_detail(MsbNotFoundError("weird MSG-SECRET text"))
    assert "MSG-SECRET" not in text
    assert "microsandbox" in text


def test_safe_error_detail_for_configuration_error_is_generic():
    text = safe_error_detail(ConfigurationError("store 'CFG-SECRET' is bad"))
    assert "CFG-SECRET" not in text
    assert "config.toml" in text


def test_safe_error_detail_for_unknown_exception_names_the_class_only():
    text = safe_error_detail(RuntimeError("boom UNK-SECRET"))
    assert "UNK-SECRET" not in text
    assert text.startswith("RuntimeError")


def test_safe_error_detail_for_oserror_names_the_class_only():
    text = safe_error_detail(OSError("disk full OS-SECRET"))
    assert "OS-SECRET" not in text
    assert text.startswith("OSError")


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


def test_check_host_kvm_passes_with_access():
    result = check_host_kvm(problem=lambda: None)
    assert result.status is PASS
    assert result.check_id == "host.kvm"
    assert "/dev/kvm" in result.summary


def test_check_host_kvm_fails_without_access():
    result = check_host_kvm(
        problem=lambda: KvmProblem(
            summary=(
                "You cannot use KVM: you have no read and write access to /dev/kvm."
            ),
            remedy=(
                "Add your account to the kvm group with: "
                "sudo usermod -aG kvm $USER. Then log out and log in again."
            ),
        )
    )
    assert result.status is FAIL
    assert "read and write access" in result.summary
    # The remedy appears once, in its own field, not in the summary.
    assert "usermod" not in result.summary
    assert result.remedy is not None
    assert "usermod -aG kvm" in result.remedy


def test_check_config_parse_passes_and_fails():
    assert check_config_parse(AgentCircusConfig(), None).status is PASS
    failed = check_config_parse(None, safe_error_detail(ConfigurationError("bad")))
    assert failed.status is FAIL
    assert failed.detail is not None
    assert failed.remedy is not None
    assert "config.toml" in failed.remedy


def test_config_parse_no_longer_reports_harness_errors():
    # The harness selection error moves to harness.definitions, so each
    # error shows once; config.parse only judges the configuration.
    assert check_config_parse(AgentCircusConfig(), None).status is PASS


def test_harness_definitions_passes_and_lists_sources(tmp_path):
    selection = builtin_selection(tmp_path)
    result = check_harness_definitions(AgentCircusConfig(), selection, None)
    assert result.status is PASS
    assert result.summary == (
        "Harnesses: claude-code (built-in), codex (built-in), "
        "mistral-vibe (built-in), opencode (built-in), pi (built-in)."
    )


def test_harness_definitions_fails_with_selection_error():
    result = check_harness_definitions(AgentCircusConfig(), None, "harness pi: broken")
    assert result.status is FAIL
    assert result.detail == "harness pi: broken"
    assert result.remedy is not None
    assert "Fix the harness definition" in result.remedy


def test_harness_definitions_skips_with_invalid_config():
    result = check_harness_definitions(None, None, None)
    assert result.status is SKIP
    assert result.summary == "Skipped: the configuration is invalid."


@pytest.mark.parametrize(
    ("config", "harnesses", "error"),
    [
        (None, None, None),
        (AgentCircusConfig(), None, "harness error"),
    ],
)
def test_check_harness_settings_skips_invalid_config_or_selection(
    config, harnesses, error
):
    result = check_harness_settings(config, harnesses, error)
    assert result.status is SKIP
    assert result.summary == "Skipped: the harness selection is invalid."


def test_check_harness_settings_passes_without_enabled_settings(tmp_path):
    result = check_harness_settings(
        AgentCircusConfig(), builtin_selection(tmp_path), None
    )
    assert result.status is PASS
    assert result.summary == "No enabled harness has settings."
    assert result.detail is None


def test_check_harness_settings_passes_when_required_values_are_set(tmp_path):
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + """[settings.model]
description = "Model name"
required = true

[settings.public_url]
description = "Public URL"
default = "http://default"

[settings.token]
description = "Secret token"
host_env = "SAMPLE_TOKEN"
required = true
""",
    )
    config = parse_config(
        {
            "harnesses": {
                "enabled": ["sample"],
                "sample": {"settings": {"model": "model-value"}},
            }
        }
    )
    selection = select_harnesses(config.harnesses, tmp_path)
    result = check_harness_settings(
        config, selection, None, environ={"SAMPLE_TOKEN": "host-secret"}
    )
    assert result.status is PASS
    assert result.summary == "All required harness settings have a value."
    assert result.detail == (
        "sample.model: set\nsample.public_url: set\nsample.token: set"
    )
    assert "model-value" not in result.detail
    assert "host-secret" not in result.detail
    assert "http://default" not in result.detail


def test_check_harness_settings_fails_when_required_value_is_missing(tmp_path):
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + """[settings.model]
description = "Model name"
required = true

[settings.public_url]
description = "Public URL"

[settings.token]
description = "Secret token"
host_env = "SAMPLE_TOKEN"
required = true
""",
    )
    config = parse_config({"harnesses": {"enabled": ["sample"]}})
    selection = select_harnesses(config.harnesses, tmp_path)
    result = check_harness_settings(config, selection, None, environ={})
    assert result.status is FAIL
    assert result.summary == "2 required harness setting(s) have no value."
    assert result.detail == (
        "sample.model: not set\nsample.public_url: not set\nsample.token: not set"
    )


def test_check_harness_settings_failure_gives_remedy(tmp_path):
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + '[settings.model]\ndescription = "Model name"\nrequired = true\n',
    )
    config = parse_config({"harnesses": {"enabled": ["sample"]}})
    selection = select_harnesses(config.harnesses, tmp_path)
    result = check_harness_settings(config, selection, None, environ={})
    assert result.status is FAIL
    assert result.remedy == (
        "Set the values in [harnesses.<name>.settings] or in the host "
        "variables. agent-circus harness list shows the settings."
    )


def test_harness_settings_check_follows_definitions_in_check_order():
    assert CHECK_ORDER.index("harness.settings") == (
        CHECK_ORDER.index("harness.definitions") + 1
    )


def test_check_msb_binary_passes_with_verbose_path():
    result = check_msb_binary(Path("/usr/bin/msb"), None, verbose=True)
    assert result.status is PASS
    assert result.detail == "Resolved msb binary: /usr/bin/msb"


def test_check_msb_binary_shows_the_resolution_source():
    result = check_msb_binary(
        Path("/usr/bin/msb"), None, verbose=True, binary_source="MSB_PATH"
    )
    assert result.status is PASS
    assert result.detail == "Resolved msb binary: /usr/bin/msb (from MSB_PATH)"


def test_check_msb_binary_hides_path_without_verbose():
    result = check_msb_binary(Path("/usr/bin/msb"), None, verbose=False)
    assert result.detail is None


def test_check_msb_binary_fails_with_remedy():
    result = check_msb_binary(None, "No msb binary found", verbose=False)
    assert result.status is FAIL
    assert result.remedy is not None
    assert "microsandbox" in result.remedy


def test_msb_binary_error_kind_classifies_the_resolution_errors():
    assert (
        msb_binary_error_kind(MsbPathConflictError("conflict")) == "msb-path-conflict"
    )
    assert msb_binary_error_kind(MsbPathNotFoundError("missing")) == "msb-path-missing"
    assert msb_binary_error_kind(MsbNotFoundError("gone")) == "not-found"


def test_check_msb_binary_hints_at_the_msb_path_conflict():
    result = check_msb_binary(
        None,
        safe_error_detail(MsbPathConflictError("conflict")),
        verbose=False,
        binary_error_kind="msb-path-conflict",
    )
    assert result.status is FAIL
    assert result.remedy is not None
    assert "Unset MSB_PATH" in result.remedy
    # The sanitized detail keeps the cause without quoting the paths.
    assert result.detail is not None
    assert "different msb binaries" in result.detail


def test_check_msb_binary_hints_at_a_missing_msb_path_file():
    result = check_msb_binary(
        None,
        safe_error_detail(MsbPathNotFoundError("missing")),
        verbose=False,
        binary_error_kind="msb-path-missing",
    )
    assert result.status is FAIL
    assert result.remedy is not None
    assert "Set MSB_PATH to an existing msb binary" in result.remedy
    assert result.detail is not None
    assert "MSB_PATH points to" in result.detail


def test_check_msb_binary_uses_the_default_remedy_without_a_kind():
    result = check_msb_binary(
        None, "No msb binary found", verbose=False, binary_error_kind=None
    )
    assert result.remedy is not None
    assert "microsandbox" in result.remedy


def test_safe_error_detail_keeps_the_msb_path_causes_static():
    conflict = safe_error_detail(
        MsbPathConflictError("MSB_PATH (/x) and [msb] binary (/y) differ")
    )
    assert "/x" not in conflict
    assert "different msb binaries" in conflict
    missing = safe_error_detail(MsbPathNotFoundError("MSB_PATH points to /x"))
    assert "/x" not in missing
    assert "MSB_PATH points to" in missing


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


def test_check_msb_runtime_names_the_libkrunfw_remedy():
    """An incomplete runtime is a finding with its own remedy."""
    error = MsbCommandError(
        "msb list failed: /fake/bin/msb has no matching libkrunfw",
        returncode=1,
        stderr="/fake/bin/msb has no matching libkrunfw",
    )
    result = check_msb_runtime(None, safe_error_detail(error))
    assert result.status is FAIL
    assert result.remedy is not None
    assert "libkrunfw" in result.remedy
    assert "unset MSB_PATH" in result.remedy


def test_check_msb_runtime_keeps_the_generic_remedy():
    result = check_msb_runtime(None, "msb command failed (exit code 1).")
    assert result.status is FAIL
    assert result.remedy == "Check that the msb runtime works: agent-circus msb list"


def test_check_msb_storage_fails_with_safe_detail():
    error = MsbCommandError(
        "msb list failed with exit code 1",
        returncode=1,
        stderr="'/msb' is not owned by this account",
    )
    result = check_msb_storage(None, safe_error_detail(error))
    assert result.status is FAIL
    assert result.detail is not None
    assert "owned by another account" in result.detail
    assert "permission denied" not in result.detail
    assert result.remedy is not None


def _stored_base() -> StoredBase:
    """Build a stored base for the doctor image checks."""
    image = PulledImage(
        reference=parse_reference("ghcr.io/example/base:1"),
        manifest_digest="sha256:" + "a" * 64,
        platform="linux/amd64",
        config_digest="sha256:" + "b" * 64,
        config={},
        layer_digests=(),
        layer_media_types=(),
    )
    return StoredBase(image=image, image_api=parse_image_api("1.4.0"), pulled=False)


def _base_state(reference: str) -> BaseImageState:
    """Build a base image state for the doctor image checks."""
    return BaseImageState(
        reference=reference,
        manifest_digest="sha256:" + "a" * 64,
        platform="linux/amd64",
        image_api="1.4.0",
        pulled_at="2026-12-12T08:00:00Z",
    )


def _composite_status(
    tag: str | None,
    *,
    base: StoredBase | None = None,
    missing_layers: tuple[str, ...] = (),
    unsupported: tuple[str, ...] = (),
) -> CompositeStatus:
    """Build a composite status for the doctor image checks."""
    return CompositeStatus(
        tag=tag,
        base=base,
        missing_layers=missing_layers,
        unsupported=unsupported,
    )


def test_image_base_passes_with_stored_base():
    result = check_image_base(
        "ghcr.io/example/base:1", _stored_base(), _base_state("ghcr.io/example/base:1")
    )
    assert result.status is PASS
    assert result.summary == (
        "Base image ghcr.io/example/base:1 is stored "
        "(image-api 1.4.0, aaaaaaaaaaaa, pulled 2026-12-12T08:00:00Z)."
    )


def test_image_base_warns_without_stored_base():
    result = check_image_base("ghcr.io/example/base:1", None, None)
    assert result.status is WARN
    assert result.summary == "No base image is stored for ghcr.io/example/base:1."
    assert result.remedy == "Run: agent-circus image pull"
    assert result.detail is None


def test_image_base_warn_names_other_stored_reference():
    state = _base_state("ghcr.io/example/other:1")
    result = check_image_base("ghcr.io/example/base:1", None, state)
    assert result.status is WARN
    assert result.detail == "The stored base is ghcr.io/example/other:1."


class ImageProbeGateway:
    """Fake gateway that scripts the ``image_exists`` answer."""

    def __init__(self, present: bool = True, fail: bool = False) -> None:
        self.present = present
        self.fail = fail

    async def image_exists(self, reference: str) -> bool:
        if self.fail:
            raise AgentCircusError("msb image inspect failed")
        return self.present


def _run_image_composite(gateway, status):
    """Run the async composite check for a sync test."""
    return asyncio.run(check_image_composite(gateway, status))


def test_image_composite_passes_when_image_is_in_msb_cache():
    status = _composite_status(
        "localhost/agent-circus:" + "a" * 12, base=_stored_base()
    )
    result = _run_image_composite(ImageProbeGateway(present=True), status)
    assert result.status is PASS
    assert result.summary == (
        "Image localhost/agent-circus:aaaaaaaaaaaa is in the msb cache."
    )


def test_image_composite_warns_when_image_is_not_in_msb_cache():
    status = _composite_status(
        "localhost/agent-circus:" + "a" * 12, base=_stored_base()
    )
    result = _run_image_composite(ImageProbeGateway(present=False), status)
    assert result.status is WARN
    assert result.summary == (
        "Image localhost/agent-circus:aaaaaaaaaaaa is not in the msb cache."
    )
    assert result.remedy == "Run: agent-circus build"


def test_image_composite_skips_when_inspect_fails():
    status = _composite_status(
        "localhost/agent-circus:" + "a" * 12, base=_stored_base()
    )
    result = _run_image_composite(ImageProbeGateway(fail=True), status)
    assert result.status is SKIP
    assert result.summary == "Skipped: msb image inspect failed."
    assert result.detail is not None


def test_image_composite_warns_without_base():
    status = _composite_status(None)
    result = _run_image_composite(ImageProbeGateway(present=True), status)
    assert result.status is WARN
    assert result.summary == "The image is not prepared: no base image is stored."
    assert result.remedy == "Run: agent-circus build"


def test_image_composite_warns_with_missing_layer_names():
    status = _composite_status(
        None, base=_stored_base(), missing_layers=("claude-code", "pi")
    )
    result = _run_image_composite(ImageProbeGateway(present=True), status)
    assert result.status is WARN
    assert result.summary == "The image is not prepared: no layer for claude-code, pi."


def test_image_composite_warns_with_unsupported_harness():
    status = _composite_status(None, base=_stored_base(), unsupported=("pi",))
    result = _run_image_composite(ImageProbeGateway(present=True), status)
    assert result.status is WARN
    assert result.summary == (
        "The image is not prepared: pi does not support the base image-api 1.4.0."
    )


def test_image_composite_skips_when_harness_selection_fails(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (tmp_path / ".git").mkdir()
    broken = tmp_path / ".agent-circus" / "harnesses" / "pi"
    broken.mkdir(parents=True)
    (broken / "harness.toml").write_bytes(b"name = ")
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _b: MsbBinary(Path("/fake"), "[msb] binary"),
    )
    monkeypatch.setattr(doctor_module, "MsbSdkGateway", lambda _b: FailingGateway())
    context = doctor_module.build_context(tmp_path)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["harness.definitions"].status is FAIL
    assert by_id["image.composite"].status is SKIP
    assert by_id["image.composite"].summary == "Skipped: the harness selection failed."
    assert by_id["config.parse"].status is PASS


def test_image_composite_warns_when_image_is_not_prepared(tmp_path, monkeypatch):
    invoker = ScriptedMsb(inspect_json=inspect_document())
    context = make_sandbox_context(tmp_path, monkeypatch, invoker)
    assert context.image_tag is None
    monkeypatch.setattr(doctor_module, "probe_version", lambda _b: "0.7.12")
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["image.composite"].status is WARN
    assert by_id["image.composite"].summary == (
        "The image is not prepared: no base image is stored."
    )
    assert by_id["image.composite"].remedy == "Run: agent-circus build"


def test_doctor_json_lists_new_check_ids_in_order(isolated_doctor):
    context = doctor_module.build_context(isolated_doctor)
    document = DoctorReport(results=collect(context)).to_json()
    entries = cast("list[dict[str, object]]", document["results"])
    ids = [str(entry["id"]) for entry in entries]
    assert ids == list(CHECK_ORDER)
    assert "harness.definitions" in ids
    assert "image.base" in ids
    assert "image.composite" in ids
    assert ids.index("harness.definitions") == ids.index("config.parse") + 1
    assert ids.index("image.base") == ids.index("image.composite") - 1


def test_sandbox_image_passes_for_current_image():
    sandbox = SandboxInfo(name="agents-demo", status="Running", raw={"image": "img:1"})
    result = check_sandbox_image("agents-demo", sandbox, "img:1")
    assert result.status is PASS
    assert result.summary == "Sandbox agents-demo uses the current image."


def test_sandbox_image_warns_for_other_image():
    sandbox = SandboxInfo(
        name="agents-demo",
        status="Stopped",
        raw={"image": "docker.io/library/msb-agents:26"},
    )
    result = check_sandbox_image("agents-demo", sandbox, "img:2")
    assert result.status is WARN
    assert (
        result.summary
        == "Sandbox agents-demo uses image docker.io/library/msb-agents:26, "
        "not the current image img:2."
    )
    assert result.remedy is not None
    assert "agent-circus rm -f && agent-circus up." in result.remedy


def test_sandbox_image_skips_without_reported_image():
    sandbox = SandboxInfo(name="agents-demo", status="Running")
    result = check_sandbox_image("agents-demo", sandbox, "img:1")
    assert result.status is SKIP
    assert result.summary == ("Skipped: msb does not report the image of the sandbox.")
    result = check_sandbox_image("agents-demo", sandbox, None)
    assert result.status is SKIP
    assert result.summary == "Skipped: the image tag cannot be computed."


# --- Orchestration -----------------------------------------------------------


class FailingGateway:
    """Gateway whose sandbox list fails like an unreachable runtime."""

    async def list_sandboxes(self, *, running_only: bool = False):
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
        "resolve_msb_binary_details",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(isolated_doctor)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert [r.check_id for r in results] == list(CHECK_ORDER)
    assert by_id["host.platform"].status is PASS
    assert by_id["config.parse"].status is PASS
    assert by_id["msb.binary"].status is FAIL
    assert by_id["msb.version"].status is SKIP
    assert by_id["msb.storage"].status is SKIP
    assert by_id["image.composite"].status is SKIP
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
        "resolve_msb_binary_details",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(bad)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["config.parse"].status is FAIL
    assert by_id["msb.binary"].status is FAIL
    assert by_id["host.platform"].status is PASS


def test_collect_results_skips_storage_when_list_fails(isolated_doctor, monkeypatch):
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: MsbBinary(Path("/fake"), "[msb] binary"),
    )
    monkeypatch.setattr(doctor_module, "MsbSdkGateway", lambda _b: FailingGateway())
    context = doctor_module.build_context(isolated_doctor)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["msb.binary"].status is PASS
    assert by_id["msb.runtime"].status is FAIL
    assert by_id["msb.storage"].status is FAIL
    assert by_id["msb.version"].status is not SKIP


class IncompleteRuntimeGateway:
    """Gateway whose sandbox list fails like an incomplete runtime.

    The SDK raises ``RuntimeIncompleteError`` (a ``MicrosandboxError``)
    when the selected msb binary has no libkrunfw next to it; the
    gateway maps it to an ``MsbCommandError`` with the remediation hint.
    """

    async def list_sandboxes(self, *, running_only: bool = False):
        raise MsbCommandError(
            "msb list failed: /fake/bin/msb has no matching libkrunfw",
            returncode=1,
            stderr="/fake/bin/msb has no matching libkrunfw",
        )


def test_collect_results_reports_incomplete_runtime_as_finding(
    isolated_doctor, monkeypatch
):
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: MsbBinary(Path("/fake"), "[msb] binary"),
    )
    monkeypatch.setattr(
        doctor_module, "MsbSdkGateway", lambda _b: IncompleteRuntimeGateway()
    )
    context = doctor_module.build_context(isolated_doctor)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["msb.binary"].status is PASS
    runtime = by_id["msb.runtime"]
    assert runtime.status is FAIL
    assert runtime.remedy is not None
    assert "libkrunfw" in runtime.remedy
    assert DoctorReport(results=results).ok is False


def test_skip_result_carries_reason():
    result = skip_result("msb.version", "Skipped: no msb binary.")
    assert result.status is SKIP
    assert result.summary == "Skipped: no msb binary."


def test_collect_results_order_is_stable(isolated_doctor):
    context = doctor_module.build_context(isolated_doctor)
    first = [r.check_id for r in collect(context)]
    second = [r.check_id for r in collect(context)]
    assert first == second


# --- Workspace and port checks (commit 2) ------------------------------------


def _selection(tmp_path):
    """Selection of the five built-in harnesses for *tmp_path*."""
    return builtin_selection(tmp_path)


def _write_harness_daemon(
    tmp_path: Path, *, name: str = "hweb", port: int | None = 8000
) -> None:
    """Write an enabled project harness definition with one daemon.

    :param tmp_path: Workspace directory.
    :param name: Daemon name.
    :param port: Optional daemon port.
    """
    port_line = f"port = {port}\n" if port is not None else ""
    write_definition(
        tmp_path / ".agent-circus" / "harnesses",
        "sample",
        MINIMAL_HARNESS_TOML.format(name="sample")
        + f'[[daemons]]\nname = "{name}"\ncommand = ["sleep", "1"]\n'
        + port_line,
    )


def _isolate_home_with_agent_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point ``$HOME`` at a temp home that has every agent config dir.

    Keeps ``config.paths`` free of host-specific warnings so tests can
    assert a clean PASS.
    """
    home = tmp_path / "home"
    for _name, mapping in builtin_selection(tmp_path).config_mounts():
        (home / mapping.below_home).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))


def test_check_config_paths_passes_when_all_present(tmp_path, monkeypatch):
    _isolate_home_with_agent_dirs(tmp_path, monkeypatch)
    config = parse_config(
        {
            "msb": {"mounts": {".": "/workspace"}},
            "additional_dirs": [{"path": str(tmp_path / "extra"), "name": "extra"}],
        }
    )
    (tmp_path / "extra").mkdir()
    result = check_config_paths(config, tmp_path, _selection(tmp_path))
    assert result.status is PASS


def test_check_config_paths_fails_on_missing_mount_source(tmp_path):
    config = parse_config(
        {"msb": {"mounts": {".": "/workspace", str(tmp_path / "gone"): "/data"}}}
    )
    result = check_config_paths(config, tmp_path, _selection(tmp_path))
    assert result.status is FAIL
    assert result.detail is not None
    assert str(tmp_path / "gone") in result.detail


def test_check_config_paths_fails_on_non_directory_source(tmp_path):
    source = tmp_path / "file"
    source.write_text("x")
    config = parse_config(
        {"msb": {"mounts": {".": "/workspace", str(source): "/data"}}}
    )
    result = check_config_paths(config, tmp_path, _selection(tmp_path))
    assert result.status is FAIL
    assert "not a directory" in (result.detail or "")


def test_check_config_paths_passes_with_missing_agent_config_dir(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    config = parse_config({"msb": {"mounts": {".": "/workspace"}}})
    result = check_config_paths(config, tmp_path, _selection(tmp_path))
    assert result.status is PASS
    assert result.summary == "All required host paths exist."
    assert str(home / ".claude") in (result.detail or "")
    assert result.remedy is None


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


def test_check_ports_proxy_skips_when_not_needed():
    result = check_ports_proxy(7700, probe=lambda _port: "free", needed=False)
    assert result.status is SKIP
    assert result.summary == "Skipped: no daemon in this project needs the proxy."
    assert result.remedy is None


def test_check_ports_proxy_warns_on_foreign_listener_when_not_needed():
    result = check_ports_proxy(7700, probe=lambda _port: "other", needed=False)
    assert result.status is WARN
    assert "another process" in result.summary


def test_check_ports_proxy_passes_when_running_even_if_not_needed():
    result = check_ports_proxy(7700, probe=lambda _port: "agent-circus", needed=False)
    assert result.status is PASS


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


def test_doctor_reports_invalid_harness_selection(tmp_path, monkeypatch):
    """A broken harness definition fails harness.definitions, while
    config.parse passes; the other config checks still run."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    (tmp_path / ".git").mkdir()
    broken = tmp_path / ".agent-circus" / "harnesses" / "pi"
    broken.mkdir(parents=True)
    (broken / "harness.toml").write_bytes(b"name = ")
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    assert context.harnesses is None
    assert context.harness_error is not None
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["config.parse"].status is PASS
    assert by_id["harness.definitions"].status is FAIL
    assert "harness definition" in by_id["harness.definitions"].summary
    assert by_id["config.paths"].status is PASS


def test_collect_results_full_order_with_config_and_no_msb(tmp_path, monkeypatch):
    _isolate_home_with_agent_dirs(tmp_path, monkeypatch)
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    results = collect(context)
    ids = [r.check_id for r in results]
    assert ids == list(CHECK_ORDER)
    by_id = {r.check_id: r for r in results}
    assert by_id["config.paths"].status is PASS
    assert by_id["workspace.worktree"].status is PASS
    assert by_id["workspace.worktrees"].status is PASS
    assert by_id["workspace.skill_links"].status is PASS
    assert by_id["ports.forwarded"].status is PASS
    # No daemon in this project needs the proxy, so the check skips.
    assert by_id["ports.proxy"].status is SKIP
    assert "no daemon" in by_id["ports.proxy"].summary


def test_collect_results_skips_proxy_for_unexposed_daemon(tmp_path, monkeypatch):
    _isolate_home_with_agent_dirs(tmp_path, monkeypatch)
    (tmp_path / ".git").mkdir()
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[[daemons]]\nname = 'web'\ncommand = ['true']\nport = 4096\nexpose = false\n"
    )
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["ports.proxy"].status is SKIP
    # The skip reason tells this apart from an invalid configuration.
    assert "no daemon" in by_id["ports.proxy"].summary


def test_collect_results_warns_proxy_for_exposed_daemon(tmp_path, monkeypatch):
    _isolate_home_with_agent_dirs(tmp_path, monkeypatch)
    (tmp_path / ".git").mkdir()
    config_dir = tmp_path / ".agent-circus"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(
        "[[daemons]]\nname = 'web'\ncommand = ['true']\nport = 4096\nexpose = true\n"
    )
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    # The proxy does not run in this test, so an exposed daemon warns.
    assert by_id["ports.proxy"].status is WARN


def test_collect_results_skips_config_dependent_checks_on_bad_config(
    tmp_path, monkeypatch
):
    (tmp_path / ".agent-circus").mkdir()
    (tmp_path / ".agent-circus" / "config.toml").write_text("not [ valid toml")
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _binary: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["config.parse"].status is FAIL
    assert by_id["config.paths"].status is SKIP
    assert by_id["workspace.skill_links"].status is SKIP
    assert by_id["ports.forwarded"].status is SKIP
    # Independent checks still run.
    assert by_id["workspace.worktree"].status is PASS
    assert by_id["workspace.worktrees"].status is PASS


# --- Sandbox checks (commit 3) ------------------------------------------------

import json as _json


def inspect_document(*, ports=(), binds=(), root_disk=None, owned=(), named=()):
    """Build an ``msb inspect`` JSON document for tests.

    :param ports: ``(host_bind, host_port, guest_port, protocol)`` tuples.
    :param binds: ``(host, guest)`` bind mounts.
    :param root_disk: ``{"kind": ..., "size_mib": ...}`` or None.
    :param owned: ``(guest, capacity_mib)`` owned disk mounts.
    :param named: ``(guest, name)`` named volume mounts.
    """
    mount_entries = [
        {"type": "Bind", "host": host, "guest": guest} for host, guest in binds
    ]
    mount_entries += [
        {
            "type": "Owned",
            "guest": guest,
            "storage": {"kind": "disk", "capacity_mib": capacity},
        }
        for guest, capacity in owned
    ]
    mount_entries += [
        {"type": "Named", "guest": guest, "name": name} for guest, name in named
    ]
    spec: dict = {"mounts": mount_entries}
    if root_disk is not None:
        spec["root_disk"] = root_disk
    document = {
        "config": {
            "spec": spec,
            "network": {
                "ports": [
                    {
                        "host_bind": host_bind,
                        "host_port": host_port,
                        "guest_port": guest_port,
                        "protocol": protocol,
                    }
                    for host_bind, host_port, guest_port, protocol in ports
                ]
            },
        }
    }
    # msb inspect emits the live settings of a running sandbox as a
    # second document; tests that read mounts for a running sandbox
    # (the shadow check) need it present.
    document["active_config"] = _json.loads(_json.dumps(document["config"]))
    return _json.dumps(document)


class ScriptedMsb:
    """Fake invoker: canned list/inspect output and scripted exec probes.

    ``exec_handlers`` maps a marker substring of the rendered argv to
    ``(returncode, stdout)``. Every invocation is recorded.
    """

    def __init__(
        self,
        list_output: str = "[]",
        inspect_json: str = "{}",
        exec_handlers: dict[str, tuple[int, str]] | None = None,
        *,
        fail_list: bool = False,
    ) -> None:
        self.calls: list[list[str]] = []
        self.list_output = list_output
        self.inspect_json = inspect_json
        self.exec_handlers = exec_handlers or {}
        self.fail_list = fail_list

    def run(self, args, **kwargs):
        self.calls.append(list(args))
        if args[0] == "list":
            if self.fail_list:
                raise AgentCircusError("msb list failed")
            return SimpleNamespace(returncode=0, stdout=self.list_output, stderr="")
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout=self.inspect_json, stderr="")
        text = " ".join(args)
        for marker, (rc, out) in self.exec_handlers.items():
            if marker in text:
                return SimpleNamespace(returncode=rc, stdout=out, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class ScriptedGateway:
    """Async gateway adapter over a scripted fake invoker.

    Serves doctor's gateway reads (sandbox list, saved config, guest
    exec probes) from the same canned answers :class:`ScriptedMsb`
    provides, so the doctor tests keep their scripted shapes.
    """

    def __init__(self, invoker) -> None:
        self._invoker = invoker
        self.exec_calls: list[list[str]] = []

    async def list_sandboxes(self, *, running_only: bool = False):
        result = self._invoker.run(["list"])
        return parse_sandbox_list_output(result.stdout)

    async def saved_config(self, name: str) -> str:
        # Like the real gateway, never deliver the live settings.
        output = self._invoker.run(["inspect", name]).stdout
        try:
            document = _json.loads(output)
        except ValueError:
            return output
        if isinstance(document, dict):
            document.pop("active_config", None)
        return _json.dumps(document)

    async def exec(self, name, command, *, check=True, timeout=None, **kwargs):
        self.exec_calls.append(list(command))
        text = " ".join(command)
        handlers = getattr(self._invoker, "exec_handlers", {}) or {}
        for marker, (rc, out) in handlers.items():
            if marker in text:
                return ExecOutcome(exit_code=rc, stdout=out, stderr="")
        return ExecOutcome(exit_code=0, stdout="", stderr="")

    async def image_exists(self, reference: str) -> bool:
        result = self._invoker.run(["image", "inspect", reference], check=False)
        return result.returncode == 0


def make_sandbox_context(
    tmp_path,
    monkeypatch,
    invoker,
    config_text="",
    status="Running",
    present=True,
    workspace_mount=True,
):
    """Build a doctor context with a fake msb and a workspace sandbox.

    Isolates ``$HOME`` and the XDG data directory so host agent config
    and skill lookups see an empty home. The invoker's inspect output is
    wrapped so the sandbox carries the workspace project-root mount of
    *tmp_path* and passes the shared ownership classification.

    :param tmp_path: Workspace directory.
    :param monkeypatch: Pytest patch helper.
    :param invoker: The scripted invoker to inject.
    :param config_text: Optional project config TOML.
    :param status: Lifecycle status reported by ``msb list``.
    :param present: Whether the workspace sandbox exists.
    :param workspace_mount: Whether the inspect output carries the
        workspace project-root mount; ``False`` builds a sandbox that
        fails the ownership classification.
    :returns: The populated DoctorContext.
    """
    from agent_circus.config import sandbox_name_for_workspace

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    if config_text:
        config_dir = tmp_path / ".agent-circus"
        config_dir.mkdir(exist_ok=True)
        (config_dir / "config.toml").write_text(config_text)
    try:
        sandbox_name = sandbox_name_for_workspace(tmp_path)
        entries = [{"name": sandbox_name, "status": status}] if present else []
    except AgentCircusError:
        # The workspace cannot yield a project name; doctor reports that.
        entries = []
    invoker.list_output = _json.dumps(entries)

    class WorkspaceInvoker:
        """Serve the scripted answers, adding the project-root mount."""

        def __init__(self, inner) -> None:
            self._inner = inner

        def __getattr__(self, attr):
            return getattr(self._inner, attr)

        def run(self, args, **kwargs):
            result = self._inner.run(args, **kwargs)
            if args[:1] == ["inspect"] and present and workspace_mount:
                result = _with_workspace_mount(result, tmp_path)
            return result

    wrapped = WorkspaceInvoker(invoker)
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _b: MsbBinary(Path("/fake"), "[msb] binary"),
    )
    # The active-config inspect read (running sandbox with shadow
    # masks) keeps the scripted invoker seam.
    monkeypatch.setattr(doctor_module, "MsbInvoker", lambda _b: wrapped)
    monkeypatch.setattr(
        doctor_module, "MsbSdkGateway", lambda _b: ScriptedGateway(wrapped)
    )
    return doctor_module.build_context(tmp_path)


def _with_workspace_mount(result, tmp_path):
    """Add the tmp_path project-root bind to an inspect result.

    Unparseable output is returned unchanged, so tests that script broken
    inspect output keep testing the failure path.
    """
    try:
        document = _json.loads(result.stdout)
        if not isinstance(document.get("config"), dict):
            return result
    except (ValueError, AttributeError, TypeError):
        return result
    for key in ("config", "active_config"):
        if not isinstance(document.get(key), dict):
            continue
        spec = document[key].setdefault("spec", {})
        mounts = spec.setdefault("mounts", [])
        if not any(
            m.get("guest") == "/workspace" and m.get("type") == "Bind"
            for m in mounts
            if isinstance(m, dict)
        ):
            mounts.insert(
                0, {"type": "Bind", "host": str(tmp_path), "guest": "/workspace"}
            )
    return SimpleNamespace(
        returncode=result.returncode,
        stdout=_json.dumps(document),
        stderr=result.stderr,
    )


RUNNING_INSPECT = inspect_document(
    ports=(("127.0.0.1", 8000, 8000, "tcp"),),
    root_disk={"kind": "managed", "size_mib": 4096},
)


def inspect_document_with_workspace(
    tmp_path, *, binds=(), root_disk=None, owned=(), ports=(())
):
    """Build an inspect document whose workspace mount classifies."""
    return inspect_document(
        ports=ports,
        binds=[(str(tmp_path), "/workspace"), *binds],
        root_disk=root_disk,
        owned=owned,
    )


MATCHING_CONFIG = "[[port_forwards]]\nguest_port = 8000\nhost_port = 8000\n"
MIRROR_OFF_CONFIG = MATCHING_CONFIG + "[git]\nworktree_mirror = false\n"


def test_sandbox_group_skips_all_without_config(tmp_path, monkeypatch):
    monkeypatch.setattr(
        doctor_module,
        "resolve_msb_binary_details",
        lambda _b: (_ for _ in ()).throw(MsbNotFoundError("No msb binary found")),
    )
    context = doctor_module.build_context(tmp_path)
    results = collect_sandbox(context)
    assert len(results) == len(doctor_module._SANDBOX_CHECK_IDS)
    assert all(r.status is SKIP for r in results)


def test_sandbox_group_warns_and_skips_without_sandbox(tmp_path, monkeypatch):
    invoker = ScriptedMsb()
    context = make_sandbox_context(tmp_path, monkeypatch, invoker, present=False)
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.exists"].status is WARN
    assert "agent-circus up" in field(by_id["sandbox.exists"], "remedy")
    assert by_id["sandbox.state"].status is SKIP
    assert by_id["sandbox.exec"].status is SKIP


def test_sandbox_group_reports_conflict_with_both_paths(tmp_path, monkeypatch):
    """A same-named sandbox from another workspace fails sandbox.exists."""
    invoker = ScriptedMsb(
        inspect_json=inspect_document(
            binds=(("/elsewhere/learning", "/workspace"),),
            root_disk={"kind": "managed", "size_mib": 4096},
        )
    )
    context = make_sandbox_context(tmp_path, monkeypatch, invoker)
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    exists = by_id["sandbox.exists"]
    assert exists.status is FAIL
    assert "/elsewhere/learning" in exists.summary
    assert str(tmp_path) in exists.summary
    assert "[project]" in field(exists, "remedy")
    # No sandbox-specific check runs against the foreign project.
    assert by_id["sandbox.state"].status is SKIP
    assert by_id["sandbox.exec"].status is SKIP
    assert by_id["sandbox.docker"].status is SKIP


def test_sandbox_group_fails_on_missing_project_root_mount(tmp_path, monkeypatch):
    """A name-carrying sandbox without the mount is invalid, not owned."""
    invoker = ScriptedMsb(inspect_json=inspect_document(root_disk=None))
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, workspace_mount=False
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    exists = by_id["sandbox.exists"]
    assert exists.status is FAIL
    assert "not a valid agent-circus project" in exists.summary
    assert by_id["sandbox.state"].status is SKIP


def test_sandbox_group_skips_when_project_name_invalid(tmp_path, monkeypatch):
    """A workspace directory that cannot yield a project name skips."""
    weird = tmp_path / "..."
    weird.mkdir()
    invoker = ScriptedMsb()
    context = make_sandbox_context(weird, monkeypatch, invoker)
    results = collect_sandbox(context)
    assert all(r.status is SKIP for r in results)


def test_sandbox_group_skips_after_failed_list(tmp_path, monkeypatch):
    invoker = ScriptedMsb(fail_list=True)
    context = make_sandbox_context(tmp_path, monkeypatch, invoker)
    assert context.sandboxes is None
    results = collect_sandbox(context)
    assert all(r.status is SKIP for r in results)


def test_running_matching_sandbox_passes_all_static_and_probe_checks(
    tmp_path, monkeypatch
):
    invoker = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={"/proc/1/comm": (0, "s6-svscan\n")},
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MIRROR_OFF_CONFIG
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.exists"].status is PASS
    assert by_id["sandbox.state"].status is PASS
    assert by_id["sandbox.ports"].status is PASS
    assert by_id["sandbox.disks"].status is PASS
    assert by_id["sandbox.mounts"].status is PASS
    assert by_id["sandbox.exec"].status is PASS
    assert by_id["sandbox.init"].status is PASS
    assert by_id["sandbox.daemons"].status is SKIP
    assert by_id["sandbox.router"].status is SKIP
    assert by_id["sandbox.docker"].status is SKIP
    assert by_id["sandbox.ssh_agent"].status is SKIP


def test_stopped_sandbox_checks_static_drift_and_skips_probes(tmp_path, monkeypatch):
    drifted = inspect_document(
        ports=(("127.0.0.1", 9000, 9000, "tcp"),),
        root_disk={"kind": "managed", "size_mib": 4096},
    )
    invoker = ScriptedMsb(inspect_json=drifted)
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MATCHING_CONFIG, status="Stopped"
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.state"].status is WARN
    assert "agent-circus start" in field(by_id["sandbox.state"], "remedy")
    assert by_id["sandbox.ports"].status is WARN
    assert by_id["sandbox.exec"].status is SKIP
    assert by_id["sandbox.init"].status is SKIP


def test_sandbox_port_disk_and_mount_drift_warn_with_recreate_remedy(
    tmp_path, monkeypatch
):
    drifted = inspect_document(
        ports=(("127.0.0.1", 9000, 9000, "tcp"),),
        root_disk={"kind": "flat", "size_mib": 32768},
    )
    invoker = ScriptedMsb(inspect_json=drifted)
    config_text = (
        MATCHING_CONFIG + "[git]\nworktree_mirror = true\n[msb.sandbox]\n"
        'docker_disk = "10G"\n'
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.ports"].status is WARN
    assert "rm -f" in field(by_id["sandbox.ports"], "remedy")
    assert by_id["sandbox.disks"].status is WARN
    assert "rm -f" in field(by_id["sandbox.disks"], "remedy")
    assert by_id["sandbox.mounts"].status is WARN
    assert "worktree mirror" in field(by_id["sandbox.mounts"], "detail")


DATA_STORE_CONFIG = (
    '[[data_stores]]\nname = "home"\nmount_path = "/var/lib/hermes"\nsize = "10G"\n'
)
NO_DATA_STORES_CONFIG = "[git]\nworktree_mirror = false\n"


def test_sandbox_disks_warns_on_missing_data_store(tmp_path, monkeypatch):
    invoker = ScriptedMsb(
        inspect_json=inspect_document(
            binds=[(str(tmp_path), "/workspace")],
            root_disk={"kind": "managed", "size_mib": 4096},
        )
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=DATA_STORE_CONFIG
    )
    results = collect_sandbox(context)
    disks = {r.check_id: r for r in results}["sandbox.disks"]
    assert disks.status is WARN
    detail = field(disks, "detail")
    assert "data store home is not mounted at /var/lib/hermes" in detail
    assert "agent-circus rm -f && agent-circus up" in field(disks, "remedy")
    assert "data stores are kept" in detail


def test_sandbox_disks_warns_on_stale_data_store_volume(tmp_path, monkeypatch):
    name = sandbox_name_for_workspace(tmp_path)
    invoker = ScriptedMsb(
        inspect_json=inspect_document(
            binds=[(str(tmp_path), "/workspace")],
            root_disk={"kind": "managed", "size_mib": 4096},
            named=[("/var/lib/old", f"{name}.data.old")],
        )
    )
    context = make_sandbox_context(
        tmp_path,
        monkeypatch,
        invoker,
        config_text=NO_DATA_STORES_CONFIG,
    )
    results = collect_sandbox(context)
    disks = {r.check_id: r for r in results}["sandbox.disks"]
    assert disks.status is WARN
    detail = field(disks, "detail")
    assert (
        f"the sandbox still mounts the data store volume {name}.data.old, "
        "which is not configured" in detail
    )
    assert "agent-circus rm -f && agent-circus up" in field(disks, "remedy")
    assert "data stores are kept" in detail


def test_sandbox_disks_warns_on_changed_data_store_mount_path(tmp_path, monkeypatch):
    name = sandbox_name_for_workspace(tmp_path)
    invoker = ScriptedMsb(
        inspect_json=inspect_document(
            binds=[(str(tmp_path), "/workspace")],
            root_disk={"kind": "managed", "size_mib": 4096},
            named=[("/var/lib/old", f"{name}.data.home")],
        )
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=DATA_STORE_CONFIG
    )
    results = collect_sandbox(context)
    disks = {r.check_id: r for r in results}["sandbox.disks"]
    assert disks.status is WARN
    assert "data store home is not mounted at /var/lib/hermes" in field(disks, "detail")


def test_sandbox_disks_passes_without_data_stores(tmp_path, monkeypatch):
    invoker = ScriptedMsb(
        inspect_json=inspect_document(
            binds=[(str(tmp_path), "/workspace")],
            root_disk={"kind": "managed", "size_mib": 4096},
        )
    )
    context = make_sandbox_context(
        tmp_path,
        monkeypatch,
        invoker,
        config_text=NO_DATA_STORES_CONFIG,
    )
    results = collect_sandbox(context)
    disks = {r.check_id: r for r in results}["sandbox.disks"]
    assert disks.status is PASS


def test_sandbox_disks_ignores_unconfigured_stores_when_harness_fails(
    tmp_path, monkeypatch
):
    name = sandbox_name_for_workspace(tmp_path)
    invoker = ScriptedMsb(
        inspect_json=inspect_document(
            binds=[(str(tmp_path), "/workspace")],
            root_disk={"kind": "managed", "size_mib": 4096},
            named=[
                ("/var/lib/hermes", f"{name}.data.home"),
                ("/var/lib/harness", f"{name}.data.harness-home"),
            ],
        )
    )
    config_text = DATA_STORE_CONFIG + '[harnesses]\nenabled = ["missing"]\n'
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text
    )
    results = collect_sandbox(context)
    disks = {r.check_id: r for r in results}["sandbox.disks"]
    assert disks.status is PASS
    assert "not configured" not in (disks.detail or "")


def test_sandbox_mounts_warn_on_missing_agent_config_mount(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    invoker = ScriptedMsb(inspect_json=RUNNING_INSPECT)
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MATCHING_CONFIG
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.mounts"].status is WARN
    assert ".codex" in field(by_id["sandbox.mounts"], "detail")


def test_sandbox_host_cas_warns_on_drift(tmp_path, monkeypatch):
    invoker = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={"host-cas": (0, "present\n")},
    )
    config_text = MATCHING_CONFIG + "[msb.network]\ntrust_host_cas = false\n"
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.host_cas"].status is WARN
    assert "rm -f" in field(by_id["sandbox.host_cas"], "remedy")


def test_sandbox_exec_fails_when_probe_fails(tmp_path, monkeypatch):
    invoker = ScriptedMsb(inspect_json=RUNNING_INSPECT, exec_handlers={"true": (7, "")})
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MATCHING_CONFIG
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.exec"].status is FAIL
    assert "7" in field(by_id["sandbox.exec"], "detail")


def test_sandbox_init_fails_when_pid1_is_not_s6(tmp_path, monkeypatch):
    invoker = ScriptedMsb(
        inspect_json=RUNNING_INSPECT, exec_handlers={"/proc/1/comm": (0, "systemd\n")}
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MATCHING_CONFIG
    )
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.init"].status is FAIL
    assert field(by_id["sandbox.init"], "remedy")


def test_sandbox_docker_passes_and_fails(tmp_path, monkeypatch):
    config_text = MATCHING_CONFIG + '[msb.sandbox]\ndocker_disk = "10G"\n'
    ok = ScriptedMsb(
        inspect_json=RUNNING_INSPECT, exec_handlers={"docker info": (0, "")}
    )
    context = make_sandbox_context(tmp_path, monkeypatch, ok, config_text=config_text)
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.docker"].status is PASS

    bad = ScriptedMsb(
        inspect_json=RUNNING_INSPECT, exec_handlers={"docker info": (1, "")}
    )
    context = make_sandbox_context(tmp_path, monkeypatch, bad, config_text=config_text)
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.docker"].status is FAIL
    assert "dockerd.log" in field(by_id["sandbox.docker"], "remedy")


def test_sandbox_ssh_agent_states(tmp_path, monkeypatch):
    config_text = MATCHING_CONFIG + "[ssh]\n"
    no_keys = ScriptedMsb(
        inspect_json=RUNNING_INSPECT, exec_handlers={"ssh-add": (1, "")}
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, no_keys, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.ssh_agent"].status is PASS
    assert "ssh-add" in (by_id["sandbox.ssh_agent"].detail or "")

    unreachable = ScriptedMsb(
        inspect_json=RUNNING_INSPECT, exec_handlers={"ssh-add": (2, "")}
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, unreachable, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.ssh_agent"].status is FAIL


def test_sandbox_daemons_states(tmp_path, monkeypatch):
    config_text = (
        MATCHING_CONFIG
        + '[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 8000\n'
    )
    running = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={
            "circus-daemon": (0, "web 0 true true 123 45\n"),
            "socat": (0, ""),
        },
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, running, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.daemons"].status is PASS

    crashed = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={"circus-daemon": (0, "web 1 false false 0 0\n")},
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, crashed, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.daemons"].status is FAIL
    assert "daemon restart" in field(by_id["sandbox.daemons"], "remedy")

    stopped = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={"circus-daemon": (0, "web 0 false false 0 0\n")},
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, stopped, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.daemons"].status is WARN
    assert "daemon start" in field(by_id["sandbox.daemons"], "remedy")

    closed_port = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={
            "circus-daemon": (0, "web 0 true true 123 45\n"),
            "socat": (1, ""),
        },
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, closed_port, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.daemons"].status is WARN
    assert "closed" in field(by_id["sandbox.daemons"], "detail")


def test_sandbox_daemons_skip_without_config_or_when_stopped(tmp_path, monkeypatch):
    invoker = ScriptedMsb(inspect_json=RUNNING_INSPECT)
    context = make_sandbox_context(tmp_path, monkeypatch, invoker)
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.daemons"].status is SKIP

    context = make_sandbox_context(tmp_path, monkeypatch, invoker, status="Stopped")
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.daemons"].status is SKIP


def test_sandbox_router_states(tmp_path, monkeypatch):
    config_text = (
        MATCHING_CONFIG
        + '[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 8000\nexpose = true\n'
    )
    missing_port = ScriptedMsb(
        inspect_json=inspect_document(
            ports=(), root_disk={"kind": "managed", "size_mib": 4096}
        )
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, missing_port, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.router"].status is FAIL
    assert "router port" in field(by_id["sandbox.router"], "summary")

    down = ScriptedMsb(
        inspect_json=inspect_document(
            ports=(
                ("127.0.0.1", 8000, 8000, "tcp"),
                ("127.0.0.1", 19000, ROUTER_GUEST_PORT, "tcp"),
            ),
            root_disk={"kind": "managed", "size_mib": 4096},
        ),
        exec_handlers={"circus-router": (0, "down\n")},
    )
    context = make_sandbox_context(tmp_path, monkeypatch, down, config_text=config_text)
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.router"].status is FAIL

    up = ScriptedMsb(
        inspect_json=inspect_document(
            ports=(
                ("127.0.0.1", 8000, 8000, "tcp"),
                ("127.0.0.1", 19000, ROUTER_GUEST_PORT, "tcp"),
            ),
            root_disk={"kind": "managed", "size_mib": 4096},
        ),
        exec_handlers={"circus-router": (0, "up\n")},
    )
    context = make_sandbox_context(tmp_path, monkeypatch, up, config_text=config_text)
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.router"].status is PASS


def test_sandbox_group_skips_router_and_daemon_probes_when_stopped(
    tmp_path, monkeypatch
):
    config_text = (
        MATCHING_CONFIG
        + '[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 8000\nexpose = true\n'
    )
    invoker = ScriptedMsb(inspect_json=RUNNING_INSPECT)
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text, status="Stopped"
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.router"].status is SKIP
    assert by_id["sandbox.daemons"].status is SKIP
    exec_calls = [c for c in invoker.calls if c and c[0] == "exec"]
    assert exec_calls == []


def test_sandbox_reports_do_not_leak_env_secrets(tmp_path, monkeypatch):
    config_text = (
        MATCHING_CONFIG
        + '[env]\nSECRET_TOKEN = "hunter2-secret"\n'
        + '[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 8000\n'
    )
    invoker = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={"circus-daemon": (0, "web 0 true true 1 1\n")},
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text
    )
    report = DoctorReport(results=tuple(collect_sandbox(context)))
    assert "hunter2-secret" not in report.to_text()
    assert "hunter2-secret" not in _json.dumps(report.to_json())


def test_sandbox_group_list_runs_once(tmp_path, monkeypatch):
    invoker = ScriptedMsb(inspect_json=RUNNING_INSPECT)
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MATCHING_CONFIG
    )
    asyncio.run(doctor_module._fetch_runtime_facts(context))
    before = len([c for c in invoker.calls if c[0] in ("list", "inspect")])
    asyncio.run(doctor_module._collect_sandbox_results(context))
    after = [c for c in invoker.calls if c[0] in ("list", "inspect")]
    assert len(after) == before  # The group reuses the fetched snapshot.


def test_collect_results_full_order_with_running_sandbox(tmp_path, monkeypatch):
    invoker = ScriptedMsb(inspect_json=RUNNING_INSPECT)
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MATCHING_CONFIG
    )
    results = collect(context)
    ids = [r.check_id for r in results]
    assert ids == list(CHECK_ORDER)
    assert ids[-1] == "sandbox.router"


# --- Stopped-sandbox port ownership (review fix 3) -----------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("Running", PASS),
        ("Stopped", WARN),
        ("Failed", WARN),
        ("Unknown", WARN),
    ],
)
def test_port_ownership_depends_on_sandbox_state(
    tmp_path, monkeypatch, status, expected
):
    """Only a running sandbox owns its published host ports."""
    host_port = pick_free_port()
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", host_port))
    blocker.listen(1)
    try:
        inspect = inspect_document(
            ports=(("127.0.0.1", host_port, 8000, "tcp"),),
            root_disk={"kind": "managed", "size_mib": 4096},
        )
        invoker = ScriptedMsb(inspect_json=inspect)
        context = make_sandbox_context(
            tmp_path,
            monkeypatch,
            invoker,
            config_text=(
                f"[[port_forwards]]\nguest_port = 8000\nhost_port = {host_port}\n"
            ),
            status=status,
        )
        results = collect(context)
        by_id = {r.check_id: r for r in results}
        assert by_id["ports.forwarded"].status is expected
        list_calls = [c for c in invoker.calls if c[0] == "list"]
        inspect_calls = [c for c in invoker.calls if c[0] == "inspect"]
        assert len(list_calls) == 1
        assert len(inspect_calls) == 1
    finally:
        blocker.close()


def test_stopped_sandbox_with_free_port_passes(tmp_path, monkeypatch):
    host_port = pick_free_port()
    inspect = inspect_document(
        ports=(("127.0.0.1", host_port, 8000, "tcp"),),
        root_disk={"kind": "managed", "size_mib": 4096},
    )
    invoker = ScriptedMsb(inspect_json=inspect)
    context = make_sandbox_context(
        tmp_path,
        monkeypatch,
        invoker,
        config_text=(
            f"[[port_forwards]]\nguest_port = 8000\nhost_port = {host_port}\n"
        ),
        status="Stopped",
    )
    results = collect(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["ports.forwarded"].status is PASS


def test_missing_sandbox_never_exempts_occupied_ports(tmp_path, monkeypatch):
    """Without a workspace sandbox no port is owned by agent-circus."""
    host_port = pick_free_port()
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", host_port))
    blocker.listen(1)
    try:
        invoker = ScriptedMsb()
        context = make_sandbox_context(
            tmp_path,
            monkeypatch,
            invoker,
            config_text=(
                f"[[port_forwards]]\nguest_port = 8000\nhost_port = {host_port}\n"
            ),
            present=False,
        )
        results = collect(context)
        by_id = {r.check_id: r for r in results}
        assert by_id["ports.forwarded"].status is WARN
    finally:
        blocker.close()


def test_shadow_check_does_not_create_system_skill_store(
    tmp_path, monkeypatch, tmp_path_factory
):
    """Doctor is read-only: an absent system skill store stays absent.

    XDG_STATE_HOME must stay outside the workspace share, because the
    fixture mounts tmp_path itself at /workspace and the mask source
    must live outside every share.
    """
    state_home = tmp_path_factory.mktemp("shadow-state")
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    invoker = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={"/proc/1/comm": (0, "s6-svscan\n")},
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=MIRROR_OFF_CONFIG
    )
    store = tmp_path / "xdg-data" / "agent-circus" / "system-skills"
    assert not store.exists()
    results = collect_sandbox(context)
    by_id = {r.check_id: r for r in results}
    assert by_id["sandbox.shadow"].status is PASS
    assert not store.exists()


def test_shadow_check_passes_for_running_sandbox_without_entries(tmp_path, monkeypatch):
    """The saved config is enough when no shadow entry is configured."""
    context = make_sandbox_context(
        tmp_path,
        monkeypatch,
        ScriptedMsb(inspect_json=RUNNING_INSPECT),
        config_text=MIRROR_OFF_CONFIG,
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.shadow"].status is PASS
    assert by_id["sandbox.shadow"].summary == "No shadow entries are configured."


def test_shadow_check_skips_when_live_mounts_are_unreadable(
    tmp_path, monkeypatch, tmp_path_factory
):
    """The saved config must not stand in for the live mounts.

    It could show a mask that the running sandbox does not have.
    """
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))
    (tmp_path / "secret.env").write_text("TOKEN=x")
    context = make_sandbox_context(
        tmp_path,
        monkeypatch,
        ScriptedMsb(inspect_json=RUNNING_INSPECT),
        config_text='shadow = ["secret.env"]\n' + MIRROR_OFF_CONFIG,
    )

    class BrokenInvoker:
        """Fail the binary inspect read of the live mounts."""

        def __init__(self, _binary) -> None:
            pass

        def run(self, args, **kwargs):
            raise AgentCircusError("inspect failed")

    monkeypatch.setattr(doctor_module, "MsbInvoker", BrokenInvoker)
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.shadow"].status is SKIP


def test_sandbox_daemons_fails_for_failed_harness_daemon(tmp_path, monkeypatch):
    _write_harness_daemon(tmp_path)
    config_text = MATCHING_CONFIG + '[harnesses]\nenabled = ["sample"]\n'
    invoker = ScriptedMsb(
        inspect_json=RUNNING_INSPECT,
        exec_handlers={"circus-daemon": (0, "hweb 1 false false 0 0\n")},
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.daemons"].status is FAIL
    assert "hweb" in field(by_id["sandbox.daemons"], "detail")


def test_sandbox_router_runs_for_harness_daemon(tmp_path, monkeypatch):
    _write_harness_daemon(tmp_path)
    config_text = MATCHING_CONFIG + '[harnesses]\nenabled = ["sample"]\n'
    router_inspect = inspect_document(
        ports=(
            ("127.0.0.1", 8000, 8000, "tcp"),
            ("127.0.0.1", 19000, ROUTER_GUEST_PORT, "tcp"),
        ),
        root_disk={"kind": "managed", "size_mib": 4096},
    )
    invoker = ScriptedMsb(
        inspect_json=router_inspect,
        exec_handlers={"circus-router": (0, "up\n")},
    )
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text
    )
    by_id = {r.check_id: r for r in collect_sandbox(context)}
    assert by_id["sandbox.router"].status is PASS


def test_ports_proxy_runs_for_harness_daemon(tmp_path, monkeypatch):
    _write_harness_daemon(tmp_path)
    config_text = '[harnesses]\nenabled = ["sample"]\n'
    context = make_sandbox_context(
        tmp_path, monkeypatch, ScriptedMsb(), config_text=config_text, present=False
    )
    by_id = {r.check_id: r for r in collect(context)}
    assert by_id["ports.proxy"].status is WARN
    assert "not running" in by_id["ports.proxy"].summary


def test_doctor_reports_harness_daemon_port_clash(tmp_path, monkeypatch):
    _write_harness_daemon(tmp_path)
    config_text = (
        MATCHING_CONFIG
        + '[[daemons]]\nname = "web"\ncommand = ["sleep", "1"]\nport = 8000\n'
        + '[harnesses]\nenabled = ["sample"]\n'
    )
    invoker = ScriptedMsb(inspect_json=RUNNING_INSPECT)
    context = make_sandbox_context(
        tmp_path, monkeypatch, invoker, config_text=config_text
    )
    assert context.harnesses is None
    assert context.harness_error is not None
    by_id = {r.check_id: r for r in collect(context)}
    assert by_id["harness.definitions"].status is FAIL
    assert "harness definition" in by_id["harness.definitions"].summary
