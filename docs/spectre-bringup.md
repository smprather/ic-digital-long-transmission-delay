# Spectre bring-up checklist

Longhaul's Spectre path was written from documentation, without a Spectre to run it against. The sources were the *Spectre Circuit Simulator Reference* (19.1, January 2020) and the *Affirma Spectre Circuit Simulator User Guide* (4.4.6). Its tests use a fake `spectre` script.

This is the checklist for the first runs on a real Spectre. Each step says what to look for and what to change if Spectre behaves differently. Work through the steps in order, because each one assumes the earlier ones pass.

When a step is confirmed, record the Spectre version (`spectre -W`) next to it in this file. Then remove the "not yet run against a real Spectre" notes from the README and from the `spectre.py` and `psf.py` docstrings once every step is confirmed.

## How longhaul drives Spectre

- **Deck:** `spectre.render_spectre` returns the deck text, which `spectre.run_spectre_deck` writes as `<edge>.sp`; it is read in Spectre's SPICE mode. `tests/golden/spectre_active_buf4_n3.sp` shows a complete one.
  - **Shared with ngspice:** `deck.render_shared` writes the cards both simulators read, character for character the same in both decks:
    - `.option TEMP=<C>`;
    - `.lib <file> <section>`, with the path unquoted;
    - `.include "<cell view>"`;
    - the V/R/C/X element lines and the `.nodeset` lines;
    - `.tran <step> <stop> 0 <step>`, whose fourth field is the maximum step.
  - **Spectre's own lines after them:**
    - `.option probe`, and `.probe tran v(in) v(p1) … i(vsense)`, naming every measured signal;
    - one Spectre-language block: `simulator lang=spectre`, `lhopts options precision="%.12g"`, `simulator lang=spice`;
    - `.end`.

  The design rule: a card both simulators read stays shared, and anything only Spectre needs goes in `render_spectre`, in the Spectre language if SPICE mode has no card for it.
- **Command:** `spectre.run_spectre_deck` runs `spectre -format psfascii -raw <edge>.raw +log <edge>.spectre.log [*spice.simulator_args] <edge>.sp`; any configured `spice.simulator_args` (`*extra`) are inserted after `+log` and before the deck filename. The deck runs under `spice.deck_timeout_min` (default 10 min; `0` disables the timeout; a timeout names that key), and a non-zero exit status is a failure.
- **Output:** `<edge>.raw/timeSweep.tran.tran` if it exists, else `<edge>.raw/timeSweep.tran`: the name Spectre gives the first SPICE `.tran`. `psf.read_psf_ascii` reads it.
- **Measurements:** computed in Python (`measure.evaluate`) from the saved waveforms, with ngspice `meas` semantics: first crossing, linear interpolation, trapezoid integrals.
- **Identity:** the `sub-version` banner from `spectre -W` when present, the sha256 of the `spectre` on the PATH, and both `spectre_DEFAULTS` and `SPECTRE_DEFAULTS` independently when present (`spectre.spectre_identity`). It is part of every probe key, so cached results never mix Spectre versions or site default options.

## Keep proprietary data out of this repository

This repository is the open-standards version. Before a fixture taken from a real run (a PSF file, a log, a deck) is committed here:
- reduce it to longhaul's own synthetic circuit;
- strip model paths, library and design names, host names and license details.

Foundry models, site wire RC and via data stay in the overlay.

## 1. The executable and its identity

- **Check:** run `spectre -W` and `spectre -V`. Find out whether the `spectre` on the PATH is a wrapper script.
- **Expect:** `-W` prints a stable line that changes with every release and ISR. It returns quickly and checks out no license. Spectre 24.1.0.078 can print it on stderr. The identity uses the banner whether it appears on stdout or stderr, so host-local startup warnings do not affect it.
- **If not:** change `spectre_identity`.
  - If `-W` is slow or takes a license, that is acceptable, because it runs only at startup/run boundaries: `load_tech` calls `spectre_identity()` when constructing the backend, and `refresh_identity()` / `Tech.begin_run` re-identifies it for each logical run. Say so in its docstring.
  - If the wrapper's sha256 never changes between versions, that is fine as long as the `-W` text does.
- **Also check site defaults.** Spectre prepends options from `%S_DEFAULTS` (`%S` is the name it runs as) or else `SPECTRE_DEFAULTS`, and a wrapper script can add more. Read the command line Spectre echoes at the top of its log.
  - The two environment variables are already in the identity.
  - An option a wrapper adds is not. If it changes the accuracy, fold it into `spectre_identity`.
  - An added option that changes the output format or the raw directory must be overridden on the command in `run_spectre_deck`. The command's own `-format psfascii` and `-raw` should already win; confirm it in the log.

## 2. The deck parses

