# Vendored: spice-subckt-rc-reduce

The RC reducer longhaul uses for LPE cell netlists. It is a git subtree, not a
copy, so it can be updated with `git subtree pull`.

- **Upstream:** https://github.com/smprather/spice-subckt-rc-reduce
- **Commit vendored:** `48c8c05c5b5b8e229a0da9e7157978b9da1ebe76`, tag
  `v0.1.2` ("Release 0.1.2"). It is the newest tagged release, and the one the
  Engineering Loadout prebuilt binary is built from; upstream `main` carries
  unreleased lump-star work, which is deliberately not vendored.
- **First vendored:** 2026-12-05 at `8b80671` ("Add LPE lump reduction and
  validate RC fidelity"), the commit that added `-a lump`.
- **Synced:** 2026-12-07 to `v0.1.2` with `git subtree pull --squash`, so the
  subtree carries one squashed commit per update rather than upstream history.
- **Not vendored:** `target/` (build output, git-ignored). The prebuilt binary
  is committed at `bin/spice-subckt-rc-reduce` (glibc 2.28, so it runs on EL8
  and newer); it is the default `[spice.lpe.reduce] binary`, and
  `$LONGHAUL_REDUCER` overrides it. Rebuild with
  `cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`;
  the fresh binary lands under `target/release/`.

If the pin ever has to move, say why here and update `reduce.reducer_id`:
longhaul keys the reduction cache on the sha256 of the binary, so a new build
invalidates cached reductions on its own.

## The prebuilt binary

The binary is the Engineering Loadout `el8.x86_64.glibc2p28` build of
tag `v0.1.2`, so source and binary are the same release.

`bin/spice-subckt-rc-reduce` was taken from the Engineering Loadout payload
`el8.x86_64.glibc2p28/bin/spice-subckt-rc-reduce.bz2`, the EL8 build that needs
only glibc 2.28:

- sha256: `21b7a8680c66b6faf4b2152c78f70e78f61f8276d52cd1fb281585c42b011a19`
- BuildID: `f6eb31b3878ceef2d7d704838da7d557305bcc07`
- It imports at most `GLIBC_2.28` (the local cargo build needed 2.34).
- License: MIT, the same as the subtree; the source is here, so the binary can
  be rebuilt rather than trusted.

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
`/vendor`).

## `open-eda-file-tools` (`2026.12.17`)

- **Upstream:** https://github.com/smprather/open-eda-file-tools
- **Tag / Release:** `v2026.12.17` (`9abb294`), EL8 (`manylinux_2_28_x86_64`)
  wheels built in `almalinux:8.10` (`--network none`, `GLIBC <= 2.28`),
  matching the release assets attached to `v2026.12.17`:
  - `open_eda_file_tools-2026.12.17-cp314-cp314-manylinux_2_28_x86_64.whl`
    sha256: `1ed47a9890ef4c5ca3e680977624c409afbb808c1beb33a61314caa8f985e38e`
  - `open_eda_file_tools-2026.12.17-cp315-cp315-manylinux_2_28_x86_64.whl`
    sha256: `05a3202808cf45b68dbd88dff065d12ea2e5512dbab923ca47aabd216e8431b3`
- **Why this pin:** Liberty memory (#53-#57): `input_info` sizing,
  `memory="auto"` streaming of files too large to hold whole, and the
  `index_dir` cell-range index.

## `lsf-emulator` (`0.3.0`)

- **Upstream:** https://github.com/smprather/lsf-emulator
- **Tag / Release:** `v0.3.0` (`1301cea`), pure-Python dev dependency used by
  the real-daemon LSF tests, matching the release asset attached to `v0.3.0`:
  - `lsf_emulator-0.3.0-py3-none-any.whl`
    sha256: `78a1243ccbf47e9fab807c39b313d572ee45968b41ab2027e4f6f7dd4a603d60`
