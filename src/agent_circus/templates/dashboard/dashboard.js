/* agent-circus dashboard: polling and rendering. Plain ES2020, no
   framework. All DOM changes go through createElement/textContent (or
   replaceChildren); sandbox names and paths from msb are never parsed
   as HTML. */
/* global navigator, document, window, localStorage */
/* global AgentCircusMetricHistory */

"use strict";

(function () {
  // ---- browser protocol version -------------------------------------------

  // Copy of the version in agent_circus.browser_protocol (the
  // authoritative source). Increase it there and here only for a
  // breaking protocol change.
  var BROWSER_PROTOCOL_VERSION = 1;
  var INCOMPATIBLE_PROTOCOL_MESSAGE =
    "This page is incompatible with the running proxy. Reload the page.";

  // ---- formatting helpers -------------------------------------------------

  /** Format bytes as B, kB, MB, GB (base 1000, one decimal). */
  function fmtBytes(n) {
    if (n === null || n === undefined) return "-";
    if (n < 1000) return n + " B";
    var units = ["kB", "MB", "GB", "TB"];
    var value = n;
    for (var i = 0; i < units.length; i++) {
      value = value / 1000;
      if (value < 1000 || i === units.length - 1) {
        return value.toFixed(1) + " " + units[i];
      }
    }
    return n + " B";
  }

  /** Format a duration in seconds compactly: 45 s, 3 m, 2 h, 4 d. */
  function fmtDuration(seconds) {
    if (seconds === null || seconds === undefined) return "-";
    if (seconds < 60) return Math.floor(seconds) + " s";
    if (seconds < 3600) return Math.floor(seconds / 60) + " m";
    if (seconds < 86400) return Math.floor(seconds / 3600) + " h";
    return Math.floor(seconds / 86400) + " d";
  }

  /** Format an age: "12 s ago". */
  function fmtAgo(seconds) {
    if (seconds === null || seconds === undefined) return "-";
    return fmtDuration(seconds) + " ago";
  }

  /** Format an epoch timestamp as local HH:MM:SS. */
  function fmtClock(epoch) {
    if (epoch === null || epoch === undefined) return "-";
    var d = new Date(epoch * 1000);
    function two(x) {
      return String(x).padStart(2, "0");
    }
    return two(d.getHours()) + ":" + two(d.getMinutes()) + ":" + two(d.getSeconds());
  }

  // ---- state --------------------------------------------------------------

  var STORAGE_PREFIX = "agent-circus.";

  var state = {
    data: null, // last parsed /api/state payload
    lastFetchAt: null, // epoch ms of the last successful fetch
    paused: false,
    failed: false, // last fetch errored
    protocolError: null, // fatal protocol mismatch message, stops polling
    backoff: 0, // current retry delay in ms
    tab: "active", // active | recent | routes
    theme: "auto", // auto | light | dark
    openCards: new Set(), // sandbox names with an open details section
    route: { view: "overview" }, // or { view: "detail", sandbox: name }
    layout: "list", // list | cards (overview only)
  };

  // Per-sandbox resource history, built from the polled state answers.
  // The module is loaded before this script; a missing module only
  // disables the charts and the split CPU text, never the rest of the
  // page.
  var metricHelpers =
    typeof AgentCircusMetricHistory === "object" && AgentCircusMetricHistory
      ? AgentCircusMetricHistory
      : null;
  var history = metricHelpers ? metricHelpers.createHistory() : null;

  /** Record one state payload into the history store (no-op without it). */
  function recordHistory(data) {
    if (history) history.record(data);
  }

  /** History series of one sandbox, or an empty array. */
  function metricSeries(name, id, limit) {
    return history ? history.series(name, id, limit) : [];
  }

  // ---- API fetch and protocol check ---------------------------------------

  /** Fetch an API URL with the protocol header and no caching. */
  function fetchApi(url) {
    return fetch(url, {
      cache: "no-store",
      headers: {
        "X-Agent-Circus-Protocol-Version": String(BROWSER_PROTOCOL_VERSION),
      },
    });
  }

  /** True when a state answer speaks this page's protocol version. */
  function isCompatibleState(data) {
    return !!data && data.protocol_version === BROWSER_PROTOCOL_VERSION;
  }

  /** Enter the fatal mismatch state. Only a page reload recovers. */
  function setProtocolError() {
    state.protocolError = INCOMPATIBLE_PROTOCOL_MESSAGE;
  }

  /** Handle a protocol rejection from any API call. Returns true when
      the response was one, so the caller stops its request flow. */
  function handleProtocolRejection(response) {
    if (response.status !== 409) return false;
    setProtocolError();
    renderBanner(state.data);
    return true;
  }

  // ---- shell token and buttons ----------------------------------------------

  /** Store a token from the address hash and strip it from the URL. */
  function takeTokenFromHash() {
    var match = /(?:^#|[&?])token=([A-Za-z0-9_-]{32,})/.exec(window.location.hash || "");
    if (!match) return;
    try {
      localStorage.setItem(STORAGE_PREFIX + "shell-token", match[1]);
    } catch (e) {
      return;
    }
    var hash = window.location.hash;
    var start = match.index;
    var end = start + match[0].length;
    // Drop a separator (& or ?) directly before the token, if any.
    if (start > 0 && (hash[start - 1] === "&" || hash[start - 1] === "?")) {
      start -= 1;
    }
    var newHash = hash.slice(0, start) + hash.slice(end);
    window.history.replaceState(null, "", window.location.pathname +
      window.location.search + newHash);
  }

  function hasShellToken() {
    try {
      return !!localStorage.getItem(STORAGE_PREFIX + "shell-token");
    } catch (e) {
      return false;
    }
  }

  function shellEnabled(data) {
    return !!(data && data.proxy && data.proxy.shell && data.proxy.shell.enabled);
  }

  /** Shell link for a running managed sandbox (or a disabled button). */
  function shellButton(sandboxName, data) {
    if (!shellEnabled(data)) return null;
    if (!hasShellToken()) {
      var disabled = make("button", "copy-btn", "Shell");
      disabled.type = "button";
      disabled.disabled = true;
      disabled.title = "Open the dashboard with agent-circus dashboard to enable the shell";
      return disabled;
    }
    var link = make("a", "copy-btn", "Shell");
    link.href = "/shell?sandbox=" + encodeURIComponent(sandboxName);
    link.target = "_blank";
    link.rel = "noopener";
    return link;
  }

  // ---- routing --------------------------------------------------------------

  /** Parse the location hash into a route object. */
  function parseRoute(hash) {
    var match = /^#\/sandbox\/(.+)$/.exec(hash || "");
    if (!match) return { view: "overview" };
    try {
      return { view: "detail", sandbox: decodeURIComponent(match[1]) };
    } catch (e) {
      return { view: "overview" };
    }
  }

  /** URL of a sandbox's detail view. */
  function detailHref(name) {
    return "#/sandbox/" + encodeURIComponent(name);
  }

  /** Apply state.route to the DOM and restart polling for its scope. */
  function applyRoute() {
    takeTokenFromHash();
    var route = parseRoute(window.location.hash);
    var scopeChanged =
      route.view !== state.route.view ||
      (route.view === "detail" && route.sandbox !== state.route.sandbox);
    state.route = route;
    el("view-overview").hidden = route.view !== "overview";
    el("view-detail").hidden = route.view !== "detail";
    document.title =
      route.view === "detail"
        ? route.sandbox + " · agent-circus dashboard"
        : "agent-circus dashboard";
    window.scrollTo(0, 0);
    if (scopeChanged) state.data = null;
    scheduleFetch(0);
  }

  window.addEventListener("hashchange", applyRoute);

  function loadStored() {
    try {
      state.tab = localStorage.getItem(STORAGE_PREFIX + "tab") || state.tab;
      state.theme = localStorage.getItem(STORAGE_PREFIX + "theme") || state.theme;
      var stopped = localStorage.getItem(STORAGE_PREFIX + "show-stopped");
      var other = localStorage.getItem(STORAGE_PREFIX + "show-other");
      var filter = localStorage.getItem(STORAGE_PREFIX + "filter");
      var paused = localStorage.getItem(STORAGE_PREFIX + "paused");
      var layout = localStorage.getItem(STORAGE_PREFIX + "layout");
      if (stopped !== null) el("show-stopped").checked = stopped === "1";
      if (other !== null) el("show-other").checked = other === "1";
      if (filter !== null) el("filter").value = filter;
      if (paused !== null) state.paused = paused === "1";
      if (layout === "cards" || layout === "list") state.layout = layout;
    } catch (e) {
      /* localStorage may be unavailable; defaults are fine. */
    }
  }

  function store(key, value) {
    try {
      localStorage.setItem(STORAGE_PREFIX + key, value);
    } catch (e) {
      /* ignore */
    }
  }

  // ---- DOM helpers --------------------------------------------------------

  function el(id) {
    return document.getElementById(id);
  }

  /** Create an element with optional class, text and title. */
  function make(tag, className, text, title) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    if (title) node.title = title;
    return node;
  }

  /** Status pill: an icon in the status colour plus a plain-text label. */
  function pill(statusClass, icon, label) {
    var span = make("span", "st " + statusClass);
    span.append(make("span", "ic", icon), make("span", "lbl", label));
    return span;
  }

  /** Copy button that flashes "Copied" for 1.5 s. */
  function copyButton(text) {
    var btn = make("button", "copy-btn", "copy");
    btn.type = "button";
    btn.addEventListener("click", function () {
      navigator.clipboard.writeText(text).then(
        function () {
          btn.textContent = "Copied";
          btn.classList.add("copied");
          setTimeout(function () {
            btn.textContent = "copy";
            btn.classList.remove("copied");
          }, 1500);
        },
        function () {
          /* clipboard unavailable; nothing to do */
        }
      );
    });
    return btn;
  }

  /** Copy button for a hint command, prefixed "cd … && " in a code box. */
  function hintCopy(command) {
    var wrap = make("span");
    var code = make("code", null, command);
    wrap.append(code, copyButton(command));
    return wrap;
  }

  /** Hint rows of a sandbox (same look in cards and detail view). */
  function hintRows(sandbox) {
    var rows = make("div", "hint-rows");
    (sandbox.hints || []).forEach(function (hint) {
      var row = make("div", "hint-row " + hint.level);
      row.append(make("span", "text", hint.text), hintCopy(hint.command));
      rows.append(row);
    });
    return rows;
  }

  // ---- rendering ----------------------------------------------------------

  var SVG_NS = "http://www.w3.org/2000/svg";

  /**
   * Pointer and keyboard selection of the nearest chart point.
   *
   * Adds the chart's only hover hit region: one transparent overlay
   * rect over the whole plot, plus a crosshair line and a tooltip.
   * The pointer position maps to a timestamp in the visible range and
   * nearestPointIndex selects the valid point closest to it. Drawing
   * and selection share chartX, so the crosshair and the tooltip always
   * describe the same horizontal position. The svg becomes focusable;
   * focus selects the newest valid point, ArrowLeft and ArrowRight step
   * through valid points, and Escape hides the exact-point display.
   *
   * :param holder: positioned div that contains the svg and tooltip
   * :param svg: the chart svg; the crosshair and overlay are appended to it
   * :param points: chart points, oldest first
   * :param valueKey: property that must hold a finite number for the point to be selectable
   * :param bounds: chartTimeBounds result for the horizontal mapping
   * :param width: viewBox width of the svg
   * :param height: viewBox height of the svg
   * :param tipText: function(point) returning the tooltip text
   */
  function addChartSelection(holder, svg, points, valueKey, bounds, width, height, tipText) {
    var tooltip = make("div", "spark-tooltip");
    tooltip.style.display = "none";
    var crosshair = document.createElementNS(SVG_NS, "line");
    crosshair.setAttribute("y1", "0");
    crosshair.setAttribute("y2", String(height));
    crosshair.setAttribute("stroke", "var(--text-muted)");
    crosshair.setAttribute("stroke-width", "1");
    crosshair.setAttribute("vector-effect", "non-scaling-stroke");
    crosshair.style.display = "none";
    var overlay = document.createElementNS(SVG_NS, "rect");
    overlay.setAttribute("x", "0");
    overlay.setAttribute("y", "0");
    overlay.setAttribute("width", String(width));
    overlay.setAttribute("height", String(height));
    overlay.setAttribute("fill", "transparent");
    overlay.setAttribute("class", "chart-overlay");

    // Indexes of the points a user can select.
    var valid = [];
    points.forEach(function (point, i) {
      var value = point ? point[valueKey] : null;
      if (
        point &&
        typeof point.t === "number" && isFinite(point.t) &&
        typeof value === "number" && isFinite(value)
      ) {
        valid.push(i);
      }
    });
    var selected = -1;

    /** Show crosshair and tooltip for one point. Also used by the keyboard. */
    function select(index) {
      var point = points[index];
      if (!point) return;
      selected = index;
      var x = metricHelpers ? metricHelpers.chartX(point.t, bounds, width) : 0;
      crosshair.setAttribute("x1", x.toFixed(2));
      crosshair.setAttribute("x2", x.toFixed(2));
      crosshair.style.display = "";
      tooltip.textContent = tipText(point);
      tooltip.style.display = "block";
      // Keep the tooltip inside its holder: measure holder and tooltip,
      // then clamp the left position to the holder width.
      var holderWidth = holder.clientWidth;
      var tipWidth = tooltip.offsetWidth;
      var svgRect = svg.getBoundingClientRect();
      var pixelX = (x / width) * (svgRect.width || holderWidth);
      var left = Math.max(0, Math.min(pixelX - tipWidth / 2, holderWidth - tipWidth));
      tooltip.style.left = Math.round(left) + "px";
      tooltip.style.top = "0";
    }

    function hide() {
      tooltip.style.display = "none";
      crosshair.style.display = "none";
    }

    overlay.addEventListener("pointermove", function (event) {
      var rect = svg.getBoundingClientRect();
      if (rect.width <= 0) return;
      // SVG coordinate, then timestamp in the visible range.
      var svgX = ((event.clientX - rect.left) / rect.width) * width;
      var span = bounds.end - bounds.start;
      var timestamp = bounds.start + (svgX / width) * span;
      var index = metricHelpers
        ? metricHelpers.nearestPointIndex(points, timestamp, valueKey)
        : -1;
      if (index < 0) {
        hide();
        return;
      }
      select(index);
    });
    overlay.addEventListener("pointerleave", hide);

    svg.setAttribute("tabindex", "0");
    svg.addEventListener("focus", function () {
      if (valid.length > 0) select(valid[valid.length - 1]);
    });
    svg.addEventListener("blur", hide);
    svg.addEventListener("keydown", function (event) {
      if (valid.length === 0) return;
      if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        event.preventDefault();
        var pos = valid.indexOf(selected);
        if (pos < 0) pos = valid.length - 1;
        var next =
          event.key === "ArrowLeft"
            ? Math.max(0, pos - 1)
            : Math.min(valid.length - 1, pos + 1);
        select(valid[next]);
      } else if (event.key === "Escape") {
        hide();
      }
    });

    svg.append(crosshair);
    svg.append(overlay);
    holder.append(svg, tooltip);
  }

  /**
   * Visible totals line of the traffic panel: connections, bytes and
   * errors summed over the ten-minute window.
   */
  function trafficTotals(buckets) {
    var totalConn = 0;
    var totalBytes = 0;
    var totalErrors = 0;
    (buckets || []).forEach(function (b) {
      totalConn += b.connections;
      totalBytes += b.bytes;
      totalErrors += b.errors;
    });
    return (
      totalConn + " connections · " + fmtBytes(totalBytes) + " · " +
      totalErrors + " errors in 10 min"
    );
  }

  /** Compact legend of the traffic panel. */
  function trafficLegend() {
    var row = make("div", "chart-legend");
    row.append(legendItem("lg-line-area", "connections per 10 s"));
    var errors = make("span", "chart-legend-item");
    errors.append(make("span", "lg-mark lg-x", "×"), make("span", null, "request errors"));
    row.append(errors);
    return row;
  }

  /**
   * Traffic chart: line with a light filled area, × error marks, hover
   * selection, visible time range and legend. The vertical scale is
   * automatic with zero at the bottom and a minimum maximum of 1, so
   * empty traffic never divides by zero.
   */
  function sparkline(buckets) {
    var W = 240;
    var H = 48;
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("role", "img");
    var maxConn = metricHelpers
      ? metricHelpers.seriesPeak(buckets, "connections")
      : null;
    if (maxConn === null || maxConn < 1) maxConn = 1;
    var totalConn = 0;
    var totalBytes = 0;
    var totalErrors = 0;
    buckets.forEach(function (b) {
      totalConn += b.connections;
      totalBytes += b.bytes;
      totalErrors += b.errors;
    });
    svg.setAttribute(
      "aria-label",
      "Traffic: " + totalConn + " connections, " + totalErrors +
        " errors, " + fmtBytes(totalBytes) + " in 10 minutes"
    );

    // The window is fixed and ends at the newest bucket; drawing and
    // selection share these timestamp positions (see chartX in
    // dashboard-metrics.js).
    var bounds = metricHelpers
      ? metricHelpers.chartTimeBounds(buckets)
      : { start: 0, end: 1 };
    function x(t) {
      return metricHelpers ? metricHelpers.chartX(t, bounds, W) : 0;
    }
    function y(v) {
      return H - (v / maxConn) * (H - 4) - 2;
    }

    if (buckets.length === 0) {
      // Quiet empty plot: a flat baseline, no line, area or marks.
      var base = document.createElementNS(SVG_NS, "line");
      base.setAttribute("x1", "0");
      base.setAttribute("x2", String(W));
      base.setAttribute("y1", String(H - 2));
      base.setAttribute("y2", String(H - 2));
      base.setAttribute("stroke", "var(--border)");
      base.setAttribute("stroke-width", "1");
      base.setAttribute("vector-effect", "non-scaling-stroke");
      svg.append(base);
    } else if (buckets.length === 1) {
      // One bucket sits at the right edge of the ten-minute window; a
      // dot stays visible where a line or area would collapse.
      var only = buckets[0];
      var dot = document.createElementNS(SVG_NS, "circle");
      dot.setAttribute("cx", (x(only.t) - 2).toFixed(2));
      dot.setAttribute("cy", y(only.connections).toFixed(2));
      dot.setAttribute("r", "2.5");
      dot.setAttribute("fill", "var(--accent)");
      svg.append(dot);
      if (only.errors > 0) svg.append(errorMark(x(only.t) - 2, H - 5));
    } else {
      // Area fill at 15 % opacity.
      var area = document.createElementNS(SVG_NS, "polygon");
      var points = "0," + H;
      buckets.forEach(function (b) {
        points += " " + x(b.t).toFixed(2) + "," + y(b.connections).toFixed(2);
      });
      points += " " + W + "," + H;
      area.setAttribute("points", points);
      area.setAttribute("fill", "var(--accent)");
      area.setAttribute("fill-opacity", "0.15");
      svg.append(area);

      // 2 px line.
      var line = document.createElementNS(SVG_NS, "polyline");
      var lpoints = "";
      buckets.forEach(function (b) {
        lpoints +=
          x(b.t).toFixed(2) + "," + y(b.connections).toFixed(2) + " ";
      });
      line.setAttribute("points", lpoints.trim());
      line.setAttribute("fill", "none");
      line.setAttribute("stroke", "var(--accent)");
      line.setAttribute("stroke-width", "2");
      line.setAttribute("stroke-linejoin", "round");
      line.setAttribute("vector-effect", "non-scaling-stroke");
      svg.append(line);

      // Error marks: a small × above the baseline for each error bucket.
      buckets.forEach(function (b) {
        if (b.errors > 0) {
          svg.append(errorMark(x(b.t), H - 5));
        }
      });
    }

    // One overlay for the whole plot; selection by timestamp.
    var holder = make("div", "spark-holder");
    addChartSelection(
      holder,
      svg,
      buckets,
      "connections",
      bounds,
      W,
      H,
      function (b) {
        return (
          fmtClock(b.t) + " · " + b.connections + " connections · " +
          b.errors + " errors · " + fmtBytes(b.bytes)
        );
      }
    );
    // Visible time range and legend; no pointer needed to read them.
    var block = make("div", "spark-block");
    block.append(holder, sparkTimeLabels(), trafficLegend());
    return block;
  }

  /**
   * Small × error mark built from two crossed lines, so it keeps its
   * shape in the stretched svg.
   */
  function errorMark(cx, cy) {
    var group = document.createElementNS(SVG_NS, "g");
    group.setAttribute("stroke", "var(--critical)");
    group.setAttribute("stroke-width", "1");
    [
      [cx - 2.5, cy - 2.5, cx + 2.5, cy + 2.5],
      [cx - 2.5, cy + 2.5, cx + 2.5, cy - 2.5],
    ].forEach(function (coords) {
      var part = document.createElementNS(SVG_NS, "line");
      part.setAttribute("x1", String(coords[0]));
      part.setAttribute("y1", String(coords[1]));
      part.setAttribute("x2", String(coords[2]));
      part.setAttribute("y2", String(coords[3]));
      part.setAttribute("vector-effect", "non-scaling-stroke");
      group.append(part);
    });
    return group;
  }

  // ---- resource metrics ------------------------------------------------------

  /** Format a percent value compactly: "40%", "4.5%", "-". */
  function fmtPercent(p) {
    if (p === null || p === undefined || !isFinite(p)) return "-";
    var rounded = p < 10 ? Math.round(p * 10) / 10 : Math.round(p);
    return rounded + "%";
  }

  /** Clamp a percent to the fixed 0..100 plot scale. */
  function clampPercent(p) {
    return Math.max(0, Math.min(100, p));
  }

  /**
   * Current one-line text of a metric, or null when unavailable.
   * CPU percent is the share of the allocated cores, so 80 across two
   * cores is "40% capacity · 0.8 of 2 cores" (see cpuUsage in
   * dashboard-metrics.js, the authoritative formula).
   */
  function metricCurrentText(id, res) {
    if (!res) return null;
    if (id === "cpu") {
      if (res.cpu_percent === null || res.cpu_percent === undefined) return null;
      var usage = metricHelpers
        ? metricHelpers.cpuUsage(res.cpu_percent, res.cpu_count)
        : null;
      if (usage) {
        return (
          fmtPercent(usage.capacity_percent) + " capacity · " +
          (Math.round(usage.used_cores * 10) / 10) +
          " of " + res.cpu_count + " cores"
        );
      }
      // Without a core count only the across-cores value is truthful.
      return fmtPercent(res.cpu_percent) + " core use";
    }
    if (id === "memory") {
      if (res.memory_used_bytes === null || res.memory_limit_bytes === null) {
        return null;
      }
      return (
        fmtBytes(res.memory_used_bytes) + " used, " +
        fmtBytes(res.memory_available_bytes) + " available"
      );
    }
    var diskId = id.indexOf("disk:") === 0 ? id.slice(5) : null;
    if (diskId) {
      var disk = (res.disks || []).find(function (d) {
        return d.id === diskId;
      });
      if (!disk) return null;
      return (
        fmtBytes(disk.used_bytes) + " used, " +
        fmtBytes(disk.available_bytes) + " available"
      );
    }
    return null;
  }

  /** Tooltip text of one history point. */
  function metricPointTip(id, point) {
    var text = fmtClock(point.t) + " · " + fmtPercent(point.percent);
    if (point.used_bytes !== null) {
      text +=
        " · " + fmtBytes(point.used_bytes) + " used, " +
        fmtBytes(point.available_bytes) + " avail";
    }
    return text;
  }

  /**
   * Percent values that get a horizontal guide line on detailed
   * resource charts; the labels echo them in plain HTML text.
   */
  var GUIDE_LINES = [0, 50, 100];

  /**
   * One legend entry: a visible mark shape plus its label.
   */
  function legendItem(markClass, text) {
    var item = make("span", "chart-legend-item");
    item.append(make("span", "lg-mark " + markClass), make("span", null, text));
    return item;
  }

  /**
   * Shared legend of the resource use section. One copy at the start
   * of the section explains all charts below it.
   */
  function resourceLegend() {
    var row = make("div", "chart-legend");
    row.append(legendItem("lg-line", "Line: used capacity"));
    row.append(legendItem("lg-guides", "Guides: 0%, 50%, 100%"));
    row.append(legendItem("lg-break", "Break: no sample"));
    return row;
  }

  /** Left and right edge time labels under a chart plot. */
  function sparkTimeLabels() {
    var row = make("div", "spark-time-labels");
    row.append(make("span", null, "10 min ago"), make("span", null, "now"));
    return row;
  }

  /**
   * Detailed chart frame: the stretched svg plus HTML guide labels
   * (normal text, so the browser does not stretch the letters) and the
   * visible time range below the plot.
   */
  function framedChart(holder) {
    var plot = make("div", "res-plot");
    var labels = make("div", "res-guide-labels");
    GUIDE_LINES.slice()
      .reverse()
      .forEach(function (value) {
        labels.append(make("span", null, value + "%"));
      });
    plot.append(labels, holder);
    var wrap = make("div", "res-plot-wrap");
    wrap.append(plot, sparkTimeLabels());
    return wrap;
  }

  /**
   * Percent line chart on a fixed 0..100 scale.
   * Points are history series items; a gap_before or missing percent
   * starts a new path. opts: {width, height, strokeWidth, fixedSize,
   * ariaLabel, tooltip, guides, frame}. guides "full" draws 0/50/100
   * guide lines, "mid" a light 50% reference line. frame wraps the
   * chart in the detailed layout with guide and time labels.
   * Returns the chart node (svg, or a holder div with tooltip when
   * opts.tooltip is set, framed when opts.frame is set).
   */
  function percentChart(points, opts) {
    var W = opts.width;
    var H = opts.height;
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("role", "img");
    if (opts.fixedSize) {
      svg.setAttribute("width", String(W));
      svg.setAttribute("height", String(H));
    }
    svg.setAttribute("aria-label", opts.ariaLabel || "chart");
    // The window is fixed and ends at the newest point; see
    // chartTimeBounds in dashboard-metrics.js.
    var bounds = metricHelpers
      ? metricHelpers.chartTimeBounds(points)
      : { start: 0, end: 1 };
    function x(point) {
      return metricHelpers ? metricHelpers.chartX(point.t, bounds, W) : 0;
    }
    function y(percent) {
      return H - (clampPercent(percent) / 100) * (H - 4) - 2;
    }
    // Horizontal guide lines under the data line.
    if (opts.guides === "full" || opts.guides === "mid") {
      var values = opts.guides === "full" ? GUIDE_LINES : [50];
      values.forEach(function (value) {
        var guide = document.createElementNS(SVG_NS, "line");
        guide.setAttribute("x1", "0");
        guide.setAttribute("x2", String(W));
        guide.setAttribute("y1", y(value).toFixed(2));
        guide.setAttribute("y2", y(value).toFixed(2));
        guide.setAttribute("stroke", "var(--border)");
        guide.setAttribute("stroke-width", "1");
        guide.setAttribute("vector-effect", "non-scaling-stroke");
        svg.append(guide);
      });
    }
    // One polyline per gap-free run of valid points.
    var run = [];
    function flushRun() {
      if (run.length < 1) return;
      var line = document.createElementNS(SVG_NS, "polyline");
      var pts = "";
      run.forEach(function (point) {
        pts += x(point).toFixed(2) + "," + y(point.percent).toFixed(2) + " ";
      });
      line.setAttribute("points", pts.trim());
      line.setAttribute("fill", "none");
      line.setAttribute("stroke", "var(--accent)");
      line.setAttribute("stroke-width", String(opts.strokeWidth || 2));
      line.setAttribute("stroke-linejoin", "round");
      line.setAttribute("vector-effect", "non-scaling-stroke");
      svg.append(line);
      run = [];
    }
    points.forEach(function (point) {
      if (
        point.percent === null ||
        point.percent === undefined ||
        !isFinite(point.percent) ||
        point.gap_before
      ) {
        flushRun();
      }
      if (point.percent !== null && point.percent !== undefined && isFinite(point.percent)) {
        run.push(point);
      }
    });
    flushRun();
    if (!opts.tooltip) return svg;

    // One overlay for the whole plot; selection by timestamp (detail charts).
    var holder = make("div", "spark-holder");
    addChartSelection(
      holder,
      svg,
      points,
      "percent",
      bounds,
      W,
      H,
      function (point) {
        return metricPointTip(opts.metricId, point);
      }
    );
    return opts.frame ? framedChart(holder) : holder;
  }

  var METRIC_LABELS = {
    cpu: "CPU",
    memory: "Memory",
    "disk:root": "Root disk",
    "disk:docker": "Docker disk",
  };

  /**
   * One compact resource row: label, current text, sparkline.
   * Returns null when the metric has neither a current value nor history.
   */
  function metricRow(sandboxName, id, res) {
    var points = metricSeries(sandboxName, id, 60);
    var current = metricCurrentText(id, res);
    if (!current && points.length === 0) return null;
    var row = make("div", "res-row");
    row.append(make("span", "res-label", METRIC_LABELS[id] || id));
    row.append(make("span", "res-value", current || "-"));
    if (points.length > 0) {
      row.append(
        percentChart(points, {
          width: 90,
          height: 18,
          strokeWidth: 1.5,
          fixedSize: true,
          guides: "mid",
          ariaLabel:
            (METRIC_LABELS[id] || id) + " over the last 10 minutes, currently " +
            fmtPercent(points[points.length - 1].percent),
        })
      );
    }
    return row;
  }

  /** Compact resource area of a sandbox card (null without data). */
  function renderCardResources(sandbox) {
    var res = sandbox.resources;
    if (!res) return null;
    var ids = ["cpu", "memory", "disk:root", "disk:docker"];
    var rows = make("div", "res-rows");
    var any = false;
    ids.forEach(function (id) {
      var row = metricRow(sandbox.name, id, res);
      if (row) {
        rows.append(row);
        any = true;
      }
    });
    return any ? rows : null;
  }

  function renderKpis(data) {
    var sandboxes = data.sandboxes || [];
    var managed = sandboxes.filter(function (s) {
      return s.managed;
    });
    var running = managed.filter(function (s) {
      return s.running;
    });
    var stopped = managed.length - running.length;

    var ks = el("kpi-sandboxes");
    ks.replaceChildren(
      make("div", "kpi-label", "Sandboxes"),
      make("div", "kpi-value", running.length + " / " + managed.length),
      make(
        "div",
        "kpi-sub",
        stopped > 0 ? stopped + " stopped" : "all running"
      )
    );

    var daemons = [];
    running.forEach(function (s) {
      (s.daemons || []).forEach(function (d) {
        daemons.push(d);
      });
    });
    var healthy = daemons.filter(isHealthy).length;
    var failed = daemons.filter(function (d) {
      return d.state === "failed";
    }).length;
    var kd = el("kpi-daemons");
    var kdSub = make("div", "kpi-sub", daemons.length + " daemons");
    if (failed > 0) {
      kdSub = make("div", "kpi-sub", "");
      kdSub.append(make("span", "failed", failed + " failed"));
    }
    kd.replaceChildren(
      make("div", "kpi-label", "Daemons"),
      make("div", "kpi-value", healthy + " / " + daemons.length),
      kdSub
    );

    var traffic = data.traffic || { active: [], series: { buckets: [] } };
    var buckets = (traffic.series && traffic.series.buckets) || [];
    var inTenMin = buckets.reduce(function (sum, b) {
      return sum + b.connections;
    }, 0);
    var ka = el("kpi-active");
    ka.replaceChildren(
      make("div", "kpi-label", "Active connections"),
      make("div", "kpi-value", String((traffic.active || []).length)),
      make("div", "kpi-sub", inTenMin + " in the last 10 min")
    );

    var kt = el("kpi-traffic");
    kt.replaceChildren(
      make("div", "kpi-label", "Traffic"),
      sparkline(buckets),
      make("div", "kpi-sub", trafficTotals(buckets))
    );
  }

  /** Sandbox headline pill from its router state and hints. */
  function sandboxPill(sandbox) {
    if (!sandbox.running) {
      return pill("st-neutral", "○", "Stopped");
    }
    var levels = (sandbox.hints || []).map(function (h) {
      return h.level;
    });
    if (levels.indexOf("error") >= 0) return pill("st-critical", "✕", "Problem");
    if (levels.indexOf("warning") >= 0) return pill("st-serious", "!", "Attention");
    return pill("st-good", "✓", "Running");
  }

  /** Healthy daemon: running and (not exposed or port answers). */
  function isHealthy(d) {
    return d.state === "running" && (!d.exposed || d.reachable !== false);
  }

  function daemonPill(d) {
    if (isHealthy(d)) {
      return pill("st-good", "✓", d.exposed ? "running" : "running (hidden)");
    }
    if (d.state === "starting") return pill("st-warning", "◐", "starting");
    if (d.state === "stopping") return pill("st-warning", "◐", "stopping");
    if (d.state === "running" && d.reachable === false) {
      return pill("st-serious", "!", "no port");
    }
    if (d.state === "failed") return pill("st-critical", "✕", "failed");
    if (d.state === "stopped") return pill("st-neutral", "○", "stopped");
    return pill("st-neutral", "?", "unknown");
  }

  function renderSandboxCard(sandbox, now, filter, activeByRoute) {
    var card = make("article", "card");
    var head = make("div", "card-head");
    var nameLink = make("a", "card-name", sandbox.name, "Open the detail view");
    nameLink.href = detailHref(sandbox.name);
    head.append(
      nameLink,
      sandboxPill(sandbox)
    );
    var shell = shellButton(sandbox.name, state.data);
    if (shell) head.append(shell);
    head.append(
      make("span", "spacer"),
      make(
        "span",
        "card-age",
        sandbox.created_at ? fmtAgo(now - sandbox.created_at) : "-"
      )
    );
    card.append(head);

    var ws = make("div", "card-workspace");
    if (sandbox.workspace) {
      ws.append(make("span", "path", sandbox.workspace), copyButton(sandbox.workspace));
    } else {
      ws.append(make("span", "path", "workspace unknown"));
    }
    card.append(ws);

    var resArea = renderCardResources(sandbox);
    if (resArea) card.append(resArea);

    (sandbox.daemons || []).forEach(function (d) {
      var row = make("div", "daemon-row");
      row.append(daemonPill(d), make("span", "name", d.name));
      if (d.exposed && d.port !== null) {
        row.append(make("span", "port", ":" + d.port));
      }
      if (d.exposed && d.url) {
        var link = make("a", null, "open ↗", d.url);
        link.href = d.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        row.append(link);
      }
      if (d.uptime_s !== null && d.uptime_s !== undefined) {
        row.append(make("span", "port", "up " + fmtDuration(d.uptime_s)));
      }
      if (d.state === "running" && d.exposed) {
        var active = activeByRoute[sandbox.name + "/" + d.name];
        if (active !== undefined) {
          row.append(make("span", "port", active + " active conn"));
        }
      }
      if (sandbox.running) {
        row.append(logsButton(sandbox.name, d.name));
      }
      card.append(row);
    });

    (sandbox.hints || []).forEach(function (hint) {
      var row = make("div", "hint-row " + hint.level);
      row.append(make("span", "text", hint.text), hintCopy(hint.command));
      card.append(row);
    });
    // (hint rows are built inline here to keep the card flat; see hintRows)

    if (sandbox.ports && sandbox.ports.length > 0) {
      var fwd = make(
        "div",
        "forwards",
        "forwards: " +
          sandbox.ports
            .map(function (p) {
              return p.host + ":" + p.host_port + "->" + p.guest_port + "/" + p.protocol;
            })
            .join(", ")
      );
      card.append(fwd);
    }

    if (sandbox.running) {
      var logRow = make("div", "daemon-row");
      logRow.append(logsButton(sandbox.name, "_router", "Router log"));
      card.append(logRow);
    }
    return card;
  }

  function matchesFilter(sandbox, filter) {
    if (!filter) return true;
    var needle = filter.toLowerCase();
    if (sandbox.name.toLowerCase().indexOf(needle) >= 0) return true;
    if (sandbox.workspace && sandbox.workspace.toLowerCase().indexOf(needle) >= 0) {
      return true;
    }
    return (sandbox.daemons || []).some(function (d) {
      return d.name.toLowerCase().indexOf(needle) >= 0;
    });
  }

  // ---- list view ------------------------------------------------------------

  /** Small 80x20 sparkline of connections per bucket. */
  function miniSparkline(counts, label) {
    var W = 80;
    var H = 20;
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("width", "80");
    svg.setAttribute("height", "20");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", label);
    var max = 1;
    counts.forEach(function (c) {
      if (c > max) max = c;
    });
    var allZero = counts.every(function (c) {
      return c === 0;
    });
    var line = document.createElementNS(SVG_NS, "polyline");
    var points = "";
    counts.forEach(function (c, i) {
      var x = (i / (counts.length - 1)) * W;
      var y = allZero ? H - 1 : H - (c / max) * (H - 2) - 1;
      points += x.toFixed(2) + "," + y.toFixed(2) + " ";
    });
    line.setAttribute("points", points.trim());
    line.setAttribute("fill", "none");
    line.setAttribute("stroke", allZero ? "var(--border)" : "var(--accent)");
    line.setAttribute("stroke-width", "1.5");
    line.setAttribute("stroke-linejoin", "round");
    svg.append(line);
    return svg;
  }

  /** Worst daemon state of a sandbox, as a list icon (or null). */
  function worstDaemonIcon(daemons) {
    var states = daemons.map(function (d) {
      return d.state === "running" && d.exposed && d.reachable === false
        ? "no-port"
        : d.state;
    });
    if (states.indexOf("failed") >= 0) return ["✕", "st-critical", "a daemon failed"];
    if (states.indexOf("no-port") >= 0) return ["!", "st-serious", "a daemon port is closed"];
    if (states.indexOf("starting") >= 0 || states.indexOf("stopping") >= 0) {
      return ["◐", "st-warning", "a daemon is starting or stopping"];
    }
    return null;
  }

  /** Worst hint level of a sandbox, as an icon + count (or null). */
  function worstHint(hints) {
    if (!hints || hints.length === 0) return null;
    var errors = hints.filter(function (h) {
      return h.level === "error";
    }).length;
    if (errors > 0) return ["✕", "st-critical", errors, hints[0].text];
    var warnings = hints.filter(function (h) {
      return h.level === "warning";
    }).length;
    if (warnings > 0) return ["!", "st-serious", warnings, hints[0].text];
    return ["i", "st-good", hints.length, hints[0].text];
  }

  /** Short list-view text of a metric, or "-" when unavailable. */
  function metricListText(id, res) {
    if (!res) return "-";
    if (id === "cpu") {
      // Show a capacity share only when the core count is known; a
      // bare across-cores percent would read as a false capacity.
      var usage = metricHelpers
        ? metricHelpers.cpuUsage(res.cpu_percent, res.cpu_count)
        : null;
      return usage ? fmtPercent(usage.capacity_percent) : "-";
    }
    if (id === "memory") {
      var used = res.memory_used_bytes;
      var limit = res.memory_limit_bytes;
      if (used === null || limit === null || limit <= 0) return "-";
      return fmtPercent((100 * used) / limit) + " · " + fmtBytes(used);
    }
    return null; // disks are stacked separately
  }

  /** Mini row of one disk for the Storage cell, or null. */
  function diskListRow(res, diskId, label) {
    var disk = res
      ? (res.disks || []).find(function (d) {
          return d.id === diskId;
        })
      : null;
    if (!disk) return null;
    var row = make("div", "res-disk-row");
    row.append(make("span", "res-label", label));
    var total = disk.used_bytes + disk.available_bytes;
    var pct = total > 0 ? (100 * disk.used_bytes) / total : null;
    row.append(
      make("span", "res-value", fmtPercent(pct) + " · " + fmtBytes(disk.used_bytes))
    );
    return row;
  }

  /**
   * Columns of the sandbox overview table: cls is the stable cell
   * class, label is the visible header text and the data-label of each
   * data cell. The actions header is blank on screen; its cells still
   * carry the "Details" label for the stacked narrow layout.
   */
  var SANDBOX_COLUMNS = [
    { cls: "col-status", label: "Status" },
    { cls: "col-name", label: "Name" },
    { cls: "col-workspace", label: "Workspace" },
    { cls: "col-daemons", label: "Daemons" },
    { cls: "col-problems", label: "Problems" },
    { cls: "col-cpu", label: "CPU" },
    { cls: "col-memory", label: "Memory" },
    { cls: "col-storage", label: "Storage" },
    { cls: "col-active", label: "Active", num: true },
    { cls: "col-traffic", label: "Traffic" },
    { cls: "col-age", label: "Age" },
    { cls: "col-actions", label: "Details", head: "" },
  ];

  /** Header cell of one sandbox column. */
  function headCell(col) {
    var cls = col.num ? col.cls + " num" : col.cls;
    return make("th", cls, col.head === undefined ? col.label : col.head);
  }

  /** Data cell of one sandbox column, labelled for the narrow layout. */
  function listCell(col) {
    var td = make("td", col.num ? col.cls + " num" : col.cls);
    td.setAttribute("data-label", col.label);
    return td;
  }

  function renderSandboxList(visible, data, now) {
    var bySandbox = (data.traffic || {}).by_sandbox || {};
    var COLS = SANDBOX_COLUMNS;
    var wrap = make("div", "table-wrap sandbox-table-wrap");
    var table = document.createElement("table");
    table.className = "sandbox-list";
    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    COLS.forEach(function (col) {
      headRow.append(headCell(col));
    });
    thead.append(headRow);
    var tbody = document.createElement("tbody");
    visible.forEach(function (s) {
      var tr = document.createElement("tr");
      tr.className = "clickable";
      tr.addEventListener("click", function (event) {
        if (event.target.closest("a, button")) return;
        window.location.hash = detailHref(s.name);
      });

      var statusCell = listCell(COLS[0]);
      statusCell.append(sandboxPill(s));

      var nameCell = listCell(COLS[1]);
      var nameLink = make("a", "mono", s.name, "Open the detail view");
      nameLink.href = detailHref(s.name);
      nameCell.append(nameLink);

      var wsCell = listCell(COLS[2]);
      wsCell.classList.add("mono");
      wsCell.textContent = s.workspace || "-";
      if (s.workspace) wsCell.title = s.workspace;

      var daemonCell = listCell(COLS[3]);
      if (!s.running) {
        daemonCell.append(make("span", null, "-"));
      } else {
        var daemons = s.daemons || [];
        var healthy = daemons.filter(isHealthy).length;
        daemonCell.append(
          make("span", null, healthy + " / " + daemons.length)
        );
        var worst = worstDaemonIcon(daemons);
        if (worst) {
          daemonCell.append(make("span", "ic " + worst[1], worst[0], worst[2]));
        }
      }

      var problems = listCell(COLS[4]);
      var hint = worstHint(s.hints);
      if (hint) {
        problems.append(
          make("span", "ic " + hint[1], hint[0] + " " + hint[2], hint[3])
        );
      }

      var summary = bySandbox[s.name];
      var res = s.resources;
      var cpuCell = listCell(COLS[5]);
      cpuCell.textContent = metricListText("cpu", res) || "-";
      var memoryCell = listCell(COLS[6]);
      memoryCell.textContent = metricListText("memory", res) || "-";
      var storageCell = listCell(COLS[7]);
      var rootRow = diskListRow(res, "root", "Root");
      var dockerRow = diskListRow(res, "docker", "Docker");
      if (rootRow) storageCell.append(rootRow);
      if (dockerRow) storageCell.append(dockerRow);
      if (!rootRow && !dockerRow) storageCell.append(make("span", null, "-"));

      var activeCell = listCell(COLS[8]);
      activeCell.textContent = String(summary ? summary.active : 0);

      var trafficCell = listCell(COLS[9]);
      var spark = summary ? summary.spark : null;
      var counts = spark && spark.length === 60 ? spark : new Array(60).fill(0);
      trafficCell.append(
        miniSparkline(
          counts,
          (summary ? summary.connections : 0) + " connections in 10 minutes"
        )
      );

      var ageCell = listCell(COLS[10]);
      ageCell.textContent = s.created_at ? fmtAgo(now - s.created_at) : "-";

      var moreCell = listCell(COLS[11]);
      var moreLink = make("a", null, "Details →", "Open the detail view");
      moreLink.href = detailHref(s.name);
      moreCell.append(moreLink);
      var shell = shellButton(s.name, state.data);
      if (shell) moreCell.append(shell);

      tr.append(
        statusCell,
        nameCell,
        wsCell,
        daemonCell,
        problems,
        cpuCell,
        memoryCell,
        storageCell,
        activeCell,
        trafficCell,
        ageCell,
        moreCell
      );
      tbody.append(tr);
    });
    table.append(thead, tbody);
    wrap.append(table);
    return wrap;
  }

  function renderSandboxes(data, now) {
    var filter = el("filter").value.trim();
    var showStopped = el("show-stopped").checked;
    var showOther = el("show-other").checked;
    var activeByRoute = {};
    ((data.traffic || {}).routes || []).forEach(function (r) {
      activeByRoute[r.sandbox + "/" + r.daemon] = r.active;
    });
    var visible = (data.sandboxes || []).filter(function (s) {
      if (!showOther && !s.managed) return false;
      if (!s.running && !showStopped) return false;
      return matchesFilter(s, filter);
    });
    var wrap = el("sandboxes");
    if (visible.length === 0) {
      wrap.className = "cards";
      wrap.replaceChildren(
        make("div", "empty", "No sandboxes match. Start one with: agent-circus up")
      );
      return;
    }
    if (state.layout === "cards") {
      wrap.className = "cards";
      wrap.replaceChildren(
        ...visible.map(function (s) {
          return renderSandboxCard(s, now, filter, activeByRoute);
        })
      );
    } else {
      wrap.className = "list";
      wrap.replaceChildren(renderSandboxList(visible, data, now));
    }
  }

  /** HTTP status chip class from the state mapping. */
  function statusChip(record) {
    if (record.status === null || record.status === undefined) {
      return make("span", "chip", "-");
    }
    var cls = "";
    if (record.status === 101) {
      var ws = make("span", "chip", "101 WS");
      return ws;
    }
    if (record.status >= 500 || record.outcome === "rejected") cls = "st-critical";
    else if (record.status >= 400) cls = "st-warning";
    var chip = make("span", "chip " + cls, String(record.status));
    if (record.error) chip.title = record.error;
    return chip;
  }

  function connRow(record, now, opts) {
    var tr = document.createElement("tr");
    if (record.outcome === "open") tr.className = "open-row";
    var time = make("td", null, fmtClock(record.started_at));
    var target = make("td", "mono");
    if (record.daemon && record.sandbox) {
      target.append(make("span", null, record.daemon + "."));
      if (opts.showSandbox) {
        var link = make("a", null, record.sandbox, "Open the detail view");
        link.href = detailHref(record.sandbox);
        target.append(link);
      } else {
        target.append(make("span", null, record.sandbox));
      }
    } else {
      target.append(make("span", null, record.host || "-"));
    }
    var request = make(
      "td",
      "request",
      (record.method || "-") + " " + (record.path || "-")
    );
    if (record.method && record.path) {
      request.title = record.method + " " + record.path;
    }
    var status = make("td");
    status.append(statusChip(record));
    var up = make("td", "num", fmtBytes(record.bytes_up));
    var down = make("td", "num", fmtBytes(record.bytes_down));
    var duration = make(
      "td",
      null,
      record.outcome === "open" ? "open " : fmtDuration(record.duration_s)
    );
    if (record.outcome === "open") {
      var pulse = make("span", "pulse");
      duration.prepend(pulse);
    }
    tr.append(time, target, request, status, up, down, duration);
    return tr;
  }

  var CONN_HEADERS = ["Time", "Target", "Request", "Status", "↑", "↓", "Duration"];

  function connTable(records, now, opts) {
    var wrap = make("div", "table-wrap");
    var table = document.createElement("table");
    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    CONN_HEADERS.forEach(function (h, i) {
      headRow.append(make("th", i >= 4 && i <= 5 ? "num" : null, h));
    });
    thead.append(headRow);
    var tbody = document.createElement("tbody");
    records.forEach(function (r) {
      tbody.append(connRow(r, now, opts));
    });
    table.append(thead, tbody);
    wrap.append(table);
    return wrap;
  }

  function routeTable(routes, now, opts) {
    var wrap = make("div", "table-wrap");
    var table = document.createElement("table");
    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    ["Route", "Active", "Total", "Errors", "↑", "↓", "Last seen"].forEach(
      function (h, i) {
        headRow.append(make("th", i >= 1 && i <= 5 ? "num" : null, h));
      }
    );
    thead.append(headRow);
    var tbody = document.createElement("tbody");
    routes.forEach(function (r) {
      var tr = document.createElement("tr");
      var route = make("td", "mono");
      route.append(make("span", null, r.daemon + "."));
      if (opts.showSandbox) {
        var link = make("a", null, r.sandbox, "Open the detail view");
        link.href = detailHref(r.sandbox);
        route.append(link);
      } else {
        route.append(make("span", null, r.sandbox));
      }
      tr.append(
        route,
        make("td", "num", String(r.active)),
        make("td", "num", String(r.total)),
        make("td", "num", String(r.errors)),
        make("td", "num", fmtBytes(r.bytes_up)),
        make("td", "num", fmtBytes(r.bytes_down)),
        make("td", null, r.last_at ? fmtAgo(now - r.last_at) : "-")
      );
      tbody.append(tr);
    });
    table.append(thead, tbody);
    wrap.append(table);
    return wrap;
  }

  /** Render the connection tabs and table into the given elements. */
  function renderConnections(traffic, tabsEl, targetEl, opts) {
    var tabDefs = [
      ["active", "Active (" + (traffic.active || []).length + ")"],
      ["recent", "Recent (" + (traffic.recent || []).length + ")"],
      ["routes", "By route"],
    ];
    tabsEl.replaceChildren(
      ...tabDefs.map(function (def) {
        var btn = make("button", "tab", def[1]);
        btn.type = "button";
        btn.setAttribute("role", "tab");
        btn.setAttribute("aria-selected", state.tab === def[0] ? "true" : "false");
        btn.addEventListener("click", function () {
          state.tab = def[0];
          store("tab", def[0]);
          renderConnections(traffic, tabsEl, targetEl, opts);
        });
        return btn;
      })
    );
    var now = Date.now() / 1000;
    if (state.tab === "routes") {
      var routes = traffic.routes || [];
      if (routes.length === 0) {
        targetEl.replaceChildren(
          make("div", "empty", opts.recentEmptyText)
        );
      } else {
        targetEl.replaceChildren(routeTable(routes, now, opts));
      }
      return;
    }
    var records = traffic[state.tab] || [];
    if (records.length === 0) {
      var emptyText =
        state.tab === "active" ? "No open connections." : opts.recentEmptyText;
      targetEl.replaceChildren(make("div", "empty", emptyText));
      return;
    }
    targetEl.replaceChildren(connTable(records, now, opts));
  }

  function renderFooter(data) {
    el("footer").replaceChildren(
      make("span", "mono", data.proxy.url_pattern),
      make("span", null, "v" + data.proxy.version),
      make("span", null, "local only")
    );
    el("proxy-label").textContent = "proxy :" + data.proxy.port;
  }

  function renderBanner(data) {
    var banner = el("banner");
    if (state.protocolError) {
      banner.hidden = false;
      banner.className = "banner serious";
      banner.textContent = state.protocolError;
      return;
    }
    if (state.failed) {
      banner.hidden = false;
      banner.className = "banner serious";
      banner.textContent =
        "Lost contact with the proxy. Is agent-circus proxy still running?";
      return;
    }
    if (data && data.refresh_error) {
      banner.hidden = false;
      banner.className = "banner warning";
      banner.textContent = data.refresh_error;
      return;
    }
    // A metrics failure is nonfatal: warn and keep polling.
    if (data && data.metrics_error) {
      banner.hidden = false;
      banner.className = "banner warning";
      banner.textContent = "Resource metrics are limited: " + data.metrics_error;
      return;
    }
    banner.hidden = true;
  }

  function renderLive() {
    var live = el("live-status");
    var badge = el("shell-badge");
    if (state.data && shellEnabled(state.data)) {
      var sessions = ((state.data.proxy || {}).shell || {}).sessions || [];
      if (sessions.length > 0) {
        badge.hidden = false;
        badge.textContent = "▣ " + sessions.length + " shell" +
          (sessions.length === 1 ? "" : "s");
      } else {
        badge.hidden = true;
      }
    } else {
      badge.hidden = true;
    }
    if (state.failed) {
      live.className = "live st-serious";
      live.replaceChildren(make("span", "ic dot", "!"), make("span", null, " offline"));
    } else {
      live.className = "live";
      live.replaceChildren(make("span", "ic dot", "●"), make("span", null, " live"));
    }
  }

  function renderUpdatedAt() {
    var node = el("updated-at");
    if (state.lastFetchAt === null) {
      node.textContent = "";
      return;
    }
    var age = (Date.now() - state.lastFetchAt) / 1000;
    node.textContent = "updated " + Math.floor(age) + " s ago";
    node.className = "updated" + (age > 15 ? " st-warning" : "");
  }

  function renderAll() {
    var data = state.data;
    if (!data) return;
    var now = Date.now() / 1000;
    renderBanner(data);
    renderLive();
    renderFooter(data);
    if (state.route.view === "detail") {
      renderDetail(data, now);
      return;
    }
    renderKpis(data);
    renderSandboxes(data, now);
    renderConnections(
      data.traffic || {},
      el("conn-tabs"),
      el("connections"),
      { showSandbox: true, recentEmptyText:
        "No connections yet. Open a daemon URL from a sandbox's details." }
    );
  }

  // ---- detail view ----------------------------------------------------------

  var ROUTER_STATE_WORDS = {
    ok: "ok",
    stopped: "stopped",
    "no-router": "no router port",
    unreachable: "not answering",
    outdated: "outdated",
  };

  function renderDetail(data, now) {
    var name = state.route.sandbox;
    var sandbox = (data.sandboxes || []).find(function (s) {
      return s.name === name;
    });
    var missing = el("detail-missing");
    var body = el("detail-body");
    if (!sandbox) {
      body.hidden = true;
      missing.hidden = false;
      var back = make("a", null, "Back to all sandboxes");
      back.href = "#/";
      missing.replaceChildren(
        make(
          "div",
          null,
          "Sandbox " + name + " does not exist (any more). It may have " +
            "been removed."
        ),
        back
      );
      return;
    }
    missing.hidden = true;
    body.hidden = false;

    el("detail-name").textContent = name;
    el("detail-title").textContent = name;
    el("detail-pill").replaceChildren(sandboxPill(sandbox));
    var pillCell = el("detail-pill");
    var pillShell = shellButton(name, data);
    if (pillShell) pillCell.append(" ", pillShell);
    renderDetailMeta(sandbox, now, data);

    var hintsEl = el("detail-hints");
    hintsEl.replaceChildren(hintRows(sandbox));

    renderDetailResources(sandbox);
    renderDetailDaemons(sandbox, data.traffic || {});
    renderDetailTraffic(data, sandbox, now);
    renderDetailPorts(sandbox);
  }

  function metaPair(label, ddNode) {
    var dt = make("dt", null, label);
    var dd = make("dd");
    dd.append(ddNode);
    return [dt, dd];
  }

  function renderDetailMeta(sandbox, now, data) {
    var dl = el("detail-meta");
    var pairs = [];
    pairs.push(...metaPair("Status", make("span", null, sandbox.status || "-")));
    if (sandbox.created_at) {
      var created = make(
        "span",
        null,
        fmtAgo(now - sandbox.created_at),
        new Date(sandbox.created_at * 1000).toLocaleString()
      );
      pairs.push(...metaPair("Created", created));
    }
    if (sandbox.workspace) {
      var ws = make("span");
      ws.append(make("span", "mono", sandbox.workspace), copyButton(sandbox.workspace));
      pairs.push(...metaPair("Workspace", ws));
    } else {
      pairs.push(...metaPair("Workspace", make("span", null, "unknown")));
    }
    var router = sandbox.router || {};
    var routerCell = make("span");
    routerCell.append(
      make("span", null, ROUTER_STATE_WORDS[router.state] || router.state || "-")
    );
    if (router.address) {
      routerCell.append(make("span", "mono", " " + router.address));
    }
    if (router.started_at) {
      routerCell.append(
        make("span", null, " · up " + fmtDuration(now - router.started_at))
      );
    }
    pairs.push(...metaPair("Router", routerCell));
    pairs.push(
      ...metaPair(
        "Kind",
        make("span", null, sandbox.managed ? "agent-circus sandbox" : "other msb sandbox")
      )
    );
    if (shellEnabled(data)) {
      var sessions = ((data.proxy || {}).shell || {}).sessions || [];
      var mine = sessions.filter(function (s) {
        return s.sandbox === sandbox.name;
      });
      var shellCell = make("span");
      shellCell.append(
        make("span", null, String(mine.length)),
        make(
          "span",
          null,
          mine.length
            ? " (" +
                mine
                  .map(function (s) {
                    return fmtClock(s.started_at);
                  })
                  .join(", ") +
                ")"
            : ""
        )
      );
      pairs.push(...metaPair("Shells", shellCell));
    } else if (sandbox.managed && sandbox.running) {
      var off = make("span");
      off.append(
        make("span", null, "Browser shell is off. Restart the proxy with: ")
      );
      off.append(make("code", null, "agent-circus proxy --shell"));
      off.append(copyButton("agent-circus proxy --shell"));
      pairs.push(...metaPair("Shells", off));
    }
    dl.replaceChildren(...pairs);
  }

  var RESOURCE_SERIES_IDS = ["cpu", "memory", "disk:root", "disk:docker"];

  /** Large chart block of one metric in the detail view, or null. */
  function resourceChartBlock(sandboxName, id, res) {
    var points = metricSeries(sandboxName, id); // all retained points
    var current = metricCurrentText(id, res);
    if (!current && points.length === 0) return null;
    var label = METRIC_LABELS[id] || id;
    var block = make("div", "res-chart");
    var head = make("div", "res-chart-head");
    head.append(make("span", "res-label", label));
    head.append(make("span", "res-value", current || "-"));
    block.append(head);
    if (points.length > 0) {
      var last = points[points.length - 1];
      block.append(
        percentChart(points, {
          width: 560,
          height: 104,
          strokeWidth: 2,
          metricId: id,
          tooltip: true,
          guides: "full",
          frame: true,
          ariaLabel:
            label + " over the last 10 minutes, currently " +
            fmtPercent(last.percent),
        })
      );
      var peak = metricHelpers.seriesPeak(points, "percent");
      block.append(
        make(
          "div",
          "res-summary",
          metricHelpers.seriesSummary(
            points.length,
            peak === null ? null : fmtPercent(peak),
            metricHelpers.hasSeriesGap(points)
          )
        )
      );
    } else {
      block.append(make("div", "res-summary", "No history yet."));
    }
    return block;
  }

  /** Resource use section of the detail view. */
  function renderDetailResources(sandbox) {
    var target = el("detail-resources");
    if (!sandbox.running) {
      target.replaceChildren(
        make("div", "empty", "Resource use needs a running sandbox.")
      );
      return;
    }
    var res = sandbox.resources;
    var blocks = [resourceLegend()];
    RESOURCE_SERIES_IDS.forEach(function (id) {
      var block = resourceChartBlock(sandbox.name, id, res);
      if (block) blocks.push(block);
    });
    if (blocks.length === 1) {
      target.replaceChildren(make("div", "empty", "No resource data available yet."));
      return;
    }
    target.replaceChildren(...blocks);
  }

  function renderDetailDaemons(sandbox, traffic) {
    var target = el("detail-daemons");
    if (!sandbox.running) {
      target.replaceChildren(
        make("div", "empty", "Daemon details need a running sandbox.")
      );
      return;
    }
    var daemons = sandbox.daemons || [];
    if (daemons.length === 0) {
      target.replaceChildren(
        make(
          "div",
          "empty",
          "No daemons registered. Add [[daemons]] to the workspace " +
            "config and run agent-circus up."
        )
      );
      return;
    }
    var activeByRoute = {};
    (traffic.routes || []).forEach(function (r) {
      activeByRoute[r.sandbox + "/" + r.daemon] = r.active;
    });
    var wrap = make("div", "table-wrap");
    var table = document.createElement("table");
    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    ["State", "Name", "Port", "URL", "PID", "Uptime", "Port answers", "Active"].forEach(
      function (h, i) {
        headRow.append(make("th", h === "Active" ? "num" : null, h));
      }
    );
    headRow.append(make("th"));
    thead.append(headRow);
    var tbody = document.createElement("tbody");
    daemons.forEach(function (d) {
      var tr = document.createElement("tr");
      var stateCell = make("td");
      stateCell.append(daemonPill(d));
      var port = make("td", "mono", d.exposed && d.port !== null ? ":" + d.port : "-");
      var urlCell = make("td");
      if (d.exposed && d.url) {
        var link = make("a", null, "open ↗", d.url);
        link.href = d.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        urlCell.append(link);
      } else {
        urlCell.append(make("span", null, "not exposed"));
      }
      var answers = make(
        "td",
        null,
        d.exposed ? (d.reachable === true ? "yes" : d.reachable === false ? "no" : "-") : "-"
      );
      var active = make(
        "td",
        "num",
        String(activeByRoute[sandbox.name + "/" + d.name] || 0)
      );
      var logsCell = make("td");
      logsCell.append(logsButton(sandbox.name, d.name));
      tr.append(
        stateCell,
        make("td", "mono", d.name),
        port,
        urlCell,
        make("td", "num", d.pid === null || d.pid === undefined ? "-" : String(d.pid)),
        make("td", null, d.uptime_s === null || d.uptime_s === undefined
          ? "-"
          : fmtDuration(d.uptime_s)),
        answers,
        active,
        logsCell
      );
      tbody.append(tr);
    });
    table.append(thead, tbody);
    wrap.append(table);
    var under = make("div", "daemon-under");
    under.append(logsButton(sandbox.name, "_router", "Router log"));
    target.replaceChildren(wrap, under);
  }

  function renderDetailTraffic(data, sandbox, now) {
    var traffic = data.traffic || { active: [], series: { buckets: [] } };
    var buckets = (traffic.series && traffic.series.buckets) || [];
    var inTenMin = buckets.reduce(function (sum, b) {
      return sum + b.connections;
    }, 0);
    var errors = buckets.reduce(function (sum, b) {
      return sum + b.errors;
    }, 0);
    el("detail-kpis").replaceChildren(
      kpiTile(
        "Active connections",
        String((traffic.active || []).length),
        null
      ),
      kpiTile("Connections", String(inTenMin), errors + " errors"),
      kpiTile("Traffic", sparkline(buckets), trafficTotals(buckets))
    );
    renderConnections(
      traffic,
      el("detail-conn-tabs"),
      el("detail-connections"),
      {
        showSandbox: false,
        recentEmptyText: "No connections yet. Open a daemon URL from the table above.",
      }
    );
  }

  /** One KPI tile: label, value node, optional sub-line text. */
  function kpiTile(label, value, subText) {
    var tile = make("div", "kpi");
    tile.append(make("div", "kpi-label", label));
    if (typeof value === "string") {
      tile.append(make("div", "kpi-value", value));
    } else {
      tile.append(value);
    }
    if (subText) tile.append(make("div", "kpi-sub", subText));
    return tile;
  }

  function renderDetailPorts(sandbox) {
    var target = el("detail-ports");
    var ports = sandbox.ports || [];
    if (ports.length === 0) {
      target.replaceChildren(make("div", "empty", "No published ports."));
      return;
    }
    var wrap = make("div", "table-wrap");
    var table = document.createElement("table");
    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    ["Host", "Host port", "Guest port", "Protocol"].forEach(function (h, i) {
      headRow.append(make("th", i >= 1 && i <= 2 ? "num" : null, h));
    });
    thead.append(headRow);
    var tbody = document.createElement("tbody");
    ports.forEach(function (p) {
      var tr = document.createElement("tr");
      tr.append(
        make("td", "mono", p.host),
        make("td", "num", String(p.host_port)),
        make("td", "num", String(p.guest_port)),
        make("td", null, p.protocol)
      );
      tbody.append(tr);
    });
    table.append(thead, tbody);
    wrap.append(table);
    target.replaceChildren(
      wrap,
      make(
        "div",
        "muted-note",
        "The router port is not listed; the proxy uses it internally."
      )
    );
  }

  // ---- theme --------------------------------------------------------------

  function applyTheme() {
    if (state.theme === "auto") {
      delete document.documentElement.dataset.theme;
    } else {
      document.documentElement.dataset.theme = state.theme;
    }
  }

  el("theme-toggle").addEventListener("click", function () {
    var order = ["auto", "light", "dark"];
    state.theme = order[(order.indexOf(state.theme) + 1) % order.length];
    store("theme", state.theme);
    applyTheme();
  });

  // ---- pause --------------------------------------------------------------

  function renderPause() {
    el("pause-toggle").textContent = state.paused ? "▶" : "⏸";
    el("pause-toggle").title = state.paused ? "Resume polling" : "Pause polling";
  }

  el("pause-toggle").addEventListener("click", function () {
    state.paused = !state.paused;
    store("paused", state.paused ? "1" : "0");
    renderPause();
    if (!state.paused) scheduleFetch(0);
  });

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && !state.paused) scheduleFetch(0);
  });

  // ---- filter inputs ------------------------------------------------------

  el("filter").addEventListener("input", function () {
    store("filter", el("filter").value);
    if (state.data) renderSandboxes(state.data, Date.now() / 1000);
  });
  el("show-stopped").addEventListener("change", function () {
    store("show-stopped", el("show-stopped").checked ? "1" : "0");
    if (state.data) renderSandboxes(state.data, Date.now() / 1000);
  });
  el("show-other").addEventListener("change", function () {
    store("show-other", el("show-other").checked ? "1" : "0");
    if (state.data) renderSandboxes(state.data, Date.now() / 1000);
  });

  // ---- layout switch --------------------------------------------------------

  function renderLayoutSwitch() {
    el("layout-switch")
      .querySelectorAll("button[data-layout]")
      .forEach(function (btn) {
        btn.setAttribute(
          "aria-pressed",
          btn.dataset.layout === state.layout ? "true" : "false"
        );
      });
  }

  el("layout-switch")
    .querySelectorAll("button[data-layout]")
    .forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.layout = btn.dataset.layout;
        store("layout", state.layout);
        renderLayoutSwitch();
        if (state.data) renderSandboxes(state.data, Date.now() / 1000);
      });
    });

  // ---- log viewer ---------------------------------------------------------

  var logTarget = null; // { sandbox, daemon }

  function openLogDialog(sandbox, daemon) {
    logTarget = { sandbox: sandbox, daemon: daemon };
    el("log-title").textContent =
      daemon === "_router"
        ? "Router log — " + sandbox
        : "Daemon log — " + daemon + " (" + sandbox + ")";
    el("log-body").textContent = "Loading…";
    el("log-dialog").showModal();
    fetchLog();
  }

  function fetchLog() {
    if (!logTarget) return;
    var lines = el("log-lines").value;
    var url =
      "/api/logs?sandbox=" + encodeURIComponent(logTarget.sandbox) +
      "&daemon=" + encodeURIComponent(logTarget.daemon) +
      "&lines=" + encodeURIComponent(lines);
    el("log-body").textContent = "Loading…";
    fetchApi(url)
      .then(function (response) {
        if (handleProtocolRejection(response)) {
          throw new Error(INCOMPATIBLE_PROTOCOL_MESSAGE);
        }
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.text();
      })
      .then(function (text) {
        el("log-body").textContent = text || "(empty)";
      })
      .catch(function (e) {
        el("log-body").textContent = "Could not load the log: " + e.message;
      });
  }

  el("log-refresh").addEventListener("click", fetchLog);
  el("log-lines").addEventListener("change", fetchLog);
  el("log-close").addEventListener("click", function () {
    el("log-dialog").close();
  });

  /** Small button that opens the log dialog for a daemon. */
  function logsButton(sandbox, daemon, label) {
    var btn = make("button", "copy-btn", label || "Logs");
    btn.type = "button";
    btn.addEventListener("click", function () {
      openLogDialog(sandbox, daemon);
    });
    return btn;
  }

  // ---- polling ------------------------------------------------------------

  var POLL_MS = 2000;
  var MAX_BACKOFF_MS = 10000;
  var fetchTimer = null;

  function scheduleFetch(delay) {
    if (fetchTimer !== null) window.clearTimeout(fetchTimer);
    fetchTimer = window.setTimeout(poll, delay === undefined ? POLL_MS : delay);
  }

  function poll() {
    if (state.protocolError) return; // a mismatch is fatal, only a reload recovers
    if (state.paused || document.hidden) return;
    var scope =
      state.route.view === "detail"
        ? encodeURIComponent(state.route.sandbox)
        : null;
    var url = scope === null ? "/api/state" : "/api/state?sandbox=" + scope;
    fetchApi(url)
      .then(function (response) {
        if (handleProtocolRejection(response)) {
          return null; // the banner shows the reload message, polling stops
        }
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      })
      .then(function (data) {
        if (data === null) return; // the rejection is already handled
        if (!isCompatibleState(data)) {
          // The answer is missing or speaks another protocol version;
          // its fields may not match this page's expectations.
          setProtocolError();
          renderBanner(state.data);
          return;
        }
        // Drop the answer when the user navigated meanwhile.
        var currentScope =
          state.route.view === "detail" ? state.route.sandbox : null;
        if ((data.scope || null) !== currentScope) {
          scheduleFetch();
          return;
        }
        state.data = data;
        state.lastFetchAt = Date.now();
        state.failed = false;
        state.backoff = 0;
        // Build history from this answer before anything renders it.
        recordHistory(data);
        renderAll();
        renderUpdatedAt();
        scheduleFetch();
      })
      .catch(function () {
        state.failed = true;
        state.backoff = state.backoff === 0 ? 2000 : Math.min(state.backoff * 2, MAX_BACKOFF_MS);
        renderLive();
        renderBanner(state.data);
        scheduleFetch(state.backoff);
      });
  }

  // "updated N s ago" ticks once per second.
  setInterval(renderUpdatedAt, 1000);

  // ---- start ---------------------------------------------------------------

  loadStored();
  applyTheme();
  renderPause();
  renderLayoutSwitch();
  applyRoute();
})();
