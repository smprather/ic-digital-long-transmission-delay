# Liberty: do not load data longhaul never reads

Blocked on smprather/open-eda-file-tools#48 (`parse_file(skip_kinds=...)` or `keep_kinds=`).
After it lands and the pin moves:

1. `[liberty] skip_kinds` (list of strings, default `["ccsn", "output_current",
   "driver_waveform", "internal_power", "constraint"]`: everything longhaul never reads;
   keeps `cell_delay`, `transition`, `ocv_sigma`, pin capacitances). Add to `config.py`,
   `config_update.py`, the probe key coverage, shipped configs and the README. Never hide
   it: it is an ordinary option.
2. `_parse_files` passes it to every parse; the Liberty document cache key includes it.
3. A test with a fixture library containing a CCSN group: the loaded catalog is identical
   with and without skipping, and the fake parse sees the kinds. A real-memory check (RSS
   before/after on a generated CCSN-heavy file) goes in the worker's report, not the suite.
4. The #24 peak estimate (3.6x decompressed size) drops with skipped kinds; re-measure before
   changing the constant.
