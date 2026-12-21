"""Collateral files are read once, through the file tools, never raw."""

import builtins
import io
import os
from pathlib import Path

from conftest import DEMO_CONFIG
from helpers import FakeWireRCBackend, FixedTransientBackend


def test_collateral_is_read_once_and_only_through_file_tools(tmp_path, monkeypatch):
    import lef_tools
    import liberty_tools
    import spice_tools

    from longhaul import cache as cache_module
    from longhaul import lef_read, spice_read
    from longhaul.cache import (
        changed_inputs,
        file_closure,
        prebuilt_sources,
        probe_key_parts,
    )
    from longhaul.config import load_config
    from longhaul.liberty import LibertyCache, find_libraries
    from longhaul.model import default_route
    from longhaul.tech import load_tech

    spice_read._parse_cached.cache_clear()
    lef_read.parse_lef_files.cache_clear()
    cache_module._file_digest.cache_clear()
    liberty_cache = LibertyCache()

    parsed_liberty = {}
    real_liberty = liberty_tools.parse_file

    def counting_liberty(path, **kwargs):
        key = Path(path).resolve()
        parsed_liberty[key] = parsed_liberty.get(key, 0) + 1
        return real_liberty(path, **kwargs)

    monkeypatch.setattr(liberty_tools, "parse_file", counting_liberty)

    parsed_lef = {}
    real_lef = lef_tools.parse_lef

    def counting_lef(paths, *, macros=None):
        for path in paths:
            key = Path(path).resolve()
            parsed_lef[key] = parsed_lef.get(key, 0) + 1
        return real_lef(paths, macros=macros)

    monkeypatch.setattr(lef_tools, "parse_lef", counting_lef)

    parsed_spice = {}
    real_spice = spice_tools.parse

    def counting_spice(path, dialect="auto"):
        key = Path(path).resolve()
        parsed_spice[key] = parsed_spice.get(key, 0) + 1
        return real_spice(path, dialect)

    monkeypatch.setattr(spice_tools, "parse", counting_spice)

    opened = set()

    def record(file):
        if isinstance(file, (str, bytes, os.PathLike)):
            try:
                opened.add(Path(os.fspath(file)).resolve())
            except (TypeError, OSError):
                pass

    orig_builtins_open = builtins.open
    orig_io_open = io.open
    orig_path_open = Path.open
    orig_read_text = Path.read_text
    orig_read_bytes = Path.read_bytes

    def wrapping_open(file, *args, **kwargs):
        record(file)
        return orig_builtins_open(file, *args, **kwargs)

    def wrapping_io_open(file, *args, **kwargs):
        record(file)
        return orig_io_open(file, *args, **kwargs)

    def wrapping_path_open(self, *args, **kwargs):
        record(self)
        return orig_path_open(self, *args, **kwargs)

    def wrapping_read_text(self, *args, **kwargs):
        record(self)
        return orig_read_text(self, *args, **kwargs)

    def wrapping_read_bytes(self, *args, **kwargs):
        record(self)
        return orig_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", wrapping_open)
    monkeypatch.setattr(io, "open", wrapping_io_open)
    monkeypatch.setattr(Path, "open", wrapping_path_open)
    monkeypatch.setattr(Path, "read_text", wrapping_read_text)
    monkeypatch.setattr(Path, "read_bytes", wrapping_read_bytes)

    cfg = load_config(DEMO_CONFIG)
    tech = load_tech(
        DEMO_CONFIG, cache_dir=tmp_path / "cache",
        wire_rc_backend=FakeWireRCBackend(),
        transient_backend=FixedTransientBackend(),
        liberty_cache=liberty_cache)
    tech.drive_ohms = lambda cell, cancel=None, executor=None, progress=None: 1000.0
    tech.begin_run()
    changed_inputs(tech)
    route = default_route(tech.cfg, tech.catalog, tech.stack)
    probe_key_parts(tech, route, 2, max_tran_ns=0.5)

    liberty_paths = {path.resolve() for path, _vth in find_libraries(cfg)}
    lef_paths = {path.resolve() for path in cfg.lef_files}
    spice_paths = {path.resolve() for path in file_closure([
        *cfg.netlists, *(m.path for m in cfg.models),
        *prebuilt_sources(cfg), *cfg.lpe_prebuilt_libraries])}

    for path in liberty_paths:
        assert parsed_liberty.get(path, 0) == 1, (path, parsed_liberty.get(path))
    for path in lef_paths:
        assert parsed_lef.get(path, 0) == 1, (path, parsed_lef.get(path))
    for path in spice_paths:
        assert parsed_spice.get(path, 0) == 1, (path, parsed_spice.get(path))
    collateral = liberty_paths | lef_paths | spice_paths
    assert not (opened & collateral), sorted(opened & collateral)
