from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

from . import _native
from ._native import InputInfo, get_threads, release_memory, set_threads
from .comparison import (
    ArcKey,
    AxisRoleMismatch,
    CompareEntry,
    Comparison,
    MalformedTable,
    UnitMismatch,
    WaveformMismatch,
    compare,
)


_Extrapolation = Literal["linear", "clamp", "error"]

def _frame_from_ipc(payload: tuple[bytes, int] | None):
    import polars as pl

    if payload is None:
        return pl.DataFrame()
    data, seen = payload
    frame = pl.read_ipc_stream(BytesIO(data))
    for index, name in enumerate(frame.columns):
        if not (seen & (1 << index)):
            frame.replace_column(index, frame[name].cast(pl.Null))
    return frame


@dataclass(frozen=True)
class MinPulseWidth:
    """The minimum clock pulse width of a pin.

    ``high`` and ``low`` are in the library's time unit. ``source`` says which
    convention the value was read from: ``"attribute"`` for the
    ``min_pulse_width_high`` / ``min_pulse_width_low`` pin attributes,
    ``"timing_group"`` for a ``min_pulse_width`` timing arc.

    The two forms measure slightly different things: the attribute form is
    the minimum high/low *phase* width, the timing group form the minimum
    width *per clock transition*.

    Unpacks as ``high, low``.
    """

    high: float | None
    low: float | None
    source: str

    def __iter__(self):
        yield self.high
        yield self.low


