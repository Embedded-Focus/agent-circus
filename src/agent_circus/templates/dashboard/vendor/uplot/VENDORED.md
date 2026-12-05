# Vendored uPlot

These files are copied from the npm package below so the dashboard
charts work offline and no third-party code is loaded at runtime.

| Package | Version | Tarball | integrity (sha512, base64) |
|---|---|---|---|
| `uplot` | 1.6.32 | `https://registry.npmjs.org/uplot/-/uplot-1.6.32.tgz` | `KIMVnG68zvu5XXUbC4LQEPnhwOxBuLyW1AHtpm6IKTXImkbLgkMy+jabjLgSLMasNuGGzQm/ep3tOkyTxpiQIw==` |

Copied files, vendored on 2026-11-27:

| File | Source in the package | SHA-256 |
|---|---|---|
| `uPlot.iife.min.js` | `package/dist/uPlot.iife.min.js` | `19c8d4c6ad88929a79f4ae49d6f7161566dfd0ba3d15cc495e974f787eb78f1f` |
| `uPlot.min.css` | `package/dist/uPlot.min.css` | `df630c6a8d6f8eeaff264b50f73ce5b114f646ffd9a0bb74f049b0a00135fa04` |
| `LICENSE` | `package/LICENSE` | `8f989229699b4fe2f1a0432d0e9edc338a8a911e250e2d1b01ecd770a5f5b1bd` |

Edit made while copying: none. The files are byte-for-byte copies of
the release. The dist build carries no source-map reference.

The IIFE build publishes one global, `uPlot`. The dashboard accesses it
through `globalThis.uPlot`; no module loader is involved.

## How to update

1. Read `https://registry.npmjs.org/uplot/latest` (fields `version`,
   `dist.tarball`, `dist.integrity`).
2. Download the tarball into an empty directory outside the
   repository; verify it against `dist.integrity` (sha512, base64)
   before extracting.
3. Copy `package/dist/uPlot.iife.min.js`, `package/dist/uPlot.min.css`
   and `package/LICENSE` here without editing them.
4. Update the tables above (version, integrity value, file hashes,
   date) and the hashes in `tests/test_uplot_vendor.py`.
