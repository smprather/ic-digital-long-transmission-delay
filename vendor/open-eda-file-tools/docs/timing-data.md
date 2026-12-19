# Timing-data readers and clock role reports

Use `timing_data` from the `open-eda-file-tools` wheel to read clock/data
roles and clock domains. The report can run on a timing-data file alone.

```python
from pathlib import Path

from timing_data import read_clock_data, write_clock_roles_csv

data = read_clock_data("design.otd.gz")
with Path("clock-roles.csv").open("w", encoding="utf-8", newline="") as report:
    write_clock_roles_csv(data, report)
```

The `sta-tools` command writes the same report. Use `--report windows` to
export individual timing windows from an OTD file.

```bash
sta-tools --source design.otd.gz --output clock-roles.csv
sta-tools --source design.otd.gz --report windows --output windows.csv
```

The CSV has columns `kind,instance,name,role,domains` and covers nets, pins,
and instances in that order. The instance column is empty for nets and uses
`-` for top-level ports. Instance rows carry the instance name in `instance`
and leave `name` empty. The domains field contains a JSON array of clock
names, or is blank when the reader supplies no domain information for the
object.

## Reader contract

A reader is a callable `reader(path: Path) -> ClockData` that reads its source
directly. It returns the backend name, source path and its object roles in
`nets`, `pins` and/or `instances`. The roles are `c` for clock, `d` for data,
`u` for unconstrained and `z` for constant. When a source has several records
for one object, collapse them to one role and give any clock record priority.
Pin keys are `(instance, pin)` tuples. Optional `domains` values are tuples
of clock names. Keys are `("net", name)`, `("pin", instance, pin)`, or
`("instance", name)`.

A separate package can publish its reader through the entry-point
group in its `pyproject.toml`:

```toml
[project.entry-points."open_eda_file_tools.clock_data"]
site-reader = "site_timing.reader:read"
```

After installing that package, call
`read_clock_data("site-reader:design.timing")` and pass the result to the same
report. You can also supply
`OPEN_EDA_CLOCK_DATA_BACKENDS="site-reader=site_timing.reader:read"` (a
comma-separated list) or call `timing_data.register_backend(name, reader)`.
In-process registrations take precedence over the environment, which takes
precedence over installed entry points. Call `backends()` to list
the registered names. The loader imports the reader selected for the source.

The reserved built-in readers are `otd` for [Open Timing Data](otd.md) and
`names` for a JSON list or newline-separated list of clock instances. Use
`[BACKEND:]PATH` to select a source. The suffixes `.otd` and `.otd.gz` select
`otd`. Select external readers with an explicit `BACKEND:PATH`.

Raise `ValueError` when a reader encounters malformed data. The loader
reports this as `ClockDataFormatError` and unavailable readers as
`ClockDataBackendError`. File errors propagate as `OSError`.

Use `timing_data.otd` to work with OTD-specific data, including timing windows.
Use `def_tools.timing_instances.resolve_clock_instances` or
`def-tools timing-instances` to join timing roles with DEF connectivity
and Liberty pin directions.
