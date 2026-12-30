"""One vocabulary for GUI setting names, layer choices and error wording."""

import re

SETTING_LABELS = {
    "length_um": "Length",
    "vth": "Vth",
    "family": "Family",
    "drive": "Drive",
    "layer": "Routing layer",
    "max_tran_ns": "Max transition",
    "width_factor": "Width",
    "spacing_factor": "Spacing",
    "below_layer": "Layer below",
    "above_layer": "Layer above",
    "below_density": "Below density",
    "above_density": "Above density",
    "below_scale": "Below scale",
    "above_scale": "Above scale",
    "via_cuts": "Via cuts",
    "supply_pin_ohms": "Supply R",
    "vdd_boost_pct": "VDD boost",
    "decap_cell": "Decap cell",
    "decap_count": "Decaps / stage",
    "decap_pin_ohms": "Decap R",
    "decap_neighbors": "Neighbor decaps",
    "sigma": "N sigma",
    "predriver": "Pre-driver",
    "end_load": "End load",
    "shielded": "Shielded",
}

SETTING_UNITS = {
    "length_um": "µm",
    "max_tran_ns": "ns",
    "width_factor": "× min",
    "spacing_factor": "× min",
    "supply_pin_ohms": "ohm",
    "vdd_boost_pct": "%",
    "decap_pin_ohms": "ohm",
}

_LAYER_RULE_LABELS = {
    "one_below": "One below",
    "one_above": "One above",
    "fox": "FOX",
    "FOX": "FOX",
    "none": "None",
}

_LAYER_RULE_PROSE = {
    "one_below": "one below",
    "one_above": "one above",
    "fox": "FOX",
    "FOX": "FOX",
    "none": "None",
}


def setting_label(name: str) -> str:
    return SETTING_LABELS.get(name, name.replace("_", " ").capitalize())


def setting_unit(name: str) -> str:
    """Active GUI display/input unit for a setting name."""
    from longhaul.gui import format as gui_format

    units = gui_format.current_units()
    if name == "length_um":
        return units.input_length_unit
    if name == "max_tran_ns":
        return units.input_time_unit
    return SETTING_UNITS.get(name, "")


def setting_choice_label(name: str) -> str:
    """A setting name with its unit, for axis and metric choice lists."""
    unit = setting_unit(name)
    label = setting_label(name)
    return f"{label} ({unit})" if unit else label


def param_label(name: str) -> str:
    return setting_choice_label(name)


def vdd_boost_readout(liberty_v: float, boost_pct: float) -> str:
    """The applied supply a VDD boost produces, against the Liberty voltage."""
    from longhaul.model import applied_vdd

    applied = applied_vdd(liberty_v, boost_pct)
    if boost_pct > 0:
        return f"{applied:.4g} V (above {liberty_v:g} V lib)"
    if boost_pct < 0:
        return f"{applied:.4g} V (below {liberty_v:g} V lib)"
    return f"{applied:.4g} V"


def vdd_boost_tooltip(liberty_v: float) -> str:
    """Explain how VDD boost compensates for supply_pin_ohms IR drop."""
    return (f"Ideal supply source before supply_pin_ohms IR drop. Liberty tables "
            f"are characterized with an ideal supply at {liberty_v:g} V "
            "(representing the cell rail after IR drop), so boosting the source "
            f"compensates for series IR drop while Liberty data is read directly at "
            f"{liberty_v:g} V.")


def layer_choice_label(token: str) -> str:
    return _LAYER_RULE_LABELS.get(token, token)


def layer_rule_prose(token: str) -> str:
    return _LAYER_RULE_PROSE.get(token, token)


def _axis_title(key: str) -> str:
    if key == "sweep.x":
        return "Primary axis"
    match = re.match(r"sweep\.group_by\[(\d+)\]", key)
    if match:
        return f"Group by {int(match.group(1)) + 1}"
    return key


def axis_error(key: str, param: str, message: str) -> str:
    return f"{_axis_title(key)}: {setting_label(param)} {message}"


_COMPOUND_KEYS = tuple(k for k in sorted(SETTING_LABELS, key=len, reverse=True)
                       if "_" in k)
_SIMPLE_KEYS = tuple(k for k in sorted(SETTING_LABELS, key=len, reverse=True)
                     if "_" not in k)
_COMPOUND_RE = re.compile(r"\b(" + "|".join(_COMPOUND_KEYS) + r")\b")
_SIMPLE_RE = re.compile(r"\b(" + "|".join(_SIMPLE_KEYS) + r")(?==)")


def translate_text(text: str) -> str:
    """Replace internal parameter tokens in a GUI sentence with their labels."""
    text = _COMPOUND_RE.sub(lambda m: setting_label(m.group(1)), text)
    return _SIMPLE_RE.sub(lambda m: setting_label(m.group(1)), text)


def error_text(message: str) -> str:
    """Translate internal field tokens in a GUI error to the control labels."""
    match = re.match(r"^sweep\.x:\s*([A-Za-z0-9_]+)\s+needs from and to$", message)
    if match:
        return f"Primary axis: {setting_label(match.group(1))} needs From and To"
    match = re.match(r"^(sweep\.x)(?:\.([A-Za-z0-9_]+))?:\s*(.*)$", message)
    if match:
        rest = match.group(3)
        if match.group(2) in SETTING_LABELS:
            rest = rest.replace(match.group(2), setting_label(match.group(2)))
        return f"Primary axis: {rest}"
    match = re.match(r"^sweep\.group_by\[(\d+)\](?:\.([A-Za-z0-9_]+))?:\s*(.*)$", message)
    if match:
        rest = match.group(3)
        if match.group(2) in SETTING_LABELS:
            rest = rest.replace(match.group(2), setting_label(match.group(2)))
        return f"Group by {int(match.group(1)) + 1}: {rest}"
    match = re.match(r"^(?:sweep\.fixed\.|fixed\.)?([a-z][a-z0-9_]*):\s*(.*)$", message)
    if match and match.group(1) in SETTING_LABELS:
        return f"{setting_label(match.group(1))}: {match.group(2)}"
    match = re.match(r"^free\.([a-z][a-z0-9_]*):\s*(.*)$", message)
    if match:
        return f"{setting_label(match.group(1))}: {match.group(2)}"
    return message
