"""Clock-tree identification: the SDC trace, OTD, and clock-data backends.

One hand-built design exercises every case; the expected answer is written
out below, not derived from the code under test.

    clk port -> u_buf -> n_buf -> u_icg.CK -> n_gck -> u_ff1.CK
                               -> u_div.CK ; u_div.Q -> divq -> u_gbuf -> u_ff2.CK
                                                             -> u_and -> u_ff2.D
                               -> u_mem.CLK ; u_mem.Q -> u_post -> u_ff1.D
                               -> u_icg2.E   (a clock on an enable pin)
                               -> u_b[1] -> n[1] -> u_ff3.CK   (escaped names)
    u_en -> u_icg.E
"""

from __future__ import annotations

import csv
import gzip
from pathlib import Path

import pytest
from click.testing import CliRunner

from def_tools import cli
from liberty_tools import _native
from def_tools.clock_roles import cell_clock_roles
from def_tools.timing_instances import resolve_clock_instances
from timing_data import (
    ClockData,
    ClockDataBackendError,
    ClockDataError,
    ClockDataFormatError,
    parse_source,
    read_clock_data,
    register_backend,
)
from timing_data import cli as sta_cli
from timing_data.otd import OtdClock, OtdWindow, read_otd, write_otd, write_otd_windows_csv

CLOCK_TREE = ["u_b\\[1\\]", "u_buf", "u_div", "u_gbuf", "u_icg"]

LIB = """\
library (clk) {
  cell (BUF) {
    pin (A) { direction : input; }
    pin (X) { direction : output; function : "A"; }
  }
  cell (AND2) {
    pin (A) { direction : input; }
    pin (B) { direction : input; }
    pin (X) { direction : output; function : "A B"; }
  }
  cell (DFF) {
    ff (IQ, IQN) { next_state : "D"; clocked_on : "CK"; }
    pin (CK) { direction : input; clock : true; }
    pin (D) { direction : input; }
    pin (Q) { direction : output; function : "IQ"; }
  }
  cell (ICG) {
    clock_gating_integrated_cell : "latch_posedge";
    latch (IQ, IQN) { enable : "!CK"; data_in : "E"; }
    pin (CK) { direction : input; clock : true; clock_gate_clock_pin : true; }
    pin (E) { direction : input; clock_gate_enable_pin : true; }
    pin (GCK) { direction : output; clock_gate_out_pin : true; }
  }
  cell (RAM) {
    pin (CLK) { direction : input; clock : true; }
    pin (Q) { direction : output; }
  }
}
"""

LEF = "VERSION 5.8 ;\nUNITS DATABASE MICRONS 1000 ;\n" + "".join(
    f"MACRO {name}\n  SIZE 1.0 BY 1.0 ;\nEND {name}\n"
    for name in ("BUF", "AND2", "DFF", "ICG", "RAM", "BLACKBOX")
)

COMPONENTS = [
    ("u_buf", "BUF"),
    ("u_icg", "ICG"),
    ("u_icg2", "ICG"),
    ("u_ff1", "DFF"),
    ("u_ff2", "DFF"),
    ("u_ff3", "DFF"),
    ("u_div", "DFF"),
    ("u_gbuf", "BUF"),
    ("u_and", "AND2"),
    ("u_mem", "RAM"),
    ("u_post", "BUF"),
    ("u_en", "BUF"),
    ("u_b\\[1\\]", "BUF"),
    ("u_box", "BLACKBOX"),
]

NETS = [
    "clk ( PIN clk ) ( u_buf A )",
    "n_buf ( u_buf X ) ( u_icg CK ) ( u_div CK ) ( u_mem CLK ) ( u_icg2 E ) "
    "( u_b\\[1\\] A ) ( u_box CLK )",
    "n_gck ( u_icg GCK ) ( u_ff1 CK )",
    "divq ( u_div Q ) ( u_gbuf A ) ( u_and A )",
    "n_gbuf ( u_gbuf X ) ( u_ff2 CK )",
    "n_and ( u_and X ) ( u_ff2 D )",
    "n_mem ( u_mem Q ) ( u_post A )",
    "n_post ( u_post X ) ( u_ff1 D )",
    "din ( PIN din ) ( u_en A ) ( u_and B ) ( u_icg2 CK )",
    "n_en ( u_en X ) ( u_icg E )",
    "n_gck2 ( u_icg2 GCK ) ( u_ff3 D )",
    "n\\[1\\] ( u_b\\[1\\] X ) ( u_ff3 CK )",
]

