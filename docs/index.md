# open-eda-file-tools

Rust-backed parsers and CLI tools for electronic design automation
files: Liberty libraries, LEF and DEF physical design data, SDC
timing constraints, SPEF and DSPF parasitics, SPICE netlists, and
ngspice nutmeg waveform output. One distribution ships several
Python libraries over a shared Rust core.

Start with the [AI Agent Reference](ai-api.md) for the complete
typed Python and CLI surface on one page. The
[CLI Reference](cli.md) covers every command. Per-tool guides
follow the same order as the packages: Liberty, LEF, DEF, SDC,
PEX, Waveform, SPICE, and Timing Data including OTD. Setup
instructions live in [Installation](installation.md).

Agents without repository access can read `llms.txt` for the
page index and `llms-full.txt` for every page concatenated,
both published beside this site.
