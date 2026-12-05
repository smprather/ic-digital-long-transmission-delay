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
- **Not vendored:** `target/` (build output, git-ignored). Build it with
  `cargo build --release --manifest-path vendor/spice-subckt-rc-reduce/Cargo.toml`;
  the binary lands at
  `vendor/spice-subckt-rc-reduce/target/release/spice-subckt-rc-reduce`, which
  is the default `[spice.lpe.reduce] binary`.

If the pin ever has to move, say why here and update `reduce.reducer_id`:
longhaul keys the reduction cache on the sha256 of the binary, so a new build
invalidates cached reductions on its own.