SDC = (
    "create_clock -name clk -period 10 [get_ports clk]\n"
    "create_generated_clock -name div -source [get_ports clk] -divide_by 2 "
    "[get_pins u_div/Q]\n"
)

NET_OTD = """\
otd 1
design clk_design
time_unit 1e-9
clock clk 10 0 5
n clk c
n n_buf c
w 0 r c 0.10 0.14 - - 0.02 0.03 - -
w 0 r d 0.60 0.90 0.60 0.95 0.04 0.06 0.04 0.07
n n_gck c
n divq c
n n_gbuf c
n n[1] c
n n_and d
n n_en d
n din u
end 9 0 2
"""

PIN_OTD = """\
otd 1
clock clk 10 0 5
i -
p clk c
i u_buf
p A c
p X c
i u_icg
p CK c
p GCK c
p E d
i u_icg2
p E c
i u_ff1
p CK c
i u_div
p CK c
p Q c
i u_gbuf
p A c
i u_mem
p CLK c
i u_b[1]
p X c
i u_and
p A d
end 0 14 0
"""


@pytest.fixture
def design(tmp_path: Path) -> dict[str, Path]:
    files = {
        "lef": tmp_path / "cells.lef",
        "def": tmp_path / "design.def",
        "lib": tmp_path / "cells.lib",
        "sdc": tmp_path / "design.sdc",
        "net_otd": tmp_path / "nets.otd",
        "pin_otd": tmp_path / "pins.otd",
    }
    files["lef"].write_text(LEF, encoding="utf-8")
    files["def"].write_text(
        "VERSION 5.8 ;\nDESIGN clk_design ;\nUNITS DISTANCE MICRONS 1000 ;\n"
        f"COMPONENTS {len(COMPONENTS)} ;\n"
        + "".join(f"  - {name} {macro} + PLACED ( 0 0 ) N ;\n" for name, macro in COMPONENTS)
        + f"END COMPONENTS\nNETS {len(NETS)} ;\n"
        + "".join(f"  - {net} ;\n" for net in NETS)
        + "END NETS\nEND DESIGN\n",
        encoding="utf-8",
    )
    files["lib"].write_text(LIB, encoding="utf-8")
    files["sdc"].write_text(SDC, encoding="utf-8")
    files["net_otd"].write_text(NET_OTD, encoding="utf-8")
    files["pin_otd"].write_text(PIN_OTD, encoding="utf-8")
    return files


def instances_cli(design: dict[str, Path], *extra: str, lib: bool = True):
    """Run ``def-tools instances``; returns the result and the is_clock column."""
    output = design["def"].with_name("instances.csv")
    output.unlink(missing_ok=True)
    args = ["instances", "--lef", str(design["lef"]), "--def", str(design["def"])]
    if lib:
        args += ["--lib", str(design["lib"])]
    args += ["--columns", "instance,is_clock", "--output", str(output), *extra]
    result = CliRunner().invoke(cli.main, args)
    rows: dict[str, str] = {}
    if output.exists():
        lines = output.read_text(encoding="utf-8").splitlines()[1:]
        rows = dict(line.split(",") for line in lines)
    return result, rows


# --- Liberty clock roles ----------------------------------------------------


def test_clock_roles_separate_gates_endpoints_and_logic(design) -> None:
    roles = cell_clock_roles([design["lib"]])

    assert roles["ICG"].clock_gate and not roles["ICG"].endpoint
    assert roles["ICG"].inputs == ("CK",)  # the enable pin carries no clock
    assert roles["ICG"].outputs == ("GCK",)
    assert roles["ICG"].sequential  # is_seq is unchanged: it has a latch
    assert roles["DFF"].endpoint and roles["DFF"].clock_pins == ("CK",)
    assert roles["RAM"].endpoint and not roles["RAM"].sequential
    assert not roles["AND2"].endpoint and roles["AND2"].inputs == ("A", "B")