class LibertyDocument:
    """A fully parsed Liberty library.

    Returned by :func:`parse_file`. Use :meth:`cell` to fetch a cell,
    :meth:`timing_tables` / :meth:`to_polars` to extract table data, and
    :meth:`write` / :meth:`to_string` to emit the source with any attribute
    edits applied.
    """

    def __init__(self, native: _native.Document):
        self._native = native

    @property
    def digest(self) -> str:
        """BLAKE3 digest of the file bytes as stored on disk."""
        return self._native.digest

    @property
    def library_name(self) -> str:
        """Name of the ``library`` group."""
        return self._native.library_name

    @property
    def voltage_unit(self) -> str | None:
        """The library's ``voltage_unit`` string, or ``None`` when undeclared."""
        return self._native.voltage_unit

    @property
    def current_unit(self) -> str | None:
        """The library's ``current_unit`` string, or ``None`` when undeclared."""
        return self._native.current_unit

    @property
    def time_unit(self) -> str | None:
        """The library's ``time_unit`` string, or ``None`` when undeclared."""
        return self._native.time_unit

    @property
    def capacitive_load_unit(self) -> str | None:
        """Capacitance unit, e.g. ``"ff"`` from ``capacitive_load_unit (1, ff)``."""
        return self._native.capacitive_load_unit

    @property
    def bus_naming_style(self) -> str:
        """The ``bus_naming_style`` format string (e.g. ``"%s[%d]"``).

        Defaults to ``"%s[%d]"`` when the library declares none. `%s` in a
        bus's bit names is replaced by the bus name and `%d` by the bit index.
        """
        return self._native.bus_naming_style

    def templates(self) -> dict[str, list[str | None]]:
        """Lookup-table templates: name -> ``[variable_1, variable_2, variable_3]``."""
        return self._native.templates()

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` library-group simple/complex attributes."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of a library-group attribute, or ``None`` if it is absent.

        The uniform escape hatch for library-level scalars::

            doc.get("default_max_transition")   # -> "0.1"
        """
        return self._native.get(key)

    def operating_conditions(self) -> list[tuple[str, list[tuple[str, str]]]]:
        """``operating_conditions`` groups: ``(name, attributes)``."""
        return self._native.operating_conditions()

    def operating_condition(self, name: str) -> list[tuple[str, str]]:
        """Attributes of one ``operating_conditions`` group.

        Raises ``KeyError`` when the library has no such group.
        """
        return self._native.operating_condition(name)

    @property
    def capacitive_load_multiplier(self) -> float | None:
        """The multiplier of ``capacitive_load_unit (1, ff)`` — the ``1``."""
        return self._native.capacitive_load_multiplier

    @property
    def leakage_power_unit(self) -> str | None:
        """``leakage_power_unit`` (e.g. ``"1pW"``) — the unit of the leakage
        power values in the library."""
        return self._native.leakage_power_unit

    @property
    def default_max_transition(self) -> float | None:
        """``default_max_transition`` in the library time unit."""
        return self._native.default_max_transition

    @property
    def default_fanout_load(self) -> float | None:
        """``default_fanout_load`` (dimensionless)."""
        return self._native.default_fanout_load

    @property
    def nom_voltage(self) -> float | None:
        """``nom_voltage`` of the default operating condition, in the library
        voltage unit."""
        return self._native.nom_voltage

    @property
    def nom_temperature(self) -> float | None:
        """``nom_temperature`` of the default operating condition."""
        return self._native.nom_temperature

    def to_string(self) -> str:
        """The Liberty source text of this document.

        With no pending edits this is the original file, byte for byte. Edits
        made through :meth:`Cell.set_attribute` / :meth:`Pin.set_attribute` /
        :meth:`Bus.set_attribute` / :meth:`Bundle.set_attribute` are
        applied to the affected cell groups; every other byte of the file is
        preserved (comments, spacing and groups this library does not model).

        Raises ``ValueError`` when the document was not parsed from a file, or
        when the source file changed since it was parsed.
        """
        return self._native.to_string()

    def write(self, path: str | Path) -> None:
        """Write the document to ``path`` (see :meth:`to_string`).

        A path ending in ``.gz`` is written gzip-compressed.
        """
        self._native.write(str(path))

    def driver_waveforms(self) -> list[TimingTable]:
        """``normalized_driver_waveform`` tables (input slew × normalized voltage
        → time). ``name`` holds the ``driver_waveform_name``."""
        return [TimingTable(w) for w in self._native.driver_waveforms()]

    def energy_unit_joules(self) -> float | None:
        """SI scale (joules) for ``internal_power`` energy values.

        ``internal_power`` is a Liberty misnomer: the table values are switching
        *energy*, not power. The scale is ``voltage_unit * current_unit *
        time_unit``; for ASAP7 (1V, 1mA, 1ps) that is ``1e-15`` (femtojoules).
        """
        return self._native.energy_unit_joules()

    def cells(self) -> list[str]:
        """Names of all cells in the library, in file order."""
        return self._native.cells()

    def cell(self, name: str) -> Cell:
        """The :class:`Cell` named ``name``. Raises ``KeyError`` if absent."""
        return Cell(self._native.cell(name))

    def bus_types(self) -> list[str]:
        """Names of all ``type`` bus definitions, in file order."""
        return self._native.bus_types()

    def bus_type(self, name: str) -> BusType:
        """The :class:`BusType` named ``name``. Raises ``KeyError`` if absent."""
        return BusType(self._native.bus_type(name))

    def voltage_maps(self) -> list[tuple[str, float]]:
        """``voltage_map`` entries as ``(rail, voltage)`` pairs."""
        return self._native.voltage_maps()

    def voltage_map(self, name: str) -> float | None:
        """Voltage of the ``voltage_map`` rail ``name``, if declared."""
        return self._native.voltage_map(name)

    def wire_loads(self) -> list[str]:
        """Names of the library ``wire_load`` groups."""
        return self._native.wire_loads()

    def wire_load(self, name: str) -> WireLoad:
        return WireLoad(self._native.wire_load(name))

    def wire_load_selections(self) -> list[str]:
        return self._native.wire_load_selections()

    def wire_load_selection(self, name: str) -> WireLoadSelection:
        return WireLoadSelection(self._native.wire_load_selection(name))

    def wire_load_tables(self) -> list[str]:
        return self._native.wire_load_tables()

    def wire_load_table(self, name: str) -> WireLoadTable:
        return WireLoadTable(self._native.wire_load_table(name))

    def input_voltages(self) -> list[str]:
        return self._native.input_voltages()

    def input_voltage(self, name: str) -> VoltageGroup:
        return VoltageGroup(self._native.input_voltage(name))

    def output_voltages(self) -> list[str]:
        return self._native.output_voltages()

    def output_voltage(self, name: str) -> VoltageGroup:
        return VoltageGroup(self._native.output_voltage(name))

    def power_supply(self) -> PowerSupply | None:
        native = self._native.power_supply()
        return PowerSupply(native) if native is not None else None

    def scaled_cells(self) -> list[tuple[str, str]]:
        """``(operating_condition, cell name)`` for every scaled cell."""
        return self._native.scaled_cells()

    def scaled_cell(self, name: str, operating_condition: str) -> Cell:
        """A scaled cell by name and operating condition."""
        return Cell(self._native.scaled_cell(name, operating_condition))

    def timing_tables(self, **filters: Any) -> list[dict[str, Any]]:
        """Flattened timing-table rows (one dict per table point).

        Accepts the same keyword filters as :meth:`to_polars`: ``cell``,
        ``pin``, ``related_pin``, ``timing_type``, ``when`` and ``table``.
        """
        return self._native.timing_tables(**filters)

    def internal_power_tables(self, **filters: Any) -> list[dict[str, Any]]:
        """Flattened ``internal_power`` (rise_power/fall_power) table rows.

        Values are switching energy in library units; multiply by
        :meth:`energy_unit_joules` for joules. Non-propagating energy on input
        pins (input switches, no output switch) appears here too, typically as
        groups with no ``related_pin`` and a 1-D table over input transition.
        """
        return self._native.internal_power_tables(**filters)

    def to_polars(self, kind: str = "timing", **filters: Any):
        """Timing or internal-power table rows as a Polars ``DataFrame``.

        ``kind="timing"`` (the default) accepts the filters for
        :meth:`timing_tables`. ``kind="power"`` accepts the filters for
        :meth:`internal_power_tables`.
        """
        if kind == "timing":
            export, row_method = self._native._timing_ipc, "timing_tables"
        elif kind == "power":
            export, row_method = self._native._power_ipc, "internal_power_tables"
        else:
            raise ValueError("kind must be 'timing' or 'power'")
        try:
            payload = export(**filters)
        except TypeError as err:
            prefix = f"Document.{export.__name__}()"
            message = str(err)
            if message.startswith(prefix):
                raise TypeError(f"Document.{row_method}(){message[len(prefix):]}") from None
            raise
        return _frame_from_ipc(payload)


class BooleanExpression:
    """A parsed Liberty boolean expression.

    ``str(expr)`` is a minimized sum-of-products (compact, human-readable).
    ``==`` and ``hash`` compare the canonical sum-of-minterms over the support,
    so two expressions are equal exactly when they are logically equivalent
    (``BooleanExpression("A | B") == BooleanExpression("B | A")``,
    ``BooleanExpression("A & (B | !B)") == BooleanExpression("A")``).

    Construct one directly from any Liberty boolean string —
    ``BooleanExpression("CLK * D * !QN")`` — or obtain it from a parsed field via
    the ``*_expr`` accessors (``pin.function_expr()``, ``arc.when_expr()``, …).
    """

    def __init__(self, source: str | _native.BooleanExpression):
        if isinstance(source, str):
            self._native = _native.BooleanExpression(source)
        else:
            self._native = source

    @property
    def source(self) -> str:
        """The original (verbatim) expression text."""
        return self._native.source

    @property
    def raw(self) -> str:
        """Alias of :attr:`source`."""
        return self._native.raw

    @property
    def variables(self) -> list[str]:
        """Support variables (those the function depends on), sorted."""
        return self._native.variables

    def minterms(self) -> list[str]:
        """Canonical product terms (sum-of-minterms over the support)."""
        return self._native.minterms()

    def canonical(self) -> str:
        """The canonical sum-of-minterms string that backs equality/hashing."""
        return self._native.canonical()

    def minimized(self) -> str:
        """The minimized sum-of-products string (same as ``str(self)``)."""
        return self._native.minimized()

    def eval(self, mapping: dict[str, bool] | None = None, **kwargs: bool) -> bool:
        """Evaluate under a ``{var: bool}`` mapping and/or keyword args; unset
        variables default to false, unknown variables are ignored."""
        return self._native.eval(mapping, **kwargs)

    def implies(self, other: BooleanExpression) -> bool:
        """True if ``self`` logically implies ``other``."""
        return self._native.implies(other._native)

    def __str__(self) -> str:
        return self._native.__str__()

    def __repr__(self) -> str:
        return self._native.__repr__()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, BooleanExpression):
            return NotImplemented
        return self._native == other._native

    def __hash__(self) -> int:
        return hash(self._native)


def _wrap_expr(native: _native.BooleanExpression | None) -> BooleanExpression | None:
    """Wrap an optional native ``BooleanExpression`` (None stays None)."""
    return BooleanExpression(native) if native is not None else None


def _axis_role_matches(role: str, keyword: str) -> bool:
    """Do two axis variable names mean the same physical quantity?

    Accepts the exact template variable name, its synonyms
    (``output_capacitance`` / ``total_output_net_capacitance``) and the usual
    shorthands (``load``, ``transition``, ``slew``, …).
    """
    return _native.axis_role_matches(role, keyword)


def _constraint_limit(arc: TimingArc, table_name: str) -> float | None:
    """Tightest limit of a constraint table (the largest value it holds)."""
    if table_name not in arc.tables():
        return None
    values = arc.table(table_name).values
    return max(values) if values else None


class Cell:
    """A cell in a Liberty library.

    Fetched by name from :meth:`LibertyDocument.cell`. Exposes the cell's
    pins, buses, bundles, power/ground pins, and sequential groups.
    """

    def __init__(self, native: _native.Cell):
        self._native = native

    @property
    def name(self) -> str:
        """Cell name."""
        return self._native.name

    @property
    def area(self) -> float | None:
        """Cell ``area`` in library area units, or ``None`` when undeclared."""
        return self._native.area

    def pins(self) -> list[str]:
        """Names of the cell's top-level pins, in file order."""
        return self._native.pins()

    def pin(self, name: str) -> Pin:
        """The :class:`Pin` named ``name``. Raises ``KeyError`` if absent."""
        return Pin(self._native.pin(name))

    def buses(self) -> list[str]:
        """Names of the cell's buses, in file order."""
        return self._native.buses()

    def bus(self, name: str) -> Bus:
        """The :class:`Bus` named ``name``. Raises ``KeyError`` if absent."""
        return Bus(self._native.bus(name))

    def bundles(self) -> list[str]:
        """Names of the cell's bundles, in file order."""
        return self._native.bundles()

    def bundle(self, name: str) -> Bundle:
        """The :class:`Bundle` named ``name``. Raises ``KeyError`` if absent."""
        return Bundle(self._native.bundle(name))

    def bus_types(self) -> list[str]:
        """Names of this cell's own ``type`` bus definitions, in file order."""
        return self._native.bus_types()

    def bus_type(self, name: str) -> BusType:
        """This cell's ``type`` definition ``name``. Raises ``KeyError`` if absent."""
        return BusType(self._native.bus_type(name))

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` cell-level simple/complex attributes."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of a cell attribute, or ``None`` if it is absent.

        The uniform escape hatch for cell-level scalars::

            cell.get("cell_leakage_power")   # -> "250.0"
        """
        return self._native.get(key)

    def set_attribute(self, key: str, value: str | float | int) -> None:
        """Set (or add) a cell attribute.

        The change is recorded on the owning document and applied by
        :meth:`LibertyDocument.write` / :meth:`LibertyDocument.to_string`; the
        rest of the file is preserved byte for byte::

            doc.cell("mycell").set_attribute("area", "59.8752")

        Setting ``area`` also updates :attr:`area`.
        """
        self._native.set_attribute(key, value)

    def set_area(self, value: float) -> None:
        """Set the cell ``area`` (the physical cell area, in library area units)."""
        self._native.set_area(value)

    @property
    def cell_leakage_power(self) -> float | None:
        """``cell_leakage_power`` in the library power unit.

        The power unit is the one the library declares as
        ``leakage_power_unit``; when the library declares no leakage unit it
        is voltage × current.
        """
        return self._native.cell_leakage_power

    @property
    def cell_leakage_power_watts(self) -> float | None:
        """``cell_leakage_power`` in watts."""
        return self._native.cell_leakage_power_watts

    @property
    def cell_footprint(self) -> str | None:
        """``cell_footprint`` (the cell's footprint name), if declared."""
        return self._native.cell_footprint

    @property
    def dont_touch(self) -> str | None:
        """``dont_touch`` as written in the file (``"true"`` / ``"false"``)."""
        return self._native.dont_touch

    @property
    def dont_use(self) -> str | None:
        """``dont_use`` as written in the file (``"true"`` / ``"false"``)."""
        return self._native.dont_use

    def dynamic_currents(self) -> list[DynamicCurrent]:
        """CCS power (``dynamic_current``) groups."""
        return [DynamicCurrent(dc) for dc in self._native.dynamic_currents()]

    def ff(self) -> Ff | None:
        """The first flip-flop (``ff`` / ``ff_bank``) group, if present."""
        native = self._native.ff()
        return Ff(native) if native is not None else None

    def latch(self) -> Latch | None:
        """The first latch (``latch`` / ``latch_bank``) group, if present."""
        native = self._native.latch()
        return Latch(native) if native is not None else None

    def ffs(self) -> list[Ff]:
        """Every ``ff``/``ff_bank`` group of the cell, in file order."""
        return [Ff(ff) for ff in self._native.ffs()]

    def latches(self) -> list[Latch]:
        """Every ``latch``/``latch_bank`` group of the cell, in file order."""
        return [Latch(latch) for latch in self._native.latches()]

    def memory(self) -> Memory | None:
        """The cell's ``memory`` group, if present."""
        native = self._native.memory()
        return Memory(native) if native is not None else None

    def statetable(self) -> StateTable | None:
        """The cell's ``statetable`` group, if present."""
        native = self._native.statetable()
        return StateTable(native) if native is not None else None

    def test_cell(self) -> TestCell | None:
        """The cell's ``test_cell`` group, if present."""
        native = self._native.test_cell()
        return TestCell(native) if native is not None else None

    def mode_definitions(self) -> list[ModeDefinition]:
        """The cell's ``mode_definition`` groups, in file order."""
        return [
            ModeDefinition(definition)
            for definition in self._native.mode_definitions()
        ]

    def mode_definition(self, name: str) -> ModeDefinition:
        """The cell's ``mode_definition`` named ``name``."""
        return ModeDefinition(self._native.mode_definition(name))

    def leakage_powers(self) -> list[LeakagePower]:
        """``leakage_power`` groups (state-dependent / default static leakage)."""
        return [LeakagePower(lp) for lp in self._native.leakage_powers()]

    def pg_pins(self) -> list[PgPin]:
        """``pg_pin`` groups (power/ground rails)."""
        return [PgPin(pg) for pg in self._native.pg_pins()]


class Pin:
    """A pin (or bus/bundle member) of a :class:`Cell`.

    Directions and boolean attributes are returned as written in the file;
    the ``*_expr`` accessors return them parsed as
    :class:`BooleanExpression`.
    """

    def __init__(self, native: _native.Pin):
        self._native = native

    @property
    def name(self) -> str:
        """Pin name."""
        return self._native.name

    @property
    def direction(self) -> str | None:
        """``direction`` as written (``"input"``, ``"output"``, …), if declared."""
        return self._native.direction

    @property
    def function(self) -> str | None:
        """``function`` expression text, if declared."""
        return self._native.function

    @property
    def three_state(self) -> str | None:
        """``three_state`` expression text, if declared."""
        return self._native.three_state

    @property
    def power_down_function(self) -> str | None:
        """``power_down_function`` expression text, if declared."""
        return self._native.power_down_function

    def function_expr(self) -> BooleanExpression | None:
        """The ``function`` as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.function_expr())

    def three_state_expr(self) -> BooleanExpression | None:
        """The ``three_state`` condition as a :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.three_state_expr())

    def power_down_function_expr(self) -> BooleanExpression | None:
        """The ``power_down_function`` as a :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.power_down_function_expr())

    def timing_arcs(
        self,
        *,
        related_pin: str | None = None,
        timing_type: str | None = None,
        when: str | None = None,
    ) -> list[TimingArc]:
        """Timing arcs that start or end at this pin.

        Optional keyword filters: ``related_pin``, ``timing_type`` and
        ``when``. ``when`` uses implication matching, so ``when="A"`` also
        matches an arc whose condition is ``"A & B"``.
        """
        return [
            TimingArc(arc)
            for arc in self._native.timing_arcs(
                related_pin=related_pin,
                timing_type=timing_type,
                when=when,
            )
        ]

    def internal_power(
        self,
        *,
        related_pin: str | None = None,
        related_pg_pin: str | None = None,
        when: str | None = None,
    ) -> list[InternalPower]:
        """``internal_power`` groups for this pin.

        Optional keyword filters: ``related_pin``, ``related_pg_pin`` and
        ``when``.
        """
        return [
            InternalPower(group)
            for group in self._native.internal_power(
                related_pin=related_pin,
                related_pg_pin=related_pg_pin,
                when=when,
            )
        ]

    def ccsn_stages(self) -> list[CcsnStage]:
        """CCSN stages declared directly on this pin, in file order."""
        return [CcsnStage(stage) for stage in self._native.ccsn_stages()]

    def receiver_capacitances(self) -> list[TimingTable]:
        """Tables nested in a pin-level ``receiver_capacitance`` group."""
        return [
            TimingTable(table) for table in self._native.receiver_capacitances()
        ]

    def memory_read(self) -> MemoryPort | None:
        """The pin's ``memory_read`` port group, if present."""
        native = self._native.memory_read()
        return MemoryPort(native) if native is not None else None

    def memory_write(self) -> MemoryPort | None:
        """The pin's ``memory_write`` port group, if present."""
        native = self._native.memory_write()
        return MemoryPort(native) if native is not None else None

    def electromigrations(self) -> list[Electromigration]:
        """``electromigration`` groups declared on this pin."""
        return [
            Electromigration(group) for group in self._native.electromigrations()
        ]

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` pin-level simple/complex attributes."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of a pin attribute, or ``None`` if it is absent.

        The uniform escape hatch for pin-level scalars::

            pin.get("capacitance")   # -> "0.0044679"
        """
        return self._native.get(key)

    def set_attribute(self, key: str, value: str | float | int) -> None:
        """Set (or add) a pin attribute.

        The change is recorded on the owning document and applied by
        :meth:`LibertyDocument.write` / :meth:`LibertyDocument.to_string`::

            doc.cell("mycell").pin("A").set_attribute("capacitance", 0.0044)
        """
        self._native.set_attribute(key, value)

    @property
    def capacitance(self) -> float | None:
        """``capacitance`` in the library capacitive-load unit."""
        return self._native.capacitance

    @property
    def capacitance_farads(self) -> float | None:
        """``capacitance`` in farads."""
        return self._native.capacitance_farads

    @property
    def rise_capacitance(self) -> float | None:
        """``rise_capacitance`` in the library capacitive-load unit."""
        return self._native.rise_capacitance

    @property
    def rise_capacitance_farads(self) -> float | None:
        """``rise_capacitance`` in farads."""
        return self._native.rise_capacitance_farads

    @property
    def fall_capacitance(self) -> float | None:
        """``fall_capacitance`` in the library capacitive-load unit."""
        return self._native.fall_capacitance

    @property
    def fall_capacitance_farads(self) -> float | None:
        """``fall_capacitance`` in farads."""
        return self._native.fall_capacitance_farads

    @property
    def max_capacitance(self) -> float | None:
        """``max_capacitance`` in the library capacitive-load unit."""
        return self._native.max_capacitance

    @property
    def max_capacitance_farads(self) -> float | None:
        """``max_capacitance`` in farads."""
        return self._native.max_capacitance_farads

    @property
    def min_capacitance(self) -> float | None:
        """``min_capacitance`` in the library capacitive-load unit."""
        return self._native.min_capacitance

    @property
    def min_capacitance_farads(self) -> float | None:
        """``min_capacitance`` in farads."""
        return self._native.min_capacitance_farads

    @property
    def max_transition(self) -> float | None:
        """``max_transition`` in the library time unit."""
        return self._native.max_transition

    @property
    def max_transition_seconds(self) -> float | None:
        """``max_transition`` in seconds."""
        return self._native.max_transition_seconds

    @property
    def min_pulse_width_high(self) -> float | None:
        """``min_pulse_width_high`` in the library time unit.

        This is the *pin attribute* form of the minimum clock pulse width; see
        :meth:`min_pulse_width` for the normalized accessor.
        """
        return self._native.min_pulse_width_high

    @property
    def min_pulse_width_high_seconds(self) -> float | None:
        """``min_pulse_width_high`` in seconds."""
        return self._native.min_pulse_width_high_seconds

    @property
    def min_pulse_width_low(self) -> float | None:
        """``min_pulse_width_low`` in the library time unit.

        This is the *pin attribute* form of the minimum clock pulse width; see
        :meth:`min_pulse_width` for the normalized accessor.
        """
        return self._native.min_pulse_width_low

    @property
    def min_pulse_width_low_seconds(self) -> float | None:
        """``min_pulse_width_low`` in seconds."""
        return self._native.min_pulse_width_low_seconds

    def min_pulse_width(self) -> MinPulseWidth | None:
        """The minimum clock pulse width, from whichever form the file uses.

        Two conventions exist and a file may use either:

        - the *attribute* form — ``min_pulse_width_high`` / ``min_pulse_width_low``
          pin attributes, one number each;
        - the *timing group* form — a ``min_pulse_width`` timing arc on the
          clock pin itself, whose ``rise_constraint`` / ``fall_constraint``
          tables hold the limit per clock transition.

        The attribute form wins when both are present. For the timing group
        form the reported number is the largest value of the constraint table
        (the tightest limit over the tabulated clock transitions).

        Returns ``None`` when the file expresses the limit in neither form.
        The result unpacks as ``high, low`` and carries the form it was read
        from in :attr:`MinPulseWidth.source`.
        """
        high = self.min_pulse_width_high
        low = self.min_pulse_width_low
        if high is not None or low is not None:
            return MinPulseWidth(high, low, "attribute")
        for arc in self.timing_arcs(timing_type="min_pulse_width"):
            high = _constraint_limit(arc, "rise_constraint")
            low = _constraint_limit(arc, "fall_constraint")
            if high is not None or low is not None:
                return MinPulseWidth(high, low, "timing_group")
        return None


class Bus:
    """A bus defined on a :class:`Cell` (a ``bus`` group)."""

    def __init__(self, native: _native.Bus):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def direction(self) -> str | None:
        return self._native.direction

    @property
    def function(self) -> str | None:
        return self._native.function

    def function_expr(self) -> BooleanExpression | None:
        """The bus ``function`` as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.function_expr())

    @property
    def three_state(self) -> str | None:
        """``three_state`` expression text, if declared on the bus."""
        return self._native.three_state

    def three_state_expr(self) -> BooleanExpression | None:
        """The bus ``three_state`` as a parsed :class:`BooleanExpression`."""
        return _wrap_expr(self._native.three_state_expr())

    @property
    def power_down_function(self) -> str | None:
        """``power_down_function`` expression text, if declared on the bus."""
        return self._native.power_down_function

    def power_down_function_expr(self) -> BooleanExpression | None:
        """The bus ``power_down_function`` as a parsed :class:`BooleanExpression`."""
        return _wrap_expr(self._native.power_down_function_expr())

    @property
    def bus_type(self) -> str | None:
        return self._native.bus_type

    def bit_names(self) -> list[str]:
        """Bit names resolved from ``bus_type`` via the library's
        ``bus_naming_style``; empty when no type resolves."""
        return self._native.bit_names()

    def pins(self) -> list[str]:
        return self._native.pins()

    def pin(self, name: str) -> Pin:
        """The bus pin ``name``. An exact name wins; otherwise ``D[3]`` also
        matches a slice pin ``D[7:0]`` whose range contains 3."""
        return Pin(self._native.pin(name))

    def timing_arcs(
        self,
        *,
        related_pin: str | None = None,
        timing_type: str | None = None,
        when: str | None = None,
    ) -> list[TimingArc]:
        return [
            TimingArc(arc)
            for arc in self._native.timing_arcs(
                related_pin=related_pin,
                timing_type=timing_type,
                when=when,
            )
        ]

    def internal_power(
        self,
        *,
        related_pin: str | None = None,
        related_pg_pin: str | None = None,
        when: str | None = None,
    ) -> list[InternalPower]:
        """``internal_power`` groups declared on the bus itself."""
        return [
            InternalPower(group)
            for group in self._native.internal_power(
                related_pin=related_pin,
                related_pg_pin=related_pg_pin,
                when=when,
            )
        ]

    def memory_read(self) -> MemoryPort | None:
        """The bus's own ``memory_read`` port group, if present."""
        native = self._native.memory_read()
        return MemoryPort(native) if native is not None else None

    def memory_write(self) -> MemoryPort | None:
        """The bus's own ``memory_write`` port group, if present."""
        native = self._native.memory_write()
        return MemoryPort(native) if native is not None else None

    def electromigrations(self) -> list[Electromigration]:
        """``electromigration`` groups declared on this bus itself."""
        return [
            Electromigration(group) for group in self._native.electromigrations()
        ]

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` bus-level simple/complex attributes."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of a bus attribute, or ``None`` if it is absent."""
        return self._native.get(key)

    def set_attribute(self, key: str, value: str | float | int) -> None:
        """Set (or add) a bus attribute, patched inside the ``bus`` group
        by :meth:`LibertyDocument.write` / :meth:`LibertyDocument.to_string`."""
        self._native.set_attribute(key, value)

    @property
    def capacitance(self) -> float | None:
        """``capacitance`` in the library capacitive-load unit."""
        return self._native.capacitance

    @property
    def capacitance_farads(self) -> float | None:
        """``capacitance`` in farads."""
        return self._native.capacitance_farads

    @property
    def rise_capacitance(self) -> float | None:
        """``rise_capacitance`` in the library capacitive-load unit."""
        return self._native.rise_capacitance

    @property
    def rise_capacitance_farads(self) -> float | None:
        """``rise_capacitance`` in farads."""
        return self._native.rise_capacitance_farads

    @property
    def fall_capacitance(self) -> float | None:
        """``fall_capacitance`` in the library capacitive-load unit."""
        return self._native.fall_capacitance

    @property
    def fall_capacitance_farads(self) -> float | None:
        """``fall_capacitance`` in farads."""
        return self._native.fall_capacitance_farads

    @property
    def max_transition(self) -> float | None:
        """``max_transition`` in the library time unit."""
        return self._native.max_transition

    @property
    def max_transition_seconds(self) -> float | None:
        """``max_transition`` in seconds."""
        return self._native.max_transition_seconds

    @property
    def max_capacitance(self) -> float | None:
        """``max_capacitance`` in the library capacitive-load unit."""
        return self._native.max_capacitance

    @property
    def max_capacitance_farads(self) -> float | None:
        """``max_capacitance`` in farads."""
        return self._native.max_capacitance_farads

    @property
    def min_capacitance(self) -> float | None:
        """``min_capacitance`` in the library capacitive-load unit."""
        return self._native.min_capacitance

    @property
    def min_capacitance_farads(self) -> float | None:
        """``min_capacitance`` in farads."""
        return self._native.min_capacitance_farads


