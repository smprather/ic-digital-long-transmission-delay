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
