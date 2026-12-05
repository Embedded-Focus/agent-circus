"""Bounded in-memory resource history for the dashboard.

The proxy owns resource-sample retention so charts keep their data
without an open browser page (mirroring the traffic history in
:mod:`agent_circus.proxy_stats`). The store keeps the raw ``resources``
dictionaries of sandbox views; the percentage formulas stay in the
browser projection layer (``dashboard-metrics.js``).

Everything is memory-only and deep-copied at the boundaries, so later
changes to a view dict can never alter stored history. The module has
no I/O and no asyncio code.
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from copy import deepcopy

#: Retention window in seconds of data time. Samples older than this
#: are dropped against the current clock, so a sandbox that stops
#: reporting loses its expired samples instead of keeping them forever.
RETENTION_S = 600.0

#: Hard cap of samples for one sandbox.
MAX_SAMPLES = 300

#: Hard cap of sandboxes with retained history. Eviction is
#: least-recently-sampled.
MAX_SANDBOXES = 64

#: Newest-sample limit of overview responses.
OVERVIEW_LIMIT = 60


def _valid_sampled_at(value: object) -> bool:
    """Return whether *value* is a usable epoch-seconds timestamp.

    :param value: Candidate ``sampled_at`` value.
    :returns: ``True`` for a finite, non-negative real number
        (Booleans excluded).
    """
    return (
        not isinstance(value, bool)
        and isinstance(value, int | float)
        and math.isfinite(value)
        and value >= 0
    )


def _storable_resources(resources: object) -> dict | None:
    """Return the resources dict to store, or ``None``.

    A sample is storable when it is a dict with
    ``sample_state == "running"`` and a valid ``sampled_at``. Partial
    resources (a failed source removed only its own fields) are kept.

    :param resources: The ``resources`` value of a sandbox view.
    :returns: The dict, or ``None`` when it is not a live sample.
    """
    if not isinstance(resources, dict):
        return None
    if resources.get("sample_state") != "running":
        return None
    if not _valid_sampled_at(resources.get("sampled_at")):
        return None
    return resources


class ResourceHistory:
    """Bounded per-sandbox store of raw resource samples.

    The store accepts the complete sandbox view list after each
    collector refresh and keeps at most :data:`MAX_SAMPLES` samples for
    at most :data:`MAX_SANDBOXES` sandboxes. Sandboxes without a fresh
    view are dropped; a stopped but still listed sandbox keeps its
    history until the samples expire. All input and output is
    deep-copied: the caller owns its objects, the store owns its own.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        *,
        retention_s: float = RETENTION_S,
        max_samples: int = MAX_SAMPLES,
        max_sandboxes: int = MAX_SANDBOXES,
    ) -> None:
        """Store the clock and the memory bounds.

        :param clock: Epoch-seconds callable (injected for tests).
        :param retention_s: Retention window in seconds.
        :param max_samples: Per-sandbox sample cap.
        :param max_sandboxes: Sandbox cap (least-recently-sampled
            eviction).
        """
        self._clock = clock
        self._retention_s = float(retention_s)
        self._max_samples = int(max_samples)
        self._max_sandboxes = int(max_sandboxes)
        # name -> samples, oldest first. OrderedDict gives the
        # least-recently-sampled eviction order.
        self._sandboxes: OrderedDict[str, deque[dict]] = OrderedDict()

    def record(self, views: list[dict]) -> None:
        """Add the running samples of one complete sandbox view list.

        A sample is stored when its view carries a live ``resources``
        dict (see :func:`_storable_resources`). A duplicate or older
        ``sampled_at`` for the same sandbox is ignored, so cached reads
        and clock skew never create duplicate or out-of-order points.
        Sandboxes missing from *views* lose their history, so *views*
        must be the complete list, not a scoped subset. Samples expire
        against the current clock, not only against the newest sample.

        :param views: The complete sandbox view list of one refresh.
        """
        names = {
            view["name"]
            for view in views
            if isinstance(view, dict) and isinstance(view.get("name"), str)
        }
        for name in list(self._sandboxes):
            if name not in names:
                del self._sandboxes[name]
        now = self._clock()
        for view in views:
            if not isinstance(view, dict) or not isinstance(view.get("name"), str):
                continue
            resources = _storable_resources(view.get("resources"))
            if resources is None:
                continue
            name = view["name"]
            samples = self._sandboxes.get(name)
            if samples is None:
                samples = deque()
                self._sandboxes[name] = samples
            self._sandboxes.move_to_end(name)
            sampled_at = resources["sampled_at"]
            if samples and sampled_at <= samples[-1]["sampled_at"]:
                continue
            samples.append(deepcopy(resources))
            while len(samples) > self._max_samples:
                samples.popleft()
        # Trim every sandbox against the current clock, not only the
        # sandboxes that just reported: a stopped sandbox loses its
        # expired samples instead of holding them until it reports again.
        cutoff = now - self._retention_s
        for name in list(self._sandboxes):
            samples = self._sandboxes[name]
            while samples and samples[0]["sampled_at"] < cutoff:
                samples.popleft()
            if not samples:
                del self._sandboxes[name]
        while len(self._sandboxes) > self._max_sandboxes:
            self._sandboxes.popitem(last=False)

    def snapshot(
        self,
        sandbox: str | None = None,
        *,
        limit: int | None = None,
    ) -> dict[str, list[dict]]:
        """Return a deep-copied history snapshot, oldest sample first.

        :param sandbox: Restrict the snapshot to this sandbox name
            (missing name gives an empty mapping).
        :param limit: Return only the newest *limit* samples per
            sandbox; ``None`` returns the full retained window.
        :returns: Mapping of sandbox name to its sample list.
        """
        now = self._clock()
        names = (
            [sandbox]
            if sandbox is not None
            else [name for name, samples in self._sandboxes.items() if samples]
        )
        result: dict[str, list[dict]] = {}
        for name in names:
            samples = self._sandboxes.get(name)
            if not samples:
                continue
            fresh = [
                sample
                for sample in samples
                if sample["sampled_at"] >= now - self._retention_s
            ]
            if limit is not None and limit >= 0:
                fresh = fresh[max(len(fresh) - limit, 0) :]
            if fresh:
                result[name] = deepcopy(fresh)
        return result