class Bundle:
    """A bundle of pins on a :class:`Cell` (a ``bundle`` group)."""

    def __init__(self, native: _native.Bundle):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def direction(self) -> str | None:
        return self._native.direction

    @property
    def function(self) -> str | None:
        return self._native.function

    def function_expr(self) -> BooleanExpression | None:
        """The bundle ``function`` as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.function_expr())

    @property
    def three_state(self) -> str | None:
        """``three_state`` expression text, if declared on the bundle."""
        return self._native.three_state

    def three_state_expr(self) -> BooleanExpression | None:
        """The bundle ``three_state`` as a parsed :class:`BooleanExpression`."""
        return _wrap_expr(self._native.three_state_expr())

    @property
    def power_down_function(self) -> str | None:
        """``power_down_function`` expression text, if declared on the bundle."""
        return self._native.power_down_function

    def power_down_function_expr(self) -> BooleanExpression | None:
        """The bundle ``power_down_function`` as a parsed :class:`BooleanExpression`."""
        return _wrap_expr(self._native.power_down_function_expr())

    @property
    def members(self) -> list[str]:
        return self._native.members

    def pins(self) -> list[str]:
        return self._native.pins()

    def pin(self, name: str) -> Pin:
        """The bundle pin ``name``. An exact name wins; otherwise ``D[3]`` also
        matches a slice pin ``D[7:0]`` whose range contains 3."""
        return Pin(self._native.pin(name))

    def timing_arcs(
        self,
        *,
        related_pin: str | None = None,
        timing_type: str | None = None,
        when: str | None = None,
    ) -> list[TimingArc]:
        return [
            TimingArc(arc)
            for arc in self._native.timing_arcs(
                related_pin=related_pin,
                timing_type=timing_type,
                when=when,
            )
        ]

    def internal_power(
        self,
        *,
        related_pin: str | None = None,
        related_pg_pin: str | None = None,
        when: str | None = None,
    ) -> list[InternalPower]:
        """``internal_power`` groups declared on the bundle itself."""
        return [
            InternalPower(group)
            for group in self._native.internal_power(
                related_pin=related_pin,
                related_pg_pin=related_pg_pin,
                when=when,
            )
        ]

    def memory_read(self) -> MemoryPort | None:
        """The bundle's own ``memory_read`` port group, if present."""
        native = self._native.memory_read()
        return MemoryPort(native) if native is not None else None

    def memory_write(self) -> MemoryPort | None:
        """The bundle's own ``memory_write`` port group, if present."""
        native = self._native.memory_write()
        return MemoryPort(native) if native is not None else None

    def electromigrations(self) -> list[Electromigration]:
        """``electromigration`` groups declared on this bundle itself."""
        return [
            Electromigration(group) for group in self._native.electromigrations()
        ]

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` bundle-level simple/complex attributes."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of a bundle attribute, or ``None`` if it is absent."""
        return self._native.get(key)

    def set_attribute(self, key: str, value: str | float | int) -> None:
        """Set (or add) a bundle attribute, patched inside the ``bundle``
        group by :meth:`LibertyDocument.write` / :meth:`LibertyDocument.to_string`."""
        self._native.set_attribute(key, value)

    @property
    def capacitance(self) -> float | None:
        """``capacitance`` in the library capacitive-load unit."""
        return self._native.capacitance

    @property
    def capacitance_farads(self) -> float | None:
        """``capacitance`` in farads."""
        return self._native.capacitance_farads

    @property
    def rise_capacitance(self) -> float | None:
        """``rise_capacitance`` in the library capacitive-load unit."""
        return self._native.rise_capacitance

    @property
    def rise_capacitance_farads(self) -> float | None:
        """``rise_capacitance`` in farads."""
        return self._native.rise_capacitance_farads

    @property
    def fall_capacitance(self) -> float | None:
        """``fall_capacitance`` in the library capacitive-load unit."""
        return self._native.fall_capacitance

    @property
    def fall_capacitance_farads(self) -> float | None:
        """``fall_capacitance`` in farads."""
        return self._native.fall_capacitance_farads

    @property
    def max_transition(self) -> float | None:
        """``max_transition`` in the library time unit."""
        return self._native.max_transition

    @property
    def max_transition_seconds(self) -> float | None:
        """``max_transition`` in seconds."""
        return self._native.max_transition_seconds

    @property
    def max_capacitance(self) -> float | None:
        """``max_capacitance`` in the library capacitive-load unit."""
        return self._native.max_capacitance

    @property
    def max_capacitance_farads(self) -> float | None:
        """``max_capacitance`` in farads."""
        return self._native.max_capacitance_farads

    @property
    def min_capacitance(self) -> float | None:
        """``min_capacitance`` in the library capacitive-load unit."""
        return self._native.min_capacitance

    @property
    def min_capacitance_farads(self) -> float | None:
        """``min_capacitance`` in farads."""
        return self._native.min_capacitance_farads


class BusType:
    """A Liberty ``type`` bus definition (library-level or cell-local)."""

    def __init__(self, native: _native.BusType):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def base_type(self) -> str | None:
        """The ``base_type`` attribute (``"array"``, ``"group"``, …)."""
        return self._native.base_type

    @property
    def data_type(self) -> str | None:
        """The ``data_type`` attribute (``"bit"``, …)."""
        return self._native.data_type

    @property
    def bit_width(self) -> int | None:
        """The ``bit_width`` attribute, if declared."""
        return self._native.bit_width

    @property
    def bit_from(self) -> int | None:
        """The ``bit_from`` attribute, if declared."""
        return self._native.bit_from

    @property
    def bit_to(self) -> int | None:
        """The ``bit_to`` attribute, if declared."""
        return self._native.bit_to

    @property
    def downto(self) -> bool | None:
        """The ``downto`` attribute as a boolean, if declared."""
        return self._native.downto

    def bit_names(
        self, bus_name: str, bus_naming_style: str = "%s[%d]"
    ) -> list[str]:
        """Bit names for a bus called ``bus_name`` of this type.

        Indices come from ``bit_from``..``bit_to`` when both are declared,
        else from ``bit_width`` (counting down from the top when ``downto``
        is true). Each is formatted with ``bus_naming_style``: ``%s`` is the
        bus name and ``%d`` the decimal index.
        """
        return self._native.bit_names(bus_name, bus_naming_style)

    def attributes(self) -> dict[str, str]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class TimingArc:
    """A timing arc between two pins.

    Exposes the arc's scalar attributes plus its timing tables
    (``cell_rise``, ``cell_fall``, constraints, …). CCS noise stages are
    available through :meth:`ccsn_stages`, and LVF ``ocv_sigma_*`` spread
    tables through :meth:`sigma_tables`.
    """

    def __init__(self, native: _native.TimingArc):
        self._native = native

    @property
    def related_pin(self) -> str | None:
        return self._native.related_pin

    @property
    def timing_type(self) -> str | None:
        return self._native.timing_type

    @property
    def when(self) -> str | None:
        return self._native.when

    @property
    def sdf_cond(self) -> str | None:
        return self._native.sdf_cond

    @property
    def timing_sense(self) -> str | None:
        return self._native.timing_sense

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` simple/complex timing attributes."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of a timing attribute, or ``None`` if it is absent."""
        return self._native.get(key)

    @property
    def related_bus_pins(self) -> str | None:
        """``related_bus_pins``, if declared on the timing group."""
        return self._native.related_bus_pins

    @property
    def mode(self) -> str | None:
        """``mode``, if declared on the timing group."""
        return self._native.mode

    @property
    def equal_or_opposite_output(self) -> str | None:
        """``equal_or_opposite_output``, if declared on the timing group."""
        return self._native.equal_or_opposite_output

    def when_expr(self) -> BooleanExpression | None:
        """The ``when`` condition as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.when_expr())

    def sdf_cond_expr(self) -> BooleanExpression | None:
        """The ``sdf_cond`` as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.sdf_cond_expr())

    def tables(self) -> list[str]:
        return self._native.tables()

    def table(self, name: str) -> TimingTable:
        return TimingTable(self._native.table(name))

    def sigma_tables(self) -> list[TimingTable]:
        """LVF ``ocv_sigma_*`` tables of this arc, in file order.

        Each table carries :attr:`TimingTable.sigma_type` (``"early"``,
        ``"late"`` or ``"early_and_late"``). Sigma tables are kept out of
        :meth:`tables` so nominal lookups and exports are unchanged.
        """
        return [TimingTable(table) for table in self._native.sigma_tables()]

    def sigma_table(
        self, name: str, sigma_type: str | None = None
    ) -> TimingTable:
        """One LVF sigma table by name, optionally narrowed by ``sigma_type``.

        Early and late groups share a name, so an ambiguous lookup raises
        ``ValueError`` instead of returning an arbitrary group. Unknown names
        raise ``KeyError``.
        """
        return TimingTable(self._native.sigma_table(name, sigma_type))

    def ccsn_stages(self) -> list[CcsnStage]:
        return [CcsnStage(stage) for stage in self._native.ccsn_stages()]


