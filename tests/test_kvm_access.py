"""Tests for the /dev/kvm access check."""

import os

from agent_circus.msb import KVM_ENABLE_REMEDY, KVM_GROUP_REMEDY, kvm_access_problem


def test_kvm_access_problem_passes_when_device_is_accessible(tmp_path):
    device = tmp_path / "kvm"
    device.touch()
    os.chmod(device, 0o600)
    assert kvm_access_problem(device, platform="linux") is None


def test_kvm_access_problem_reports_missing_device(tmp_path):
    problem = kvm_access_problem(tmp_path / "kvm", platform="linux")
    assert problem is not None
    assert (
        problem.summary == f"KVM is not available: {tmp_path / 'kvm'} does not exist."
    )
    assert problem.remedy == KVM_ENABLE_REMEDY


def test_kvm_access_problem_reports_missing_permission(tmp_path, monkeypatch):
    device = tmp_path / "kvm"
    device.touch()
    monkeypatch.setattr("agent_circus.msb.os.access", lambda *args, **kwargs: False)
    problem = kvm_access_problem(device, platform="linux")
    assert problem is not None
    assert problem.summary == (
        f"You cannot use KVM: you have no read and write access to {device}."
    )
    assert problem.remedy == KVM_GROUP_REMEDY
    assert "usermod -aG kvm" in problem.remedy


def test_kvm_access_problem_skips_non_linux_hosts(tmp_path):
    assert kvm_access_problem(tmp_path / "missing", platform="darwin") is None
