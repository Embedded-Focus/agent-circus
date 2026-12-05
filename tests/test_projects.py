"""Tests for project identity and workspace ownership."""

import json
from pathlib import Path

import pytest

from agent_circus.config import parse_config
from agent_circus.exceptions import (
    AgentCircusError,
    ProjectWorkspaceConflictError,
)
from agent_circus.projects import (
    CANONICAL_GUEST_PROJECT_ROOT,
    ProjectIdentity,
    canonical_host_path,
    classify_project_sandbox,
    classify_sandbox_inspect_output,
    project_root_mount_sources,
    require_valid_project_sandbox,
    resolve_project_identity,
    same_host_path,
    verify_workspace_ownership,
)
from agent_circus.sandbox import parse_inspect_bind_mounts


def inspect_output(*binds: tuple[str, str]) -> str:
    """Build an ``msb inspect`` payload with the given bind mounts.

    :param binds: ``(host path, guest path)`` pairs.
    :returns: JSON document in msb's inspect shape.
    """
    mounts = [{"type": "Bind", "host": host, "guest": guest} for host, guest in binds]
    return json.dumps({"config": {"spec": {"mounts": mounts}}})


def workspace_mount(host: str) -> tuple[str, str]:
    """Return the canonical project-root bind mount for a host path."""
    return (host, CANONICAL_GUEST_PROJECT_ROOT)


IDENTITY = ProjectIdentity(
    project_name="stempelwerk", sandbox_name="agents-stempelwerk"
)


class TestClassification:
    def test_valid_sandbox_classifies_with_recorded_workspace(self):
        binds = [
            workspace_mount("/work/stempelwerk"),
            ("/home/user/.claude", "/root/.claude"),
        ]
        identity = classify_project_sandbox("agents-stempelwerk", binds)
        assert identity == IDENTITY

    def test_foreign_name_is_not_a_project(self):
        binds = [workspace_mount("/work/stempelwerk")]
        assert classify_project_sandbox("database-test", binds) is None

    def test_bare_reserved_prefix_is_not_a_project(self):
        binds = [workspace_mount("/work/stempelwerk")]
        assert classify_project_sandbox("agents-", binds) is None

    def test_invalid_project_syntax_behind_prefix_is_not_a_project(self):
        binds = [workspace_mount("/work/stempelwerk")]
        assert classify_project_sandbox("agents-With-Caps", binds) is None

    def test_missing_project_root_mount_is_invalid(self):
        assert classify_project_sandbox("agents-stempelwerk", []) is None

    def test_mount_at_other_guest_path_is_invalid(self):
        binds = [("/work/stempelwerk", "/srv/workspace")]
        assert classify_project_sandbox("agents-stempelwerk", binds) is None

    def test_ambiguous_project_root_mounts_are_invalid(self):
        binds = [
            workspace_mount("/work/stempelwerk"),
            workspace_mount("/elsewhere"),
        ]
        assert classify_project_sandbox("agents-stempelwerk", binds) is None

    def test_guest_path_options_are_ignored(self):
        binds = [("/work/stempelwerk", CANONICAL_GUEST_PROJECT_ROOT + ":ro")]
        assert classify_project_sandbox("agents-stempelwerk", binds) == IDENTITY

    def test_inspect_output_wrapper_matches_binds_classification(self):
        output = inspect_output(workspace_mount("/work/stempelwerk"))
        assert classify_sandbox_inspect_output("agents-stempelwerk", output) == IDENTITY

    def test_unparseable_inspect_output_fails_closed(self):
        assert classify_sandbox_inspect_output("agents-stempelwerk", "not json") is None
        assert classify_sandbox_inspect_output("agents-stempelwerk", "{}") is None


class TestMountSources:
    def test_sources_list_all_project_root_mounts(self):
        binds = [
            workspace_mount("/work/a"),
            ("/x", "/data"),
            workspace_mount("/work/b"),
        ]
        assert project_root_mount_sources(binds) == ["/work/a", "/work/b"]

    def test_empty_binds_have_no_sources(self):
        assert project_root_mount_sources([]) == []