class CcsnStage:
    """One CCS-noise stage (``ccsn_first_stage`` / ``ccsn_last_stage``)."""

    def __init__(self, native: _native.CcsnStage):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def is_inverting(self) -> str | None:
        return self._native.is_inverting

    @property
    def is_needed(self) -> str | None:
        return self._native.is_needed

    @property
    def is_pass_gate(self) -> str | None:
        return self._native.is_pass_gate

    @property
    def stage_type(self) -> str | None:
        return self._native.stage_type

    @property
    def miller_cap_rise(self) -> float | None:
        return self._native.miller_cap_rise

    @property
    def miller_cap_fall(self) -> float | None:
        return self._native.miller_cap_fall

    @property
    def when(self) -> str | None:
        return self._native.when

    @property
    def mode(self) -> str | None:
        return self._native.mode

    def dc_current(self) -> TimingTable | None:
        native = self._native.dc_current()
        return TimingTable(native) if native is not None else None

    def output_voltage_rise(self) -> list[TimingTable]:
        return [TimingTable(table) for table in self._native.output_voltage_rise()]

    def output_voltage_fall(self) -> list[TimingTable]:
        return [TimingTable(table) for table in self._native.output_voltage_fall()]


class InternalPower:
    """An ``internal_power`` group (switching energy, not power)."""

    def __init__(self, native: _native.InternalPower):
        self._native = native

    @property
    def related_pin(self) -> str | None:
        return self._native.related_pin

    @property
    def related_pg_pin(self) -> str | None:
        return self._native.related_pg_pin

    @property
    def when(self) -> str | None:
        return self._native.when

    def when_expr(self) -> BooleanExpression | None:
        """The ``when`` condition as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.when_expr())

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` simple/complex internal-power attributes."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of an internal-power attribute, or ``None`` if absent."""
        return self._native.get(key)

    @property
    def related_bus_pins(self) -> str | None:
        """``related_bus_pins``, if declared on the group."""
        return self._native.related_bus_pins

    @property
    def mode(self) -> str | None:
        """``mode``, if declared on the group."""
        return self._native.mode

    @property
    def equal_or_opposite_output(self) -> str | None:
        """``equal_or_opposite_output``, if declared on the group."""
        return self._native.equal_or_opposite_output

    def tables(self) -> list[str]:
        return self._native.tables()

    def _table_shapes(self) -> list[tuple[str, int, bool]]:
        return self._native._table_shapes()

    def table(self, name: str) -> TimingTable:
        return TimingTable(self._native.table(name))

    def sigma_tables(self) -> list[TimingTable]:
        """LVF sigma/moment power tables of this group, in source order.

        Each table carries :attr:`TimingTable.sigma_type` (``"early"``,
        ``"late"`` or ``"early_and_late"``). Sigma tables are kept out of
        :meth:`tables` so nominal lookups and exports are unchanged.
        """
        return [TimingTable(table) for table in self._native.sigma_tables()]

    def sigma_table(
        self, name: str, sigma_type: str | None = None
    ) -> TimingTable:
        """One LVF sigma/moment power table by name.

        Early and late groups share a name, so an ambiguous lookup raises
        ``ValueError`` instead of returning an arbitrary group; pass
        ``sigma_type="early"`` or ``"late"`` to select one side. A table
        with no declared ``sigma_type`` counts as ``"early_and_late"``.
        Unknown names raise ``KeyError``.
        """
        return TimingTable(self._native.sigma_table(name, sigma_type))