def test_clock_gate_without_pin_attributes_uses_the_latch_clock(tmp_path: Path) -> None:
    lib = tmp_path / "bare.lib"
    lib.write_text(
        "library (bare) {\n  cell (ICG) {\n"
        '    clock_gating_integrated_cell : "latch_posedge";\n'
        '    latch (IQ, IQN) { enable : "!CLK"; data_in : "EN"; }\n'
        "    pin (CLK) { direction : input; }\n"
        "    pin (EN) { direction : input; }\n"
        "    pin (GCLK) { direction : output; }\n"
        "  }\n}\n",
        encoding="utf-8",
    )

    role = cell_clock_roles([lib])["ICG"]

    assert role.inputs == ("CLK",)
    assert role.outputs == ("GCLK",)


# --- SDC forward trace (issue: datapath leak, ICG traversal) ----------------


def test_sdc_trace_goes_through_gates_and_skips_the_divider_datapath(design) -> None:
    from sdc_tools import clock_cells

    result = clock_cells(design["def"], [design["lib"]], design["sdc"])

    assert list(result.cells) == CLOCK_TREE


def test_sdc_trace_unpruned_reports_every_cell_it_touches(design) -> None:
    from sdc_tools import clock_cells

    result = clock_cells(design["def"], [design["lib"]], design["sdc"], prune=False)

    # u_and reads the divided clock but only ever reaches a data pin.
    assert list(result.cells) == ["u_and", *CLOCK_TREE]


def test_sdc_clock_cells_cli_no_prune(design) -> None:
    from sdc_tools.cli import main

    args = ["clock-cells", "--sdc", str(design["sdc"]), "--def", str(design["def"])]
    args += ["--lib", str(design["lib"])]
    pruned = CliRunner().invoke(main, args)
    unpruned = CliRunner().invoke(main, [*args, "--no-prune"])

    assert pruned.output.splitlines() == CLOCK_TREE
    assert unpruned.output.splitlines() == ["u_and", *CLOCK_TREE]


# --- OTD --------------------------------------------------------------------


def test_net_based_otd_marks_the_drivers_of_clock_nets(design) -> None:
    roles = cell_clock_roles([design["lib"]])

    result = resolve_clock_instances(read_clock_data(design["net_otd"]), design["def"], roles)

    assert list(result.cells) == CLOCK_TREE
    assert result.unmatched_nets == ()
    # u_box sits on a clock net but has no Liberty cell: reported, not guessed.
    assert result.unclassified == ("u_box",)


def test_pin_based_otd_gives_the_same_answer(design) -> None:
    roles = cell_clock_roles([design["lib"]])

    result = resolve_clock_instances(read_clock_data(design["pin_otd"]), design["def"], roles)

    assert list(result.cells) == CLOCK_TREE
    assert result.unmatched_pins == ()


def test_unmatched_objects_are_reported(design, tmp_path: Path) -> None:
    source = tmp_path / "extra.otd"
    source.write_text("otd 1\nn n_buf c\nn gone c\ni ghost\np A c\ni -\np nope c\nend 2 2 0\n", encoding="utf-8")

    result = resolve_clock_instances(read_clock_data(source), design["def"], cell_clock_roles([design["lib"]]))

    assert result.cells == ("u_buf",)
    assert result.unmatched_nets == ("gone",)
    assert result.unmatched_pins == (("ghost", "A"), ("-", "nope"))
    assert len(result.warnings()) == 3


def test_source_for_another_design_is_an_error(design, tmp_path: Path) -> None:
    source = tmp_path / "other.otd"
    source.write_text("otd 1\nn some_other_clk c\nend 1 0 0\n", encoding="utf-8")

    with pytest.raises(ClockDataError, match="does not describe this design"):
        resolve_clock_instances(read_clock_data(source), design["def"], cell_clock_roles([design["lib"]]))