class TestResolveIdentity:
    def test_default_name_from_workspace_basename(self, tmp_path):
        identity = resolve_project_identity(None, tmp_path / "My Repo")
        assert identity == ProjectIdentity(
            project_name="my-repo", sandbox_name="agents-my-repo"
        )

    def test_explicit_name_wins(self, tmp_path):
        config = parse_config({"project": {"name": "personal-learning"}})
        identity = resolve_project_identity(config, tmp_path / "learning")
        assert identity.project_name == "personal-learning"
        assert identity.sandbox_name == "agents-personal-learning"

    def test_underscores_rejected_directory_fails(self, tmp_path):
        with pytest.raises(AgentCircusError):
            resolve_project_identity(None, tmp_path / "...")


class TestSameHostPath:
    def test_equal_paths_match(self, tmp_path):
        assert same_host_path(tmp_path, tmp_path)

    def test_symlink_alias_matches(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        assert same_host_path(link, real)

    def test_relative_components_match(self, tmp_path):
        assert same_host_path(tmp_path / "sub" / "..", tmp_path)

    def test_distinct_paths_do_not_match(self, tmp_path):
        a = tmp_path / "a"
        b = tmp_path / "b"
        a.mkdir()
        b.mkdir()
        assert not same_host_path(a, b)

    def test_missing_path_still_compares_by_normalized_form(self, tmp_path):
        missing = tmp_path / "gone" / "workspace"
        assert not same_host_path(missing, tmp_path)
        assert same_host_path(
            missing, Path("/") / tmp_path.relative_to(Path("/")) / "gone" / "workspace"
        )

    def test_none_never_matches(self, tmp_path):
        assert not same_host_path(None, tmp_path)
        assert not same_host_path(tmp_path, None)
        assert not same_host_path(None, None)

    def test_canonical_host_path_resolves_symlinks(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        assert canonical_host_path(link) == canonical_host_path(real)


class TestOwnership:
    def test_matching_workspace_passes(self, tmp_path):
        verify_workspace_ownership(IDENTITY, tmp_path, tmp_path)

    def test_symlinked_workspace_passes(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real)
        verify_workspace_ownership(IDENTITY, link, real)

    def test_moved_workspace_raises_typed_conflict(self, tmp_path):
        recorded = tmp_path / "old"
        current = tmp_path / "new"
        with pytest.raises(ProjectWorkspaceConflictError) as excinfo:
            verify_workspace_ownership(IDENTITY, current, recorded)
        error = excinfo.value
        assert error.project_name == "stempelwerk"
        assert error.current_workspace == current
        assert error.recorded_workspace == recorded
        message = str(error)
        assert "stempelwerk" in message
        assert str(current) in message
        assert str(recorded) in message
        assert "[project]" in message
        assert "personal-learning" in message

    def test_unknown_recorded_workspace_conflicts(self, tmp_path):
        with pytest.raises(ProjectWorkspaceConflictError):
            verify_workspace_ownership(IDENTITY, tmp_path, None)

    def test_unknown_current_workspace_conflicts(self, tmp_path):
        with pytest.raises(ProjectWorkspaceConflictError):
            verify_workspace_ownership(IDENTITY, None, tmp_path)


class TestRequireValidProjectSandbox:
    def test_valid_sandbox_returns_target_with_recorded_workspace(self, tmp_path):
        output = inspect_output(workspace_mount(str(tmp_path)), ("/x", "/data"))
        target = require_valid_project_sandbox(IDENTITY, output, tmp_path)
        assert target.identity == IDENTITY
        assert target.current_workspace == tmp_path
        assert target.recorded_workspace == Path(str(tmp_path))

    def test_missing_project_root_mount_raises(self, tmp_path):
        output = inspect_output(("/x", "/data"))
        with pytest.raises(AgentCircusError, match="no bind mount"):
            require_valid_project_sandbox(IDENTITY, output, tmp_path)

    def test_ambiguous_project_root_mounts_raise(self, tmp_path):
        output = inspect_output(
            workspace_mount(str(tmp_path)), workspace_mount("/elsewhere")
        )
        with pytest.raises(AgentCircusError, match="cannot tell which workspace"):
            require_valid_project_sandbox(IDENTITY, output, tmp_path)

    def test_unparseable_inspect_output_raises(self, tmp_path):
        with pytest.raises(AgentCircusError, match="Cannot verify"):
            require_valid_project_sandbox(IDENTITY, "not json", tmp_path)


def test_parse_inspect_bind_mounts_reads_generated_payload():
    """The test payload shape matches the real parser used in production."""
    output = inspect_output(workspace_mount("/work/stempelwerk"))
    assert parse_inspect_bind_mounts(output) == [workspace_mount("/work/stempelwerk")]
