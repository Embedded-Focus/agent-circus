"""Tests for the bounded resource history store (pure, fake clock)."""

from typing import cast

import pytest

from agent_circus.dashboard_history import (
    MAX_SAMPLES,
    MAX_SANDBOXES,
    OVERVIEW_LIMIT,
    RETENTION_S,
    ResourceHistory,
)


def make_view(
    name: str,
    sampled_at: float | None,
    *,
    state: str = "running",
    overrides: dict | None = None,
) -> dict:
    """Build one sandbox view with a resources dict.

    :param name: Sandbox name.
    :param sampled_at: ``sampled_at`` value (``None`` removes it).
    :param state: ``sample_state`` value.
    :param overrides: Extra resources fields merged on top.
    :returns: The sandbox view dict.
    """
    resources = {"sample_state": state, "sampled_at": sampled_at}
    resources.update(overrides or {})
    if sampled_at is None:
        del resources["sampled_at"]
    return {"name": name, "resources": resources}


class FakeClock:
    """Settable epoch-seconds clock."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_one_running_sample_is_stored():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000, overrides={"cpu_percent": 40.0})])
    snapshot = history.snapshot()
    assert list(snapshot) == ["agents-a"]
    assert len(snapshot["agents-a"]) == 1
    assert snapshot["agents-a"][0]["cpu_percent"] == 40
    assert snapshot["agents-a"][0]["sampled_at"] == 1000


def test_duplicate_timestamp_is_ignored():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000.0)])
    history.record([make_view("agents-a", 1000.0)])
    assert len(history.snapshot()["agents-a"]) == 1


def test_older_timestamp_is_ignored():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000.0)])
    history.record([make_view("agents-a", 900.0)])
    samples = history.snapshot()["agents-a"]
    assert [sample["sampled_at"] for sample in samples] == [1000.0]


def test_partial_resources_are_preserved():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record(
        [
            make_view(
                "agents-a",
                1000.0,
                overrides={
                    "cpu_percent": None,
                    "memory_used_bytes": 512,
                    "disks": [],
                },
            )
        ]
    )
    sample = history.snapshot()["agents-a"][0]
    assert sample["cpu_percent"] is None
    assert sample["memory_used_bytes"] == 512
    assert sample["disks"] == []


def test_stalled_and_missing_resources_are_not_stored():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record(
        [
            make_view("agents-a", 1000.0, state="stalled"),
            {"name": "agents-b", "resources": None},
            {"name": "agents-c"},
        ]
    )
    assert history.snapshot() == {}


def test_stopped_sandbox_keeps_recent_history():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000.0)])
    clock.advance(5.0)
    # The sandbox is still listed but stopped: no resources any more.
    history.record([{"name": "agents-a", "resources": None}])
    assert len(history.snapshot()["agents-a"]) == 1


def test_removed_sandbox_loses_history():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000.0), make_view("agents-b", 1000.0)])
    history.record([make_view("agents-a", 1003.0)])
    assert list(history.snapshot()) == ["agents-a"]


def test_samples_expire_against_the_injected_clock():
    clock = FakeClock(1000)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000)])
    clock.advance(RETENTION_S + 1.0)
    history.record([make_view("agents-b", 1601)])
    snapshot = history.snapshot()
    # The old sample expired even though agents-a never reported again.
    assert "agents-a" not in snapshot
    assert [s["sampled_at"] for s in snapshot["agents-b"]] == [1601]


def test_samples_expire_partially():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000.0)])
    clock.advance(300.0)
    history.record([make_view("agents-a", 1300.0)])
    clock.advance(400.0)
    history.record([make_view("agents-a", 1700.0)])
    samples = history.snapshot()["agents-a"]
    assert [sample["sampled_at"] for sample in samples] == [1300.0, 1700.0]


def test_one_sandbox_never_exceeds_300_samples():
    clock = FakeClock(0)
    history = ResourceHistory(clock)
    views: list[dict] = []
    for i in range(MAX_SAMPLES + 50):
        views.append(make_view("agents-a", i))
        history.record(list(views))
        clock.advance(1.0)
    samples = history.snapshot()["agents-a"]
    assert len(samples) == MAX_SAMPLES
    # The newest samples survive; the oldest were dropped.
    assert samples[-1]["sampled_at"] == MAX_SAMPLES + 49


def test_store_never_exceeds_64_sandboxes():
    clock = FakeClock(0)
    history = ResourceHistory(clock)
    views: list[dict] = []
    for i in range(MAX_SANDBOXES + 10):
        # Each record gets the complete list, so older sandboxes survive.
        views.append(make_view(f"agents-{i}", 1 + i))
        history.record(list(views))
        clock.advance(0.1)
    snapshot = history.snapshot()
    assert len(snapshot) == MAX_SANDBOXES
    # The least recently sampled sandboxes were evicted first.
    assert "agents-0" not in snapshot
    assert f"agents-{MAX_SANDBOXES + 9}" in snapshot


def test_limit_returns_only_newest_samples():
    clock = FakeClock(1000)
    history = ResourceHistory(clock)
    for t in range(100):
        history.record([make_view("agents-a", 1000 + t)])
    snapshot = history.snapshot(limit=OVERVIEW_LIMIT)
    samples = snapshot["agents-a"]
    assert len(samples) == OVERVIEW_LIMIT
    assert samples[0]["sampled_at"] == 1000 + 40
    assert samples[-1]["sampled_at"] == 1000 + 99


def test_scoped_snapshot_returns_only_requested_sandbox():
    clock = FakeClock(1000.0)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000.0), make_view("agents-b", 1000.0)])
    snapshot = history.snapshot("agents-b")
    assert list(snapshot) == ["agents-b"]
    assert history.snapshot("agents-unknown") == {}


def test_input_mutation_does_not_alter_stored_data():
    clock = FakeClock(1000)
    history = ResourceHistory(clock)
    view = make_view("agents-a", 1000, overrides={"cpu_percent": 10})
    history.record([view])
    view["resources"]["cpu_percent"] = 99.0
    assert history.snapshot()["agents-a"][0]["cpu_percent"] == 10


def test_output_mutation_does_not_alter_stored_data():
    clock = FakeClock(1000)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000, overrides={"cpu_percent": 10})])
    snapshot = history.snapshot()
    snapshot["agents-a"][0]["cpu_percent"] = 99.0
    snapshot["agents-a"].append({"sampled_at": 2})
    again = history.snapshot()
    assert again["agents-a"][0]["cpu_percent"] == 10
    assert len(again["agents-a"]) == 1


def test_malformed_views_are_skipped_without_raising():
    clock = FakeClock(1000)
    history = ResourceHistory(clock)
    # The store must never raise on malformed input from a caller.
    malformed = cast(
        "list[dict]",
        [
            "not-a-dict",
            {"resources": make_view("x", 1)},  # no name
            {"name": 42, "resources": {"sampled_at": 1}},  # non-string name
            make_view("agents-a", True),  # Boolean timestamp
            make_view("agents-a", float("nan")),  # NaN timestamp
            make_view("agents-a", 1000),
        ],
    )
    history.record(malformed)
    assert list(history.snapshot()) == ["agents-a"]


def test_constants_match_the_plan_limits():
    assert RETENTION_S == pytest.approx(600.0)
    assert MAX_SAMPLES == 300
    assert MAX_SANDBOXES == 64
    assert OVERVIEW_LIMIT == 60


@pytest.mark.parametrize("limit", [5])
def test_small_limits_return_the_newest_tail(limit):
    clock = FakeClock(1000)
    history = ResourceHistory(clock)
    for t in range(10):
        history.record([make_view("agents-a", 1000 + t)])
    samples = history.snapshot(limit=limit)["agents-a"]
    assert [s["sampled_at"] for s in samples] == [
        1000 + t for t in range(10 - limit, 10)
    ]


def test_zero_limit_returns_no_samples():
    clock = FakeClock(1000)
    history = ResourceHistory(clock)
    history.record([make_view("agents-a", 1000)])
    assert history.snapshot(limit=0) == {}
