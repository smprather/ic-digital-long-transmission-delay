# Vendored: spice-subckt-rc-reduce

The RC reducer longhaul uses for LPE cell netlists. It is a git subtree, not a
copy, so it can be updated with `git subtree pull`.

- **Upstream:** https://github.com/smprather/spice-subckt-rc-reduce
- **Commit vendored:** `8b80671c81c852f767c33da545232a6e350ff1af`
  ("Add LPE lump reduction and validate RC fidelity") — the commit the design
  addendum pins, and the one that adds `-a lump`.
- **Vendored on:** 2026-12-05, with `git subtree add --squash`, so the subtree
  carries one squashed commit rather than upstream history.
- **Branch used for the add:** a temporary `longhaul-pin` branch in a local
  clone at that commit, because `git subtree add` needs a ref rather than a
  bare SHA.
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

`bin/spice-subckt-rc-reduce` was taken from the Engineering Loadout payload
`el8.x86_64.glibc2p28/bin/spice-subckt-rc-reduce.bz2`, the EL8 build that needs
only glibc 2.28:

- sha256: `21b7a8680c66b6faf4b2152c78f70e78f61f8276d52cd1fb281585c42b011a19`
- BuildID: `f6eb31b3878ceef2d7d704838da7d557305bcc07`
- It imports at most `GLIBC_2.28` (the local cargo build needed 2.34).
- License: MIT, the same as the subtree; the source is here, so the binary can
  be rebuilt rather than trusted.
