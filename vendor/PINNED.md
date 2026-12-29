# Vendored: spice-subckt-rc-reduce

Longhaul uses the reducer for extracted cell netlists.

- **Upstream:** https://github.com/smprather/spice-subckt-rc-reduce
- **Commit:** `1e4db71d853eb2d22719d1c0956b0f1a4044f392` ([upstream issue #9](https://github.com/smprather/spice-subckt-rc-reduce/issues/9)).
- **Tree:** `c158e0a644400fc7d9f438f7d6068f1bcbb3361e`. The entire subtree is
  the upstream commit's source tree.
- **Packaged executable:** `src/longhaul/demo/bin/spice-subckt-rc-reduce`.
  It is outside the upstream subtree and comes from the same pinned commit.
  `$LONGHAUL_REDUCER` can override the executable for an installation.

To update the pin, import the full tree of a merged upstream commit and record
its commit, tree and build information here. Longhaul includes the binary's
SHA-256 in the reduction cache key, so a different build refreshes the cache.

## The prebuilt binary

Built for x86-64 with Rust 1.100.1 in the AlmaLinux 8 build image
`sha256:cfafded8e8b152f660a8e771420acdf2348e05eaecaa9e4ab72d92cac95242ee`.
The resulting binary imports at most `GLIBC_2.28`.

- SHA-256: `5d0e079dc0bd9303514f02e7a9dd70ce639c20893db1dabacea7b8ebe903dbda`
- ELF Build ID: `4a4c006109aa07dfeaba9230cc137010205c08b8`
- License: MIT.

To build from source, run
`cargo build --locked --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`.
Cargo writes `target/release/rc-reduce` under the reducer directory. Build on
EL8 for the same glibc compatibility floor.

# Vendored: open-eda-file-tools

The Liberty/LEF/SPICE readers longhaul reads all collateral through. It is a
git subtree, like the reducer, so it can be updated with `git subtree pull`.
Installs still come from the prebuilt wheels in `vendor/wheels/` (below); the
source is here so the wheels can be rebuilt offline (its own `vendor/cargo`
holds every crate) and read without GitHub access.

- **Upstream:** https://github.com/smprather/open-eda-file-tools
- **Commit vendored:** `fab41e4a349b0638617a66b45b70d419063379f2`, tag
  `v2026.12.29` ("release: 2026.12.29"), the commit the two vendored wheels
  were built from. Vendored tree hash
  `6a95439691a3690641c91db028f9148e7181f0e9`, the same as the tag's tree, so
  the copy is byte-for-byte upstream.
- **First vendored:** 2026-12-19 with `git subtree add --squash`, so the
  subtree carries one squashed commit per update rather than upstream history.
- **Kept out:** the longhaul sdist excludes the subtree (it installs from the
  wheels), and ruff and ty skip `vendor/`. pytest collects only `tests/`.
- **Rebuild the wheels** from the subtree in AlmaLinux 8.10, once per Python
  (see its `BUILD.md`, "Wheels: always RHEL 8.10-compatible"):

  ```sh
  cd vendor/open-eda-file-tools
  WHEEL_OUT=../wheels scripts/build-wheel-el8.sh
  PYTHON_HOME=~/.local/share/uv/python/cpython-3.14.<n>-linux-x86_64-gnu \
      WHEEL_OUT=../wheels scripts/build-wheel-el8.sh
  ```

- **Repin:** `git subtree pull --prefix=vendor/open-eda-file-tools
  https://github.com/smprather/open-eda-file-tools vX --squash`, replace both
  wheels with that tag's, move the `open-eda-file-tools==` pin in
  `pyproject.toml` and `uv lock`, then update this file and the wheel hashes
  below. `tests/test_packaging.py` fails while the subtree version, the pin
  and the wheel filenames disagree.
- **License:** MIT, the same as the subtree's `LICENSE`.

# Bundled: libxcb-cursor (xcb-util-cursor)

Qt 6.5 and later link their X11 platform plugin against `libxcb-cursor.so.0`.
RHEL 8 ships it only in EPEL (`xcb-util-cursor`), so without EPEL the GUI
aborts at start on a real X display. The wheel carries the EPEL 8 build at
`src/longhaul/gui/native/libxcb-cursor.so.0`; `longhaul/gui/xcb.py` loads it
when the GUI is imported, unless the system has its own copy, and the dynamic
loader then hands it to Qt's plugin by soname.

- **Package:** `xcb-util-cursor-0.1.3-9.el8.x86_64` from EPEL 8 (vendor
  Fedora Project, built 2019-10-25, source `xcb-util-cursor-0.1.3-9.el8.src.rpm`).
  Its signature checked against the EPEL 8 key (`rpm -K`).
- **RPM sha256:** `0f24f2646e3b33c46d3c19d0d31c2246f1ca45352e7f1ea80d3c3563874bb369`
- **Library:** `/usr/lib64/libxcb-cursor.so.0.0.0` from that RPM, stored under
  its soname.
  - sha256: `283f9e71cf0f8ed788a939384dca9333dbe455e8d87956b6529e6a1205cb9bca`
  - BuildID: `38dd3f31596249633f9f09c718bce5a9ffb15bba`
  - Imports at most `GLIBC_2.8`; no RPATH or RUNPATH.
  - Needs `libxcb`, `libxcb-render`, `libxcb-shm`, `libxcb-image` and
    `libxcb-render-util`, all in the RHEL 8 base repos (`libxcb`,
    `xcb-util-image`, `xcb-util-renderutil`) and all needed by Qt's xcb plugin
    anyway.
- **License:** MIT, Copyright 2013 Michael Stapelberg; the RPM's `COPYING`
  ships beside the library as `COPYING.xcb-util-cursor`.

`scripts/fetch_xcb_cursor.sh` downloads and unpacks the same RPM in an
`almalinux:8.10` container, checks both hashes and writes the two files back.

# Bundled: Noto Sans & Noto Sans Mono fonts

The GUI ships `Noto Sans` (Regular, Medium, Bold, Italic, BoldItalic) and
`Noto Sans Mono` (Regular, Bold) at `src/longhaul/gui/fonts/` so RHEL 8 and
minimal hosts without `google-noto-sans-fonts` render identically to the
reference desktop. `longhaul/gui/theme.py` (`install_fonts()`) registers them
in-process via `QFontDatabase.addApplicationFont`, and registers matplotlib's
bundled `DejaVu Sans` as a glyph fallback (`→`, `≥`, `★`) if the host lacks a
system copy.

- **Upstream:** `notofonts/latin-greek-cyrillic` (`Noto Sans` v2.015,
  `Noto Sans Mono` v2.014; `noto-fonts 1:2026.12.01-1`).
- **License:** SIL Open Font License 1.1 (`src/longhaul/gui/fonts/LICENSE`).
- **Files (sha256):**
  - `NotoSans-Regular.ttf`: `478c558ea716033cd60c03438f628dfa75694dcf6b5f6d505a2f05fd2b4f3823`
  - `NotoSans-Medium.ttf`: `635d93d1131d791f2576de90b3bb0f7cdf61929906e8420a61b5f7f8e76420bb`
  - `NotoSans-Bold.ttf`: `1df075a380fc7cb898acf64c1f7b3b4dd780de3caa860178bf929de35817a913`
  - `NotoSans-Italic.ttf`: `467e3f89eeca4108bb8710a2b9e0cf2281ac56d5b0609211a83776d0505eecb5`
  - `NotoSans-BoldItalic.ttf`: `1b602a9d6353be42c91df097a4857b69fa2696f26703d7a33b54a15d87c2622c`
  - `NotoSansMono-Regular.ttf`: `65b5e2b2c4a1fba9ae8be1f026cb35b03dcb8886d9b2a4147054fde12f7e767d`
  - `NotoSansMono-Bold.ttf`: `a21ea0ba6ea49fda7b34ca39a504b487f1130885d36e1a4f9f4255b3ba6994bc`

# Wheelhouse: `vendor/wheels/`

Private/GitHub-only Python dependencies are pre-built and stored in
`vendor/wheels/` so `uv sync` and offline `--offline --no-index` builds
never need GitHub access or a Rust toolchain at install time (`pyproject.toml`
configures `[tool.uv] find-links = ["vendor/wheels"]`, and the sdist includes
`/vendor`, less the file-tools source).

## `open-eda-file-tools` (`2026.12.29`)

- **Upstream:** https://github.com/smprather/open-eda-file-tools
- **Tag / Release:** `v2026.12.29` (`fab41e4`, the source vendored above),
  EL8 (`manylinux_2_28_x86_64`) wheels (imports at most `GLIBC_2.28`), identical to the release assets
  attached to `v2026.12.29`:
  - `open_eda_file_tools-2026.12.29-cp314-cp314-manylinux_2_28_x86_64.whl`
    sha256: `36ccae76cfdf0465b86e28a1bd9f45ecb72d6e6fc67fbef417a4d26ab4b90300`
  - `open_eda_file_tools-2026.12.29-cp315-cp315-manylinux_2_28_x86_64.whl`
    sha256: `921f7da45731f936f1326c4085847f1f0893a18ffe3ace7ebaf83bbf0bf867c9`
- **Why this pin:** `spice_tools.fingerprint()` / `fingerprint_manifest()` for
  section-aware recursive SPICE input closures and BLAKE3 hashing, including
  symlink parent-directory preservation (#68), ngspice `pre_osdi` and bare
  `endc` (#69), and `path_aliases` for portable cross-run cache keys (#70).
  Earlier pins: `2026.12.19` for Spectre-syntax subckt definitions (#67),
  `2026.12.17` for the Liberty memory work (#53-#57: `input_info` sizing,
  `memory="auto"` streaming, the `index_dir` cell-range index).

## `lsf-emulator` (`0.4.0`)

- **Upstream:** https://github.com/smprather/lsf-emulator
- **Tag / Release:** `v0.4.0` (`b08a52e`), pure-Python dev dependency used by
  the real-daemon LSF tests. Published on PyPI (no GitHub release assets);
  the wheel is that published artifact:
  - `lsf_emulator-0.4.0-py3-none-any.whl`
    sha256: `1dbd6f5b4a053afdfc4050f02faba202472b3513f057c97558de88f32327446a`
- **Why this pin:** Emulated execution hosts now honour `HIDDEN_PATHS` for
  `-o`/`-oo`/`-e`/`-eo` output files (lsf-emulator #8), and `bsub -ptl`,
  `bmod -ptl`/`-ptln` and the queue `PEND_TIME_LIMIT` are implemented (#9).
  Earlier pins: `0.3.0` for `bjobs -o` and the stable emulator test harness.
