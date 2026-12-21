# Agent Guide for `longhaul`

## Setting Up `config.toml` or Onboarding a PDK
Read [`docs/config-guide.md`](docs/config-guide.md) first. It has the complete key-by-key TOML schema, Liberty `pvt_regex` / `sources` rules, `[cells.rail_pins]` multi-rail mapping, `[lef] ignore_layers`, Magic vs custom `[rc] backend` (`module:callable` + `WireRCBackend`), ngspice vs Spectre + `[spice.lpe]`, starter templates, and `check` / `doctor` troubleshooting.

Validate every config change without polluting the repo:
```sh
uv run longhaul check --root /tmp/lh-run --config path/to/config.toml
uv run longhaul doctor --root /tmp/lh-run --local --config path/to/config.toml
```

## Run Directories (`--root` / `$LONGHAUL_ROOT`)
Every CLI invocation creates `<root>/runs/<YYYYMMDD-HHMMSS>-<pid>/` (`cache/`, `logs/`, `tmp/`, `assets/`, `farm/`, `sweeps/`, `optimizations/`), defaulting to `./longhaul` in the launch directory. Always pass `--root <tmp>` (or export `LONGHAUL_ROOT`) when automating CLI runs so you don't create `./longhaul/` in the workspace and so you know where logs and study outputs land. Separate CLI runs do not share probe caches; reuse happens within one invocation, a GUI session, `gui --resume`, or `gui --cache-from` (read-only from earlier runs). With `[execution.lsf]` enabled, `/farm/` holds per-job directories and the `/farm/pool/` pilot pool (`endpoint.json`, `secret`, `queue/`, `claimed/`, `cancel/`, `requests/`, `fallback/`, `session.heartbeat`, `stop`); set `execution.lsf.pilot_idle_min = 0` to run one LSF job per simulation as before. Pilots talk to the session over an authenticated TCP endpoint (`pilot_host`, `pilot_port`; `0` = OS-chosen) and send decks/run-root files in work messages; the TCP bootstrap is inline, so the run root can be local disk (the `-oo` scheduler log then lands on the execution host and PDK collateral outside the run root must be readable there), while the file-queue fallback still needs the pool directory on a shared filesystem; pilots that cannot connect fall back to the file queue with counter heartbeats.

## Diagnosing Runs / Agent Help

Run/study/tool log diagnosis reference is `longhaul help logs` (grep `WARNING`, then `INFO`; never read a whole VERBOSE run log or `cycle.log`). The bundled `longhaul-debugging` skill sequences diagnosis — install it for the user (ask first) with `longhaul install-skills [. | --global]`; `--list` previews it. Per-command stdout/stderr/exit-code contracts are in each subcommand's `--help` epilog; other topics: `longhaul help results|config|studies|agents`.

## Keep the CLI Docs and the Skill in Sync
Every CLI change updates, in the same commit, all of: the README's CLI section (every flag of every subcommand appears there; `tests/test_help.py` enforces it), the subcommand's epilog and the `longhaul help` topics in `src/longhaul/help_text.py`, and the bundled skill `src/longhaul/skills/longhaul-debugging/SKILL.md` where it touches diagnosis. A flag, output, exit code or log location that changes in one and not the others is a bug.

## Offline Installs & Environment
- Private dependencies (`open-eda-file-tools==2026.12.19` EL8 wheels for Python 3.14/3.15 and `lsf-emulator==0.3.0`) live in [`vendor/wheels/`](vendor/wheels/) and are wired via `[tool.uv] find-links` in [`pyproject.toml`](pyproject.toml). See [`vendor/PINNED.md`](vendor/PINNED.md) for checksums and provenance.
- `uv sync` works without GitHub access for those packages; airgapped builds work with `uv sync --offline --no-index --find-links /path/to/wheelhouse`.

## Vendored RC Reducer

Keep `vendor/spice-subckt-rc-reduce/` an exact copy of a recorded upstream commit. Make reducer changes upstream first, then sync the complete subtree after they land. Build shipping binaries from that same upstream source and keep them outside the subtree under `src/longhaul/demo/bin/`. Record the pin and binary provenance in `vendor/PINNED.md`.

## Vendored open-eda-file-tools

Keep `vendor/open-eda-file-tools/` an exact copy of the upstream release tag that built the wheels in `vendor/wheels/`, and keep that tag, the `open-eda-file-tools==` pin in `pyproject.toml` and the wheel filenames on one version. Make file-tools changes upstream first, then repin: `git subtree pull --squash` the new tag, rebuild or download its two EL8 wheels into `vendor/wheels/`, and update `vendor/PINNED.md`. Never edit the subtree in place. Installs keep resolving from the wheels; the source is there for offline rebuilds and reading. ruff, ty and the sdist leave it out.

## Test Tiers & Repo Hygiene
- Fast iteration: `.venv/bin/pytest -q -m "not slow"` (~25 s; excludes ngspice/Magic; tool identities and simulator fixtures are faked).
- Full verification: `.venv/bin/pytest -q` (includes ngspice, Magic, and LSF daemon tests; avoid overlapping heavy ngspice runs on 32 GB hosts). LSF pilot tests use the `lsf-emulator` under a private `LSF_EMULATOR_ROOT`; `pilot_idle_min = 0` keeps the legacy one-job-per-simulation LSF tests unchanged.
- Never commit or revert user-owned scratch files if present in the working tree (e.g. `.commandcode/`, exported report SVGs/HTMLs).
- Root `solve.toml` / `optimize.toml` / `sweep.toml` and `configs/sg13cmos5l_slow.toml` are the user's own tracked study files and config. Change them only when the user asks (e.g. a `check --update` migration); never use them as test fixtures or scratch inputs.