def test_write_otd_round_trips_through_gzip(tmp_path: Path) -> None:
    path = tmp_path / "round.otd.gz"
    window = OtdWindow(0, "r", "c", (0.1, 0.14, None, None, 0.02, 0.03, None, None))

    write_otd(
        path,
        design="top",
        time_unit=1e-9,
        clocks=[OtdClock("clk", 10.0, 0.0, 5.0)],
        attributes=[("source", "unit test")],
        nets={"clk": "c", "d0": "d"},
        pins={("u1", "CK"): "c", ("-", "clk"): "c"},
        windows={"clk": [window]},
    )
    parsed = read_otd(path)

    assert gzip.open(path, "rt").readline() == "otd 1\n"
    assert parsed.design == "top"
    assert parsed.time_unit == 1e-9
    assert parsed.clocks == (OtdClock("clk", 10.0, 0.0, 5.0),)
    assert parsed.attributes == (("source", "unit test"),)
    assert parsed.nets == {"clk": "c", "d0": "d"}
    assert parsed.pins == {("u1", "CK"): "c", ("-", "clk"): "c"}
    assert parsed.windows == 1
    assert parsed.domains == {"clk": (0,)}  # derived from its window


def test_otd_carries_domains_slack_and_free_attributes(tmp_path: Path) -> None:
    path = tmp_path / "rich.otd"
    clocks = [
        OtdClock("clk", 10.0, 0.0, 5.0, (("source", "clk"),)),
        OtdClock("div2", 20.0, 0.0, 10.0, (("master", "0"),)),
    ]
    values = (0.1, 0.2, 0.1, 0.2, 0.01, 0.02, 0.01, 0.02)

    write_otd(
        path,
        time_unit=1e-9,
        cap_unit=1e-12,
        res_unit=1e3,
        slew_thresholds=(10, 90),
        attributes=[("corner", "ss_125c"), ("default_input_slew", "0.05")],
        clocks=clocks,
        nets={"gated": "c", "async_in": "u"},
        pins={("u_icg", "CK"): "c"},
        domains={"gated": [1, 0], ("u_icg", "CK"): [0]},
        object_attributes={"gated": {"acme_group": "core", "load": "0.0032"}},
        windows={
            "gated": [
                OtdWindow(
                    0, "r", "c", values,
                    rise_res=(0.59, 0.61), rise_slack=(0.31, 0.37), attributes=(("k", "2"),),
                )
            ],
            "async_in": [OtdWindow(None, "-", "u", values)],
        },
    )
    text = path.read_text(encoding="utf-8").splitlines()
    parsed = read_otd(path)
    data = read_clock_data(path)

    assert "n gated c clocks=0,1 acme_group=core load=0.0032" in text
    assert (
        "w 0 r c 0.1 0.2 0.1 0.2 0.01 0.02 0.01 0.02 "
        "rise_res=0.59:0.61 rise_slack=0.31:0.37 k=2"
    ) in text
    assert (parsed.cap_unit, parsed.res_unit, parsed.slew_thresholds) == (1e-12, 1e3, (10.0, 90.0))
    assert ("corner", "ss_125c") in parsed.attributes
    assert "w - - u 0.1 0.2 0.1 0.2 0.01 0.02 0.01 0.02" in text
    assert text[-3:] == ["i u_icg", "p CK c clocks=0", "end 2 1 2"]
    assert parsed.clocks == tuple(clocks)
    assert parsed.domains == {"gated": (0, 1), ("u_icg", "CK"): (0,)}
    assert parsed.domain_names("gated") == ("clk", "div2")
    assert parsed.object_attributes == {"gated": {"acme_group": "core", "load": "0.0032"}}
    assert data.domains == {("net", "gated"): ("clk", "div2"), ("pin", "u_icg", "CK"): ("clk",)}


def test_write_otd_numbers_are_fixed_point_without_exponent(tmp_path: Path) -> None:
    path = tmp_path / "small.otd"
    values = (1e-5, 2.5, None, None, 1e-9, 0.0, None, None)

    write_otd(
        path,
        clocks=[OtdClock("clk", 10.0, 0.0, 5.0)],
        nets={"n": "d"},
        windows={"n": [OtdWindow(0, "r", "d", values, rise_slack=(-0.25, 1e-7))]},
        precision=7,
    )

    assert "w 0 r d 0.00001 2.5 - - 0 0 - - rise_slack=-0.25:0.0000001" in path.read_text()
    assert read_otd(path).windows == 1


