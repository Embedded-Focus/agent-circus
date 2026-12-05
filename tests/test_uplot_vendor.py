"""Guards for the vendored uPlot files (hashes, license, serving, CSP)."""

import hashlib
import re
from importlib import resources
from pathlib import Path

from agent_circus.dashboard_http import DASHBOARD_CSP, STATIC_FILES

VENDOR_DIR = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "agent_circus"
    / "templates"
    / "dashboard"
    / "vendor"
    / "uplot"
)

DASHBOARD_DIR = VENDOR_DIR.parent.parent


def _index() -> str:
    return (DASHBOARD_DIR / "index.html").read_text()


def _recorded_hashes() -> dict[str, str]:
    """Parse the file-hash table of VENDORED.md.

    :returns: Mapping of file name to SHA-256 hex digest.
    """
    text = (VENDOR_DIR / "VENDORED.md").read_text()
    hashes: dict[str, str] = {}
    for row in text.splitlines():
        match = re.match(r"^\| `([^`]+)` \|[^|]+\| `([0-9a-f]{64})` \|$", row)
        if match:
            hashes[match.group(1)] = match.group(2)
    return hashes


def _expected_sha256(name: str) -> str:
    """Read the SHA-256 of a vendored file.

    :param name: File name inside the vendor directory.
    :returns: The hex digest of the file content.
    """
    return hashlib.sha256((VENDOR_DIR / name).read_bytes()).hexdigest()


def test_vendored_files_match_recorded_hashes():
    hashes = _recorded_hashes()
    assert set(hashes) == {"uPlot.iife.min.js", "uPlot.min.css", "LICENSE"}
    for name, expected in hashes.items():
        assert _expected_sha256(name) == expected, name


def test_vendored_files_match_release_hashes():
    # The plan-recorded release hashes; a mismatch means someone edited
    # or replaced a vendored file.
    assert _expected_sha256("uPlot.iife.min.js") == (
        "19c8d4c6ad88929a79f4ae49d6f7161566dfd0ba3d15cc495e974f787eb78f1f"
    )
    assert _expected_sha256("uPlot.min.css") == (
        "df630c6a8d6f8eeaff264b50f73ce5b114f646ffd9a0bb74f049b0a00135fa04"
    )
    assert _expected_sha256("LICENSE") == (
        "8f989229699b4fe2f1a0432d0e9edc338a8a911e250e2d1b01ecd770a5f5b1bd"
    )


def test_vendored_files_have_no_source_map_references():
    for name in ("uPlot.iife.min.js", "uPlot.min.css"):
        assert "sourceMappingURL" not in (VENDOR_DIR / name).read_text(), name


def test_vendored_license_present():
    text = (VENDOR_DIR / "LICENSE").read_text()
    assert "MIT" in text
    assert "uPlot" in text or "Leon Sorokin" in text


def test_vendored_files_record_tarball_integrity():
    text = (VENDOR_DIR / "VENDORED.md").read_text()
    assert "uplot-1.6.32.tgz" in text
    assert (
        "KIMVnG68zvu5XXUbC4LQEPnhwOxBuLyW1AHtpm6IKTXImkbLgkMy+"
        "jabjLgSLMasNuGGzQm/ep3tOkyTxpiQIw==" in text
    )


def test_vendor_files_are_served():
    for path, file_name in (
        ("/vendor/uplot/uPlot.iife.min.js", "vendor/uplot/uPlot.iife.min.js"),
        ("/vendor/uplot/uPlot.min.css", "vendor/uplot/uPlot.min.css"),
    ):
        assert path in STATIC_FILES
        assert STATIC_FILES[path][0] == file_name
        resource = resources.files("agent_circus").joinpath(
            f"templates/dashboard/{file_name}"
        )
        assert resource.is_file(), f"missing packaged asset for {path}"


def test_vendor_files_use_matching_content_types():
    assert STATIC_FILES["/vendor/uplot/uPlot.iife.min.js"][1].startswith(
        "text/javascript"
    )
    assert STATIC_FILES["/vendor/uplot/uPlot.min.css"][1].startswith("text/css")


def test_index_loads_local_uplot_files_only():
    index = _index()
    assert 'src="vendor/uplot/uPlot.iife.min.js"' in index
    assert 'href="vendor/uplot/uPlot.min.css"' in index
    # No CDN or other remote URL in any script or stylesheet link.
    for match in re.finditer(r'(?:src|href)="([^"]+)"', index):
        url = match.group(1)
        assert not url.startswith("http"), url
        assert "//" not in url.split("#")[0].split("?")[0] or url.startswith("/"), url


def test_uplot_stylesheet_loads_before_dashboard_css():
    index = _index()
    uplot_at = index.index('href="vendor/uplot/uPlot.min.css"')
    dashboard_at = index.index('href="dashboard.css"')
    assert uplot_at < dashboard_at, "dashboard.css must override uPlot defaults"


def test_deferred_script_order_matches_required_order():
    index = _index()
    order = [
        "vendor/uplot/uPlot.iife.min.js",
        "dashboard-metrics.js",
        "dashboard-charts.js",
        "dashboard.js",
    ]
    positions = []
    for name in order:
        src_at = index.index(f'src="{name}"')
        tag_start = index.rindex("<script", 0, src_at)
        tag_end = index.index(">", src_at)
        assert "defer" in index[tag_start:tag_end], f"{name} must be deferred"
        positions.append(src_at)
    assert positions == sorted(positions), "script order changed"


def test_dashboard_policy_allows_style_attributes_only():
    # Inline style attributes are allowed (uPlot needs them), but
    # inline style elements and inline scripts stay blocked.
    assert "style-src-attr 'unsafe-inline'" in DASHBOARD_CSP
    assert "style-src-elem 'self'" in DASHBOARD_CSP
    assert "style-src 'self'" in DASHBOARD_CSP
    assert "script-src 'self'" in DASHBOARD_CSP
    # No unsafe-inline outside the style-src-attr directive.
    rest = DASHBOARD_CSP.replace("style-src-attr 'unsafe-inline'", "")
    assert "unsafe-inline" not in rest
