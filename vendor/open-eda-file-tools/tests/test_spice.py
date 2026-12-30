import gzip
from pathlib import Path

import pytest

import spice_tools

FIXTURE = """RC lowpass
.subckt inv a y vdd vss w=1u
M1 y a vss vss nch w=1u l=0.1u
.model nch nmos level=1
.ends
X1 in out vdd vss inv
.include "models.sp"
.end
"""


def write_netlist(tmp_path: Path) -> Path:
    path = tmp_path / "cell.sp"
    path.write_text(FIXTURE, encoding="utf-8")
    return path


def test_parses_title_subckt_and_nested_model(tmp_path):
    netlist = spice_tools.parse(write_netlist(tmp_path))
    assert netlist.title == "RC lowpass"
    assert netlist.dialect == "hspice"
    assert [subckt.name for subckt in netlist.subckts()] == ["inv"]

    subckt = netlist.subckt("INV")
    assert subckt.ports == ["a", "y", "vdd", "vss"]
    assert [(param.name, param.value) for param in subckt.params] == [("w", "1u")]
    assert [instance.name for instance in subckt.instances()] == ["M1"]
    device = subckt.instances()[0]
    assert device.kind == "M"
    assert device.positional == ["y", "a", "vss", "vss", "nch"]
    assert device.nodes == ["y", "a", "vss", "vss"]
    assert device.model_or_value == "nch"
    assert [(param.name, param.value) for param in device.params] == [
        ("w", "1u"),
        ("l", "0.1u"),
    ]
    assert [directive.name for directive in subckt.directives()] == ["model"]
    assert subckt.directives()[0].args == ["nch", "nmos"]
    assert [
        (param.name, param.value)
        for param in subckt.directives()[0].params
    ] == [("level", "1")]
    assert [statement.name for statement in subckt.statements()] == ["M1", "model"]

    assert [instance.name for instance in netlist.instances()] == ["X1"]
    assert netlist.instances()[0].model_or_value == "inv"
    assert [directive.name for directive in netlist.directives()] == [
        "include",
        "end",
    ]


def test_continuation_keeps_device_and_line(tmp_path):
    path = tmp_path / "cont.sp"
    path.write_text(
        "demo\n.subckt inv a y\nM1 y a 0 0 nch\n+ w=1u\n.ends\n",
        encoding="utf-8",
    )
    netlist = spice_tools.parse(path)
    device = netlist.subckt("inv").instances()[0]
    assert [(param.name, param.value) for param in device.params] == [("w", "1u")]
    assert device.line == 3


def test_control_and_protected_blocks_are_skipped(tmp_path):
    path = tmp_path / "blocks.sp"
    path.write_text(
        ".control\nrun\n.endc\n.protect\nRsecret a b 1k\n.unprotect\nR1 a b 1k\n",
        encoding="utf-8",
    )
    netlist = spice_tools.parse(path)
    assert [instance.name for instance in netlist.instances()] == ["R1"]
    assert [directive.name for directive in netlist.directives()] == [
        "control",
        "endc",
        "protect",
        "unprotect",
    ]


def test_five_terminal_mos_keeps_positional(tmp_path):
    path = tmp_path / "mos.sp"
    path.write_text(
        ".subckt x d g s b t\nM1 d g s b t nch w=1u\n.ends\n",
        encoding="utf-8",
    )
    device = spice_tools.parse(path).subckt("x").instances()[0]
    assert device.positional == ["d", "g", "s", "b", "t", "nch"]
    assert device.nodes == ["d", "g", "s", "b"]


def test_first_line_subckt_has_no_title(tmp_path):
    path = tmp_path / "cdl.sp"
    path.write_text(".subckt inv a y\n.ends\n", encoding="utf-8")
    assert spice_tools.parse(path).title is None


def test_end_stops_the_file(tmp_path):
    path = tmp_path / "end.sp"
    path.write_text("demo\nR1 a b 1k\n.end\nR2 c d 2k\n", encoding="utf-8")
    netlist = spice_tools.parse(path)
    assert [instance.name for instance in netlist.instances()] == ["R1"]


