"""Resolve clock data to DEF instances."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from timing_data import ClockData, ClockDataError, PinKey

from .clock_roles import CellClockRole, native_macro_roles


@dataclass(frozen=True)
class ClockInstances:
    """Clock-tree instances, plus everything that could not be decided.

    ``unmatched_*`` name clock objects the DEF does not contain.
    ``unclassified`` instances sit on a clock object but their macro has no
    Liberty cell, so whether they distribute the clock is unknown; they are
    reported here and are *not* in ``cells``.
    """

    cells: tuple[str, ...]
    unmatched_nets: tuple[str, ...] = ()
    unmatched_pins: tuple[PinKey, ...] = ()
    unclassified: tuple[str, ...] = ()

    def warnings(self) -> list[str]:
        notes: list[str] = []
        if self.unmatched_nets:
            notes.append(
                f"{len(self.unmatched_nets)} clock net(s) are not in the DEF "
                f"(first: {self.unmatched_nets[0]})"
            )
        if self.unmatched_pins:
            instance, pin = self.unmatched_pins[0]
            notes.append(
                f"{len(self.unmatched_pins)} clock pin(s) are not in the DEF "
                f"(first: {instance} {pin})"
            )
        if self.unclassified:
            notes.append(
                f"{len(self.unclassified)} instance(s) on clock objects have no Liberty "
                f"cell and are left unmarked (first: {self.unclassified[0]})"
            )
        return notes


def resolve_clock_instances(
    data: ClockData,
    def_path: Path | str,
    roles: Mapping[str, CellClockRole] | None,
) -> ClockInstances:
    """Map the clock objects in ``data`` onto DEF instances.

    * A clock **instance** is taken as given.
    * A clock **net** marks the instances that drive it, including sequential
      drivers such as divider flip-flops.
    * A clock **pin** marks its instance when it is an output or a
      clock-through input. A sequential endpoint qualifies through its output
      only. For integrated clock gates, the clock input qualifies.

    An instance with several nets or pins is a clock cell when any one of
    them marks it. Nets and pins need ``roles`` (Liberty pin directions).
    """
    from liberty_tools._native import clock_object_instances

    cells = set(data.clock_instances())
    nets = data.clock_nets()
    pins = data.clock_pins()
    if not nets and not pins:
        return ClockInstances(cells=tuple(sorted(cells)))
    if not roles:
        raise ClockDataError(
            f"{data.source}: mapping clock nets/pins to instances needs Liberty pin "
            "directions; supply --lib"
        )
    found, unmatched_nets, unmatched_pins, unclassified = clock_object_instances(
        str(def_path), nets, pins, native_macro_roles(dict(roles))
    )
    if len(unmatched_nets) == len(nets) and len(unmatched_pins) == len(pins):
        raise ClockDataError(
            f"{data.source}: none of its {len(nets) + len(pins)} clock nets/pins exist in "
            f"{def_path}; the source does not describe this design"
        )
    cells.update(found)
    return ClockInstances(
        cells=tuple(sorted(cells)),
        unmatched_nets=tuple(unmatched_nets),
        unmatched_pins=tuple(unmatched_pins),
        unclassified=tuple(unclassified),
    )


__all__ = ["ClockInstances", "resolve_clock_instances"]
