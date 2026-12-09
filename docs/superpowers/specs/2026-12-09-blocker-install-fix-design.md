# Blocker fix: installable fresh clones (2026-12-09)

## Intent

Remove the install blockers from the 2026-12-09 deep review. Today a fresh
clone cannot install: `open-eda-file-tools` is unpublished and sourced only
as an editable sibling checkout at `../open-eda-file-tools`, the wheel
metadata names no version, and the sibling pin (`400af718`) exists only in
the README and the smoke script. The sibling `main` has since moved to
`f711ecb` (pushed), eight commits past the pin, including Liberty LVF sigma
parsing that longhaul's variation path reads.

## Chosen approach

Make the dependency a PEP 508 direct reference to the exact git commit:

```toml
dependencies = [
    "open-eda-file-tools @ git+https://github.com/smprather/open-eda-file-tools@f711ecb5a7351bc66b0dfc5c8aa7ace612df197c",
]
```

- One source of truth for the rev: the dependency string. `uv.lock` records
  the same rev. The `[tool.uv.sources]` editable mapping is deleted.
- Both uv and pip honor direct references, so `uv sync`, `pip install` from
  the sdist, and install from the wheel all resolve the same commit.
- The smoke script drops its sibling-checkout logic (separate sibling wheel
  build, pin comparison) and instead preflights the tools a git-source build
  needs (uv, git, tar, cargo/rustc). The rev itself is enforced by the
  lockfile and a packaging test.
- README prerequisites and install sections describe the git-pinned
  dependency instead of a sibling checkout.

Rejected: keeping the sibling layout with stronger pin enforcement (fresh
clones still fail), publishing the sibling to PyPI (needs multi-platform
maturin wheels and release credentials; revisit later), vendoring the
sibling subtree (duplicates an actively developed repo).

## Non-goals

- The wheel stays `py3-none-linux_x86_64`. The bundled reducer and OSDI
  modules are x86-64 ELF. Other hosts install from source and build the
  reducer locally, per the existing README fallback.
- No change to the sibling repo. Its dirty working tree is left untouched;
  the pin names the pushed commit `f711ecb`.

## Verification

- A packaging test reads `pyproject.toml` and asserts the dependency is a
  direct git reference at a full 40-character commit, not a branch or bare
  name. It fails against the old editable-path setup.
- `uv lock` regenerates the lockfile against the git source.
- `uv sync` succeeds in this repo.
- A clean copy of the repo in a scratch directory, with no sibling checkout
  beside it, runs `uv sync --locked` successfully. This is the blocker proof.
- The fast test suite (`uv run pytest -q -m 'not slow'`) passes.