def test_gzip_input(tmp_path):
    path = tmp_path / "cell.sp.gz"
    path.write_bytes(gzip.compress(FIXTURE.encode()))
    assert spice_tools.parse(path).subckt("inv").name == "inv"


def test_cli_subckts_prints_inv(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(main, ["subckts", str(write_netlist(tmp_path))])
    assert result.exit_code == 0
    assert "inv" in result.output
    assert "a,y,vdd,vss" in result.output


def test_cli_summary_counts(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(main, ["summary", str(write_netlist(tmp_path))])
    assert result.exit_code == 0
    assert "subckts: 1" in result.output


def test_cli_instances_filters_subckt(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(
        main, ["instances", str(write_netlist(tmp_path)), "--subckt", "inv"]
    )
    assert result.exit_code == 0
    assert "M1" in result.output
    assert "X1" not in result.output


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_uppercase_directives_are_lowercased(tmp_path):
    path = _write(
        tmp_path,
        "upper.cdl",
        ".SUBCKT inv a y\n.MODEL nch nmos level=1\n.PARAM x=1\n.ENDS\n.END\n",
    )
    netlist = spice_tools.parse(path)
    assert [d.name for d in netlist.subckt("inv").directives()] == ["model", "param"]
    assert [d.name for d in netlist.directives()] == ["end"]


def test_spaced_equals_params_are_merged(tmp_path):
    for card in [
        "M1 d g s b nch w = 1u l=0.1u",
        "M1 d g s b nch w= 1u l=0.1u",
        "M1 d g s b nch w =1u l=0.1u",
    ]:
        path = _write(tmp_path, "spaced.sp", f".subckt inv d g s b\n{card}\n.ends\n")
        device = spice_tools.parse(path).subckt("inv").instances()[0]
        assert [(p.name, p.value) for p in device.params] == [
            ("w", "1u"),
            ("l", "0.1u"),
        ], card


def test_slash_comment_is_not_an_instance(tmp_path):
    path = _write(tmp_path, "slash.sp", "demo\n// ripple note\nR1 a b 1k\n.end\n")
    netlist = spice_tools.parse(path)
    assert [inst.name for inst in netlist.instances()] == ["R1"]
    assert netlist.instances()[0].line == 3


def test_simulator_lang_is_not_an_instance(tmp_path):
    for first in ["simulator lang=spectre", "simulator lang = spectre"]:
        path = _write(tmp_path, "spectre.sp", f"{first}\nM1 (d g s b) nch\n")
        netlist = spice_tools.parse(path)
        assert netlist.title is None, first
        assert [inst.name for inst in netlist.instances()] == ["M1"], first


def test_control_with_unterminated_subckt_recovers(tmp_path):
    path = _write(
        tmp_path,
        "blocks.sp",
        ".control\n.subckt s a b\nR1 a b 1k\n.endc\nR2 a b 1k\n",
    )
    netlist = spice_tools.parse(path)
    assert netlist.subckts() == []
    assert [inst.name for inst in netlist.instances()] == ["R2"]
    assert netlist.instances()[0].line == 5
    assert [d.name for d in netlist.directives()] == ["control", "endc"]


def test_unterminated_control_raises(tmp_path):
    path = _write(tmp_path, "open.sp", ".control\nrun\n")
    with pytest.raises(ValueError, match="unterminated"):
        spice_tools.parse(path)


def test_five_terminal_params_pin_heuristic(tmp_path):
    # Documented heuristic: nodes truncate to four, the fifth token is
    # reported as the model, and the real model name stays as a
    # valueless first param. `positional` is the reliable field.
    path = _write(
        tmp_path, "mos.sp", ".subckt x d g s b t\nM1 d g s b t nch w=1u\n.ends\n"
    )
    device = spice_tools.parse(path).subckt("x").instances()[0]
    assert device.positional == ["d", "g", "s", "b", "t", "nch"]
    assert device.model_or_value == "t"
    assert [(p.name, p.value) for p in device.params] == [("nch", ""), ("w", "1u")]


def test_duplicate_subckt_last_wins(tmp_path):
    path = _write(
        tmp_path,
        "dup.cdl",
        ".subckt inv a y\n.ends\n.subckt inv a y vdd\n.ends\n",
    )
    netlist = spice_tools.parse(path)
    assert [sub.name for sub in netlist.subckts()] == ["inv", "inv"]
    assert netlist.subckt("INV").ports == ["a", "y", "vdd"]


def test_eof_closed_subckt(tmp_path):
    path = _write(tmp_path, "eof.sp", ".subckt inv a y\nM1 y a 0 0 nch\n")
    netlist = spice_tools.parse(path)
    assert [inst.name for inst in netlist.subckt("inv").instances()] == ["M1"]


def test_blanks_and_comments_before_first_statement(tmp_path):
    path = _write(tmp_path, "blank.cdl", "* deck\n\n.subckt inv a y\n.ends\n")
    assert spice_tools.parse(path).title is None
    path = _write(tmp_path, "blank2.sp", "* deck\n\ndemo title\nR1 a b 1k\n")
    assert spice_tools.parse(path).title == "demo title"


def test_unknown_dialect_raises(tmp_path):
    with pytest.raises(ValueError, match="unknown SPICE dialect"):
        spice_tools.parse(write_netlist(tmp_path), dialect="bogus")


def test_non_utf8_uses_latin1(tmp_path):
    path = tmp_path / "bad.sp"
    path.write_bytes(b"\xff\xfe\x00bad")
    assert spice_tools.parse(path).source == "ÿþ\x00bad"


def test_missing_file_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        spice_tools.parse(tmp_path / "missing.sp")


def test_line_numbers_after_skipped_block(tmp_path):
    path = _write(tmp_path, "lines.sp", ".control\nrun\n.endc\nR1 a b 1k\n")
    netlist = spice_tools.parse(path)
    assert netlist.instances()[0].line == 4


def test_global_is_a_directive(tmp_path):
    path = _write(
        tmp_path, "global.sp", ".global vdd\n.subckt inv a y\n.ends\n"
    )
    netlist = spice_tools.parse(path)
    assert netlist.directives()[0].name == "global"
    assert netlist.directives()[0].args == ["vdd"]


def test_every_content_line_accounted(tmp_path):
    text = (
        "* deck comment\n"
        "\n"
        "demo title\n"
        ".subckt inv a y\n"
        "M1 y a 0 0 nch w=1u\n"
        ".model nch nmos level=1\n"
        ".ends\n"
        "X1 a y inv\n"
        ".global vdd\n"
        ".end\n"
        "R9 x y 1k\n"
    )
    path = _write(tmp_path, "accounted.sp", text)
    netlist = spice_tools.parse(path)
    content_lines = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("*"):
            content_lines += 1
        if stripped.lower() == ".end":
            break
    instances = len(netlist.instances()) + sum(
        len(sub.instances()) for sub in netlist.subckts()
    )
    directives = len(netlist.directives()) + sum(
        len(sub.directives()) for sub in netlist.subckts()
    )
    accounted = (
        (1 if netlist.title else 0)
        + 2 * len(netlist.subckts())
        + instances
        + directives
    )
    assert accounted == content_lines


def test_cli_missing_subckt_is_clean_error(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(
        main, ["instances", str(write_netlist(tmp_path)), "--subckt", "nope"]
    )
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "nope" in result.output


def test_cli_unterminated_control_is_clean_error(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    path = _write(tmp_path, "open.sp", ".control\nrun\n")
    result = CliRunner().invoke(main, ["summary", str(path)])
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "unterminated" in result.output


def test_cli_output_writes_file(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    out = tmp_path / "subs.tsv"
    result = CliRunner().invoke(
        main, ["subckts", str(write_netlist(tmp_path)), "--output", str(out)]
    )
    assert result.exit_code == 0
    assert result.output == ""
    assert "name\tports\tparams\tinstances\tdirectives\tline" in out.read_text(
        encoding="utf-8"
    )
    assert "inv" in out.read_text(encoding="utf-8")


def test_dialect_auto_and_aliases_any_case(tmp_path):
    path = write_netlist(tmp_path)
    assert spice_tools.parse(path, dialect="AUTO").dialect == "hspice"
    assert spice_tools.parse(path, dialect="Auto").dialect == "hspice"
    assert spice_tools.parse(path, dialect="HSP").dialect == "hspice"
    assert spice_tools.parse(path, dialect="NGSPICE").dialect == "ngspice"


def test_cli_dialect_aliases(tmp_path):
    from click.testing import CliRunner
    from spice_tools.cli import main

    result = CliRunner().invoke(
        main, ["summary", str(write_netlist(tmp_path)), "--dialect", "NG"]
    )
    assert result.exit_code == 0
    assert "dialect: ngspice" in result.output
    result = CliRunner().invoke(
        main, ["summary", str(write_netlist(tmp_path)), "--dialect", "AUTO"]
    )
    assert result.exit_code == 0


def test_empty_subckt_name_raises(tmp_path):
    path = _write(tmp_path, "empty.sp", ".subckt\n.ends\n")
    with pytest.raises(ValueError, match="empty .subckt name"):
        spice_tools.parse(path)


def test_subckt_lookup_is_ascii_only(tmp_path):
    path = _write(tmp_path, "uni.sp", ".subckt ßx a y\n.ends\n")
    netlist = spice_tools.parse(path)
    assert netlist.subckt("ßX").name == "ßx"
    with pytest.raises(KeyError):
        netlist.subckt("SSX")


def test_spectre_paren_nodes_are_clean(tmp_path):
    path = _write(
        tmp_path,
        "paren.sp",
        "simulator lang=spectre\nM1 (d g s b) nch w=1u\n",
    )
    device = spice_tools.parse(path).instances()[0]
    assert device.nodes == ["d", "g", "s", "b"]
    assert device.positional == ["d", "g", "s", "b", "nch"]
    assert device.model_or_value == "nch"


@pytest.mark.parametrize("compressed", [False, True])
def test_source_spans_preserve_latin1_dspf_and_line_endings(tmp_path, compressed):
    raw = (
        b"*|DSPF 1.0\r\n"
        b"* caf\xe9 \xb5m\r\n"
        b'.include "common.lib"\r\n'
        b"+ tt\r\n"
        b".subckt inv a\r\n"
        b"+ y vss\r\n"
        b"*|NET y 0.1\r\n"
        b"R1 y vss 1\r\n"
        b"+ tc=0\r\n"
        b'.include "cell.lib"\r\n'
        b".ends inv"
    )
    path = tmp_path / "cell.dspf"
    path.write_bytes(gzip.compress(raw) if compressed else raw)
    net = spice_tools.parse(path)
    assert net.source.encode("latin-1") == raw
    top, = net.directives()
    sub = net.subckt("inv")
    resistor, inside = sub.statements()
    assert sub.ports == ["a", "y", "vss"]
    assert (top.line, top.end_line) == (3, 4)
    assert (sub.line, sub.end_line) == (5, 11)
    assert sub.ends_line == 11
    assert (resistor.line, resistor.end_line) == (8, 9)
    assert (inside.line, inside.end_line) == (10, 10)
    lines = net.source.splitlines(keepends=True)
    for record in (top, sub, resistor, inside):
        assert record.source == "".join(lines[record.line - 1:record.end_line])
    assert "".join(lines[:top.line - 1]) + top.source + sub.source == net.source
    if not compressed:
        assert net.digest == "blake3:00cdbb239b4fc40b40f6f9adcf678bc6e506c458d79bc57326c07c3ff765c182"
    else:
        assert net.digest.startswith("blake3:")


def test_unterminated_source_spans_to_eof_and_survives_parent(tmp_path):
    path = tmp_path / "unfinished.sp"
    raw = ".subckt demo a b\rR1 a b 1k\u2028* trailing comment"
    path.write_text(raw, encoding="utf-8")
    sub = spice_tools.parse(path).subckt("demo")
    assert sub.source == raw
    assert (sub.line, sub.end_line) == (1, 3)
    assert sub.ends_line is None
    instance, = sub.instances()
    assert instance.source == "R1 a b 1k\u2028"
    assert (instance.line, instance.end_line) == (2, 2)


SPECTRE_BASIC = """// x
simulator lang=spectre
subckt INV A Y VDD VSS
  M1 (Y A VSS VSS) nch w=1u
ends INV
"""


@pytest.mark.parametrize(
    "text",
    [
        SPECTRE_BASIC,
        "subckt INV A Y \\\n  VDD VSS\nends INV\n",
        "subckt INV (A Y VDD VSS) w=1u\nends INV\n",
        "subckt INV A Y // comment\n+ VDD VSS\nends INV\n",
        "subckt INV A Y \\ // comment\n  VDD VSS\nends INV\n",
        "inline subckt INV A Y VDD VSS\nends INV\n",
    ],
)
def test_spectre_subckt_header_forms(tmp_path, text):
    path = _write(tmp_path, "cell.scs", text)
    netlist = spice_tools.parse(path, dialect="spectre")
    sub = netlist.subckt("INV")
    assert sub.ports == ["A", "Y", "VDD", "VSS"]


@pytest.mark.parametrize("dialect", ["auto", "spectre", "hspice", "ngspice", "ltspice"])
def test_spectre_subckt_forms_under_any_dialect(tmp_path, dialect):
    path = _write(tmp_path, "cell.scs", SPECTRE_BASIC)
    netlist = spice_tools.parse(path, dialect=dialect)
    sub = netlist.subckt("INV")
    assert sub.ports == ["A", "Y", "VDD", "VSS"]
    device, = sub.instances()
    assert device.name == "M1"
    assert device.nodes == ["Y", "A", "VSS", "VSS"]
    assert [(p.name, p.value) for p in device.params] == [("w", "1u")]


def test_spectre_subckt_parameters_line_and_spans(tmp_path):
    text = (
        "// x\n"
        "simulator lang=spectre\n"
        "subckt INV (A Y VDD VSS)\n"
        "parameters w=1u l = 0.1u\n"
        "  M1 (Y A VSS VSS) nch w=1u\n"
        "ends INV\n"
    )
    path = _write(tmp_path, "cell.scs", text)
    netlist = spice_tools.parse(path, dialect="spectre")
    assert netlist.title is None
    sub = netlist.subckt("INV")
    assert sub.ports == ["A", "Y", "VDD", "VSS"]
    assert [(p.name, p.value) for p in sub.params] == [("w", "1u"), ("l", "0.1u")]
    assert [inst.name for inst in sub.instances()] == ["M1"]
    assert (sub.line, sub.end_line, sub.ends_line) == (3, 6, 6)
    assert sub.ends_name is None
    lines = netlist.source.splitlines(keepends=True)
    assert sub.source == "".join(lines[2:6])
    assert (sub.instances()[0].line, sub.instances()[0].end_line) == (5, 5)


def test_spectre_parenthesized_ports_with_params_on_header(tmp_path):
    path = _write(tmp_path, "cell.scs", "subckt INV (A Y VDD VSS) w=1u\nends INV\n")
    sub = spice_tools.parse(path, dialect="spectre").subckt("INV")
    assert sub.ports == ["A", "Y", "VDD", "VSS"]
    assert [(p.name, p.value) for p in sub.params] == [("w", "1u")]


def test_mixed_simulator_lang_sections_parse_both_subckt_syntaxes(tmp_path):
    text = (
        "simulator lang=spice\n"
        ".subckt INV A Y\n"
        "+ VDD VSS\n"
        ".ends INV\n"
        "simulator lang=spectre\n"
        "subckt BUF (A Y VDD VSS) w=2u\n"
        "ends BUF\n"
        "simulator lang=spice\n"
        ".subckt INV2 A Y VDD VSS\n"
        ".ends INV2\n"
    )
    path = _write(tmp_path, "mixed.scs", text)
    netlist = spice_tools.parse(path)
    assert [(sub.name, sub.ports) for sub in netlist.subckts()] == [
        ("INV", ["A", "Y", "VDD", "VSS"]),
        ("BUF", ["A", "Y", "VDD", "VSS"]),
        ("INV2", ["A", "Y", "VDD", "VSS"]),
    ]
    assert [(p.name, p.value) for p in netlist.subckt("BUF").params] == [("w","2u")]


def test_native_spectre_deck_and_dependencies(tmp_path):
    text = r"""global 0 VSS
include "my models/corners.scs" \
  section = FF // corner
ahdl_include "cell.va"
vec_include "stim.vec"
dspf_include "chip.dspf"
parameters vn=1.0 gain=(1 + 2)
model nf bsim4 type=n
subckt buf (a q)
parameters width = (gain * 1u)
include "body.scs"
stage (q a 0 0 t) nf w=width
ends buf
Drive (a 0) vsource type=pwl file="wave data.pwl"
gainStage (a q) buf
load q 0 capacitor c=1p
simulatorOptions options temp=25
RunFast tran stop=1u
save q
"""
    path = _write(tmp_path, "native.scs", text)
    deck = spice_tools.parse(path)
    assert deck.dialect == "spectre" and deck.title is None
    assert [d.name for d in deck.directives()] == [
        "global",
        "include",
        "ahdl_include",
        "vec_include",
        "dspf_include",
        "parameters",
        "model",
        "options",
        "tran",
        "save",
    ]
    include = deck.directives()[1]
    assert include.args == ['"my models/corners.scs"']
    assert (include.line, include.end_line) == (2, 3)
    assert include.source == "".join(text.splitlines(keepends=True)[1:3])
    assert deck.directives()[-2].label == "RunFast"
    assert deck.directives()[5].params[1].value == "(1 + 2)"
    assert [i.name for i in deck.instances()] == ["Drive", "gainStage", "load"]
    assert deck.instances()[-1].model_or_value == "capacitor"
    assert deck.instances()[-1].nodes == ["q", "0"]
    sub = deck.subckt("buf")
    assert sub.params[0].value == "(gain * 1u)"
    assert sub.instances()[0].nodes == ["q", "a", "0", "0", "t"]
    assert sub.instances()[0].model_or_value == "nf"
    assert deck.references() == [
        (2, "netlist", "my models/corners.scs", "FF"),
        (4, "verilog", "cell.va", None),
        (5, "leaf", "stim.vec", None),
        (6, "leaf", "chip.dspf", None),
        (11, "netlist", "body.scs", None),
        (14, "leaf", "wave data.pwl", None),
    ]


def test_native_spectre_first_instance_and_sections(tmp_path):
    path = _write(
        tmp_path,
        "corner.scs",
        """Rload (out 0) resistor r=1k
library Models
section TT
include "tt.scs"
endsection TT
endlibrary Models
simulator lang=spice
.include "common.inc"
simulator lang=spectre
include "extra.scs"
""",
    )
    deck = spice_tools.parse(path)
    assert deck.instances()[0].model_or_value == "resistor"
    assert [d.name for d in deck.directives()] == [
        "library",
        "section",
        "include",
        "endsection",
        "endlibrary",
        "include",
        "include",
    ]
    assert [r.path for r in deck.references()] == ["tt.scs", "common.inc", "extra.scs"]


def test_reference_rules_follow_the_dialect(tmp_path):
    path = _write(
        tmp_path,
        "input.sp",
        """test
.option search='model directory'
.lib TT
.lib 'corners.lib' TT
.vec 'pattern.vec'
.hdl "source.va"
.end
""",
    )
    assert spice_tools.parse(path, dialect="hspice").references() == [
        (2, "search", "model directory", None),
        (4, "netlist", "corners.lib", "TT"),
        (5, "leaf", "pattern.vec", None),
        (6, "verilog", "source.va", None),
    ]
    assert spice_tools.parse(path, dialect="ngspice").references() == [
        (4, "netlist", "corners.lib", "TT"),
    ]


def test_native_spectre_transient_vectors_and_state_inputs(tmp_path):
    path = _write(
        tmp_path,
        "run.scs",
        """testSrc(in 0) vsource type=pwl wave=[0 0 1n 1]
trMain tran stop=2u readns="old.ic" writefinal="new.ic"
simulator lang=spice
.vec 'spice.vec'
simulator lang=spectre
vec_include "digital.vec"
""",
    )
    netlist = spice_tools.parse(path)
    assert netlist.instances()[0].nodes == ["in", "0"]
    assert netlist.instances()[0].params[-1].value == "[0 0 1n 1]"
    assert netlist.references() == [
        (2, "leaf", "old.ic", None),
        (6, "leaf", "digital.vec", None),
    ]


def test_references_cli_source_order(tmp_path):
    import json

    from click.testing import CliRunner

    from spice_tools.cli import main

    deck = _write(tmp_path, "vec.scs", 'vec_include "part one.vec"\n')
    result = CliRunner().invoke(main, ["references", str(deck)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        {"line": 1, "kind": "leaf", "path": "part one.vec", "section": None}
    ]


def test_ngspice_pre_osdi_in_control_and_bare_endc(tmp_path):
    deck = _write(
        tmp_path,
        "osdi.cir",
        """osdi demo
.control
  pre_osdi "model dir/bsimcmg.osdi"
  PRE_OSDI 'asmhemt.osdi' extra.osdi ; load models
  wrdata results.txt v(out)
endc
R1 in out 1k
.end
""",
    )
    netlist = spice_tools.parse(deck)
    assert netlist.dialect == "ngspice"
    assert [d.name for d in netlist.directives()] == ["control", "endc", "end"]
    assert [i.name for i in netlist.instances()] == ["R1"]
    assert netlist.references() == [
        (3, "leaf", "model dir/bsimcmg.osdi", None),
        (4, "leaf", "asmhemt.osdi", None),
        (4, "leaf", "extra.osdi", None),
    ]


def test_highlight_tokens_spice_spectre_and_multibyte(tmp_path):
    text = (
        "* café µm\n"
        ".subckt inv a y w=1u\n"
        "M1 y a 0 0 nch w=1u l=0.1u ; µs\n"
        ".ends inv\n"
        ".control\n"
        'pre_osdi "models/bsim.osdi"\n'
        "endc\n"
    )
    tokens = spice_tools.highlight_tokens(text, dialect="ngspice")
    for prev, curr in zip(tokens, tokens[1:]):
        assert prev.end <= curr.start
    sliced = [(text[t.start : t.end], t.kind) for t in tokens]
    assert ("* café µm", "comment") in sliced
    assert (".subckt", "keyword") in sliced
    assert ("inv", "type") in sliced
    assert ("M1", "function") in sliced
    assert ("a", "variable") in sliced
    assert ("w", "property") in sliced
    assert ("1u", "number") in sliced
    assert ("; µs", "comment") in sliced
    assert ("pre_osdi", "keyword") in sliced
    assert ('"models/bsim.osdi"', "string") in sliced
    assert ("endc", "keyword") in sliced

    path = _write(tmp_path, "deck.cir", text)
    netlist = spice_tools.parse(path)
    assert netlist.highlight_tokens() == tokens

    spectre_text = (
        '// spectre\n'
        'include "m.scs" section=tt\n'
        'inline subckt BUF (A Y) w=1u\n'
        '  M1 (Y A 0 0) nch w=w\n'
        'ends BUF\n'
        'RunFast tran stop=20n\n'
    )
    scs_path = _write(tmp_path, "deck.scs", spectre_text)
    scs = spice_tools.parse(scs_path)
    scs_sliced = [(scs.source[t.start : t.end], t.kind) for t in scs.highlight_tokens()]
    assert ("include", "keyword") in scs_sliced
    assert ('"m.scs"', "string") in scs_sliced
    assert ("section", "property") in scs_sliced
    assert ("inline", "keyword") in scs_sliced
    assert ("subckt", "keyword") in scs_sliced
    assert ("BUF", "type") in scs_sliced
    assert ("A", "variable") in scs_sliced
    assert ("RunFast", "function") in scs_sliced
    assert ("tran", "keyword") in scs_sliced
    assert ("20n", "number") in scs_sliced

    with pytest.raises(ValueError, match="unknown SPICE dialect"):
        spice_tools.highlight_tokens("R1 a b 1k\n", dialect="bogus")