def test_otd_round_trips_optional_net_drivers(tmp_path: Path) -> None:
    path = tmp_path / "drivers.otd.gz"
    drivers = {"leaf": ("u_top/u_buf", "Q[0]"), "root": ("-", "clk")}
    write_otd(
        path,
        nets={"leaf": "c", "root": "c", "mesh": "c"},
        net_drivers=drivers,
        object_attributes={"leaf": {"acme_group": "core"}},
    )

    parsed = read_otd(path)
    assert parsed.net_drivers == drivers
    assert parsed.object_attributes == {"leaf": {"acme_group": "core"}}
    assert parsed.pins == {}

    output = tmp_path / "windows.csv"
    write_otd_windows_csv(path, output)
    with output.open(newline="") as stream:
        rows = {row["name"]: row for row in csv.DictReader(stream)}
    assert rows["leaf"]["object_attrs"] == "driver_instance=u_top/u_buf driver_pin=Q[0] acme_group=core"
    assert rows["root"]["object_attrs"] == "driver_instance=- driver_pin=clk"
    assert rows["mesh"]["object_attrs"] == ""


@pytest.mark.parametrize(
    ("records", "message"),
    [
        ("n a c driver_instance=u\nend 1 0 0", "must appear together"),
        ("n a c driver_pin=Q\nend 1 0 0", "must appear together"),
        ("n a c driver_instance=u driver_pin=Q driver_pin=Y\nend 1 0 0", "more than once"),
        ("i u\np Q c driver_instance=u driver_pin=Q\nend 0 1 0", "only on net records"),
        ("n a c driver_instance=u driver_pin=Q\x07\nend 1 0 0", "visible ASCII"),
    ],
)
def test_otd_reader_rejects_invalid_driver_attributes(
    tmp_path: Path, records: str, message: str
) -> None:
    path = tmp_path / "bad-driver.otd"
    path.write_text(f"otd 1\n{records}\n", encoding="ascii")
    with pytest.raises(ValueError, match=message):
        read_otd(path)


def test_otd_writer_rejects_invalid_driver_data(tmp_path: Path) -> None:
    path = tmp_path / "bad-driver.otd"
    with pytest.raises(ValueError, match="undeclared net"):
        write_otd(path, nets={"a": "c"}, net_drivers={"b": ("u", "Q")})
    with pytest.raises(ValueError, match="visible ASCII"):
        write_otd(path, nets={"a": "c"}, net_drivers={"a": ("u", "Q\x07")})
    with pytest.raises(ValueError, match="attribute 'driver_pin' is not allowed"):
        write_otd(path, nets={"a": "c"}, object_attributes={"a": {"driver_pin": "Q"}})


def test_gzip_members_may_be_concatenated(tmp_path: Path) -> None:
    # A writer may compress groups independently and append the members.
    path = tmp_path / "members.otd.gz"
    parts = [b"otd 1\nn a c\n", b"i u\np Z c\n", b"n b d\nend 2 1 0\n"]
    path.write_bytes(b"".join(gzip.compress(part) for part in parts))

    parsed = read_otd(path)

    assert parsed.nets == {"a": "c", "b": "d"}
    assert parsed.pins == {("u", "Z"): "c"}


def test_write_otd_refuses_what_the_reader_would_reject(tmp_path: Path) -> None:
    window = OtdWindow(0, "r", "c", (None,) * 8)
    clocks = [OtdClock("clk", 10.0, 0.0, 5.0)]

    with pytest.raises(ValueError, match="clock window"):
        write_otd(tmp_path / "a.otd", clocks=clocks, nets={"n": "d"}, windows={"n": [window]})
    with pytest.raises(ValueError, match="role"):
        write_otd(tmp_path / "b.otd", nets={"n": "C"})
    with pytest.raises(ValueError, match="token"):
        write_otd(tmp_path / "c.otd", nets={"a b": "c"})


# --- backend seam -----------------------------------------------------------