- **Check:** run Spectre by hand on one generated deck, built with the site config. Read the log.
- **Expect:** no errors, and no warnings about any of these:
  - the title card;
  - `.option TEMP=`: the log reports the run's temperature;
  - `.lib <file> <section>`: the unquoted path is found with its case intact, and the section name matches the model file;
  - `.include "<file>"` of each cell view;
  - the `PWL(…)` input source, and the 0 V sense sources (`VSENSE vdd vdd_r 0`);
  - `.nodeset v(<node>)=<value>`;
  - in the cell views written from DSPF, `*|` comment lines, ` $X=… $Y=… $layer=…` tags, and node names with punctuation (`n$1`, `net/a`, `x1:2`);
  - `.tran <step> <stop> 0 <step>`: the log should show a maximum step equal to `<step>`. Spectre's SPICE reader follows SPICE2/3 here. An HSPICE reading would take `0 <step>` as a second step/stop pair and fail;
  - `.option probe`, `.probe tran …`, and the `options precision` block.
- **If not:**
  - The shared cards come from `deck.render_shared`, which ngspice also reads. Change a shared card only if the change suits both simulators. Otherwise move that card out of `render_shared` and into each renderer, in the form each simulator takes:
    - for a `.lib` path that loses its case, quote it for Spectre only;
    - for a `.tran` whose fourth field is not the maximum step, append the Spectre parameter `maxstep=<step>` to Spectre's `.tran` line, which SPICE mode passes through;
    - for an `.option TEMP` that is ignored, set `temp=` in the `options` block.
  - View text comes from `lpe_library.write_view` and the RC reducer. If the ` $` tags break SPICE mode, strip them when the view is written. That changes the ngspice probe keys too; a cache miss is acceptable.

## 3. Names and case

- **Check:** the trace names in the PSF file, and that it holds only the probed signals.
- **Expect:** lower-case names, in one of two forms. A probed voltage is `in` or `v(in)`, and the current is `vsense:p` or `i(vsense)`; Spectre's `dotprobefmt` option picks the form. `Waveforms.signal` accepts either form, in any case.
- **If not:**
  - If the traces have another form, add it to `Waveforms.signal`.
  - If the file holds every node, `.option probe` was ignored. Add a Spectre `save` statement inside the `options` block, naming the same signals in lower case (`save in p3 vsense:p`).
  - If it holds none of them, `.probe` was ignored. Use that `save` statement instead of `.probe`.

## 4. The output file

- **Check:** list `<edge>.raw/`, and open the transient file.
- **Expect:**
  - one transient file, `timeSweep.tran` or `timeSweep.tran.tran`;
  - PSF ASCII, starting with `HEADER`. A site default `rawfmt` must not have replaced it with PSF-XL or a binary format.
- **Compare its layout with the grammar in `psf.py`:**
  - `GROUP` traces;
  - `PROP( … )` blocks after traces and values;
  - `"name" "type" value` entries;
  - how NaN and infinity are written.
- **Expect about 12 significant digits** in the `VALUE` numbers. About 6 digits means `precision="%.12g"` was ignored, and times are then resolved only to a few femtoseconds per nanosecond. Find the option your release uses instead.
- **If not:**
  - `run_spectre_deck` chooses the file, and `read_psf_ascii` parses it.
  - Add a trimmed copy of the real layout, rebuilt from synthetic values, as a fixture under `tests/fixtures/spectre/`, with a test.
- **Then decide whether probes keep the PSF.** A local run leaves `<edge>.raw/` and `<edge>.spectre.log` in the published probe directory, at full resolution; ngspice probes keep only the decimated waveform. A farm run does not keep `<edge>.raw/`, but `farm_worker.py` copies back `<edge>.sp`, `<edge>.log`, `<edge>.spectre.log`, and `<edge>_wave_full.dat` (so `spectre.log` is kept too).
  - **Check:** the size of one probe directory after a typical route.
  - **If it is large:** delete `<edge>.raw/` in `run_spectre_deck` once the waveform file is written, so local and farm probes match. `SpectreTransientBackend.parse_output` re-reads that PSF, but nothing in longhaul calls it; drop it or make it read the waveform file.
  - **If it is small and useful:** keep it while bring-up lasts, and decide again afterwards.

## 5. Timepoints, accuracy and initial state

- **Check:** the time column of one PSF file.
- **Expect:** every accepted timepoint, with no strobing. The steps should never be longer than `maxstep`, and should be dense around edges.
- **Check accuracy:** re-run one deck with `errpreset=conservative` added to the `tran` line.
  - If `delay` or `tr_*` move by more than about 0.1 %, choose the accuracy setting the site trusts and add it to the `tran` line in `render_spectre`. Deck text is part of the probe key, so the cache invalidates itself.
  - Do the same for any site-standard `method=` or tolerance options.
- **Check the log for:**
  - a DC operating point that converges without warnings about the `.nodeset` values;
  - a temperature that matches the run's PVT (set by the shared `.option TEMP=`).

## 6. Measurements agree with Spectre's own

Spectre's SPICE mode also accepts HSPICE `.measure` statements. Use them once as an independent check of longhaul's Python measurements.

- **Check:**
  - Copy one deck.
  - In the SPICE section (before `simulator lang=spectre`), add `.measure tran` statements that mirror the deck's measures. Take them from the ngspice deck for the same route, with `meas tran` changed to `.measure tran`.
  - Run it and read the `.mt0`/`.measure` results from the raw directory.