class DynamicCurrent:
    """A ``dynamic_current`` group (CCS power: per-condition PG current waves)."""

    def __init__(self, native: _native.DynamicCurrent):
        self._native = native

    @property
    def related_inputs(self) -> str | None:
        return self._native.related_inputs

    @property
    def related_outputs(self) -> str | None:
        return self._native.related_outputs

    @property
    def when(self) -> str | None:
        return self._native.when

    def when_expr(self) -> BooleanExpression | None:
        """The ``when`` condition as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.when_expr())

    def switching_groups(self) -> list[SwitchingGroup]:
        return [SwitchingGroup(sg) for sg in self._native.switching_groups()]


class SwitchingGroup:
    """A CCS switching group inside ``dynamic_current``."""

    def __init__(self, native: _native.SwitchingGroup):
        self._native = native

    @property
    def input_switching_condition(self) -> str | None:
        return self._native.input_switching_condition

    @property
    def output_switching_condition(self) -> str | None:
        return self._native.output_switching_condition

    def input_switching_expr(self) -> BooleanExpression | None:
        """``input_switching_condition`` as a :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.input_switching_expr())

    def output_switching_expr(self) -> BooleanExpression | None:
        """``output_switching_condition`` as a :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.output_switching_expr())

    def pg_currents(self) -> list[PgCurrent]:
        return [PgCurrent(pg) for pg in self._native.pg_currents()]


class PgCurrent:
    """A ``pg_current`` group: current-vs-time waves for one PG pin."""

    def __init__(self, native: _native.PgCurrent):
        self._native = native

    @property
    def pg_pin(self) -> str | None:
        return self._native.pg_pin

    def vectors(self) -> list[TimingTable]:
        return [TimingTable(v) for v in self._native.vectors()]


class PgPin:
    """A ``pg_pin`` group (power/ground rail): a name and its simple attributes
    (``pg_type``, ``voltage_name``, …)."""

    def __init__(self, native: _native.PgPin):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` simple attributes of the pg_pin group."""
        return self._native.attributes()


class LeakagePower:
    """A ``leakage_power`` group: a static leakage ``value`` (library power
    units), optionally gated by a ``when`` state and tied to a power rail."""

    def __init__(self, native: _native.LeakagePower):
        self._native = native

    @property
    def value(self) -> float | None:
        return self._native.value

    @property
    def when(self) -> str | None:
        return self._native.when

    @property
    def related_pg_pin(self) -> str | None:
        return self._native.related_pg_pin

    def when_expr(self) -> BooleanExpression | None:
        """The ``when`` condition as a parsed :class:`BooleanExpression` (None if absent)."""
        return _wrap_expr(self._native.when_expr())