def test_backend_is_chosen_by_prefix_or_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert parse_source("otd:/x/y.txt") == ("otd", Path("/x/y.txt"))
    assert parse_source("/x/design.otd.gz") == ("otd", Path("/x/design.otd.gz"))
    assert parse_source("site:/x/design.timing") == ("site", Path("/x/design.timing"))

    monkeypatch.chdir(tmp_path)
    Path("site:design.otd").touch()
    assert parse_source("site:design.otd") == ("site", Path("design.otd"))
    assert parse_source(Path("site:design.otd")) == ("otd", Path("site:design.otd"))
    with pytest.raises(ClockDataBackendError, match="BACKEND:PATH"):
        parse_source("/x/design.txt")


def test_missing_backend_and_malformed_source_are_distinct_errors(tmp_path: Path) -> None:
    source = tmp_path / "design.timing"
    source.write_text("synthetic timing data\n", encoding="utf-8")
    bad = tmp_path / "bad.otd"
    bad.write_text("otd 1\nn clk q\nend 1 0 0\n", encoding="utf-8")
    empty = tmp_path / "empty.otd"
    empty.write_text("otd 1\nend 0 0 0\n", encoding="utf-8")

    with pytest.raises(ClockDataBackendError, match="no 'unit-missing' clock-data backend"):
        read_clock_data(f"unit-missing:{source}")
    with pytest.raises(ClockDataFormatError, match="bad.otd:2"):
        read_clock_data(bad)
    with pytest.raises(ClockDataFormatError, match="describes no net"):
        read_clock_data(empty)


def test_registered_backend_supplies_the_answer(design) -> None:
    def reader(path: Path) -> ClockData:
        return ClockData("unit-vendor", path, nets={"n_gck": "c"}, instances={"u_post": "c"})

    register_backend("unit-vendor", reader)
    result = resolve_clock_instances(
        read_clock_data(f"unit-vendor:{design['def']}"), design["def"], cell_clock_roles([design["lib"]])
    )

    assert result.cells == ("u_icg", "u_post")
    with pytest.raises(ValueError, match="built in"):
        register_backend("otd", reader)


def test_backend_with_an_unknown_role_is_rejected(tmp_path: Path) -> None:
    register_backend("unit-bad", lambda path: ClockData("unit-bad", path, nets={"a": "C"}))

    with pytest.raises(ClockDataFormatError, match="role 'C'"):
        read_clock_data(f"unit-bad:{tmp_path}")


# --- def-tools CLI ----------------------------------------------------------


@pytest.mark.parametrize("source", ["net_otd", "pin_otd"])
def test_instances_cli_fills_is_clock_from_otd(design, source: str) -> None:
    result, rows = instances_cli(design, "--clock-data", str(design[source]))

    assert result.exit_code == 0, result.output
    assert sorted(name for name, flag in rows.items() if flag == "true") == CLOCK_TREE
    assert len(rows) == len(COMPONENTS)


def test_instances_cli_default_columns_gain_is_clock(design, tmp_path: Path) -> None:
    output = tmp_path / "out.csv"
    result = CliRunner().invoke(
        cli.main,
        ["instances", "--lef", str(design["lef"]), "--def", str(design["def"])]
        + ["--lib", str(design["lib"]), "--clock-data", f"otd:{design['net_otd']}"]
        + ["--output", str(output)],
    )

    assert result.exit_code == 0, result.output
    header = output.read_text(encoding="utf-8").splitlines()[0]
    assert header == "instance,base_cell,llx,lly,urx,ury,is_seq,is_clock"
    assert "u_box" in result.stderr  # the unclassified instance is warned about


def test_instances_cli_unknown_backend_exits_3(design, tmp_path: Path) -> None:
    source = tmp_path / "design.timing"
    source.write_bytes(b"")

    result, rows = instances_cli(design, "--clock-data", f"unit-missing:{source}")

    assert result.exit_code == 3
    assert "no 'unit-missing' clock-data backend is installed" in result.stderr
    assert rows == {}  # never an all-false is_clock column


