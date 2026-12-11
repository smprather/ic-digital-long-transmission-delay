"""Ordered device-model sections by corner and Vth (pure resolution tests)."""

from pathlib import Path

import pytest

from longhaul.config import ModelInclude, ModelLib, resolve_models
from longhaul.errors import ConfigError

A, B = Path("/m/corner.lib"), Path("/m/devices.lib")
FLAVORS = (ModelLib(A, "Corner_SS", corners=("SS",)), ModelLib(A, "Corner_TT", corners=("TT",)),
           ModelLib(B, "LVT_Devices", vths=("lvt",)), ModelLib(B, "SVT_Devices", vths=("svt",)))


def test_a_corner_only_entry_resolves_as_before():
    assert resolve_models((ModelLib(A, "mos_{corner}"),), "SS", ["std"]) == (
        ModelInclude(A, "mos_ss"),)


def test_each_vth_gets_its_corner_and_device_sections_in_order():
    assert resolve_models(FLAVORS, "SS", ["lvt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "LVT_Devices"))
    assert resolve_models(FLAVORS, "SS", ["svt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "SVT_Devices"))


def test_two_vths_follow_config_order_not_vth_order():
    assert resolve_models(FLAVORS, "SS", ["svt", "lvt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "LVT_Devices"),
        ModelInclude(B, "SVT_Devices"))


def test_a_shared_section_is_included_once_at_its_first_place():
    models = (ModelLib(A, "Corner_SS", vths=("lvt",)), ModelLib(B, "LVT", vths=("lvt",)),
              ModelLib(A, "Corner_SS", vths=("svt",)), ModelLib(B, "SVT", vths=("svt",)))
    assert resolve_models(models, "SS", ["lvt", "svt"]) == (
        ModelInclude(A, "Corner_SS"), ModelInclude(B, "LVT"), ModelInclude(B, "SVT"))


def test_section_spelling_is_kept_exactly():
    assert resolve_models((ModelLib(A, "TT_Lib"),), "SS", ["std"]) == (
        ModelInclude(A, "TT_Lib"),)


def test_a_vth_without_a_mapping_is_refused():
    with pytest.raises(ConfigError, match=r"spice\.models.*Vth hvt.*corner SS"):
        resolve_models(FLAVORS, "SS", ["hvt"])


def test_a_corner_without_a_mapping_is_refused():
    with pytest.raises(ConfigError, match=r"spice\.models.*corner FF"):
        resolve_models(FLAVORS, "FF", ["lvt"])


def test_corner_matching_is_case_sensitive():
    with pytest.raises(ConfigError, match=r"corner SS.*'ss'"):
        resolve_models((ModelLib(A, "c", corners=("ss",)),), "SS", ["std"])
