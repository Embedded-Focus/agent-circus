"""Static guards for the dashboard assets (no JS test runner here)."""

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from agent_circus.browser_protocol import (
    BROWSER_PROTOCOL_HEADER,
    BROWSER_PROTOCOL_SUBPROTOCOL,
    BROWSER_PROTOCOL_VERSION,
)

DASHBOARD_DIR = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "agent_circus"
    / "templates"
    / "dashboard"
)

METRICS_JS = DASHBOARD_DIR / "dashboard-metrics.js"
CHARTS_JS = DASHBOARD_DIR / "dashboard-charts.js"

REQUIRED_IDS = [
    "live-status",
    "updated-at",
    "theme-toggle",
    "pause-toggle",
    "kpi-sandboxes",
    "kpi-daemons",
    "kpi-active",
    "kpi-traffic",
    "filter",
    "show-stopped",
    "sandboxes",
    "conn-tabs",
    "connections",
    "footer",
    "banner",
    "view-overview",
    "view-detail",
    "detail-back",
    "detail-name",
    "detail-missing",
    "detail-body",
    "detail-title",
    "detail-pill",
    "detail-meta",
    "detail-hints",
    "detail-resources",
    "detail-daemons",
    "detail-kpis",
    "detail-conn-tabs",
    "detail-connections",
    "detail-ports",
    "layout-switch",
]

#: Skips Node-based tests when Node.js is not installed.
needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is not installed"
)