def test_instances_cli_uses_a_plugged_in_backend(
    design, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "site_timing_reader.py").write_text(
        "from timing_data import ClockData\n"
        "def read(path):\n"
        "    return ClockData('site-reader', path, pins={('u_icg', 'GCK'): 'c', ('u_icg', 'E'): 'd'})\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(plugin))
    monkeypatch.setenv("OPEN_EDA_CLOCK_DATA_BACKENDS", "site-reader=site_timing_reader:read")
    source = tmp_path / "design.timing"
    source.write_text("vendor content this project never parses\n", encoding="utf-8")

    result, rows = instances_cli(design, "--clock-data", f"site-reader:{source}")

    assert result.exit_code == 0, result.output
    assert [name for name, flag in rows.items() if flag == "true"] == ["u_icg"]


def test_instances_cli_malformed_source_exits_4(design, tmp_path: Path) -> None:
    bad = tmp_path / "bad.otd"
    bad.write_text("otd 1\nn clk c\nn clk d\nend 2 0 0\n", encoding="utf-8")

    result, _rows = instances_cli(design, "--clock-data", str(bad))

    assert result.exit_code == 4
    assert "declared more than once" in result.stderr


def test_instances_cli_net_source_needs_liberty(design) -> None:
    result, _rows = instances_cli(design, "--clock-data", str(design["net_otd"]), lib=False)

    assert result.exit_code == 1
    assert "--lib" in result.stderr


def test_offline_entry_point_reports_the_same_exit_codes(design, tmp_path: Path, capfd) -> None:
    from def_tools.instances import main

    base = ["--lef", str(design["lef"]), "--def", str(design["def"]), "--lib", str(design["lib"])]
    source = tmp_path / "design.timing"
    source.write_text("", encoding="utf-8")

    assert main([*base, "--clock-data", f"unit-missing:{source}"]) == 3
    assert main([*base, "--clock-data", str(design["pin_otd"])]) == 0
    assert "u_icg,ICG,0.0,0.0,1.0,1.0,true,true" in capfd.readouterr().out


def test_timing_instances_and_windows_reports(design, tmp_path: Path) -> None:
    runner = CliRunner()
    instances = runner.invoke(
        cli.main,
        ["timing-instances", "--source", str(design["net_otd"])]
        + ["--def", str(design["def"]), "--lib", str(design["lib"])],
    )
    windows_csv = tmp_path / "windows.csv"
    windows = runner.invoke(
        sta_cli.main,
        ["--source", str(design["net_otd"]), "--report", "windows"]
        + ["--output", str(windows_csv)],
    )

    assert instances.exit_code == 0, instances.output
    assert instances.stdout.splitlines() == CLOCK_TREE
    assert windows.exit_code == 0, windows.output
    assert windows_csv.read_text(encoding="utf-8").splitlines()[2] == (
        "net,,n_buf,c,,0,r,c,0.10,0.14,,,0.02,0.03,,,,,,,"
    )


@pytest.mark.parametrize("alias", ["same", "hardlink", "symlink"])
def test_windows_export_rejects_source_aliases(tmp_path: Path, alias: str) -> None:
    source = tmp_path / "source.otd"
    contents = b"otd 1\nn clk c\nend 1 0 0\n"
    source.write_bytes(contents)
    target = tmp_path / "windows.csv"
    if alias == "same":
        target = source
    elif alias == "hardlink":
        target.hardlink_to(source)
    else:
        target.symlink_to(source)
    with pytest.raises(OSError, match="same file"):
        write_otd_windows_csv(source, target)
    assert source.read_bytes() == target.read_bytes() == contents
    result = CliRunner().invoke(sta_cli.main, [
        "--source", str(source), "--report", "windows", "--output", str(target)
    ])
    assert result.exit_code != 0 and "same file" in result.output
    assert source.read_bytes() == contents


def test_windows_export_preserves_destination_on_late_failure(tmp_path: Path) -> None:
    source = tmp_path / "source.otd"
    source.write_text("otd 1\nn clk c\nn data d\nend 3 0 0\n")
    target = tmp_path / "windows.csv"
    target.write_bytes(b"published\n")
    with pytest.raises(ValueError, match="does not match"):
        write_otd_windows_csv(source, target)
    assert target.read_bytes() == b"published\n"
    assert set(tmp_path.iterdir()) == {source, target}


def test_windows_export_preserves_existing_file_permissions(tmp_path: Path) -> None:
    import os

    if os.name != "posix":
        pytest.skip("checks POSIX file permissions")
    source, target = tmp_path / "source.otd", tmp_path / "windows.csv"
    source.write_text("otd 1\nn clk c\nend 1 0 0\n")
    target.touch(mode=0o600)
    assert write_otd_windows_csv(source, target) == 1
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("compressed", [False, True])
def test_windows_cli_streams_without_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd, compressed: bool
) -> None:
    import gzip

    contents = b"otd 1\nn clk c\nend 1 0 0\n"
    source = tmp_path / "source.data"
    source.write_bytes(gzip.compress(contents) if compressed else contents)
    target = tmp_path / "windows.csv"
    args = ["--source", f"otd:{source}", "--report", "windows", "--threads", "1"]

    def fail(_source):
        pytest.fail("windows must not build a clock-role summary")

    monkeypatch.setattr(sta_cli, "read_clock_data", fail)
    runner = CliRunner()
    file_result = runner.invoke(sta_cli.main, [*args, "--output", str(target)])
    assert file_result.exit_code == 0, file_result.output
    stream_result = runner.invoke(sta_cli.main, args)
    assert stream_result.exit_code == 0, stream_result.output
    assert capfd.readouterr().out.encode() == target.read_bytes()
    assert target.read_bytes().splitlines()[1].startswith(b"net,,clk,c,")