class Ff:
    """A flip-flop (``ff`` / ``ff_bank``) group. The boolean attributes are
    available raw (strings) and as parsed expressions via ``*_expr``."""

    def __init__(self, native: _native.Ff):
        self._native = native

    @property
    def variable1(self) -> str | None:
        return self._native.variable1

    @property
    def variable2(self) -> str | None:
        return self._native.variable2

    @property
    def bank_width(self) -> int | None:
        """Bank width from ``ff_bank``, or ``None`` for a plain ``ff``."""
        return self._native.bank_width

    @property
    def next_state(self) -> str | None:
        return self._native.next_state

    @property
    def clocked_on(self) -> str | None:
        return self._native.clocked_on

    @property
    def clocked_on_also(self) -> str | None:
        return self._native.clocked_on_also

    @property
    def clear(self) -> str | None:
        return self._native.clear

    @property
    def preset(self) -> str | None:
        return self._native.preset

    @property
    def clear_preset_var1(self) -> str | None:
        """``clear_preset_var1`` expression text, if declared."""
        return self._native.clear_preset_var1

    @property
    def clear_preset_var2(self) -> str | None:
        """``clear_preset_var2`` expression text, if declared."""
        return self._native.clear_preset_var2

    @property
    def power_down_function(self) -> str | None:
        return self._native.power_down_function

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` attributes of the ff group."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of an ff attribute, or ``None`` if absent."""
        return self._native.get(key)

    def next_state_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.next_state_expr())

    def clocked_on_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.clocked_on_expr())

    def clocked_on_also_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.clocked_on_also_expr())

    def clear_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.clear_expr())

    def preset_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.preset_expr())

    def power_down_function_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.power_down_function_expr())


class Latch:
    """A latch (``latch`` / ``latch_bank``) group."""

    def __init__(self, native: _native.Latch):
        self._native = native

    @property
    def variable1(self) -> str | None:
        return self._native.variable1

    @property
    def variable2(self) -> str | None:
        return self._native.variable2

    @property
    def bank_width(self) -> int | None:
        """Bank width from ``latch_bank``, or ``None`` for a plain ``latch``."""
        return self._native.bank_width

    @property
    def enable(self) -> str | None:
        return self._native.enable

    @property
    def enable_also(self) -> str | None:
        """``enable_also`` expression text, if declared."""
        return self._native.enable_also

    @property
    def data_in(self) -> str | None:
        return self._native.data_in

    @property
    def clear(self) -> str | None:
        return self._native.clear

    @property
    def preset(self) -> str | None:
        return self._native.preset

    @property
    def clear_preset_var1(self) -> str | None:
        """``clear_preset_var1`` expression text, if declared."""
        return self._native.clear_preset_var1

    @property
    def clear_preset_var2(self) -> str | None:
        """``clear_preset_var2`` expression text, if declared."""
        return self._native.clear_preset_var2

    @property
    def power_down_function(self) -> str | None:
        """``power_down_function`` expression text, if declared."""
        return self._native.power_down_function

    def attributes(self) -> list[tuple[str, str]]:
        """Ordered ``(name, value)`` attributes of the latch group."""
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        """Value of a latch attribute, or ``None`` if absent."""
        return self._native.get(key)

    def enable_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.enable_expr())

    def enable_also_expr(self) -> BooleanExpression | None:
        """The ``enable_also`` condition as a parsed :class:`BooleanExpression`."""
        return _wrap_expr(self._native.enable_also_expr())

    def power_down_function_expr(self) -> BooleanExpression | None:
        """The ``power_down_function`` as a parsed :class:`BooleanExpression`."""
        return _wrap_expr(self._native.power_down_function_expr())

    def data_in_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.data_in_expr())

    def clear_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.clear_expr())

    def preset_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.preset_expr())


class Memory:
    """An SRAM/register-file ``memory`` group on a cell."""

    def __init__(self, native: _native.Memory):
        self._native = native

    @property
    def memory_type(self) -> str | None:
        """The ``type`` attribute (``"ram"``, ``"rom"``, …)."""
        return self._native.memory_type

    @property
    def address_width(self) -> int | None:
        return self._native.address_width

    @property
    def word_width(self) -> int | None:
        return self._native.word_width

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class MemoryPort:
    """A ``memory_read`` / ``memory_write`` port group."""

    def __init__(self, native: _native.MemoryPort):
        self._native = native

    @property
    def address(self) -> str | None:
        return self._native.address

    @property
    def clocked_on(self) -> str | None:
        return self._native.clocked_on

    @property
    def enable(self) -> str | None:
        return self._native.enable

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class StateTable:
    """A ``statetable`` group: node lists, the raw table, and parsed rows."""

    def __init__(self, native: _native.StateTable):
        self._native = native

    @property
    def input_nodes(self) -> list[str]:
        return self._native.input_nodes

    @property
    def internal_nodes(self) -> list[str]:
        return self._native.internal_nodes

    @property
    def table(self) -> str | None:
        """The raw ``table`` attribute string."""
        return self._native.table

    @property
    def rows(self) -> list[tuple[list[str], list[str], list[str]]]:
        """``(inputs, current_state, next_state)`` token lists per row."""
        return self._native.rows

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class ModeValue:
    """One ``mode_value`` group inside a mode definition."""

    def __init__(self, native: _native.ModeValue):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def when(self) -> str | None:
        return self._native.when

    @property
    def sdf_cond(self) -> str | None:
        return self._native.sdf_cond

    def when_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.when_expr())

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class ModeDefinition:
    """A cell-level ``mode_definition`` group with its mode values."""

    def __init__(self, native: _native.ModeDefinition):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    def values(self) -> list[ModeValue]:
        return [ModeValue(value) for value in self._native.values()]

    def value(self, name: str) -> ModeValue:
        return ModeValue(self._native.value(name))

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class TestCell:
    """A cell's ``test_cell`` scan/test wrapper group."""

    def __init__(self, native: _native.TestCell):
        self._native = native

    def pins(self) -> list[str]:
        return self._native.pins()

    def pin(self, name: str) -> Pin:
        return Pin(self._native.pin(name))

    def buses(self) -> list[str]:
        return self._native.buses()

    def bus(self, name: str) -> Bus:
        return Bus(self._native.bus(name))

    def bundles(self) -> list[str]:
        return self._native.bundles()

    def bundle(self, name: str) -> Bundle:
        return Bundle(self._native.bundle(name))

    def ffs(self) -> list[Ff]:
        return [Ff(ff) for ff in self._native.ffs()]

    def ff(self) -> Ff | None:
        native = self._native.ff()
        return Ff(native) if native is not None else None

    def latches(self) -> list[Latch]:
        return [Latch(latch) for latch in self._native.latches()]

    def latch(self) -> Latch | None:
        native = self._native.latch()
        return Latch(native) if native is not None else None

    def statetable(self) -> StateTable | None:
        native = self._native.statetable()
        return StateTable(native) if native is not None else None

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class WireLoad:
    """A library-level ``wire_load`` group."""

    def __init__(self, native: _native.WireLoad):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def resistance(self) -> float | None:
        return self._native.resistance

    @property
    def capacitance(self) -> float | None:
        return self._native.capacitance

    @property
    def area(self) -> float | None:
        return self._native.area

    @property
    def slope(self) -> float | None:
        return self._native.slope

    @property
    def fanout_lengths(self) -> list[tuple[float, float]]:
        return self._native.fanout_lengths

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class WireLoadSelection:
    """A library-level ``wire_load_selection`` group."""

    def __init__(self, native: _native.WireLoadSelection):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    @property
    def areas(self) -> list[tuple[float, float, str]]:
        """``(min_area, max_area, wire_load_name)`` entries."""
        return self._native.areas

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class WireLoadTable:
    """A library-level ``wire_load_table`` group."""

    def __init__(self, native: _native.WireLoadTable):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class VoltageGroup:
    """A library-level ``input_voltage`` / ``output_voltage`` group."""

    def __init__(self, native: _native.VoltageGroup):
        self._native = native

    @property
    def name(self) -> str:
        return self._native.name

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)

    @property
    def vil(self) -> float | None:
        return self._native.vil

    @property
    def vih(self) -> float | None:
        return self._native.vih

    @property
    def vimin(self) -> float | None:
        return self._native.vimin

    @property
    def vimax(self) -> float | None:
        return self._native.vimax

    @property
    def vol(self) -> float | None:
        return self._native.vol

    @property
    def voh(self) -> float | None:
        return self._native.voh

    @property
    def vomin(self) -> float | None:
        return self._native.vomin

    @property
    def vomax(self) -> float | None:
        return self._native.vomax


class PowerSupply:
    """The library-level ``power_supply`` group."""

    def __init__(self, native: _native.PowerSupply):
        self._native = native

    @property
    def default_power_rail(self) -> str | None:
        return self._native.default_power_rail

    @property
    def power_rails(self) -> list[tuple[str, float]]:
        return self._native.power_rails

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)


class Electromigration:
    """An ``electromigration`` group on a pin, bus, or bundle."""

    def __init__(self, native: _native.Electromigration):
        self._native = native

    @property
    def related_pin(self) -> str | None:
        return self._native.related_pin

    @property
    def related_bus_pins(self) -> str | None:
        return self._native.related_bus_pins

    @property
    def when(self) -> str | None:
        return self._native.when

    def when_expr(self) -> BooleanExpression | None:
        return _wrap_expr(self._native.when_expr())

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def get(self, key: str) -> str | None:
        return self._native.get(key)

    def tables(self) -> list[str]:
        return self._native.tables()

    def table(self, name: str) -> TimingTable:
        return TimingTable(self._native.table(name))


class TimingTable:
    """One Liberty lookup table.

    The ``values`` list is **flat** and **row-major** over the table's axes:
    ``index_1`` is the slowest axis and ``index_3`` the fastest. For a 2-D
    table::

        values[i * len(index_2) + j]     # i on index_1, j on index_2

    and for a 3-D table::

        values[i * len(index_2) * len(index_3) + j * len(index_3) + k]

    The long-form dataframes use the same convention (``row`` indexes
    ``index_1``, ``col`` indexes ``index_2``, ``depth`` indexes ``index_3``).
    Use :meth:`lookup` or :meth:`value_at` rather than deriving the flat
    index yourself.
    """

    def __init__(self, native: _native.TimingTable):
        self._native = native

    @property
    def name(self) -> str:
        """Table name, e.g. ``"cell_rise"`` or ``"rise_constraint"``."""
        return self._native.name

    @property
    def sigma_type(self) -> str | None:
        """LVF sigma type: ``"early"``, ``"late"`` or ``"early_and_late"``.

        ``None`` for a nominal table. Sigma tables default to
        ``"early_and_late"`` when the Liberty group omits ``sigma_type``.
        """
        return self._native.sigma_type

    @property
    def index_1(self) -> list[float]:
        """Values of the ``index_1`` axis, in file order."""
        return self._native.index_1

    @property
    def index_2(self) -> list[float]:
        """Values of the ``index_2`` axis; empty when the table has no such axis."""
        return self._native.index_2

    @property
    def index_3(self) -> list[float]:
        """Values of the ``index_3`` axis; empty when the table has no such axis."""
        return self._native.index_3

    @property
    def values(self) -> list[float]:
        """Flat table values, row-major with ``index_1`` slowest.

        Use :meth:`lookup` or :meth:`value_at` instead of indexing this list
        directly.
        """
        return self._native.values

    @property
    def template(self) -> str | None:
        """Template that supplies axis variables and omitted axes."""
        return self._native.template

    def axis_roles(self) -> list[str | None]:
        """The physical variable of each axis, in index order.

        ``["input_net_transition", "total_output_net_capacitance"]`` for a
        2-D NLDM table whose template says so. The list is truncated to the
        axes the table actually has; entries are ``None`` when the table has
        no template or the template does not name that axis.
        """
        return self._native.axis_roles()

    def axis_role(self, axis: int) -> str | None:
        """The variable of one axis: 1 = ``index_1``, 2 = ``index_2``,
        3 = ``index_3``."""
        return self._native.axis_role(axis)

    @property
    def index_1_variable(self) -> str | None:
        """The variable of the ``index_1`` axis, e.g. ``"input_net_transition"``."""
        return self._native.index_1_variable

    @property
    def index_2_variable(self) -> str | None:
        """The variable of the ``index_2`` axis."""
        return self._native.index_2_variable

    @property
    def index_3_variable(self) -> str | None:
        """The variable of the ``index_3`` axis."""
        return self._native.index_3_variable

    def lookup(
        self,
        index_1: float | None = None,
        index_2: float | None = None,
        index_3: float | None = None,
        **roles: float,
    ) -> float | None:
        """The value at a grid point, or ``None`` when the point is off-grid.

        Give the position on each axis either by index::

            table.lookup(index_1=0.108, index_2=0.0966)

        or by the axis's physical variable — the template's variable name, or
        the usual shorthands ``load`` and ``transition``::

            table.lookup(load=0.108, transition=0.0966)

        Every axis of the table needs a coordinate; a missing one is an error
        (``ValueError``). Coordinates are matched against the axis values with
        a small relative tolerance after checking for an exact match.
        """
        return self._native.lookup(
            index_1=index_1,
            index_2=index_2,
            index_3=index_3,
            **roles,
        )

    def interpolate(
        self,
        index_1: float | None = None,
        index_2: float | None = None,
        index_3: float | None = None,
        *,
        extrapolate: _Extrapolation = "linear",
        **roles: float,
    ) -> float:
        """Interpolate in the table's units using axis values or role names.

        Interpolation is linear along each axis. Beyond the grid, ``"linear"``
        extends the edge segment, ``"clamp"`` holds the edge, and ``"error"``
        raises ``ValueError``. An axis with one index contributes a constant.
        """
        return self._native.interpolate(
            index_1, index_2, index_3, extrapolate=extrapolate, **roles
        )

    def interpolate_ex(
        self,
        index_1: float | None = None,
        index_2: float | None = None,
        index_3: float | None = None,
        *,
        extrapolate: _Extrapolation = "linear",
        **roles: float,
    ) -> tuple[float, bool]:
        """Like :meth:`interpolate`, with a flag for coordinates outside the grid."""
        return self._native.interpolate_ex(
            index_1, index_2, index_3, extrapolate=extrapolate, **roles
        )

    def interpolate_many(
        self,
        points: Sequence[Sequence[float]],
        *,
        extrapolate: _Extrapolation = "linear",
    ) -> tuple[list[float], list[bool]]:
        """Interpolate coordinate rows in index order and return values and outside flags.

        Each row has one coordinate per table axis, or is empty for a scalar
        table. Under ``"error"``, any out-of-range row raises ``ValueError``.
        """
        return self._native.interpolate_many(points, extrapolate=extrapolate)

    def value_at(self, row: int, col: int, depth: int | None = None) -> float:
        """The value at a grid position.

        ``row`` indexes ``index_1``, ``col`` indexes ``index_2`` and ``depth``
        indexes ``index_3`` — the same meaning the ``row`` / ``col`` / ``depth``
        columns of :meth:`LibertyDocument.to_polars` have. Raises
        ``IndexError`` when the position is outside the table.
        """
        if depth is None:
            return self._native.value_at(row, col)
        return self._native.value_at(row, col, depth)

    @property
    def reference_time(self) -> float | None:
        """CCS only: the ``reference_time`` of a ``vector`` group."""
        return self._native.reference_time

    def vectors(self) -> list[TimingTable]:
        """CCS only: nested ``vector`` sub-tables (current-vs-time waves).

        Empty for ordinary NLDM tables. Each vector has a single ``index_1``
        (input slew) and ``index_2`` (output cap), an ``index_3`` time axis, and
        ``values`` holding the output current samples.
        """
        return [TimingTable(v) for v in self._native.vectors()]

    def to_polars(self):
        """The table as a Polars ``DataFrame`` (one row per table point)."""
        return _frame_from_ipc(self._native._rows_ipc())


class LibraryIndex:
    """Lazy, cell-indexed view of a Liberty file for fast open on large libs.

    Reads the (decompressed) file into memory once and records each cell's byte
    range; the library header (units/templates/attrs) is parsed up front, but
    individual cells are parsed only when :meth:`cell` is called. Use this
    instead of :func:`parse_file` when you need to list/inspect a few cells of a
    multi-GB library without paying for a full parse.
    """

    def __init__(self, native: _native.LibraryIndex):
        self._native = native

    @classmethod
    def open(cls, path: str | Path) -> LibraryIndex:
        return cls(_native.LibraryIndex.open(str(path)))

    @property
    def library_name(self) -> str:
        return self._native.library_name

    @property
    def voltage_unit(self) -> str | None:
        return self._native.voltage_unit

    @property
    def current_unit(self) -> str | None:
        return self._native.current_unit

    @property
    def time_unit(self) -> str | None:
        return self._native.time_unit

    @property
    def capacitive_load_unit(self) -> str | None:
        return self._native.capacitive_load_unit

    @property
    def bus_naming_style(self) -> str:
        """The ``bus_naming_style`` format string (default ``"%s[%d]"``)."""
        return self._native.bus_naming_style

    def bus_types(self) -> list[str]:
        """Names of the library-level ``type`` bus definitions."""
        return self._native.bus_types()

    def bus_type(self, name: str) -> BusType:
        """The library-level ``type`` definition ``name``."""
        return BusType(self._native.bus_type(name))

    def voltage_maps(self) -> list[tuple[str, float]]:
        return self._native.voltage_maps()

    def voltage_map(self, name: str) -> float | None:
        return self._native.voltage_map(name)

    def wire_loads(self) -> list[str]:
        return self._native.wire_loads()

    def wire_load(self, name: str) -> WireLoad:
        return WireLoad(self._native.wire_load(name))

    def wire_load_selections(self) -> list[str]:
        return self._native.wire_load_selections()

    def wire_load_selection(self, name: str) -> WireLoadSelection:
        return WireLoadSelection(self._native.wire_load_selection(name))

    def wire_load_tables(self) -> list[str]:
        return self._native.wire_load_tables()

    def wire_load_table(self, name: str) -> WireLoadTable:
        return WireLoadTable(self._native.wire_load_table(name))

    def input_voltages(self) -> list[str]:
        return self._native.input_voltages()

    def input_voltage(self, name: str) -> VoltageGroup:
        return VoltageGroup(self._native.input_voltage(name))

    def output_voltages(self) -> list[str]:
        return self._native.output_voltages()

    def output_voltage(self, name: str) -> VoltageGroup:
        return VoltageGroup(self._native.output_voltage(name))

    def power_supply(self) -> PowerSupply | None:
        native = self._native.power_supply()
        return PowerSupply(native) if native is not None else None

    def energy_unit_joules(self) -> float | None:
        return self._native.energy_unit_joules()

    def templates(self) -> dict[str, list[str | None]]:
        return self._native.templates()

    def attributes(self) -> list[tuple[str, str]]:
        return self._native.attributes()

    def driver_waveforms(self) -> list[TimingTable]:
        return [TimingTable(w) for w in self._native.driver_waveforms()]

    def cell_names(self) -> list[str]:
        return self._native.cell_names()

    def num_cells(self) -> int:
        return self._native.num_cells()

    def cell(self, name: str) -> Cell:
        return Cell(self._native.cell(name))

    def cell_source(self, name: str) -> str:
        """Raw Liberty source text of one cell, sliced from the in-memory buffer
        (O(cell size), independent of total file size)."""
        return self._native.cell_source(name)


def parse_file(
    path: str | Path,
    cells: Sequence[str] | None = None,
    *,
    cell_regex: str | None = None,
    skip_tables: bool = False,
    skip_kinds: Collection[str] | None = None,
    progress: Callable[[int, int], object] | None = None,
    max_memory_bytes: int | None = None,
    max_memory_growth_bytes: int | None = None,
    memory: Literal["fast", "low", "auto"] = "fast",
    index_dir: str | Path | None = None,
) -> LibertyDocument:
    """Parse a Liberty file into a :class:`LibertyDocument`.

    Large files parse cell bodies in parallel across the shared native thread
    pool within the :func:`set_threads` CPU limit (``set_threads(1)`` uses
    one native parser thread).

    Args:
        path: ``.lib`` or ``.lib.gz`` path.
        cells: Optional cell-name whitelist. Unselected cell bodies are skipped
            at parse time without materializing their contents.
        cell_regex: Optional regex searched within each cell name during
            parsing. Use ``^`` and ``$`` to anchor a match. Rust regex syntax is
            used; look-around assertions are removed to form a wider prefilter
            and emit a ``UserWarning``. Scaled cells are matched by base name.
            Invalid patterns and combinations with ``cells`` raise
            ``ValueError`` before any file I/O.
        skip_tables: When ``True``, parses structure (cells, pins, timing arcs,
            scalar attributes, ``ff``/``latch`` groups) and skips all
            floating-point table bodies (``cell_rise``, ``cell_fall``,
            transitions, constraints, internal power, CCSN waves, driver
            waveforms) at the byte level, leaving table lists empty.
        skip_kinds: Optional collection of table kinds to skip at the byte
            level while keeping structure as with ``skip_tables``. Family
            aliases: ``"cell_delay"`` (``cell_rise``/``cell_fall``),
            ``"transition"`` (``rise_transition``/``fall_transition``),
            ``"constraint"`` (``rise_constraint``/``fall_constraint``),
            ``"output_current"`` (``output_current_rise``/``_fall``),
            ``"ccst"``, ``"ccsp"``, ``"retaining"``, ``"receiver_capacitance"``,
            ``"internal_power"``, ``"ocv_sigma"`` (all LVF sigma/moment groups),
            ``"ccsn"`` (all CCSN stage waves), ``"driver_waveform"``
            (``normalized_driver_waveform``), ``"electromigration"``, and
            ``"dynamic_current"``. Exact table group names (for example
            ``"rise_power"``, ``"vector"``, ``"ocv_sigma_cell_rise"``,
            ``"em_max_toggle_rate"``, ``"ccsn_first_stage"``,
            ``"receiver_capacitance2_fall"``) are also accepted. Containers such as
            timing arcs, internal_power groups, and
            CCSN stage scalars remain, with skipped table/vector lists empty.
            A single string is accepted as one kind. Unknown kinds raise
            ``ValueError`` before file I/O. ``skip_tables=True`` skips every kind.
        progress: Optional ``progress(done, total)`` callback. Both arguments
            are integer work units. ``total`` stays fixed, and ``done`` starts
            at zero and reaches ``total`` on success. Intermediate updates are
            at least 50 ms and one percentage point apart. The callback runs
            on the calling thread with the GIL held. Its return value is ignored.
            An exception cancels parsing and propagates to the caller.
        max_memory_bytes: Optional positive ceiling on total process resident
            memory (Linux ``VmRSS``) while parsing. The parser checks large
            allocations before making them and monitors RSS during the parse;
            exceeding the ceiling cancels the parse and raises ``MemoryError``.
            Zero or negative values raise ``ValueError``. Only Linux is
            supported; other platforms raise ``ValueError`` when a limit is
            requested. The ceiling includes pre-existing process memory and the
            input buffer, not just the returned document.
        max_memory_growth_bytes: Optional positive ceiling on how much the
            process RSS may grow during this parse: the ceiling is the RSS
            when the call starts plus this value. It is what callers can
            compute from available memory, which leaves the process's own
            RSS out. With ``max_memory_bytes`` too, the lower ceiling wins.
        memory: ``"fast"`` (default) holds the whole decompressed input,
            plus the compressed bytes for gzip, and parses it in parallel.
            ``"low"`` streams the input through one 64 MiB window and keeps
            only the library header, library-level items and the cells that
            ``cells`` / ``cell_regex`` select, so peak memory follows the
            selection instead of the file; it reads the file once, more
            slowly. Without a selection it saves only the compressed buffer.
            ``"auto"`` picks ``"low"`` when a memory ceiling is set and the
            input's :func:`input_info` floor would not fit under it, else
            ``"fast"``. Documents are identical in every mode.
        index_dir: A cache directory for cell-range indexes. With ``cells``
            or ``cell_regex``, the first parse of a plain or single-member
            gzip file streams it once (as ``memory="low"``) and stores where
            every cell lies, plus inflate checkpoints every 4 MiB of gzip
            text; later selective parses read only the selected cells. An
            index is keyed by the file's path and checked against its
            (device, inode, size, mtime) stamp, then its BLAKE3 digest, so a
            changed file rebuilds it. Ignored without a selection, and for
            BGZF, multi-member gzip and custom-opener inputs. The directory
            is created if missing; an index that cannot be written is
            skipped. Documents equal those of a full parse.

    Examples:
        >>> doc = parse_file("library.lib", cells=["target_cell"])
        >>> buffers = parse_file("library.lib.gz", cell_regex=r"^(BUF|INV)_X\\d+$")
        >>> delay_only = parse_file(
        ...     "library.lib.gz",
        ...     skip_kinds=["ccsn", "output_current", "driver_waveform",
        ...                 "internal_power", "constraint"],
        ... )
        >>> pins_only = parse_file("library.lib", skip_tables=True)
    """
    cell_list = list(cells) if cells is not None else None
    if isinstance(skip_kinds, str):
        kind_list = [skip_kinds]
    else:
        kind_list = list(skip_kinds) if skip_kinds is not None else None
    return LibertyDocument(
        _native.parse_file(
            str(path),
            cells=cell_list,
            cell_regex=cell_regex,
            skip_tables=skip_tables,
            skip_kinds=kind_list,
            progress=progress,
            max_memory_bytes=max_memory_bytes,
            max_memory_growth_bytes=max_memory_growth_bytes,
            memory=memory,
            index_dir=None if index_dir is None else str(index_dir),
        )
    )


def input_info(path: str | Path) -> InputInfo:
    """Describe a Liberty input without parsing it.

    Reads only the header, the trailer and a few MiB at most: the format
    (``plain``, ``gzip``, ``bgzf`` or ``custom``), ``file_bytes``, the
    decompressed ``text_bytes`` (``None`` when the input does not record it)
    and whether that size is exact. Gzip records the size mod 2^32; past
    4 GiB the ratio of the stream's start picks the multiple
    (``text_bytes_exact`` is then ``False``).

    ``floor_bytes`` is what any parse holds whatever it selects: the whole
    text, plus the compressed bytes for gzip. ``estimated_peak_bytes()`` is
    an upper estimate of what a parse adds: the floor plus 2.5x the text with
    tables, or 1.0x with ``skip_tables=True``. Cell selection and
    ``skip_kinds`` lower the real peak toward the floor.
    """
    return _native.input_info(str(path))


def _process_rss() -> int | None:
    try:
        text = Path("/proc/self/status").read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return None


def parse_files(
    paths: Sequence[str | Path],
    cells: Sequence[str] | None = None,
    *,
    cell_regex: str | None = None,
    skip_tables: bool = False,
    skip_kinds: Collection[str] | None = None,
    max_memory_growth_bytes: int | None = None,
    workers: int | None = None,
    progress: Callable[[Path, int, int], object] | None = None,
    memory: Literal["fast", "low", "auto"] = "auto",
    index_dir: str | Path | None = None,
) -> list[LibertyDocument]:
    """Parse several Liberty files under one memory budget, in path order.

    The library schedules the batch itself instead of the caller sizing a
    pool from estimates. :func:`input_info` gives each file's decompressed
    size, floor and estimated peak; the largest files start first, and a
    parse starts only while the estimated peaks running fit in
    ``max_memory_growth_bytes`` (one parse always runs). Every parse shares
    one process ceiling, the RSS at the call plus the budget, so a wrong
    estimate ends as ``MemoryError``, not an OOM abort.

    A file whose floor (its whole text, plus the compressed bytes for gzip,
    held whatever ``cells`` / ``cell_regex`` select in the fast mode) exceeds
    the budget streams with ``memory="low"`` and runs alone under the
    default ``memory="auto"``; with ``memory="fast"`` it is refused with
    ``MemoryError`` before any parse starts.

    Args:
        paths: Liberty files; the result keeps their order.
        cells, cell_regex, skip_tables, skip_kinds: As for :func:`parse_file`.
        max_memory_growth_bytes: How much the process may grow while the
            batch runs. ``None`` parses without a memory limit, up to
            ``workers`` files at once.
        workers: Most files parsed at once (default: one per CPU, at most the
            number of files). Each parse also uses the native thread pool.
        progress: Optional ``progress(path, done, total)`` callback per file,
            with the units of :func:`parse_file`'s callback.
        memory: As for :func:`parse_file`; ``"auto"`` (default) streams
            only the files whose floor cannot fit the budget.
        index_dir: As for :func:`parse_file`.

    Raises:
        MemoryError: a file cannot fit, or a parse crossed the ceiling.
    """
    import os
    import threading
    from concurrent.futures import Future, ThreadPoolExecutor

    files = [Path(p) for p in paths]
    if not files:
        return []
    limit = workers if workers and workers > 0 else (os.cpu_count() or 1)
    limit = max(1, min(limit, len(files)))
    if max_memory_growth_bytes is not None and max_memory_growth_bytes <= 0:
        raise ValueError("max_memory_growth_bytes must be a positive integer")
    budget = max_memory_growth_bytes
    ceiling: int | None = None
    costs = [0] * len(files)
    modes: list[Literal["fast", "low", "auto"]] = [
        "fast" if memory == "auto" else memory for _ in files
    ]
    if budget is not None:
        held = _process_rss()
        if held is None:
            raise ValueError("max_memory_growth_bytes requires Linux /proc/self/status")
        ceiling = held + budget
        blocked = []
        for i, path in enumerate(files):
            info = input_info(path)
            floor = info.floor_bytes
            peak = info.estimated_peak_bytes(skip_tables)
            costs[i] = min(budget, peak if peak is not None else budget)
            if floor is not None and floor > budget and memory != "low":
                if memory == "fast":
                    blocked.append(f"{path} (at least {floor} bytes)")
                else:
                    modes[i] = "low"
                    costs[i] = budget  # its selection is unknown: run it alone
        if blocked:
            raise MemoryError(
                "Liberty files cannot fit the memory budget of "
                f"{budget} bytes in the fast mode whatever cells they select "
                f"(memory=\"auto\" or \"low\" streams them): {'; '.join(blocked)}"
            )
    order = sorted(range(len(files)), key=lambda i: costs[i], reverse=True)
    results: list[LibertyDocument | None] = [None] * len(files)
    lock = threading.Condition()
    state = {"reserved": 0, "running": 0}
    failure: list[BaseException] = []

    def admit(i: int) -> bool:
        if budget is None:
            return state["running"] < limit
        return state["running"] == 0 or (
            state["running"] < limit and state["reserved"] + costs[i] <= budget
        )

    def run(i: int) -> None:
        path = files[i]
        callback = None
        if progress is not None:

            def callback(done: int, total: int) -> object:
                return progress(path, done, total)
        try:
            results[i] = parse_file(
                path,
                cells,
                cell_regex=cell_regex,
                skip_tables=skip_tables,
                skip_kinds=skip_kinds,
                progress=callback,
                max_memory_bytes=ceiling,
                memory=modes[i],
                index_dir=index_dir,
            )
        finally:
            with lock:
                state["reserved"] -= costs[i]
                state["running"] -= 1
                lock.notify_all()

    futures: list[Future[None]] = []
    with ThreadPoolExecutor(max_workers=limit) as pool:
        for i in order:
            with lock:
                lock.wait_for(lambda: admit(i) or _any_failed(futures))
                if _any_failed(futures):
                    break
                state["reserved"] += costs[i]
                state["running"] += 1
            futures.append(pool.submit(run, i))
        for future in futures:
            error = future.exception()
            if error is not None and not failure:
                failure.append(error)
    if failure:
        raise failure[0]
    return [doc for doc in results if doc is not None]


def _any_failed(futures: Sequence[Any]) -> bool:
    return any(f.done() and f.exception() is not None for f in futures)


__all__ = [
    "ArcKey",
    "AxisRoleMismatch",
    "BooleanExpression",
    "Cell",
    "Bus",
    "Bundle",
    "BusType",
    "CcsnStage",
    "CompareEntry",
    "Comparison",
    "DynamicCurrent",
    "Electromigration",
    "Ff",
    "InternalPower",
    "Latch",
    "LeakagePower",
    "LibertyDocument",
    "LibraryIndex",
    "MalformedTable",
    "Memory",
    "MemoryPort",
    "MinPulseWidth",
    "ModeDefinition",
    "ModeValue",
    "Pin",
    "PgCurrent",
    "PgPin",
    "PowerSupply",
    "StateTable",
    "SwitchingGroup",
    "TestCell",
    "TimingArc",
    "TimingTable",
    "VoltageGroup",
    "WireLoad",
    "WireLoadSelection",
    "WireLoadTable",
    "UnitMismatch",
    "WaveformMismatch",
    "compare",
    "get_threads",
    "InputInfo",
    "input_info",
    "parse_file",
    "parse_files",
    "release_memory",
    "set_threads",
]
