import os
import re

import pytest
import spice_tools

from longhaul.errors import ConfigError
from longhaul.spice_read import first_subckt, parse_spice


def _write(tmp_path, text, name="cells.spice"):
    path = tmp_path / name
    path.write_text(text)
    return path


def _counting_parse(monkeypatch):
    calls = []
    real = spice_tools.parse

    def counting(path, dialect="auto"):
        calls.append(path)
        return real(path, dialect)

    monkeypatch.setattr(spice_tools, "parse", counting)
    return calls


def test_same_path_and_stamp_parse_once(tmp_path, monkeypatch):
    path = _write(tmp_path, "Title\n.subckt Foo a b\n.ends\n")
    calls = _counting_parse(monkeypatch)
    first = parse_spice(path)
    second = parse_spice(path)
    assert len(calls) == 1
    assert first is second
    assert [s.name for s in first.subckts()] == ["Foo"]


def test_a_touched_file_parses_again(tmp_path, monkeypatch):
    path = _write(tmp_path, "Title\n.subckt Foo a b\n.ends\n")
    calls = _counting_parse(monkeypatch)
    parse_spice(path)
    parse_spice(path)
    assert len(calls) == 1
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
    parse_spice(path)
    assert len(calls) == 2
    parse_spice(path)
    assert len(calls) == 2


def test_a_latin1_netlist_is_read(tmp_path):
    # A PDK comment in Latin-1 (here a degree sign) used to make the file unreadable.
    path = tmp_path / "latin1.spice"
    path.write_bytes(b"* corner at 125 \xb0C\n.subckt Foo a b\nR1 a b 1\n.ends\n")
    sub = first_subckt(parse_spice(path), "foo")
    assert sub is not None and list(sub.ports) == ["a", "b"]


def test_a_malformed_netlist_raises_config_error_naming_the_path(tmp_path):
    path = tmp_path / "bad.spice"
    path.write_text(".subckt Outer a\n.subckt Inner b\n.ends\n.ends\n")
    with pytest.raises(ConfigError) as excinfo:
        parse_spice(path)
    message = str(excinfo.value)
    assert str(path) in message
    assert re.search(r"cannot read SPICE file", message)


def test_a_missing_file_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        parse_spice(tmp_path / "missing.spice")


def test_first_subckt_picks_the_first_of_two_definitions(tmp_path):
    path = _write(
        tmp_path,
        "Title\n.subckt Foo a b\n.ends\n.SUBCKT foo x y z\n.ends\n",
    )
    doc = parse_spice(path)
    found = first_subckt(doc, "FOO")
    assert found is not None
    assert found.name == "Foo"
    assert list(found.ports) == ["a", "b"]
    assert first_subckt(doc, "missing") is None