def _run_node_test(script: str, *module_paths: Path) -> str:
    """Run a Node test script with paths to shipped modules.

    Node receives each module path in *module_paths* as consecutive
    arguments starting at ``process.argv[2]``. The script must require
    the modules it needs.

    :param script: JavaScript source of the test.
    :param module_paths: Module paths passed to the Node script.
    :returns: The stdout of the script.
    :raises AssertionError: If Node exits non-zero.
    """
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".js", delete=False
    ) as fh:
        fh.write(script)
        path = fh.name
    try:
        result = subprocess.run(
            ["node", path, *(str(module_path) for module_path in module_paths)],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        Path(path).unlink(missing_ok=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _run_history_test(script: str) -> str:
    """Run a Node script against the real dashboard-metrics.js module.

    :param script: JavaScript source of the test.
    :returns: The stdout of the script.
    :raises AssertionError: If Node exits non-zero.
    """
    return _run_node_test(script, METRICS_JS)


#: Common prologue of a history test: require the module and provide
#: payload builders matching the /api/state contract.
HISTORY_PROLOGUE = """
const assert = require("assert");
// The module is an IIFE that publishes its namespace on globalThis;
// requiring it runs the real implementation.
require(require("path").resolve(process.argv[2]));
const H = globalThis.AgentCircusMetricHistory;
assert(H && typeof H.createHistory === "function");

function state(sandboxes, startedAt) {
  return { proxy: { started_at: startedAt === undefined ? 1000 : startedAt }, sandboxes };
}

function view(name, sampledAt, overrides) {
  const resources = Object.assign(
    {
      sample_state: "running",
      sampled_at: sampledAt,
      cpu_percent: 80,
      cpu_count: 2,
      memory_used_bytes: 512,
      memory_available_bytes: 512,
      memory_limit_bytes: 1024,
      disks: [
        { id: "root", label: "Root disk", mount: "/",
          used_bytes: 100, available_bytes: 300, total_bytes: 400 },
        { id: "docker", label: "Docker disk", mount: "/var/lib/docker",
          used_bytes: 10, available_bytes: 90, total_bytes: 100 },
      ],
    },
    overrides || {}
  );
  return { name, resources };
}
"""


def _js() -> str:
    return (DASHBOARD_DIR / "dashboard.js").read_text()


def _index() -> str:
    return (DASHBOARD_DIR / "index.html").read_text()


def test_dashboard_js_never_uses_html_injection():
    js = _js()
    for needle in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert needle not in js, f"dashboard.js must not use {needle}"


def test_index_has_no_inline_script_or_style():
    index = _index()
    assert '<script src="dashboard.js"' in index
    # No inline <script> without a src attribute.
    assert "<script>" not in index
    # No style attributes and no inline event handlers.
    assert "style=" not in index
    import re

    assert not re.search(r"\son[a-z]+=", index)


def test_index_contains_required_ids():
    index = _index()
    for required in REQUIRED_IDS:
        assert f'id="{required}"' in index, f"missing #{required}"


def test_index_has_no_foreign_vm_control():
    """The foreign-VM checkbox and its label are removed everywhere."""
    index = _index()
    assert "show-other" not in index
    assert "other msb sandbox" not in index.lower()


def test_dashboard_js_has_no_foreign_vm_filter_or_label():
    """No filter branch or detail label can reveal foreign VMs."""
    js = _js()
    assert "show-other" not in js
    assert "showOther" not in js
    assert "other msb sandbox" not in js.lower()
    # The collector is the only gate; the browser never re-filters by a
    # managed flag.
    assert ".managed" not in js


def test_index_brand_links_to_overview():
    index = _index()
    # The brand (logo and label) must open the overview, like the
    # "Sandboxes" crumb in the detail view.
    assert '<a class="brand-link" href="#/">' in index


def test_dashboard_js_routes_by_hash():
    js = _js()
    for needle in (
        "hashchange",
        "#/sandbox/",
        "encodeURIComponent",
        "decodeURIComponent",
    ):
        assert needle in js, f"dashboard.js does not handle routing: {needle}"


def test_dashboard_js_has_list_and_cards_layouts():
    js = _js()
    for needle in ("data-layout", '"list"', '"cards"', "miniSparkline", "by_sandbox"):
        assert needle in js, f"dashboard.js lacks list/cards support: {needle}"


def test_dashboard_js_reads_contract_keys():
    js = _js()
    for key in (
        "sandboxes",
        "traffic",
        "series",
        "buckets",
        "hints",
        "refresh_error",
        "scope",
    ):
        assert key in js, f"dashboard.js does not read {key}"


def test_dashboard_js_protocol_version_matches_python():
    js = _js()
    match = re.search(r"var BROWSER_PROTOCOL_VERSION = (\d+);", js)
    assert match, "dashboard.js has no BROWSER_PROTOCOL_VERSION"
    assert int(match.group(1)) == BROWSER_PROTOCOL_VERSION


def test_dashboard_js_sends_protocol_header_for_api_requests():
    js = _js()
    assert f'"{BROWSER_PROTOCOL_HEADER}"' in js
    # Both API call sites (state poll and log fetch) go through the
    # fetchApi helper, which adds the header and no-store caching.
    # The count includes the helper definition itself.
    assert js.count("fetchApi(url)") == 3, "an API request bypasses the fetchApi helper"


def test_dashboard_js_has_fatal_protocol_mismatch_path():
    js = _js()
    assert "setProtocolError" in js
    assert "isCompatibleState" in js
    assert "This page is incompatible with the running proxy. Reload the page." in js


def test_dashboard_js_both_api_paths_use_fatal_rejection_helper():
    """A 409 from state polling and from the log dialog must both set
    the fatal state; a log path that only throws would keep polling."""
    js = _js()
    assert "function handleProtocolRejection(response)" in js
    assert "handleProtocolRejection(response)" in js
    # Both call sites go through the helper (plus its definition).
    assert js.count("handleProtocolRejection(response)") == 3
    # The helper itself sets the fatal state and renders the banner.
    helper_at = js.index("function handleProtocolRejection")
    helper_body = js[helper_at : js.index("}", helper_at)]
    assert "setProtocolError()" in helper_body
    assert "renderBanner(state.data)" in helper_body
    # No call site keeps the old direct 409 comparison.
    assert js.count("response.status === 409") == 0


def _charts_js() -> str:
    return (DASHBOARD_DIR / "dashboard-charts.js").read_text()


def test_full_traffic_chart_uses_uplot_with_totals_and_range():
    js = _js()
    charts = _charts_js()
    # Both full traffic call sites use the adapter (the count includes
    # the function definition); the table miniSparkline stays native SVG.
    assert js.count("trafficChart(buckets)") == 3
    assert "function miniSparkline(counts, label)" in js
    assert "createElementNS" in js
    # Visible totals, readable without pointer movement.
    assert " connections · " in js
    assert " errors in 10 min" in js
    # Time labels under the plot.
    assert '"10 min ago"' in js
    assert '"now"' in js
    # uPlot series labels: the legend explains both series.
    assert 'label: "Connections"' in charts
    assert 'label: "Request error"' in charts
    # Error series: connection value when the bucket has errors, else null.
    assert "bucket.errors > 0 ? count : null" in charts
    # Automatic vertical scale: zero bottom, minimum maximum of 1.
    assert "Math.max(1, dataMax)" in charts
    # Zero and one bucket never create invalid data.
    assert "buckets.length === 0" in charts
    assert "u.data[0].length <= 1" in charts


def test_traffic_panel_is_wide_with_single_line_legend():
    js = _js()
    css = _css()
    assert '"kpi-traffic"' in js
    assert "#view-overview > .kpis" in css
    assert "minmax(400px, 2fr)" in css
    assert "#view-overview > .kpis .kpi-traffic" in css
    assert ".chart-traffic .u-legend tbody" in css
    assert "flex-wrap: nowrap" in css
    assert "white-space: nowrap" in css


@needs_node
def test_traffic_series_data_covers_bucket_edge_cases():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
// The fixed ten-minute window stays finite for empty and thin series.
const bounds = H.chartTimeBounds([]);
assert.equal(Number.isFinite(bounds.start), true);
assert.equal(Number.isFinite(bounds.end), true);
// One bucket sits at the right edge of the ten-minute window.
const one = [{ t: 500, connections: 3, errors: 0, bytes: 0 }];
const b1 = H.chartTimeBounds(one);
assert.equal(H.chartX(500, b1, 240), 240);
// Sixty zero buckets: the peak is 0, so the scale must fall back to 1.
const zeros = Array.from({ length: 60 }, (_, i) => ({ t: i * 10, connections: 0 }));
assert.equal(H.seriesPeak(zeros, "connections"), 0);
// One large spike dominates the scale.
const spike = zeros.slice();
spike[30] = { t: 300, connections: 80, errors: 0, bytes: 0 };
assert.equal(H.seriesPeak(spike, "connections"), 80);
// Error buckets carry finite timestamps for the marker positions.
const errs = [
  { t: 0, connections: 1, errors: 2, bytes: 10 },
  { t: 10, connections: 0, errors: 0, bytes: 0 },
  { t: 20, connections: 4, errors: 1, bytes: 40 },
];
assert.equal(H.seriesPeak(errs, "connections"), 4);
errs.forEach(function (b) {
  assert.equal(Number.isFinite(H.chartX(b.t, H.chartTimeBounds(errs), 240)), true);
});
console.log("ok");
"""
    )
    assert "ok" in out


def _css() -> str:
    return (DASHBOARD_DIR / "dashboard.css").read_text()


def _css_rule(selector_needle: str) -> str:
    """Concatenated bodies of all rules whose selector contains the needle."""
    bodies = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", _css()):
        if selector_needle in match.group(1):
            bodies.append(match.group(2))
    return "\n".join(bodies)


def _css_media_block(query: str) -> str:
    """Body of the first @media rule matching *query*, braces included."""
    css = _css()
    start = css.find("@media " + query)
    assert start >= 0, f"missing @media {query}"
    depth = 0
    body_start = None
    for i in range(start, len(css)):
        if css[i] == "{":
            depth += 1
            if depth == 1:
                body_start = i + 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[body_start:i]
    raise AssertionError("unbalanced braces in dashboard.css")


def test_render_sandbox_list_uses_sandbox_classes_and_labels():
    js = _js()
    # Sandbox-specific wrapper class next to the shared table-wrap.
    assert '"table-wrap sandbox-table-wrap"' in js
    # Every data cell carries the visible header text as data-label.
    assert js.count('setAttribute("data-label"') == 1  # single cell factory
    assert js.count("listCell(COLS[") == 12  # one factory call per column
    cols = [
        "col-status",
        "col-name",
        "col-workspace",
        "col-daemons",
        "col-problems",
        "col-cpu",
        "col-memory",
        "col-storage",
        "col-active",
        "col-traffic",
        "col-age",
        "col-actions",
    ]
    for col in cols:
        assert col in js, f"sandbox table lacks column class {col}"


def test_sandbox_table_uses_fixed_layout_without_scrollbar():
    assert "table-layout: fixed" in _css_rule(".sandbox-list")
    wrap = _css_rule(".sandbox-table-wrap")
    assert "overflow-x: hidden" in wrap
    assert "overflow-x: clip" in wrap
    # No minimum table width: the columns must fit the viewport.
    assert "min-width" not in wrap
    assert "min-width" not in _css_rule(".sandbox-list")


def test_page_uses_wide_layout_with_centered_detail_view():
    # The page is wider than the old 1180 px.
    body = _css_rule("body")
    assert "max-width: 1480px" in body
    assert "1180px" not in body
    # The detail view keeps the former width and is centered.
    detail = _css_rule("#view-detail")
    assert "max-width: 1180px" in detail
    assert "margin: 0 auto" in detail
    # The name column keeps a stable share of the table.
    name_col = _css_rule("th.col-name")
    assert "width: 22%" in name_col


def test_sandbox_table_hides_secondary_columns_at_medium_width():
    medium = _css_media_block("(max-width: 1360px)")
    for col in ("col-workspace", "col-problems", "col-age"):
        assert col in medium, f"medium breakpoint keeps {col} visible"
    assert "display: none" in medium


def test_sandbox_table_stacks_rows_at_narrow_width():
    narrow = _css_media_block("(max-width: 720px)")
    # The header is hidden and cells are labelled by their data-label.
    assert ".sandbox-list thead" in narrow
    assert "attr(data-label)" in narrow
    assert "display: none" in narrow


def test_sandbox_cells_wrap_instead_of_widening_the_page():
    assert "overflow-wrap: anywhere" in _css_rule(".col-name")
    workspace = _css_rule(".col-workspace")
    assert "text-overflow: ellipsis" in workspace
    # The nowrap override keeps unbounded text inside its column.
    assert "white-space: normal" in _css_rule(".sandbox-list th")


def test_detail_hints_panel_hides_when_sandbox_has_no_hints():
    js = _js()
    # The panel is hidden for an empty hint list and shown otherwise;
    # renderDetail sets both states, so navigation between sandboxes
    # always lands in the correct one.
    assert "hints.length === 0" in js
    assert "hintsEl.hidden = true" in js
    assert "hintsEl.hidden = false" in js
    hidden_at = js.index("hintsEl.hidden = true")
    shown_at = js.index("hintsEl.hidden = false")
    guard_at = js.rindex("hints.length === 0", 0, hidden_at)
    assert hidden_at > guard_at
    assert shown_at > guard_at
    # No placeholder text in the panel.
    assert "No hints" not in js
    assert "no problems" not in js


def test_detail_hints_panel_hides_when_sandbox_has_no_hints_placeholder():
    # The healthy detail body keeps the section markup; only the
    # panel's hidden state changes between navigations.
    index = _index()
    assert 'id="detail-hints"' in index


def test_ram_is_the_visible_memory_label():
    js = _js()
    # Chart label and table column label both say RAM.
    assert 'memory: "RAM"' in js
    assert '{ cls: "col-memory", label: "RAM" }' in js
    # Internal identifiers keep the memory names.
    assert '"memory"' in js
    assert "memory_used_bytes" in js
    assert "memory_limit_bytes" in js
    assert '"col-memory"' in js  # CSS class is unchanged


def test_required_resources_show_unavailable_state():
    js = _js()
    # resourceChartBlock takes a required flag.
    assert "function resourceChartBlock(sandboxName, id, res, required)" in js
    # The explicit unavailable block.
    assert '"Not available"' in js
    assert '"No " + missingLabel + " samples are available."' in js
    # CPU, RAM and root disk are required; Docker disk stays optional.
    assert 'id !== "disk:docker"' in js
    assert 'RESOURCE_SERIES_IDS = ["cpu", "memory", "disk:root", "disk:docker"]' in js
    # A running sandbox with RAM data keeps used and available bytes.
    assert 'used, " +' in js  # metricCurrentText memory branch
    assert '" available"' in js


def test_old_full_svg_chart_code_is_removed():
    """Task 8 guard: the full SVG chart implementation must not return
    behind dashboard.js; uPlot renders full charts only."""
    js = _js()
    for dead in (
        "chart-overlay",
        "addChartSelection",
        "mouseenter",
        "spark-tooltip",
        "spark-holder",
        "metricPointTip",
        "framedChart",
        "res-guide-labels",
        "function sparkline(",
    ):
        assert dead not in js, f"dead full-chart code returned: {dead}"
    # Full charts go through the adapter; compact percent rows stay SVG.
    assert "createResourceChart(host, points" in js
    assert "function percentChart(points, opts)" in js


def test_uplot_adapter_provides_the_required_namespace():
    charts = _charts_js()
    assert "globalThis.AgentCircusCharts" in charts
    for fn in (
        "function createResourceChart(host, points, options)",
        "function createTrafficChart(host, buckets, options)",
        "function destroyAll()",
    ):
        assert fn in charts, f"adapter lacks {fn}"


def test_uplot_adapter_lifecycle_destroys_instances_and_observers():
    charts = _charts_js()
    # Every chart registers its plot and its ResizeObserver...
    assert "new ResizeObserver" in charts
    assert "ro.observe(host)" in charts
    # ...and destroyAll disconnects the observer and destroys the plot.
    destroy_at = charts.index("function destroyAll()")
    body = charts[
        destroy_at : charts.index("}", charts.index("active = []", destroy_at))
    ]
    assert "ro.disconnect()" in body
    assert "plot.destroy()" in body
    assert "active = []" in body
    # Rendering drops the charts before their hosts are replaced.
    assert "charts.destroyAll()" in _js()
    # Resize only on real width changes, not on every observer tick.
    assert "width !== lastWidth" in charts
    assert "plot.setSize(" in charts


def test_uplot_adapter_reads_theme_colors_and_disables_zoom():
    charts = _charts_js()
    # Canvas needs concrete colors: they come from computed styles.
    assert "getComputedStyle(document.documentElement)" in charts
    for name in (
        "--accent",
        "--critical",
        "--border",
        "--text-primary",
        "--text-muted",
        "--surface-1",
    ):
        assert name in charts, f"adapter does not read {name}"
    assert ".trim()" in charts
    # Drag selection, zoom and pan are disabled.
    assert "setScale: false" in charts
    assert "x: false" in charts
    assert "y: false" in charts


def test_uplot_adapter_keeps_fixed_window_and_accessible_hosts():
    charts = _charts_js()
    # uPlot time scales consume Unix seconds, as does metric history.
    assert "chartTimeBounds" in charts
    assert "xRangeSeconds" in charts
    assert "* 1000" not in charts
    # Hosts are named images for assistive technology.
    assert 'host.setAttribute("role", "img")' in charts
    assert 'host.setAttribute("aria-label"' in charts
    # Fixed heights: resource detail 128 px, traffic KPI 80 px.
    assert "RESOURCE_HEIGHT = 128" in charts
    assert "TRAFFIC_HEIGHT = 80" in charts


def _css() -> str:
    return (DASHBOARD_DIR / "dashboard.css").read_text()


def test_full_resource_charts_use_uplot_guides_and_range():
    js = _js()
    charts = _charts_js()
    # Visible time range under each detailed chart.
    assert '"10 min ago"' in js
    assert '"now"' in js
    # Shared legend of the resource section.
    for label in ("Line: used capacity", "Guides: 0%, 50%, 100%", "Break: no sample"):
        assert label in js, f"dashboard.js lacks legend label {label}"
    # Guides at exactly 0 %, 50 % and 100 %, drawn by the y axis.
    assert "splits = [0, 50, 100]" in charts
    assert "return [0, 100]" in charts
    # Gaps stay disconnected: null values and spanGaps false.
    assert "spanGaps: false" in charts
    assert "!point.gap_before" in charts
    # The detail plot is 128 px tall (the adapter sizes the canvas; the
    # host must not clip the legend, so it carries no fixed height).
    assert "RESOURCE_HEIGHT = 128" in charts
    assert "height: 128px" not in _css()
    # Current value and summary stay as visible text outside the canvas.
    assert "res-summary" in js
    assert "seriesSummary(" in js


def test_dashboard_js_resource_summary_uses_helpers():
    js = _js()
    assert "seriesSummary(" in js
    assert "seriesPeak(" in js
    assert "hasSeriesGap(" in js
    # The gap note is part of the summary line; it lives in
    # dashboard-metrics.js, not in dashboard.js.
    assert '"gaps in data"' not in js


@needs_node
def test_resource_summary_variants_render_expected_strings():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
// A summary with a peak.
assert.equal(
  H.seriesSummary(123, "72%", false),
  "123 samples in 10 minutes · peak 72%"
);
// A summary with a gap.
assert.equal(
  H.seriesSummary(123, "72%", true),
  "123 samples in 10 minutes · peak 72% · gaps in data"
);
// A summary without a valid peak omits the peak part.
assert.equal(H.seriesSummary(5, null, false), "5 samples in 10 minutes");
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_dashboard_js_parses():
    result = subprocess.run(
        ["node", "--check", str(DASHBOARD_DIR / "dashboard.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@needs_node
def test_dashboard_metrics_js_parses():
    result = subprocess.run(
        ["node", "--check", str(METRICS_JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_every_index_script_and_style_is_a_served_static_file():
    """Every script and stylesheet the index references must be
    registered in STATIC_FILES; otherwise the request falls through to
    the text/plain 404 and nosniff blocks the resource."""
    from agent_circus.dashboard_http import STATIC_FILES

    index = _index()
    for match in re.finditer(r'(?:src|href)="([^"]+\.js|[^"]+\.css)"', index):
        path = "/" + match.group(1)
        assert path in STATIC_FILES, f"{path} is referenced but not served"
        assert STATIC_FILES[path][1].startswith(("text/javascript", "text/css")), path


def test_index_loads_metrics_module_before_dashboard_js():
    index = _index()
    metrics_at = index.index('src="dashboard-metrics.js"')
    dashboard_at = index.index('src="dashboard.js"')
    assert metrics_at < dashboard_at, (
        "dashboard-metrics.js must load before dashboard.js"
    )


def test_dashboard_js_records_history_before_rendering():
    js = _js()
    assert "recordHistory(data)" in js
    record_at = js.index("recordHistory(data);")
    render_at = js.index("renderAll();", record_at)
    assert render_at > record_at
    assert "AgentCircusMetricHistory" in js


def test_resource_lines_have_one_color_per_metric():
    js = _js()
    charts = _charts_js()
    css = _css()
    # Each metric maps to its own CSS variable, derived from the id.
    assert "function metricColorVar(id)" in js
    assert '"--metric-" + id.replace' in js
    # Detail charts resolve the variable on the canvas side.
    assert "colorVar: metricColorVar(id)" in js
    assert "options.colorVar" in charts
    assert "function resolveColorVar(name, fallback)" in charts
    # Card sparklines take the color as an option; accent stays the
    # fallback for callers without one.
    assert 'opts.color || "var(--accent)"' in js
    assert 'color: "var(" + metricColorVar(id) + ")"' in js
    # Every theme block (light, dark via media query, dark explicit)
    # defines all four metric colors.
    for name in (
        "--metric-cpu",
        "--metric-memory",
        "--metric-disk-root",
        "--metric-disk-docker",
    ):
        assert css.count(name + ":") == 3, f"{name} not in all theme blocks"
    # The shared legend mark shows all four metric colors.
    assert "var(--metric-cpu) 0 25%" in css


@needs_node
def test_resource_chart_line_uses_resolved_metric_color():
    """Behavior check: uPlot receives the resolved CSS variable color.

    A stubbed getComputedStyle and uPlot prove that resolveColorVar
    really reads the metric variable (trimmed) and that a missing or
    empty variable falls back to the accent color. Source-string tests
    alone cannot catch a resolveColorVar that always returns the
    fallback.
    """
    out = _run_node_test(
        """
const assert = require("assert");
const path = require("path");
require(path.resolve(process.argv[2]));  // dashboard-metrics.js
require(path.resolve(process.argv[3]));  // dashboard-charts.js
const C = globalThis.AgentCircusCharts;
assert(C && typeof C.createResourceChart === "function");

// Theme values the adapter resolves at chart creation.
let vars = { "--accent": "#2a78d6", "--metric-memory": "  #7a52c7  " };
const asked = [];
globalThis.document = { documentElement: {} };
globalThis.getComputedStyle = () => ({
  getPropertyValue(name) {
    asked.push(name);
    return vars[name] === undefined ? "" : vars[name];
  },
});
globalThis.ResizeObserver = class {
  observe() {}
  disconnect() {}
};

const created = [];
globalThis.uPlot = function (opts) {
  created.push(opts);
  this.destroy = () => {};
};

const points = [
  { t: 100, percent: 40, used_bytes: null, available_bytes: null, total_bytes: null },
  { t: 103, percent: 50, used_bytes: null, available_bytes: null, total_bytes: null },
];
const host = { clientWidth: 320, setAttribute() {} };

C.createResourceChart(host, points, { colorVar: "--metric-memory" });
assert.equal(created.length, 1);
// The requested variable is the one read, and its trimmed value
// becomes the uPlot line color.
assert.ok(asked.includes("--metric-memory"), "metric variable not read");
assert.equal(created[0].series[1].stroke, "#7a52c7");

// A missing variable falls back to the accent color.
vars = { "--accent": "#2a78d6" };
created.length = 0;
C.createResourceChart(host, points, { colorVar: "--metric-missing" });
assert.equal(created[0].series[1].stroke, "#2a78d6");

// An empty (whitespace-only) variable also falls back.
vars = { "--accent": "#2a78d6", "--metric-memory": "   " };
created.length = 0;
C.createResourceChart(host, points, { colorVar: "--metric-memory" });
assert.equal(created[0].series[1].stroke, "#2a78d6");

// Without a colorVar option the accent color is used directly.
vars = { "--accent": "#2a78d6", "--metric-memory": "#7a52c7" };
created.length = 0;
C.createResourceChart(host, points, {});
assert.equal(created[0].series[1].stroke, "#2a78d6");
console.log("ok");
""",
        METRICS_JS,
        CHARTS_JS,
    )
    assert "ok" in out


@needs_node
def test_resource_chart_legend_value_shows_percent_unit():
    """The live legend shows "42%", not the bare number uPlot prints."""
    out = _run_node_test(
        """
const assert = require("assert");
const path = require("path");
require(path.resolve(process.argv[2]));  // dashboard-metrics.js
require(path.resolve(process.argv[3]));  // dashboard-charts.js
globalThis.document = { documentElement: {} };
globalThis.getComputedStyle = () => ({ getPropertyValue: () => "#2a78d6" });
globalThis.ResizeObserver = class {
  observe() {}
  disconnect() {}
};
const created = [];
globalThis.uPlot = function (opts) {
  created.push(opts);
  this.destroy = () => {};
};
const host = { clientWidth: 320, setAttribute() {} };
globalThis.AgentCircusCharts.createResourceChart(
  host, [{ t: 100, percent: 40 }, { t: 103, percent: 50 }], {});
const value = created[0].series[1].value;
assert.equal(typeof value, "function");
assert.equal(value(null, 42.4), "42%");
assert.equal(value(null, 4.34), "4.3%");
assert.equal(value(null, 0), "0%");
assert.equal(value(null, null), "--");
// The x series shows the cursor time in 24-hour form, without am/pm.
assert.equal(created[0].series[0].value, "{HH}:{mm}:{ss}");
console.log("ok");
""",
        METRICS_JS,
        CHARTS_JS,
    )
    assert "ok" in out


def test_dashboard_js_renders_resource_charts():
    js = _js()
    for needle in (
        "metricRow",
        "renderCardResources",
        "renderDetailResources",
        "metricListText",
        "diskListRow",
        "percentChart",
        "metrics_error",
    ):
        assert needle in js, f"dashboard.js lacks resource rendering: {needle}"


# ---- pure helpers (executed in Node.js) -------------------------------------


@needs_node
def test_cpu_usage_helper_splits_capacity_and_core_use():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
// 80 across 2 cores: 0.8 busy cores, 40 percent of the capacity.
assert.deepEqual(H.cpuUsage(80, 2), { used_cores: 0.8, capacity_percent: 40 });
assert.deepEqual(H.cpuUsage(100, 1), { used_cores: 1, capacity_percent: 100 });
// Unusable counts give no capacity result.
assert.equal(H.cpuUsage(80, undefined), null);
assert.equal(H.cpuUsage(80, null), null);
assert.equal(H.cpuUsage(80, 0), null);
assert.equal(H.cpuUsage(80, true), null);
assert.equal(H.cpuUsage(80, NaN), null);
assert.equal(H.cpuUsage(80, Infinity), null);
// An unusable percent does not produce NaN either.
assert.equal(H.cpuUsage(undefined, 2), null);
assert.equal(H.cpuUsage(true, 2), null);
assert.equal(H.cpuUsage(NaN, 2), null);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_chart_time_bounds_spans_fixed_retention_window():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
// The window is the retention length, not the sample span.
const bounds = H.chartTimeBounds([{ t: 100 }, { t: 103 }]);
assert.deepEqual(bounds, { start: -497, end: 103 });
assert.equal(bounds.end - bounds.start, H.RETENTION_S);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_chart_time_bounds_keeps_sparse_points_near_right_edge():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
// Mirrors percentChart's x mapping on a 560 px detail chart.
const W = 560;
const points = [{ t: 100 }, { t: 103 }];
const bounds = H.chartTimeBounds(points);
function x(t) { return ((t - bounds.start) / (bounds.end - bounds.start)) * W; }
// The newest point is at the right edge; the older one is close by.
assert.equal(x(103), W);
assert.ok(x(100) > W * 0.99, "older point must stay near the right edge");
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_chart_x_maps_timestamps_and_clamps_out_of_range():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const bounds = { start: 0, end: 600 };
assert.equal(H.chartX(0, bounds, 100), 0);          // start timestamp
assert.equal(H.chartX(600, bounds, 100), 100);      // end timestamp
assert.equal(H.chartX(300, bounds, 100), 50);       // middle
assert.equal(H.chartX(-10, bounds, 100), 0);        // before the start clamps
assert.equal(H.chartX(601, bounds, 100), 100);      // after the end clamps
// A range that does not start at zero.
assert.equal(H.chartX(1050, { start: 1000, end: 1100 }, 200), 100);
// Invalid ranges return a finite value inside 0..width.
assert.equal(H.chartX(50, { start: 600, end: 0 }, 100), 0);
assert.equal(H.chartX(50, { start: 5, end: 5 }, 100), 0);
assert.equal(H.chartX(50, null, 100), 0);
assert.equal(H.chartX(NaN, bounds, 100), 0);
assert.equal(Number.isFinite(H.chartX(50, { start: NaN, end: 10 }, 100)), true);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_nearest_point_index_finds_closest_valid_point():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
assert.equal(H.nearestPointIndex([], 5, "percent"), -1);  // empty array
assert.equal(H.nearestPointIndex([{ t: 7, percent: 1 }], 5, "percent"), 0);
const even = [
  { t: 0, percent: 10 },
  { t: 10, percent: 20 },
  { t: 20, percent: 30 },
];
assert.equal(H.nearestPointIndex(even, 4, "percent"), 0);
assert.equal(H.nearestPointIndex(even, 6, "percent"), 1);
// Irregular timestamps still select by time, not by array position.
const irregular = [
  { t: 0, percent: 1 },
  { t: 3, percent: 2 },
  { t: 40, percent: 3 },
];
assert.equal(H.nearestPointIndex(irregular, 4, "percent"), 1);
assert.equal(H.nearestPointIndex(irregular, 39, "percent"), 2);
// A tie between two equally close points selects the newer one.
const tie = [{ t: 0, percent: 1 }, { t: 10, percent: 2 }];
assert.equal(H.nearestPointIndex(tie, 5, "percent"), 1);
// Invalid timestamps and null values are skipped.
const mixed = [
  { t: NaN, percent: 9 },
  { t: 10, percent: null },
  { t: 20, percent: 5 },
];
assert.equal(H.nearestPointIndex(mixed, 0, "percent"), 2);
assert.equal(H.nearestPointIndex([{ t: 1, percent: null }], 1, "percent"), -1);
// The first and last chart positions select the edge points.
const bounds = { start: 0, end: 20 };
assert.equal(H.nearestPointIndex(even, bounds.start, "percent"), 0);
assert.equal(H.nearestPointIndex(even, bounds.end, "percent"), 2);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_series_peak_and_gap_helpers():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const pts = [
  { t: 0, percent: 10 },
  { t: 5, percent: 42.5 },
  { t: 9, percent: 30 },
];
assert.equal(H.seriesPeak(pts, "percent"), 42.5);
assert.equal(H.seriesPeak([], "percent"), null);
assert.equal(H.seriesPeak(null, "percent"), null);
assert.equal(H.seriesPeak([{ t: 0, percent: null }], "percent"), null);
assert.equal(H.seriesPeak([{ t: 0, percent: 0 }], "percent"), 0);
assert.equal(
  H.hasSeriesGap([{ t: 0, gap_before: false }, { t: 60, gap_before: true }]),
  true
);
assert.equal(H.hasSeriesGap([{ t: 0, gap_before: false }]), false);
assert.equal(H.hasSeriesGap([]), false);
assert.equal(H.hasSeriesGap([{ t: 0 }]), false);
assert.equal(H.hasSeriesGap(null), false);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_series_peak_traffic_extremes():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
// Sixty zero buckets: the peak is 0, so a chart scale must fall back to 1.
const zeros = Array.from({ length: 60 }, (_, i) => ({ t: i * 10, connections: 0 }));
assert.equal(H.seriesPeak(zeros, "connections"), 0);
// One large spike dominates the scale.
const spike = zeros.slice();
spike[30] = { t: 300, connections: 80 };
assert.equal(H.seriesPeak(spike, "connections"), 80);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_series_summary_text_variants():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
assert.equal(
  H.seriesSummary(123, "72%", false),
  "123 samples in 10 minutes · peak 72%"
);
assert.equal(
  H.seriesSummary(123, "72%", true),
  "123 samples in 10 minutes · peak 72% · gaps in data"
);
// Without a valid peak the part is omitted.
assert.equal(H.seriesSummary(5, null, false), "5 samples in 10 minutes");
assert.equal(H.seriesSummary(5, null, true), "5 samples in 10 minutes · gaps in data");
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_chart_time_bounds_empty_series_is_finite_and_nonzero():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const bounds = H.chartTimeBounds([]);
assert.equal(Number.isFinite(bounds.start), true);
assert.equal(Number.isFinite(bounds.end), true);
assert.notEqual(bounds.start, bounds.end);
console.log("ok");
"""
    )
    assert "ok" in out


# ---- browser history module (executed in Node.js) ----------------------------


@needs_node
def test_history_deduplicates_cached_responses():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
h.record(state([view("a", 100)]));
h.record(state([view("a", 100)]));  // same sampled_at: cached duplicate
assert.equal(h.series("a", "cpu").length, 1);
h.record(state([view("a", 103)]));
assert.equal(h.series("a", "cpu").length, 2);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_returns_all_series_with_correct_percentages():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
h.record(state([view("a", 100)]));
const cpu = h.series("a", "cpu");
assert.equal(cpu.length, 1);
// CPU percent is the share of the allocated cores: 80 across 2 cores.
assert.equal(cpu[0].percent, 40);
assert.equal(cpu[0].used_bytes, null);
assert.equal(cpu[0].available_bytes, null);
assert.equal(cpu[0].total_bytes, null);
assert.equal(cpu[0].gap_before, false);
const mem = h.series("a", "memory");
assert.equal(mem[0].percent, 50);  // 100 * 512 / 1024
assert.equal(mem[0].used_bytes, 512);
assert.equal(mem[0].available_bytes, 512);
assert.equal(mem[0].total_bytes, 1024);
const root = h.series("a", "disk:root");
assert.equal(root[0].percent, 25);  // 100 * 100 / (100 + 300)
assert.equal(root[0].total_bytes, 400);
const docker = h.series("a", "disk:docker");
assert.equal(docker[0].percent, 10);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_percent_null_without_valid_denominator():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
h.record(state([
  view("a", 100, { cpu_count: null }),
  view("b", 100, { memory_used_bytes: 512, memory_limit_bytes: 0, memory_available_bytes: null }),
  view("c", 100, { disks: [{ id: "root", used_bytes: 0, available_bytes: 0, total_bytes: 0 }] }),
]));
assert.equal(h.series("a", "cpu")[0].percent, null);
assert.equal(h.series("b", "memory")[0].percent, null);
assert.equal(h.series("c", "disk:root")[0].percent, null);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_missing_data_gives_no_series():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
h.record(state([
  { name: "bare" },  // no resources object
  view("partial", 100, { disks: [] }),
]));
assert.deepEqual(h.series("bare", "cpu"), []);
assert.deepEqual(h.series("unknown", "cpu"), []);
assert.deepEqual(h.series("partial", "disk:root"), []);
assert.equal(h.series("partial", "cpu").length, 1);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_skips_stalled_samples_and_marks_gaps():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
h.record(state([view("a", 100)]));
h.record(state([view("a", 110, { sample_state: "stalled" })]));
assert.equal(h.series("a", "cpu").length, 1);  // stalled values are not live samples
h.record(state([view("a", 160)]));  // 60 s after the last live sample
const series = h.series("a", "cpu");
assert.equal(series.length, 2);
assert.equal(series[1].gap_before, true);
assert.equal(series[1].t, 160);
// A dense sample is not a gap.
h.record(state([view("a", 163)]));
assert.equal(h.series("a", "cpu")[2].gap_before, false);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_retention_and_point_cap():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
// 71 points, 10 s apart, ending at t=700: only t >= 100 survive.
for (let t = 0; t <= 700; t += 10) h.record(state([view("a", t)]));
const series = h.series("a", "cpu");
assert.equal(series.length, 61);
assert.equal(series[0].t, 100);
assert.equal(series[series.length - 1].t, 700);
// The hard cap applies before the retention window is full.
const h2 = H.createHistory();
for (let t = 0; t < 320; t += 1) h2.record(state([view("b", t)]));
assert.equal(h2.series("b", "cpu").length, 300);
assert.equal(h2.series("b", "cpu")[0].t, 20);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_limits_overview_series():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
for (let t = 0; t < 100; t += 1) h.record(state([view("a", t)]));
assert.equal(h.series("a", "cpu").length, 100);  // no limit: all retained
assert.equal(h.series("a", "cpu", 60).length, 60);
assert.equal(h.series("a", "cpu", 60)[0].t, 40);  // last 60 of 100 points
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_removes_deleted_sandboxes():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
h.record(state([view("a", 100), view("b", 100)]));
assert.equal(h.series("b", "cpu").length, 1);
h.record(state([view("a", 103)]));  // b disappeared from the state
assert.deepEqual(h.series("b", "cpu"), []);
assert.equal(h.series("a", "cpu").length, 2);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_history_resets_after_proxy_restart():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
h.record(state([view("a", 100)], 1000));
assert.equal(h.series("a", "cpu").length, 1);
h.record(state([view("a", 103)], 2000));  // proxy restarted
// The restart clears the old lifetime; the revealing sample is fresh
// data of the new proxy, so it stays.
assert.equal(h.series("a", "cpu").length, 1);
assert.equal(h.series("a", "cpu")[0].t, 103);
h.record(state([view("a", 106)], 2000));
assert.equal(h.series("a", "cpu").length, 2);
console.log("ok");
"""
    )
    assert "ok" in out


# ---- server history hydration (executed in Node.js) --------------------------


def _server_state_prologue() -> str:
    """Extra builders for /api/state payloads with resource_history."""
    return (
        HISTORY_PROLOGUE
        + """
function sample(t, overrides) {
  const resources = Object.assign(
    {
      sample_state: "running",
      sampled_at: t,
      cpu_percent: 80,
      cpu_count: 2,
      memory_used_bytes: 512,
      memory_available_bytes: 512,
      memory_limit_bytes: 1024,
      disks: [
        { id: "root", used_bytes: 100, available_bytes: 300, total_bytes: 400 },
      ],
    },
    overrides || {}
  );
  return resources;
}

function serverState(samples, names, startedAt) {
  // names: sandbox names present in data.sandboxes (the state array
  // always contains every sandbox, even in a scoped response).
  const sandboxes = names.map((n) => view(n, samples[n] ? samples[n][samples[n].length - 1].sampled_at : undefined));
  return {
    proxy: { started_at: startedAt === undefined ? 1000 : startedAt },
    sandboxes,
    resource_history: { retention_s: 600, samples },
  };
}
"""
    )


@needs_node
def test_browser_history_hydrates_server_samples_immediately():
    out = _run_history_test(
        _server_state_prologue()
        + """
const h = H.createHistory();
h.record(serverState(
  { "agents-a": [sample(100), sample(103), sample(106)] },
  ["agents-a"]
));
const cpu = h.series("agents-a", "cpu");
assert.equal(cpu.length, 3);
assert.deepEqual(cpu.map((p) => p.t), [100, 103, 106]);
// Percentages come from the shared projection, not duplicated formulas.
assert.equal(cpu[0].percent, 40);
assert.equal(h.series("agents-a", "memory")[0].percent, 50);
assert.equal(h.series("agents-a", "disk:root")[0].percent, 25);
// No gap within the regular cadence.
assert.equal(cpu[2].gap_before, false);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_loads_all_returned_sandbox_names():
    out = _run_history_test(
        _server_state_prologue()
        + """
const h = H.createHistory();
h.record(serverState(
  {
    "agents-a": [sample(100)],
    "agents-b": [sample(100), sample(103)],
    "agents-c": [sample(100)],
  },
  ["agents-a", "agents-b", "agents-c"]
));
const snap = { a: h.series("agents-a", "cpu").length, b: h.series("agents-b", "cpu").length, c: h.series("agents-c", "cpu").length };
assert.deepEqual(snap, { a: 1, b: 2, c: 1 });
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_scoped_update_keeps_other_sandboxes():
    out = _run_history_test(
        _server_state_prologue()
        + """
const h = H.createHistory();
// Overview response: both sandboxes have history.
h.record(serverState(
  { "agents-a": [sample(100), sample(103)], "agents-b": [sample(100)] },
  ["agents-a", "agents-b"]
));
// Scoped detail response for b: a's projection must survive.
h.record(serverState(
  { "agents-b": [sample(100), sample(103), sample(106), sample(109)] },
  ["agents-a", "agents-b"]
));
assert.equal(h.series("agents-a", "cpu").length, 2);  // kept
assert.equal(h.series("agents-b", "cpu").length, 4);  // replaced
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_detail_switch_shows_full_history_for_target():
    out = _run_history_test(
        _server_state_prologue()
        + """
const h = H.createHistory();
const manyA = [];
for (let t = 100; t < 220; t += 3) manyA.push(sample(t));
h.record(serverState({ "agents-a": manyA, "agents-b": [sample(100)] }, ["agents-a", "agents-b"]));
assert.equal(h.series("agents-a", "cpu").length, 40);
// Switch to sandbox B: the full returned history for B appears.
h.record(serverState(
  { "agents-b": [sample(200), sample(203), sample(206)] },
  ["agents-a", "agents-b"]
));
assert.equal(h.series("agents-b", "cpu").length, 3);
assert.equal(h.series("agents-a", "cpu").length, 40);  // untouched
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_reload_restores_server_samples():
    out = _run_history_test(
        _server_state_prologue()
        + """
// Reload simulation: a fresh store (the old one died with the page).
const h = H.createHistory();
h.record(serverState({ "agents-a": [sample(100), sample(103), sample(106)] }, ["agents-a"]));
assert.equal(h.series("agents-a", "cpu").length, 3);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_malformed_samples_do_not_break_valid_ones():
    out = _run_history_test(
        _server_state_prologue()
        + """
const h = H.createHistory();
h.record(serverState(
  {
    "agents-a": [
      null,
      "not-an-object",
      sample(NaN),
      { sample_state: "running", sampled_at: "bad" },
      sample(100),
      sample(103),
    ],
  },
  ["agents-a"]
));
const cpu = h.series("agents-a", "cpu");
assert.deepEqual(cpu.map((p) => p.t), [100, 103]);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_gap_marks_real_collection_failures():
    out = _run_history_test(
        _server_state_prologue()
        + """
const h = H.createHistory();
// 60 s between samples: the proxy collected nothing in between.
h.record(serverState({ "agents-a": [sample(100), sample(160), sample(163)] }, ["agents-a"]));
const cpu = h.series("agents-a", "cpu");
assert.equal(cpu[1].gap_before, true);
assert.equal(cpu[2].gap_before, false);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_without_field_uses_browser_ingestion():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h = H.createHistory();
// A payload without resource_history keeps the compatibility path.
h.record(state([view("a", 100)]));
h.record(state([view("a", 103)]));
assert.equal(h.series("a", "cpu").length, 2);
console.log("ok");
"""
    )
    assert "ok" in out


@needs_node
def test_browser_history_drops_removed_sandboxes_on_server_path():
    out = _run_history_test(
        _server_state_prologue()
        + """
const h = H.createHistory();
h.record(serverState(
  { "agents-a": [sample(100)], "agents-b": [sample(100)] },
  ["agents-a", "agents-b"]
));
assert.equal(h.series("agents-b", "cpu").length, 1);
// b disappeared from the complete sandboxes list: its cache entry goes.
h.record(serverState({ "agents-a": [sample(103)] }, ["agents-a"]));
assert.deepEqual(h.series("agents-b", "cpu"), []);
assert.equal(h.series("agents-a", "cpu").length, 1);
console.log("ok");
"""
    )
    assert "ok" in out


def test_browser_history_header_states_proxy_ownership():
    js = (DASHBOARD_DIR / "dashboard-metrics.js").read_text()
    assert "proxy-owned" in js or "The running proxy collects" in js
    assert "projection" in js


@needs_node
def test_history_stores_are_independent():
    out = _run_history_test(
        HISTORY_PROLOGUE
        + """
const h1 = H.createHistory();
const h2 = H.createHistory();
h1.record(state([view("a", 100)]));
assert.equal(h2.series("a", "cpu").length, 0);
console.log("ok");
"""
    )
    assert "ok" in out


SHELL_DIR = DASHBOARD_DIR


def _shell_js() -> str:
    return (SHELL_DIR / "shell.js").read_text()


def _shell_html() -> str:
    return (SHELL_DIR / "shell.html").read_text()


def _favicon_bytes() -> bytes:
    return (DASHBOARD_DIR / "favicon.png").read_bytes()


def test_shell_js_never_uses_html_injection():
    js = _shell_js()
    for needle in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert needle not in js, f"shell.js must not use {needle}"


def test_shell_html_has_no_inline_script_or_style():
    import re

    html = _shell_html()
    assert "<script>" not in html
    assert "style=" not in html
    assert not re.search(r"\son[a-z]+=", html)
    for required in (
        "shell-back",
        "shell-sandbox",
        "shell-status",
        "shell-theme",
        "shell-font-down",
        "shell-font-up",
        "shell-reconnect",
        "shell-message",
        "shell-message-text",
        "terminal",
    ):
        assert f'id="{required}"' in html, f"missing #{required}"


def test_shell_js_sends_hello_with_token_and_size():
    js = _shell_js()
    for needle in (
        '"hello"',
        "token",
        "cols",
        "rows",
        "binaryType",
        "protocol_version",
    ):
        assert needle in js, f"shell.js does not send {needle}"


def test_shell_js_protocol_version_matches_python():
    js = _shell_js()
    match = re.search(r"var BROWSER_PROTOCOL_VERSION = (\d+);", js)
    assert match, "shell.js has no BROWSER_PROTOCOL_VERSION"
    assert int(match.group(1)) == BROWSER_PROTOCOL_VERSION


def test_shell_js_subprotocol_matches_python():
    js = _shell_js()
    match = re.search(r'var BROWSER_PROTOCOL_SUBPROTOCOL = "([^"]+)";', js)
    assert match, "shell.js has no BROWSER_PROTOCOL_SUBPROTOCOL"
    assert match.group(1) == BROWSER_PROTOCOL_SUBPROTOCOL


def test_shell_js_compares_subprotocol_before_hello():
    js = _shell_js()
    # The page requests the subprotocol in the WebSocket constructor.
    constructor_at = js.index("new WebSocket(")
    assert (
        "BROWSER_PROTOCOL_SUBPROTOCOL"
        in js[constructor_at : js.index(";", constructor_at)]
    )
    # ws.protocol is compared in onopen, and the mismatch path closes
    # with a return before the first ws.send call.
    onopen_at = js.index("ws.onopen")
    send_at = js.index("ws.send(", onopen_at)
    onopen_before_send = js[onopen_at:send_at]
    assert "ws.protocol !== BROWSER_PROTOCOL_SUBPROTOCOL" in onopen_before_send
    assert "ws.close(" in onopen_before_send
    assert "return;" in onopen_before_send


def test_shell_js_has_fatal_protocol_mismatch_path():
    js = _shell_js()
    assert "INCOMPATIBLE_PROTOCOL_CLOSE_CODE" in js
    assert "This page is incompatible with the running proxy. Reload the page." in js
    # The reload message must not offer a reconnect button.
    mismatch_at = js.index("INCOMPATIBLE_PROTOCOL_CLOSE_CODE)")
    block = js[mismatch_at : js.index("}", mismatch_at)]
    assert 'el("shell-reconnect").hidden = true' in block


def test_dashboard_js_strips_token_from_hash():
    js = _js()
    assert "replaceState" in js
    # The localStorage key (built from the prefix constant).
    assert 'STORAGE_PREFIX + "shell-token"' in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_shell_js_parses():
    result = subprocess.run(
        ["node", "--check", str(SHELL_DIR / "shell.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_pages_link_the_favicon():
    for html in (_index(), _shell_html()):
        assert 'rel="icon"' in html, "page does not link a favicon"
        assert 'href="favicon.png"' in html, "page does not link favicon.png"


def test_favicon_is_a_valid_32x32_png():
    import struct

    data = _favicon_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG file"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (32, 32), f"favicon is {width}x{height}, not 32x32"


def test_shell_html_loads_themes_before_shell_js():
    html = _shell_html()
    themes_at = html.index('src="shell-themes.js"')
    shell_at = html.index('src="shell.js"')
    assert themes_at < shell_at, "shell-themes.js must load before shell.js"
    tag_start = html.rindex("<script", 0, themes_at)
    tag_end = html.index(">", themes_at)
    assert "defer" in html[tag_start:tag_end], "shell-themes.js must have defer"


def test_shell_js_applies_themes():
    js = _shell_js()
    for needle in (
        "MSB_SHELL_THEMES",
        '"shell-theme"',
        "term.options.theme",
        "prefers-color-scheme",
        '"storage"',
        'read("theme")',
        "optgroup",
        "--term-bg",
    ):
        assert needle in js, f"shell.js lacks theme handling: {needle}"


def test_shell_js_has_no_hard_coded_selection_rgba():
    js = _shell_js()
    assert "rgba(" not in js, "shell.js must not hard-code selection colors"


def test_log_dialog_title_uses_project_name():
    js = _js()
    start = js.index("function openLogDialog(")
    body = js[start : js.index("function fetchLog(", start)]
    assert "logTarget = { sandbox: sandbox.name" in body
    assert "displayName(sandbox)" in body
    assert "logsButton(sandbox.name" not in js


def test_detail_title_is_set_only_by_render_detail():
    js = _js()
    start = js.index("function applyRoute(")
    body = js[start : js.index('window.addEventListener("hashchange"', start)]
    assert 'document.title = "agent-circus dashboard";' in body
    assert "route.sandbox +" not in body
    assert js.count('" · agent-circus dashboard"') == 2


def test_shell_link_carries_only_the_sandbox_name():
    js = _js()
    assert "&project=" not in js
    assert 'link.href = "/shell?sandbox=" + encodeURIComponent(sandboxName);' in js


def test_shell_js_looks_up_the_project_name_from_the_api():
    js = _shell_js()
    assert 'get("project")' not in js
    for needle in (
        '"/api/state?sandbox="',
        '"X-Agent-Circus-Protocol-Version"',
        "data.protocol_version !== BROWSER_PROTOCOL_VERSION",
        "match.project",
    ):
        assert needle in js, f"shell.js lacks the project lookup: {needle}"


def test_chart_legends_show_24_hour_time():
    charts = CHARTS_JS.read_text()
    assert 'return { value: "{HH}:{mm}:{ss}" };' in charts
    # Both the resource and the traffic chart use the shared x series.
    assert charts.count("timeSeries(),") == 2
    assert "{aa}" not in charts and "{h}" not in charts


def test_dashboard_shows_dates_in_one_fixed_format():
    js = _js()
    # toLocaleString follows the browser language and can show am/pm.
    assert "toLocale" not in js
    assert "fmtDateTime(sandbox.created_at)" in js
    assert '"." + two(d.getMonth() + 1) + "." + d.getFullYear()' in js


def test_shell_reconnect_button_is_inside_the_message():
    html = _shell_html()
    header = html[html.index('<header class="shell-bar">') : html.index("</header>")]
    assert 'id="shell-reconnect"' not in header
    message_at = html.index('id="shell-message"')
    text_at = html.index('id="shell-message-text"')
    assert message_at < text_at < html.index('id="shell-reconnect"')
    js = _shell_js()
    assert 'el("shell-message-text").replaceChildren(' in js
    assert "Reconnect?" not in js


def test_shell_enter_reconnects_only_when_offered():
    js = _shell_js()
    on_data = js[js.index("term.onData(") : js.index("term.onResize(")]
    assert 'reconnectOffered && data === "\\r"' in on_data
    assert "reconnect();" in on_data
    assert "Press Enter to reconnect." in js
    # Only offerReconnect shows the button, and only two close paths
    # call it. The fatal paths (4401, 4406, 4503) keep it hidden.
    assert js.count('el("shell-reconnect").hidden = false') == 1
    assert js.count("offerReconnect();") == 2