@pytest.mark.parametrize("body", ["n clk c\nn clk d\nend 2 0 0", "end 0 0 0"])
def test_windows_cli_validates_objects(tmp_path: Path, body: str) -> None:
    source = tmp_path / "source.otd"
    source.write_text(f"otd 1\n{body}\n")
    result = CliRunner().invoke(sta_cli.main, [
        "--source", str(source), "--report", "windows"
    ])
    assert result.exit_code == 4


ESCAPED_DEF = r"""VERSION 5.8 ;
DESIGN d ;
UNITS DISTANCE MICRONS 1000 ;
COMPONENTS 6 ;
  - u\[0\] BUF + PLACED ( 0 0 ) N ;
  - dup BUF + PLACED ( 0 0 ) N ;
  - dup FF + PLACED ( 0 0 ) N ;
  - bus\/x INV + PLACED ( 0 0 ) N ;
  - nomacro NOPE + PLACED ( 0 0 ) N ;
  - plain BUF + PLACED ( 0 0 ) N ;
END COMPONENTS
PINS 1 ;
  - clk + NET clk + DIRECTION INPUT ;
END PINS
NETS 4 ;
  - clk ( PIN clk ) ( u\[0\] A ) ( dup CK ) ( ghost Z ) ;
  - n\/1 ( u\[0\] X ) ( bus\/x A ) ( nomacro Z ) ( dup A ) ( ghost A ) ;
  - bus\[2\] ( bus\/x ZN ) ( plain A ) ( PIN pout ) ;
  - n3 ( plain X ) ( dup Q ) ;
END NETS
END DESIGN
"""


def test_clock_object_instances_with_escaped_duplicate_and_net_only_names(
    tmp_path: Path,
) -> None:
    # Escaped names, a duplicated component (the last definition, an
    # endpoint FF, wins), a port, a macro without a role, and `ghost`, an
    # instance that appears only in nets. The endpoint's selected Q pin marks
    # the instance as a clock driver.
    design = tmp_path / "e.def"
    design.write_text(ESCAPED_DEF, encoding="utf-8")
    macros = [
        ("BUF", ["A"], ["X"], False, []),
        ("INV", ["A"], ["ZN"], False, []),
        ("FF", ["D", "CK"], ["Q"], True, ["CK"]),
    ]
    nets = ["clk", "n/1", "n\\/1", "bus[2]", "bus\\[2\\]", "n3", "missing"]
    pins = [
        ("u[0]", "A"),
        ("u\\[0\\]", "X"),
        ("dup", "CK"),
        ("dup", "Q"),
        ("bus/x", "ZN"),
        ("nomacro", "Z"),
        ("ghost", "A"),
        ("plain", "A"),
        ("plain", "Q"),
        ("-", "clk"),
        ("-", "pout"),
        ("-", "nope"),
    ]
    assert _native.clock_object_instances(design, nets, pins, macros) == (
        ["bus\\/x", "dup", "plain", "u\\[0\\]"],
        ["missing"],
        [("ghost", "A"), ("-", "nope")],
        ["nomacro"],
    )
