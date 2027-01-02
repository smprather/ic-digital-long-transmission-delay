"""Pure ordering and visibility rules for the Optimize results table columns.

No Qt imports: config loading and `check --update` use the stable ids and
`known_ids` without pulling in the GUI.
"""

from collections.abc import Collection, Sequence

#: Every Optimize table column that can be chosen, in default order. Rank is
#: the frozen overlay column and is never part of the picker.
OPTIMIZE_COLUMN_IDS: tuple[str, ...] = (
    "family", "drive", "layer", "width_factor", "spacing_factor", "shielded",
    "n_stages", "delay_late_s", "ir_drop_pct", "energy_cycle_j", "area_um2",
    "um_per_bit", "tracks_per_bit", "cell_area_per_mm_um2", "route_area_per_mm_um2",
    "objective", "window_s", "delay_base_s", "delay_per_um_s",
    "sigma_early_s", "sigma_late_s", "worst_tran_s",
    "max_tran_ns", "vth",
)

#: Every Sweep table column that can be chosen, in default order. ``#`` is the
#: frozen row-index column and is never part of the picker.
SWEEP_COLUMN_IDS: tuple[str, ...] = (
    "status", "reason",
    "family", "drive", "layer", "length_um", "width_factor", "spacing_factor",
    "shielded", "max_tran_ns", "vth", "sigma", "below_layer", "above_layer",
    "below_density", "above_density", "below_scale", "above_scale",
    "supply_pin_ohms", "vdd_boost_pct", "decap_cell", "decap_count",
    "decap_pin_ohms", "via_cuts", "predriver",
    "n_stages", "delay_late_s", "delay_base_s", "delay_per_um_s", "ir_drop_pct",
    "energy_cycle_j", "area_um2", "um_per_bit", "tracks_per_bit",
    "window_s", "sigma_early_s", "sigma_late_s", "worst_tran_s",
    "delay_worst_s", "delay_rise_s", "delay_fall_s", "delay_early_s",
    "critical_edge", "elmore_delay_s", "worst_tran_stage", "worst_tran_edge",
    "stage_length_um", "cells", "area_per_mm_um2", "route_area_per_mm_um2",
    "energy_rise_j", "energy_fall_j", "power_per_ghz_w", "energy_per_mm_j",
    "ideal_ratio", "leakage_w", "vdd_v", "cell_vdd_min_v", "ir_drop_v",
    "ir_drop_rise_pct", "ir_drop_fall_pct", "ir_drop_stage", "ir_drop_edge",
    "c_raw_total_f", "c_total_f", "c_raw_stage_f", "c_stage_f",
    "c_couple_stage_f", "c_below_stage_f", "c_above_stage_f",
    "c_sub_stage_f", "c_ground_stage_f", "load_stage_f", "r_stage_ohm",
    "via_r_stage_ohm", "r_ohm_per_um", "c_f_per_um", "c_ground_f_per_um",
    "c_couple_f_per_um", "min_space_um", "space_um", "track_pitch_um",
    "polarity_fix", "polarity_alt_delay_s",
)

#: When ``sweep_hidden_columns`` is unconfigured, hide non-swept params and
#: secondary outputs so the initial table stays compact like Optimize.
SWEEP_CORE_METRICS: tuple[str, ...] = (
    "n_stages", "delay_late_s", "delay_base_s", "delay_per_um_s", "ir_drop_pct",
    "energy_cycle_j", "area_um2", "um_per_bit", "tracks_per_bit",
    "window_s", "worst_tran_s",
)


def known_ids(
    ids: Sequence[str], valid: Collection[str]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split `ids` into (kept, unknown), preserving order and deduplicating each."""
    valid_set = set(valid)
    kept: list[str] = []
    unknown: list[str] = []
    seen_kept: set[str] = set()
    seen_unknown: set[str] = set()
    for item in ids:
        if item in valid_set:
            if item not in seen_kept:
                seen_kept.add(item)
                kept.append(item)
        elif item not in seen_unknown:
            seen_unknown.add(item)
            unknown.append(item)
    return tuple(kept), tuple(unknown)


def arrange(
    present: Sequence[str],
    default: Sequence[str],
    order: Sequence[str],
    hidden: Collection[str],
) -> tuple[list[str], set[str]]:
    """The visible order of `present` and the subset of `present` that is hidden.

    Configured `order` entries come first in their given order (unknown or
    absent ids ignored). Any present id missing from `order` goes right after
    its nearest preceding default-order column, or at the front when it has
    none; ids not in `default` are appended in their present order.
    """
    present_list = list(present)
    present_set = set(present_list)
    default_list = list(default)
    default_index = {key: index for index, key in enumerate(default_list)}

    placed = [key for key in dict.fromkeys(order) if key in present_set]
    placed_set = set(placed)

    for key in default_list:
        if key not in present_set or key in placed_set:
            continue
        anchor = next(
            (prior for prior in reversed(default_list[:default_index[key]])
             if prior in present_set),
            None,
        )
        if anchor is not None and anchor in placed:
            placed.insert(placed.index(anchor) + 1, key)
        else:
            placed.insert(0, key)
        placed_set.add(key)

    for key in present_list:
        if key not in placed_set:
            placed.append(key)
            placed_set.add(key)

    hidden_present = {key for key in hidden if key in present_set}
    return placed, hidden_present
