/* agent-circus full charts: thin adapter around the vendored uPlot.
   Plain ES2020, no framework. All full-size charts (detail resources,
   traffic KPIs) render here; tiny card and table sparklines stay
   native SVG in dashboard.js. The adapter owns the uPlot lifecycle:
   instances and their ResizeObservers are registered on creation and
   destroyed by destroyAll() before dashboard rendering replaces the
   chart hosts. */
/* global document, ResizeObserver, getComputedStyle */
/* global uPlot, AgentCircusMetricHistory */

"use strict";

(function () {
  // ---- lifecycle registry ---------------------------------------------------

  /** All live charts: { plot, ro, host }. Cleared by destroyAll(). */
  var active = [];

  /**
   * Destroy every active chart and disconnect its ResizeObserver.
   * Call this before rendering replaces chart hosts, so canvases,
   * listeners and observers never accumulate across polls.
   */
  function destroyAll() {
    active.forEach(function (entry) {
      entry.ro.disconnect();
      entry.plot.destroy();
    });
    active = [];
  }

  // ---- theme ----------------------------------------------------------------

  /**
   * Dashboard colors as concrete strings for the canvas. CSS variable
   * strings cannot be used directly by canvas drawing, so they are
   * resolved here at chart creation; a theme change recreates charts.
   */
  function readTheme() {
    var style = getComputedStyle(document.documentElement);
    function pick(name, fallback) {
      var value = style.getPropertyValue(name);
      value = typeof value === "string" ? value.trim() : "";
      return value || fallback;
    }
    return {
      accent: pick("--accent", "#2a78d6"),
      critical: pick("--critical", "#d03b3b"),
      border: pick("--border", "#e2e1dc"),
      text: pick("--text-primary", "#0b0b0b"),
      muted: pick("--text-muted", "#7a7975"),
      surface: pick("--surface-1", "#fcfcfb"),
      font: pick("--sans", "system-ui, sans-serif"),
    };
  }

  /**
   * Resolve one CSS variable name to a concrete color for the canvas.
   * Falls back when the variable is missing or empty.
   */
  function resolveColorVar(name, fallback) {
    var value = getComputedStyle(document.documentElement)
      .getPropertyValue(name);
    value = typeof value === "string" ? value.trim() : "";
    return value || fallback;
  }

  /**
   * Six-digit hex color with the alpha suffix appended (26 is about
   * 15 % opacity). Non-hex values pass through unchanged.
   */
  function withAlpha(color, alphaHex) {
    return /^#[0-9a-fA-F]{6}$/.test(color) ? color + alphaHex : color;
  }

  // ---- shared plumbing ------------------------------------------------------

  /** Mark the host as a named image for assistive technology. */
  function labelHost(host, ariaLabel) {
    host.setAttribute("role", "img");
    host.setAttribute("aria-label", ariaLabel || "chart");
  }

  /**
   * Fixed ten-minute x window in Unix seconds, ending at the newest
   * point (see chartTimeBounds in dashboard-metrics.js). uPlot's time
   * scale and the metric history both use seconds.
   */
  function xRangeSeconds(points) {
    var helpers = globalThis.AgentCircusMetricHistory;
    var bounds = helpers
      ? helpers.chartTimeBounds(points)
      : { start: 0, end: 600 };
    return [bounds.start, bounds.end];
  }

  /**
   * Keep the host as wide as its box allows: observe it and call
   * plot.setSize() only when the width actually changes. Height stays
   * fixed per chart type. Returns the observer for destroyAll().
   */
  function attachResize(host, plot, height) {
    var lastWidth = -1;
    var ro = new ResizeObserver(function () {
      var width = Math.floor(host.clientWidth);
      if (width > 0 && width !== lastWidth) {
        lastWidth = width;
        plot.setSize({ width: width, height: height });
      }
    });
    ro.observe(host);
    return ro;
  }

  /** Register one chart in the lifecycle registry. */
  function track(host, plot, ro) {
    active.push({ plot: plot, ro: ro, host: host });
  }

  /** x series of every chart. The live legend shows the cursor time as
   *  24-hour HH:MM:SS; the date is left out, because a chart spans only
   *  ten minutes. */
  function timeSeries() {
    return { value: "{HH}:{mm}:{ss}" };
  }

  /** Shared option skeleton: fixed x window, no zoom, live legend. */
  function baseOpts(theme, range, height, initialWidth) {
    var axisFont = "11px " + theme.font;
    return {
      width: initialWidth,
      height: height,
      series: [{}, {}],
      scales: {
        x: {
          time: true,
          // The window is fixed; drag zoom is disabled, so it never changes.
          range: function () {
            return range;
          },
        },
      },
      cursor: {
        drag: {
          // No drag selection and no zoom or pan: the fixed
          // ten-minute window is the whole interaction range.
          setScale: false,
          x: false,
          y: false,
        },
      },
      legend: {
        show: true,
        live: true,
      },
      axes: [
        {
          stroke: theme.muted,
          font: axisFont,
          space: 90,
          // One label line: reserve less height than uPlot's default.
          size: 28,
          grid: { show: false },
          ticks: { show: false },
          // uPlot formats its own time splits (Unix seconds here).
          values: "{HH}:{mm}",
        },
        {
          stroke: theme.muted,
          font: axisFont,
          grid: { stroke: theme.border, width: 1 },
          ticks: { show: false },
        },
      ],
    };
  }

  // ---- resource charts ------------------------------------------------------

  var RESOURCE_HEIGHT = 128;

  /** uPlot legend value of a resource series: "4.3%" or "42%", or "--"
   *  when the cursor is on a gap. Rounds like fmtPercent in
   *  dashboard.js, so the legend matches the text below the chart. */
  function formatPercent(u, value) {
    if (value == null || !isFinite(value)) return "--";
    var rounded = value < 10 ? Math.round(value * 10) / 10 : Math.round(value);
    return rounded + "%";
  }

  /**
   * Full resource chart (percent of capacity) on a fixed 0..100 scale.
   * points are history series items with {t, percent, gap_before}; a
   * gap or missing value becomes null, so the line stays disconnected
   * across gaps (spanGaps is false). options: {label, ariaLabel,
   * colorVar}: colorVar names the CSS variable with this metric's
   * line color (one distinct color per metric, see dashboard.css);
   * it falls back to the accent color.
   */
  function createResourceChart(host, points, options) {
    options = options || {};
    labelHost(host, options.ariaLabel);
    if (typeof uPlot === "undefined") return null; // module failed to load
    var theme = readTheme();
    var xs = [];
    var ys = [];
    (points || []).forEach(function (point) {
      var value =
        point &&
        typeof point.percent === "number" &&
        isFinite(point.percent) &&
        !point.gap_before
          ? point.percent
          : null;
      xs.push(point ? point.t : null);
      ys.push(value);
    });
    if (xs.length === 0) return null;

    var opts = baseOpts(theme, xRangeSeconds(points || []), RESOURCE_HEIGHT,
      Math.floor(host.clientWidth) || 320);
    opts.series = [
      timeSeries(),
      {
        label: options.label || "used capacity",
        stroke: options.colorVar
          ? resolveColorVar(options.colorVar, theme.accent)
          : theme.accent,
        width: 2,
        spanGaps: false,
        value: formatPercent,
      },
    ];
    // Percent of the allocated capacity, always the full 0..100 scale.
    opts.scales.y = {
      time: false,
      range: function () {
        return [0, 100];
      },
    };
    // Guides at exactly 0 %, 50 % and 100 %, labelled on the axis.
    opts.axes[1].splits = [0, 50, 100];
    opts.axes[1].values = function (u, splits) {
      return splits.map(function (value) {
        return value + "%";
      });
    };
    var plot = new uPlot(opts, [xs, ys], host);
    var ro = attachResize(host, plot, RESOURCE_HEIGHT);
    track(host, plot, ro);
    return plot;
  }

  // ---- traffic charts ---------------------------------------------------------

  var TRAFFIC_HEIGHT = 80;

  /**
   * Full traffic chart: connections per bucket as a line with a light
   * area fill, and request errors as distinct points without a
   * connecting line. The y scale starts at zero with a minimum maximum
   * of 1, so empty traffic never divides by zero. Zero buckets render
   * a quiet empty host; one bucket shows as a single point at the
   * right edge of the ten-minute window. options: {ariaLabel}.
   */
  function createTrafficChart(host, buckets, options) {
    options = options || {};
    labelHost(host, options.ariaLabel);
    var theme = readTheme();
    buckets = buckets || [];
    if (buckets.length === 0) {
      // Quiet empty plot: a flat baseline, no canvas, no axes.
      host.classList.add("chart-empty");
      return null;
    }
    if (typeof uPlot === "undefined") return null; // module failed to load
    var xs = [];
    var conns = [];
    var errors = [];
    buckets.forEach(function (bucket) {
      var t = bucket && typeof bucket.t === "number" ? bucket.t : null;
      var count =
        bucket && typeof bucket.connections === "number" && isFinite(bucket.connections)
          ? bucket.connections
          : null;
      xs.push(t);
      conns.push(count);
      // Error marker position: the connection value when the bucket
      // has errors, null otherwise (no connecting line).
      errors.push(bucket && bucket.errors > 0 ? count : null);
    });

    var opts = baseOpts(theme, xRangeSeconds(buckets), TRAFFIC_HEIGHT,
      Math.floor(host.clientWidth) || 320);
    opts.series = [
      timeSeries(),
      {
        label: "Connections",
        stroke: theme.accent,
        width: 2,
        // Light area fill under the line.
        fill: withAlpha(theme.accent, "26"),
        points: {
          // A lone bucket must stay visible as a point.
          show: function (u, seriesIdx) {
            return u.data[0].length <= 1;
          },
        },
      },
      {
        label: "Request error",
        stroke: theme.critical,
        // No connecting line: paths returns null, points still draw.
        paths: function () {
          return null;
        },
        points: {
          show: function () {
            return true;
          },
          size: 8,
          width: 2,
          stroke: theme.critical,
          fill: theme.surface,
        },
      },
    ];
    // Zero at the bottom; the visible maximum, at least 1.
    opts.scales.y = {
      time: false,
      range: function (u, dataMin, dataMax) {
        return [0, Math.max(1, dataMax)];
      },
    };
    // Label only zero and the top of the scale; the chart is short.
    opts.axes[1].splits = function (u, axisIdx, min, max) {
      return [0, max];
    };
    opts.axes[1].values = function (u, splits) {
      return splits.map(function (value) {
        return String(Math.round(value));
      });
    };
    var plot = new uPlot(opts, [xs, conns, errors], host);
    var ro = attachResize(host, plot, TRAFFIC_HEIGHT);
    track(host, plot, ro);
    return plot;
  }

  globalThis.AgentCircusCharts = {
    createResourceChart: createResourceChart,
    createTrafficChart: createTrafficChart,
    destroyAll: destroyAll,
  };
})();
