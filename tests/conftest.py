import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

# Must be set before Qt is imported.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

CONFIG = Path(__file__).parents[1] / "configs/sg13cmos5l_slow.toml"


@pytest.fixture(autouse=True)
def _isolated_cache_home(tmp_path_factory, monkeypatch):
    """Keep every test out of the user's real results store."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("xdg-cache")))


@dataclass(frozen=True)
class Pdk:
    cfg: Any
    pvt: Any
    th: Any
    catalog: Any
    stack: Any
    rules: Any

    @property
    def model_args(self):
        """Leading positional arguments of wire_model()."""
        return self.cfg, self.pvt, self.catalog, self.stack, self.rules


@pytest.fixture(scope="session")
def pdk():
    from longhaul.catalog import build_catalog
    from longhaul.config import load_config
    from longhaul.liberty import load_libraries
    from longhaul.magic_rules import read_magic_rules
    from longhaul.techlef import read_tech_lef

    cfg = load_config(CONFIG)
    libs, pvt, th = load_libraries(cfg)
    return Pdk(cfg, pvt, th, build_catalog(cfg, libs), read_tech_lef(cfg.lef_files[0]),
               read_magic_rules(cfg.magic_tech, cfg.magic_style))


@pytest.fixture(scope="session")
def tech(tmp_path_factory):
    from longhaul.tech import load_tech

    return load_tech(CONFIG, cache_dir=tmp_path_factory.mktemp("cache"))
