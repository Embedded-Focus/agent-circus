/* agent-circus metric history: chart projection of proxy-owned samples.
   Plain ES2020, no framework, no DOM access (see the interface comment
   on the factory below). The running proxy collects and retains ten
   minutes of resource samples; this module only projects the returned
   server samples into chart points and keeps them for the page
   lifetime. Without a resource_history field (older responses,
   fixtures) it falls back to building history from the polled state
   answers itself. */
/* global globalThis */

"use strict";

(function () {
  // ---- limits ---------------------------------------------------------------

  // Retention window in seconds of data time (point timestamps), not
  // wall time, so a paused tab does not silently empty the store.
  var RETENTION_S = 600;
  // Hard cap of points per sandbox and series.
  var MAX_POINTS = 300;
  // A returned point is marked gap_before when the prior point is more
  // than this many seconds earlier (poll cadence is about 3 s).
  var GAP_S = 10;
  // Point cap for overview sparklines; detail charts use all points.
  var OVERVIEW_POINTS = 60;

  // ---- validation helpers ---------------------------------------------------

  /** True for a finite, non-negative number (no Booleans). */
  function isCount(n) {
    return typeof n === "number" && isFinite(n) && n >= 0;
  }

  /** Percent share of used against a total, or null. */
  function usedPercent(used, total) {
    if (!isCount(used) || !isCount(total) || total <= 0) return null;
    return (100 * used) / total;
  }

  /**
   * Split an across-cores CPU percent into capacity and core use.
   * cpu_percent is use across all cores (100 means one busy core), so
   * capacity_percent is cpu_percent / cpu_count and used_cores is
   * cpu_percent / 100. Returns null when either value cannot produce
   * a truthful capacity result (missing, zero, Boolean, or non-finite
   * count).
   */
  function cpuUsage(cpuPercent, cpuCount) {
    if (
      !isCount(cpuPercent) ||
      typeof cpuCount !== "number" ||
      !isFinite(cpuCount) ||
      cpuCount <= 0
    ) {
      return null;
    }
    return {
      used_cores: cpuPercent / 100,
      capacity_percent: cpuPercent / cpuCount,
    };
  }

  /**
   * Horizontal time range of a chart, in data seconds: the
   * RETENTION_S window that ends at the newest point, so sparse
   * history never stretches across the full chart width. An empty or
   * unusable series returns a finite placeholder range.
   */
  function chartTimeBounds(points) {
    var last = points.length > 0 ? points[points.length - 1] : null;
    var end = last !== null && isCount(last.t) ? last.t : 0;
    return { start: end - RETENTION_S, end: end };
  }

  /**
   * Build one history point for a series from a resources object.
   * Returns null when this series has no usable sample.
   */
  function pointFor(id, resources) {
    var t = resources.sampled_at;
    if (!isCount(t)) return null;
    if (id === "cpu") {
      var usage = cpuUsage(resources.cpu_percent, resources.cpu_count);
      return {
        t: t,
        percent: usage === null ? null : usage.capacity_percent,
        used_bytes: null,
        available_bytes: null,
        total_bytes: null,
      };
    }
    if (id === "memory") {
      var used = resources.memory_used_bytes;
      var available = resources.memory_available_bytes;
      var limit = resources.memory_limit_bytes;
      if (!isCount(used) || !isCount(limit)) return null;
      return {
        t: t,
        percent: usedPercent(used, limit),
        used_bytes: used,
        available_bytes: isCount(available) ? available : null,
        total_bytes: limit,
      };
    }
    if (id.indexOf("disk:") === 0) {
      var diskId = id.slice(5);
      var disks = Array.isArray(resources.disks) ? resources.disks : [];
      for (var i = 0; i < disks.length; i++) {
        var disk = disks[i];
        if (
          disk &&
          disk.id === diskId &&
          isCount(disk.used_bytes) &&
          isCount(disk.available_bytes)
        ) {
          return {
            t: t,
            percent: usedPercent(disk.used_bytes, disk.used_bytes + disk.available_bytes),
            used_bytes: disk.used_bytes,
            available_bytes: disk.available_bytes,
            total_bytes: isCount(disk.total_bytes) ? disk.total_bytes : null,
          };
        }
      }
      return null;
    }
    return null;
  }

  // ---- chart geometry helpers -----------------------------------------------

  /** True for a finite number (no Booleans), usable as a metric value. */
  function isValidNumber(value) {
    return typeof value === "number" && isFinite(value);
  }

  /**
   * Horizontal position of a timestamp on a chart of the given width.
   * bounds is a chartTimeBounds result. Timestamps outside the visible
   * range clamp to the chart edges; an unusable timestamp, range or
   * width returns 0, so drawing and pointer selection never produce
   * NaN coordinates.
   */
  function chartX(timestamp, bounds, width) {
    if (
      !isValidNumber(timestamp) ||
      !bounds ||
      !isValidNumber(bounds.start) ||
      !isValidNumber(bounds.end) ||
      !isValidNumber(width) ||
      width <= 0 ||
      bounds.end <= bounds.start
    ) {
      return 0;
    }
    var share = (timestamp - bounds.start) / (bounds.end - bounds.start);
    if (share < 0) return 0;
    if (share > 1) return width;
    return share * width;
  }

  /**
   * Index of the valid point closest in time to targetTimestamp.
   * A point is valid when it has a finite timestamp and a finite value
   * in valueKey. A tie between two equally close points selects the
   * newer one. Returns -1 when no point is valid.
   */
  function nearestPointIndex(points, targetTimestamp, valueKey) {
    if (!Array.isArray(points) || !isValidNumber(targetTimestamp)) return -1;
    var best = -1;
    var bestDist = 0;
    for (var i = 0; i < points.length; i++) {
      var point = points[i];
      if (!point || !isValidNumber(point.t) || !isValidNumber(point[valueKey])) {
        continue;
      }
      var dist = Math.abs(point.t - targetTimestamp);
      if (
        best === -1 ||
        dist < bestDist ||
        (dist === bestDist && point.t > points[best].t)
      ) {
        best = i;
        bestDist = dist;
      }
    }
    return best;
  }

  /**
   * Largest finite value of valueKey across the series, or null when
   * no point has one. Used for automatic vertical chart scales.
   */
  function seriesPeak(points, valueKey) {
    if (!Array.isArray(points)) return null;
    var peak = null;
    for (var i = 0; i < points.length; i++) {
      var value = points[i] ? points[i][valueKey] : null;
      if (isValidNumber(value) && (peak === null || value > peak)) {
        peak = value;
      }
    }
    return peak;
  }

  /** True when any point is separated from its predecessor by a gap. */
  function hasSeriesGap(points) {
    if (!Array.isArray(points)) return false;
    return points.some(function (point) {
      return !!point && point.gap_before === true;
    });
  }

  /**
   * One-line summary under a chart: sample count, optional peak (peakText
   * is already formatted, or null when unknown) and an optional gap note.
   */
  function seriesSummary(sampleCount, peakText, hasGap) {
    var parts = [sampleCount + " samples in 10 minutes"];
    if (typeof peakText === "string" && peakText !== "") {
      parts.push("peak " + peakText);
    }
    if (hasGap) parts.push("gaps in data");
    return parts.join(" · ");
  }

  // ---- store ----------------------------------------------------------------

  /** Series identifiers the store projects for every sandbox. */
  var SERIES_IDS = ["cpu", "memory", "disk:root", "disk:docker"];

  /**
   * Create an independent history store.
   *
   * The proxy owns collection and retention; the store is a projection
   * cache of the samples the state API returns. record(data) has two
   * paths. When data.resource_history.samples is present, the store
   * replaces its projection for every sandbox named there from the
   * server samples (the server snapshot already includes the current
   * sample, so the views are not ingested again) and keeps entries for
   * sandboxes the scoped response did not cover. Without the optional
   * field the store keeps the compatibility behavior and builds
   * history from data.sandboxes[].resources itself. Entries for
   * sandboxes missing from data.sandboxes are dropped on both paths.
   *
   * Series identifiers: "cpu", "memory", "disk:root", "disk:docker".
   *
   * record(data) ingests one parsed /api/state payload.
   * series(name, id, limit) returns points oldest-first, each
   * {t, percent, used_bytes, available_bytes, total_bytes, gap_before};
   * percent is null without a valid denominator, and gap_before marks
   * a prior point more than GAP_S seconds earlier.
   */
  function createHistory() {
    var proxyStartedAt = null;
    /** name -> { lastSampledAt: number|null, series: Map(id -> points[]) } */
    var sandboxes = new Map();

    function drop(name) {
      sandboxes.delete(name);
    }

    /** Trim one series to the retention window and point cap. */
    function trim(points) {
      if (points.length === 0) return;
      var newest = points[points.length - 1].t;
      var cutoff = newest - RETENTION_S;
      while (points.length > 0 && points[0].t < cutoff) points.shift();
      while (points.length > MAX_POINTS) points.shift();
    }

    function recordSandbox(view) {
      var resources = view && view.resources;
      if (!resources || resources.sample_state !== "running") return;
      var sampledAt = resources.sampled_at;
      if (!isCount(sampledAt)) return;
      var store = sandboxes.get(view.name);
      if (store === undefined) {
        store = { lastSampledAt: null, series: new Map() };
        sandboxes.set(view.name, store);
      }
      if (store.lastSampledAt === sampledAt) return; // cached duplicate
      for (var i = 0; i < SERIES_IDS.length; i++) {
        var point = pointFor(SERIES_IDS[i], resources);
        if (point === null) continue;
        var points = store.series.get(SERIES_IDS[i]);
        if (points === undefined) {
          points = [];
          store.series.set(SERIES_IDS[i], points);
        }
        points.push(point);
        trim(points);
      }
      store.lastSampledAt = sampledAt;
    }

    /** Rebuild one sandbox projection from server samples. */
    function rebuildFromSamples(name, rawSamples) {
      var store = { lastSampledAt: null, series: new Map() };
      var samples = Array.isArray(rawSamples) ? rawSamples.slice() : [];
      // The server returns oldest-first; a sort keeps that guarantee
      // even when a future producer changes the order.
      samples.sort(function (a, b) {
        return (isCount(a && a.sampled_at) ? a.sampled_at : 0) -
          (isCount(b && b.sampled_at) ? b.sampled_at : 0);
      });
      samples.forEach(function (resources) {
        if (!resources || typeof resources !== "object") return;
        var t = resources.sampled_at;
        if (!isCount(t)) return;
        if (store.lastSampledAt !== null && t <= store.lastSampledAt) return;
        SERIES_IDS.forEach(function (id) {
          var point = pointFor(id, resources);
          if (point === null) return;
          var points = store.series.get(id);
          if (points === undefined) {
            points = [];
            store.series.set(id, points);
          }
          var prior = points.length > 0 ? points[points.length - 1] : null;
          point.gap_before = prior !== null && point.t - prior.t > GAP_S;
          points.push(point);
          trim(points);
        });
        store.lastSampledAt = t;
      });
      sandboxes.set(name, store);
    }

    return {
      record: function (data) {
        if (!data || !data.proxy) return;
        var startedAt = data.proxy.started_at;
        // A changed proxy start time means the history predates the
        // running proxy: drop it instead of mixing lifetimes.
        if (
          proxyStartedAt !== null &&
          startedAt !== null &&
          startedAt !== undefined &&
          startedAt !== proxyStartedAt
        ) {
          sandboxes.clear();
        }
        proxyStartedAt =
          startedAt === undefined || startedAt === null ? proxyStartedAt : startedAt;
        var views = Array.isArray(data.sandboxes) ? data.sandboxes : [];
        var seen = new Set();
        views.forEach(function (view) {
          if (view && typeof view.name === "string") seen.add(view.name);
        });
        Array.from(sandboxes.keys()).forEach(function (name) {
          if (!seen.has(name)) drop(name);
        });
        var serverHistory =
          data.resource_history &&
          data.resource_history.samples &&
          typeof data.resource_history.samples === "object"
            ? data.resource_history.samples
            : null;
        if (serverHistory) {
          // The proxy owns retention: replace the projections it sent
          // and skip browser ingestion (its samples already contain
          // the current one). A scoped response covers one name, so
          // the other known entries stay untouched.
          Object.keys(serverHistory).forEach(function (name) {
            if (seen.has(name)) rebuildFromSamples(name, serverHistory[name]);
          });
          return;
        }
        // Compatibility path for responses without resource_history
        // (older proxies, fixtures): build history in the browser.
        views.forEach(recordSandbox);
      },
      series: function (name, id, limit) {
        var store = sandboxes.get(name);
        if (store === undefined) return [];
        var points = store.series.get(id);
        if (points === undefined) return [];
        var cap = typeof limit === "number" && limit > 0 ? limit : points.length;
        var slice = points.slice(Math.max(points.length - cap, 0));
        return slice.map(function (point, index) {
          var prior = index > 0 ? slice[index - 1] : null;
          return {
            t: point.t,
            percent: point.percent,
            used_bytes: point.used_bytes,
            available_bytes: point.available_bytes,
            total_bytes: point.total_bytes,
            gap_before: prior !== null && point.t - prior.t > GAP_S,
          };
        });
      },
    };
  }

  globalThis.AgentCircusMetricHistory = {
    createHistory: createHistory,
    cpuUsage: cpuUsage,
    chartTimeBounds: chartTimeBounds,
    chartX: chartX,
    nearestPointIndex: nearestPointIndex,
    seriesPeak: seriesPeak,
    hasSeriesGap: hasSeriesGap,
    seriesSummary: seriesSummary,
    RETENTION_S: RETENTION_S,
    MAX_POINTS: MAX_POINTS,
    GAP_S: GAP_S,
    OVERVIEW_POINTS: OVERVIEW_POINTS,
  };
})();
