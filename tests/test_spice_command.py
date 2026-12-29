import json

import pytest
from click.testing import CliRunner

from spice_tools import Argument, UnknownFileOption, parse_command
from spice_tools.cli import main


def test_ngspice_cluster_multiple_files_and_end_options():
    parsed = parse_command(
        [
            "/opt/bin/ngspice",
            "-bnrout.raw",
            "-Dcorner=TT",
            "--define=flag",
            "--circuitfile=first.cir",
            "second.cir",
            "-o",
            "my log",
            "--",
            "-last.cir",
        ]
    )
    assert parsed.netlists == ("first.cir", "second.cir", "-last.cir")
    assert parsed.arguments[:5] == (
        Argument("-b", None, "flag"),
        Argument("-n", None, "flag"),
        Argument("-r", "out.raw", "output"),
        Argument("-D", "corner=TT", "define"),
        Argument("--define", "flag", "define"),
    )


def test_hspice_explicit_dialect_and_repeated_options():
    args = [
        "-mt",
        "8",
        "-i",
        "input.sp",
        "-hdlpath",
        "a",
        "-hdlpath",
        "b",
        "-hdl",
        "block.va",
        "-o",
        "run",
        "-restore",
        "last.store.gz",
    ]
    result = parse_command(args, simulator="hspice")
    assert result.argv == tuple(args)
    assert result.netlists == ("input.sp",)
    assert [arg.role for arg in result.arguments] == [
        "setting",
        "netlist",
        "search",
        "search",
        "verilog",
        "output",
        "leaf",
    ]


def test_spectre_options_and_paths_are_ordered():
    argv = [
        "spectre",
        "-64",
        "+escchars",
        "-Ilib one",
        "-I",
        "$PDK/models",
        "-DVAR=1",
        "demo.scs",
        "+log",
        "run.log",
        "-raw",
        "results.raw",
        "+mt=8",
        "+preset=mx",
        "+param",
        "limits.txt",
        "=log",
        "later.log",
    ]
    result = parse_command(argv)
    assert result.argv == tuple(argv)
    assert result.netlists == ("demo.scs",)
    assert [a.value for a in result.arguments if a.role == "search"] == [
        "lib one",
        "$PDK/models",
    ]
    assert [a.value for a in result.arguments if a.role == "output"] == [
        "run.log",
        "results.raw",
        "later.log",
    ]
    assert result.arguments[-2] == Argument("+param", "limits.txt", "leaf")


@pytest.mark.parametrize("simulator", ["ngspice", "hspice", "spectre"])
def test_unknown_engine_switches_are_retained(simulator):
    parsed = parse_command(
        [simulator, "--new-engine", "test.scs", "+vNext=fast", "-extra"]
    )
    assert parsed.netlists == ("test.scs",)
    assert [a.option for a in parsed.arguments if a.role == "unknown"] == [
        "--new-engine",
        "+vNext",
        "-extra",
    ]


@pytest.mark.parametrize(
    "tokens",
    [
        ["+mystery", "my patterns.vec"],
        ["--future=relative/input"],
        ["-new", "$MODEL_DIR"],
        ["+unknown=foo.scs"],
        ["--table", r"C:\data\x"],
    ],
)
def test_unknown_options_with_path_operands(tokens):
    with pytest.raises(UnknownFileOption) as result:
        parse_command(["spectre", "top.scs", *tokens])
    assert result.value.option == tokens[0].split("=")[0]


def test_invalid_known_options_and_simulators():
    with pytest.raises(ValueError, match="missing"):
        parse_command(["hspice", "-i"])
    with pytest.raises(ValueError, match="unsupported"):
        parse_command(["other", "deck.sp"])
    assert parse_command('spectre "design folder/run.scs"').netlists == (
        "design folder/run.scs",
    )


def test_simulator_cli_is_json_and_does_not_run_a_process():
    cli = CliRunner()
    result = cli.invoke(main, ["command", "--", "spectre", "test.scs", "+mt=8"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["arguments"][0]["value"] == "test.scs"
    bad = cli.invoke(main, ["command", "--", "hspice", "top.sp", "-new", "in.vec"])
    assert bad.exit_code == 1
    assert "in.vec" in bad.output


def test_spectre_configuration_decks_and_future_switches():
    command = parse_command(
        "spectre +future +fast +mt=8 chip.scs +config cfg.scs "
        "+pre_config first.scs +newengine turbo =log output.log"
    )
    assert command.netlists == ("chip.scs", "cfg.scs", "first.scs")
    assert command.arguments[-2] == Argument("+newengine", "turbo", "unknown")
    assert command.arguments[-1] == Argument("=log", "output.log", "output")
    with pytest.raises(UnknownFileOption):
        parse_command("spectre chip.scs +futurefile stimulus")


def test_spectre_restart_and_unknown_scalar_value():
    command = parse_command(
        "spectre +recover=state.gz +newOpt=3.1 +config defaults.scs run.scs"
    )
    assert command.arguments[0] == Argument("+recover", "state.gz", "leaf")
    assert command.arguments[1] == Argument("+newOpt", "3.1", "unknown")
    assert command.netlists == ("defaults.scs", "run.scs")


def test_unknown_option_ambiguity_and_explicit_positionals():
    assert parse_command("spectre +next top.scs -raw run.raw").netlists == ("top.scs",)
    with pytest.raises(UnknownFileOption):
        parse_command("spectre +newFile setup.scs")
    command = parse_command(["ngspice", "-newEngine", "--", "run.cir"])
    assert command.arguments[0] == Argument("-newEngine", None, "unknown")
    assert command.netlists == ("run.cir",)
    assert parse_command("spectre +mt 8 test.scs").netlists == ("test.scs",)