- **Expect:** the times (`delay`, `tr_*`, `d_*`, `t_settle`) agree with longhaul's values to `rel=1e-3`, and `i_init` and `q_route` to `rel=1e-2`. For `q_route`, integrate up to the `t_settle` value by hand if the `to=` reference to another measure does not carry over.
- **If not:** the crossing and integration rules are in `measure.evaluate`. Fix the rule, not the tolerance.
- **The current's sign.** Longhaul expects `q_route` to be positive: the charge drawn from the route supply. A Spectre terminal current is documented as positive into the component, which is the same sign as ngspice's `i(vsense)`.
  - If every probe fails with `q_route … C is implausibly negative`, the sign is reversed.
  - In that case, negate `i` signals in `Waveforms.signal`.

## 7. Failures are reported and retried

- **Expect these exit statuses:**
  - `0` for a normal run;
  - `1` when an analysis stopped on an error;
  - `2` when the simulation stopped early on a Spectre error;
  - `3` when it was stopped by the user or the OS.
- **Check each failure:**
  - a deck with a syntax error;
  - a DC operating point that does not converge;
  - a transient that stops with "time step too small";
  - no license available.

  Each must exit non-zero, and longhaul's error must quote the log.
- **If not:**
  - If Spectre exits 0 after errors, make `run_spectre_deck` read the log's final `spectre completes with N errors` line and fail when N > 0.
  - Decide whether "no license" should fail at once or wait. A long license queue can run into `spice.deck_timeout_min` (default 10 min).
- **Check an infeasible cycle:** set `max_tran_ns` too short for one route. Cycle probes set `retries=0` and use the fixed `CycleTiming.tstop_s` (quiet window plus two periods), so an unsettled cycle does not retry with a doubled stop time: it returns `infeasible` with its reason and is cached like any other probe result.

## 8. The farm

- **Check:** an LSF run with the Spectre config.
- **Expect:**
  - `spectre` is on the PATH, and licenses are available, inside LSF jobs;
  - `spectre -W` on the workers reports the same sub-version as on the submit host.

  The submit side refuses results from a different simulator identity, with the error "another simulator".
- **If not:** set up the job environment, or the module loads, in the LSF config. Do not loosen the identity check.

## 9. Speed (optional)

- **Measure** the wall time per probe. Spectre startup and license checkout can dominate short transients.
- **Candidates:** APS mode (`+aps`) and multithreading (`+mt`).
- **Adopt one only after** step 6's comparison passes with it, and only if it reaches the identity or the deck text. Anything that changes results must change the probe key.

## 10. The overlay's wire RC backend

The overlay selects its backend with `[rc] backend = "<module>:<callable>"`. The callable takes the `Config` and returns a `WireRCBackend`.

- **Contract:**
  - `rc_per_um` returns ohm/um and F/um. `c_f_per_um` must equal ground plus coupling; coupling is the total to both same-layer neighbors and is never scaled. It may return an `RCPerUm` with all three of `c_below_f_per_um`, `c_above_f_per_um`, and `c_sub_f_per_um` set (summing to `c_ground_f_per_um`) or all three `None` (no plane scaling possible).
  - `via_cut_ohm` is optional. It defaults to the tech LEF's cut-layer `RESISTANCE`, and a cut layer with none is refused at load.
  - `name` is used in refusal messages; `identity` must change whenever the backend's data changes, because it is part of every probe key and the technology revision. A stale identity silently reuses old results.
  - `requires_tools = False`, unless the backend runs a tool that `Tech.begin_run` must re-identify.
  - `supports_over_under_planes()` says whether ground and over planes may be chosen.
  - `supports_layer_density()` (default `False`) says whether `rc_per_um` models normalized `below_density`/`above_density` on adjacent routing layers; when false, density controls are disabled and density cannot be swept.
  - `below_layer_choices(stack, layer)` and `above_layer_choices(stack, layer)` (optional, default `None` = the adjacent choices) return the planes a layer really offers; a tuple in stack order names `FOX` or a metal below / a metal above or `none`. A backend whose offered planes are not freely combinable overrides `supports_plane_pair(stack, layer, below_layer, above_layer)` to say which resolved pairs it models.
  - `input_files()` (optional, default `()`) returns `(path, config_key)` pairs the backend reads; they are checked at load, hashed into the technology revision/input hashes, and deduplicated against config files. `refresh(cancel=None)` (optional no-op) is called at every `begin_run` to re-identify tools and drop stale caches. `summary(cfg)` (optional, default `None`) supplies the one-line `Wire RC: <name> — <summary>` text for `check`/`doctor`.
  - A site backend's own settings live in optional `[rc.options]` (any TOML values), read through `Config.rc_options` (read-only mapping) and recorded in the technology revision. The backend resolves any path-valued options explicitly with `Config.resolve_path(value)`; longhaul does not rewrite the table.
- **Check:** for one route, compare R and C per um, and the via resistance from pin layer to route layer, against an extraction from the site flow.
- **Check that no Magic setting is needed:** with `[rc]` holding only `backend` and prebuilt views covering every cell, the config must load without Magic keys. `rc.magicrc` and the `magic` executable are still needed if GDS extraction runs (`spice.lpe.gds` for a cell with no prebuilt view).
