use flate2::write::GzEncoder;
use rayon::prelude::*;
use regex::Regex;
use std::borrow::Cow;
use std::collections::{HashMap, HashSet};
use std::fmt;
use std::fs::File;
use std::io::{self, Read, Write};
use std::path::Path;
use std::sync::atomic::Ordering::Relaxed;
use std::sync::{Arc, Mutex};

mod clock_roles;
mod dense_ccs;
#[cfg(test)]
mod digest_perf;
mod gzip_pipe;
mod input_info;
mod range_index;
mod streaming;
pub use range_index::CHECKPOINT_SPAN_BYTES;
pub use streaming::STREAM_WINDOW_BYTES;
mod memory;
pub use memory::current_rss_bytes as process_rss_bytes;
#[doc(hidden)]
pub mod number_storage;
mod progress;
pub(crate) mod simd_scan;
mod table_storage;
mod wave_storage;
pub use clock_roles::{CellClockRole, cell_clock_roles_for_cells};
pub use input_info::{
    InputFormat, InputInfo, STRUCTURE_PARSE_FACTOR, TABLE_PARSE_FACTOR, input_info,
};
use number_storage::{FloatValues, PackedValues};
pub use progress::ParseProgress;

/// How a Liberty parse trades speed for memory (issue #55).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum MemoryMode {
    /// Hold the whole decompressed input (plus the compressed bytes for
    /// gzip) and parse it in parallel: the fastest.
    #[default]
    Fast,
    /// Stream the input through one fixed window, keeping only the header,
    /// library-level items and the selected cells: peak memory scales with
    /// the selection, not the file.
    Low,
    /// `Fast` unless a memory ceiling is set and the input's floor
    /// ([`InputInfo::floor_bytes`]) would not fit under it; then `Low`.
    Auto,
}
use progress::ProgressCursor;
use wave_storage::{FrozenWaves, WaveView};

/// Unit scales resolved from the library header and inherited by every cell
/// and pin, so that scalar accessors can report values with their scale
/// attached (and SI-converted variants where useful).
#[derive(Debug, Clone, Copy, Default)]
pub struct UnitContext {
    /// Seconds per library time unit (`time_unit : "1ns"` -> 1e-9).
    pub time: Option<f64>,
    /// Farads per library capacitive-load unit
    /// (`capacitive_load_unit (1, ff)` -> 1e-15).
    pub capacitance: Option<f64>,
    /// Watts per library power unit (voltage * current).
    pub power: Option<f64>,
}

impl UnitContext {
    pub(crate) fn from_library(
        voltage: Option<&str>,
        current: Option<&str>,
        time: Option<&str>,
        capacitance_multiplier: Option<f64>,
        capacitance_unit: Option<&str>,
        leakage_power: Option<&str>,
    ) -> Self {
        let voltage = voltage.and_then(unit_scale);
        let current = current.and_then(unit_scale);
        let time = time.and_then(unit_scale);
        let capacitance = capacitance_unit
            .and_then(unit_scale)
            .map(|scale| scale * capacitance_multiplier.unwrap_or(1.0));
        // Leakage power uses its own unit when the library declares one
        // (`leakage_power_unit : "1pW"`); otherwise it is voltage * current.
        let power = leakage_power
            .and_then(unit_scale)
            .or_else(|| match (voltage, current) {
                (Some(v), Some(c)) => Some(v * c),
                _ => None,
            });
        Self {
            time,
            capacitance,
            power,
        }
    }
}

/// The kind of group that owns a pin.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
#[doc(hidden)]
pub enum ContainerKind {
    Bus,
    Bundle,
}

impl ContainerKind {
    /// The Liberty keyword of the group this kind stands for.
    pub fn keyword(&self) -> &'static str {
        match self {
            ContainerKind::Bus => "bus",
            ContainerKind::Bundle => "bundle",
        }
    }
}

/// A pending attribute edit recorded by `Cell::set_attribute` /
/// `Pin::set_attribute`. The writer replays these against the original
/// source text.
#[derive(Clone, Debug)]
#[doc(hidden)]
pub struct AttrEdit {
    pub cell: String,
    /// `None` for a cell-level attribute, `Some(pin)` for a pin attribute.
    pub pin: Option<String>,
    /// The bus or bundle that owns the pin, `None` for a cell-level pin.
    pub container: Option<(ContainerKind, String)>,
    pub key: String,
    pub value: String,
}

#[derive(Debug, Clone)]
#[doc(hidden)]
pub struct Document {
    pub library_name: String,
    pub voltage_unit: Option<String>,
    pub current_unit: Option<String>,
    pub time_unit: Option<String>,
    /// Second arg of `capacitive_load_unit (1, ff)` -> "ff".
    pub capacitive_load_unit: Option<String>,
    /// template name -> [variable_1, variable_2, variable_3] from the
    /// `*_lut_template` / `*_table_template` groups (`lu_table_template`,
    /// `power_lut_template`, `output_current_template`, `ocv_table_template`,
    /// `iv_table_template`, `propagation_lut_template`, `em_lut_template`,
    /// `compact_lut_template`).
    pub templates: Vec<(String, [Option<String>; 3])>,
    template_axes: Vec<[Vec<f64>; 3]>,
    /// Ordered library-group simple/complex attributes (technology, delay_model,
    /// nom_*, default_*, thresholds, …) — everything that isn't a sub-group.
    pub attributes: Vec<(String, String)>,
    /// `operating_conditions` groups: name -> simple/complex attributes.
    pub operating_conditions: Vec<(String, Vec<(String, String)>)>,
    /// First arg of `capacitive_load_unit (1, ff)` -> the "1" multiplier.
    pub capacitive_load_multiplier: Option<f64>,
    /// `leakage_power_unit` (e.g. "1pW"), the unit of leakage power values.
    pub leakage_power_unit: Option<String>,
    /// `normalized_driver_waveform` tables: index_1 = input slew, index_2 =
    /// normalized voltage (0..1), values = time. `name` = driver_waveform_name.
    pub driver_waveforms: Vec<TimingTableData>,
    pub cells: Vec<CellData>,
    /// `scaled_cell (name, operating_condition)` groups as
    /// `(operating_condition, cell)`, in file order. Kept out of `cells`
    /// so cell counts, spans, and table exports only see normal cells.
    pub scaled_cells: Vec<(String, CellData)>,
    /// `voltage_map (RAIL, voltage)` entries, in file order.
    pub voltage_maps: Vec<(String, f64)>,
    /// Library-level `wire_load` groups.
    pub wire_loads: Vec<WireLoadData>,
    /// Library-level `wire_load_selection` groups.
    pub wire_load_selections: Vec<WireLoadSelectionData>,
    /// Library-level `wire_load_table` groups.
    pub wire_load_tables: Vec<WireLoadTableData>,
    /// Library-level `input_voltage` groups.
    pub input_voltages: Vec<VoltageGroupData>,
    /// Library-level `output_voltage` groups.
    pub output_voltages: Vec<VoltageGroupData>,
    /// The library-level `power_supply` group, if any.
    pub power_supply: Option<PowerSupplyData>,
    pub bus_types: Vec<BusTypeData>,
    /// Path the document was parsed from (None for synthetic documents).
    pub source_path: Option<String>,
    /// BLAKE3 identity of the original input bytes.
    pub digest: Option<String>,
    /// Byte length of the source, used to detect a changed file before writing.
    pub source_len: usize,
    /// Writer fingerprint for decoded input when the public digest covers gzip bytes.
    pub source_hash: Option<u64>,
    /// Byte span of every parsed cell group: (name, start, end).
    pub cell_spans: Vec<(String, usize, usize)>,
    /// Pending attribute edits, shared with the `Cell`/`Pin` handles handed out
    /// by `Document::cell` / `Cell::pin` so that mutations survive the copy.
    pub edits: Arc<Mutex<Vec<AttrEdit>>>,
    /// Unit scales resolved from the library header.
    pub units: UnitContext,
}

/// An `internal_power` group. Despite the Liberty name, the table values are
/// switching **energy** (joules in SI), not power; scale = voltage * current *
/// time unit (see `Document::energy_unit_joules`).

#[derive(Debug, Clone)]
pub struct CellData {
    pub name: String,
    pub area: Option<f64>,
    pub pins: Vec<PinData>,
    pub buses: Vec<BusData>,
    pub bundles: Vec<BundleData>,
    /// Cell-local `type (...)` bus definitions, in file order. A bus in this
    /// cell resolves its `bus_type` against these before the library-level
    /// definitions.
    pub bus_types: Vec<BusTypeData>,
    pub attributes: Vec<(String, String)>,
    pub dynamic_currents: Vec<DynamicCurrentData>,
    /// Every `ff`/`ff_bank` group in file order. Multi-bit flops declare
    /// one per bit (or one bank); a cell may carry several.
    pub ffs: Vec<FfData>,
    /// Every `latch`/`latch_bank` group in file order.
    pub latches: Vec<LatchData>,
    /// The first `ff` group, kept for existing callers; see `ffs`.
    pub ff: Option<FfData>,
    /// The first `latch` group, kept for existing callers; see `latches`.
    pub latch: Option<LatchData>,
    /// The cell's SRAM/register-file `memory` group, if any.
    pub memory: Option<MemoryData>,
    /// The cell's `statetable` group, if any.
    pub statetable: Option<StateTableData>,
    /// The cell's `test_cell` group, if any.
    pub test_cell: Option<TestCellData>,
    /// The cell's `mode_definition` groups, in file order.
    pub mode_definitions: Vec<ModeDefinitionData>,
    pub leakage_powers: Vec<LeakagePowerData>,
    pub pg_pins: Vec<PgPinData>,
    pub units: UnitContext,
}

/// A `pg_pin` group (power/ground rail): name + its simple attributes
/// (pg_type, voltage_name, …).
#[derive(Debug, Clone)]
pub struct PgPinData {
    pub name: String,
    pub attributes: Vec<(String, String)>,
}

/// A `leakage_power` group: a state-dependent (or default) static leakage value,
/// optionally per power rail.
#[derive(Debug, Clone, Default)]
pub struct LeakagePowerData {
    pub value: Option<f64>,
    pub when: Option<String>,
    pub related_pg_pin: Option<String>,
}

/// A flip-flop (`ff` / `ff_bank`) group. The two header args are the
/// state-variable names (e.g. `IQ, IQN`); a third header arg on `ff_bank`
/// is the bank width. The rest are boolean expressions.
#[derive(Debug, Clone, Default)]
pub struct FfData {
    pub variable1: Option<String>,
    pub variable2: Option<String>,
    /// Bank width from `ff_bank (IQ, IQN, 4)`; `None` for a plain `ff`.
    pub bank_width: Option<usize>,
    pub next_state: Option<String>,
    pub clocked_on: Option<String>,
    pub clocked_on_also: Option<String>,
    pub clear: Option<String>,
    pub preset: Option<String>,
    pub clear_preset_var1: Option<String>,
    pub clear_preset_var2: Option<String>,
    pub power_down_function: Option<String>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// A latch (`latch` / `latch_bank`) group.
#[derive(Debug, Clone, Default)]
pub struct LatchData {
    pub variable1: Option<String>,
    pub variable2: Option<String>,
    /// Bank width from `latch_bank (IQ, IQN, 4)`; `None` for a plain `latch`.
    pub bank_width: Option<usize>,
    pub enable: Option<String>,
    pub enable_also: Option<String>,
    pub data_in: Option<String>,
    pub clear: Option<String>,
    pub preset: Option<String>,
    pub clear_preset_var1: Option<String>,
    pub clear_preset_var2: Option<String>,
    pub power_down_function: Option<String>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// An SRAM/register-file `memory` group on a cell.
#[derive(Debug, Clone, Default)]
pub struct MemoryData {
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

impl MemoryData {
    fn attribute(&self, key: &str) -> Option<&str> {
        self.attributes
            .iter()
            .find(|(name, _)| name == key)
            .map(|(_, value)| value.as_str())
    }

    /// The `type` attribute (e.g. `ram`, `rom`), if declared.
    pub fn memory_type(&self) -> Option<&str> {
        self.attribute("type")
    }

    /// The `address_width` attribute, if declared.
    pub fn address_width(&self) -> Option<usize> {
        self.attribute("address_width")
            .and_then(|value| value.trim().parse::<usize>().ok())
    }

    /// The `word_width` attribute, if declared.
    pub fn word_width(&self) -> Option<usize> {
        self.attribute("word_width")
            .and_then(|value| value.trim().parse::<usize>().ok())
    }
}

/// A `memory_read` / `memory_write` port group on a pin, bus, or bundle.
#[derive(Debug, Clone, Default)]
pub struct MemoryPortData {
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

impl MemoryPortData {
    fn attribute(&self, key: &str) -> Option<&str> {
        self.attributes
            .iter()
            .find(|(name, _)| name == key)
            .map(|(_, value)| value.as_str())
    }

    /// The `address` expression, if declared.
    pub fn address(&self) -> Option<&str> {
        self.attribute("address")
    }

    /// The `clocked_on` expression, if declared.
    pub fn clocked_on(&self) -> Option<&str> {
        self.attribute("clocked_on")
    }

    /// The `enable` expression, if declared.
    pub fn enable(&self) -> Option<&str> {
        self.attribute("enable")
    }
}

/// A `statetable` group: header node lists plus the raw transition table.
#[derive(Debug, Clone, Default)]
pub struct StateTableData {
    /// First header argument split on whitespace/commas.
    pub input_nodes: Vec<String>,
    /// Second header argument split on whitespace/commas.
    pub internal_nodes: Vec<String>,
    /// The raw `table` attribute string, if declared.
    pub table: Option<String>,
    /// Parsed rows: `(inputs, current_state, next_state)` token lists.
    pub rows: Vec<(Vec<String>, Vec<String>, Vec<String>)>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// One `mode_value` group inside a `mode_definition`.
#[derive(Debug, Clone, Default)]
pub struct ModeValueData {
    pub name: String,
    pub when: Option<String>,
    pub sdf_cond: Option<String>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// A cell-level `mode_definition` group with its `mode_value`s.
#[derive(Debug, Clone, Default)]
pub struct ModeDefinitionData {
    pub name: String,
    pub values: Vec<ModeValueData>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// A cell-level `test_cell` group: a scan/test wrapper with its own
/// pins, buses, bundles, state elements, and statetable.
#[derive(Debug, Clone, Default)]
pub struct TestCellData {
    pub pins: Vec<PinData>,
    pub buses: Vec<BusData>,
    pub bundles: Vec<BundleData>,
    pub ffs: Vec<FfData>,
    pub latches: Vec<LatchData>,
    pub statetable: Option<StateTableData>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// A library-level `wire_load` group.
#[derive(Debug, Clone, Default)]
pub struct WireLoadData {
    pub name: String,
    pub resistance: Option<f64>,
    pub capacitance: Option<f64>,
    pub area: Option<f64>,
    /// The `slope` attribute (fanout/length slope), if declared.
    pub slope: Option<f64>,
    /// `(fanout, length)` pairs from repeated `fanout_length` entries.
    pub fanout_lengths: Vec<(f64, f64)>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// A library-level `wire_load_selection` group.
#[derive(Debug, Clone, Default)]
pub struct WireLoadSelectionData {
    pub name: String,
    /// `(min_area, max_area, wire_load_name)` from `wire_load_from_area`.
    pub areas: Vec<(f64, f64, String)>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// A library-level `wire_load_table` group.
#[derive(Debug, Clone, Default)]
pub struct WireLoadTableData {
    pub name: String,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// A library-level `input_voltage` / `output_voltage` group.
#[derive(Debug, Clone, Default)]
pub struct VoltageGroupData {
    pub name: String,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// The library-level `power_supply` group.
#[derive(Debug, Clone, Default)]
pub struct PowerSupplyData {
    pub default_power_rail: Option<String>,
    /// `(rail name, voltage)` from `power_rail (name, voltage)` entries.
    pub power_rails: Vec<(String, f64)>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
}

/// CCS power (`dynamic_current`): per-condition power/ground current waveforms.
#[derive(Debug, Clone)]
pub struct DynamicCurrentData {
    pub related_inputs: Option<String>,
    pub related_outputs: Option<String>,
    pub when: Option<String>,
    pub switching_groups: Vec<SwitchingGroupData>,
}

#[derive(Debug, Clone)]
pub struct SwitchingGroupData {
    pub input_switching_condition: Option<String>,
    pub output_switching_condition: Option<String>,
    pub pg_currents: Vec<PgCurrentData>,
}

#[derive(Debug, Clone)]
pub struct PgCurrentData {
    pub pg_pin: Option<String>,
    /// One `vector` per (slew, cap): a current-vs-time wave (reuses the timing
    /// table's index_1/2 = slew/cap, index_3 = time, values = current).
    pub vectors: Vec<TimingTableData>,
}

#[derive(Debug, Clone)]
pub struct PinData {
    pub name: String,
    pub direction: Option<String>,
    pub function: Option<String>,
    pub three_state: Option<String>,
    pub power_down_function: Option<String>,
    pub timing_arcs: Vec<TimingArcData>,
    pub internal_powers: Vec<InternalPowerData>,
    /// Pin-level CCSN stages (`ccsn_*_stage` groups directly on the pin).
    pub ccsn_stages: Vec<CcsnStageData>,
    /// Tables nested in a pin-level `receiver_capacitance () { ... }` group.
    pub receiver_capacitances: Vec<TimingTableData>,
    /// The pin's `memory_read` port group, if any.
    pub memory_read: Option<MemoryPortData>,
    /// The pin's `memory_write` port group, if any.
    pub memory_write: Option<MemoryPortData>,
    /// `electromigration` groups declared on the pin.
    pub electromigrations: Vec<ElectromigrationData>,
    pub attributes: Vec<(String, String)>,
    pub units: UnitContext,
}

#[derive(Debug, Clone)]
pub struct InternalPowerData {
    pub related_pin: Option<String>,
    pub related_pg_pin: Option<String>,
    pub when: Option<String>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
    pub tables: Vec<TimingTableData>,
    /// LVF sigma/moment tables (`ocv_sigma_*`, `ocv_mean_shift_*`,
    /// `ocv_std_dev_*`, `ocv_skewness_*`), kept out of `tables` so nominal
    /// lookups and exports do not see them.
    pub sigma_tables: Vec<TimingTableData>,
}

#[derive(Debug, Clone)]
pub struct BusData {
    pub name: String,
    pub direction: Option<String>,
    pub function: Option<String>,
    pub three_state: Option<String>,
    pub power_down_function: Option<String>,
    pub bus_type: Option<String>,
    pub pins: Vec<PinData>,
    pub timing_arcs: Vec<TimingArcData>,
    pub internal_powers: Vec<InternalPowerData>,
    /// The bus's own `memory_read` port group, if any.
    pub memory_read: Option<MemoryPortData>,
    /// The bus's own `memory_write` port group, if any.
    pub memory_write: Option<MemoryPortData>,
    /// `electromigration` groups declared on the bus itself.
    pub electromigrations: Vec<ElectromigrationData>,
    pub attributes: Vec<(String, String)>,
    pub units: UnitContext,
    /// Bit names resolved from `bus_type` at parse time (the cell-local
    /// definition first, then the library-level one), formatted with the
    /// library's `bus_naming_style`. Empty when the bus declares no
    /// `bus_type` or the type is undefined.
    pub resolved_bit_names: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct BundleData {
    pub name: String,
    pub direction: Option<String>,
    pub function: Option<String>,
    pub three_state: Option<String>,
    pub power_down_function: Option<String>,
    pub members: Vec<String>,
    pub pins: Vec<PinData>,
    pub timing_arcs: Vec<TimingArcData>,
    pub internal_powers: Vec<InternalPowerData>,
    /// The bundle's own `memory_read` port group, if any.
    pub memory_read: Option<MemoryPortData>,
    /// The bundle's own `memory_write` port group, if any.
    pub memory_write: Option<MemoryPortData>,
    /// `electromigration` groups declared on the bundle itself.
    pub electromigrations: Vec<ElectromigrationData>,
    pub attributes: Vec<(String, String)>,
    pub units: UnitContext,
}

#[derive(Debug, Clone)]
#[doc(hidden)]
pub struct BusTypeData {
    pub name: String,
    pub attributes: Vec<(String, String)>,
}

/// Cap on the number of bit indices a `type` definition can expand to, so a
/// malformed library cannot claim an unbounded bus width.
const MAX_BUS_BITS: usize = 65536;

impl BusTypeData {
    fn attribute(&self, key: &str) -> Option<&str> {
        self.attributes
            .iter()
            .find(|(name, _)| name == key)
            .map(|(_, value)| value.as_str())
    }

    /// The `base_type` attribute (`array`, `group`, …), if declared.
    pub fn base_type(&self) -> Option<&str> {
        self.attribute("base_type")
    }

    /// The `data_type` attribute (`bit`, …), if declared.
    pub fn data_type(&self) -> Option<&str> {
        self.attribute("data_type")
    }

    /// The `bit_width` attribute, if declared and a non-negative integer.
    pub fn bit_width(&self) -> Option<usize> {
        self.attribute("bit_width")
            .and_then(|value| value.trim().parse::<i64>().ok())
            .and_then(|value| usize::try_from(value).ok())
    }

    /// The `bit_from` attribute, if declared.
    pub fn bit_from(&self) -> Option<i64> {
        self.attribute("bit_from")
            .and_then(|value| value.trim().parse::<i64>().ok())
    }

    /// The `bit_to` attribute, if declared.
    pub fn bit_to(&self) -> Option<i64> {
        self.attribute("bit_to")
            .and_then(|value| value.trim().parse::<i64>().ok())
    }

    /// The `downto` attribute (`true`/`false`, case-insensitive), if declared.
    pub fn downto(&self) -> Option<bool> {
        match self.attribute("downto") {
            Some(value) if value.trim().eq_ignore_ascii_case("true") => Some(true),
            Some(value) if value.trim().eq_ignore_ascii_case("false") => Some(false),
            _ => None,
        }
    }

    /// The bit indices of this bus type. An explicit `bit_from`..=`bit_to`
    /// range wins; otherwise `bit_width` counts from the top (`downto`) or
    /// from zero. The result is capped at [MAX_BUS_BITS] entries.
    pub fn bit_indices(&self) -> Vec<i64> {
        if let (Some(from), Some(to)) = (self.bit_from(), self.bit_to()) {
            let step: i64 = if from > to { -1 } else { 1 };
            let mut indices = Vec::new();
            let mut current = from;
            loop {
                indices.push(current);
                if current == to || indices.len() >= MAX_BUS_BITS {
                    break;
                }
                current += step;
            }
            return indices;
        }
        if let Some(width) = self.bit_width() {
            let count = width.min(MAX_BUS_BITS);
            if self.downto() == Some(true) {
                return (0..count)
                    .map(|offset| (count - 1 - offset) as i64)
                    .collect();
            }
            return (0..count).map(|offset| offset as i64).collect();
        }
        Vec::new()
    }

    /// The bit names of a bus of this type: each index formatted with
    /// `style` (default `"%s[%d]"`), `%s` replaced by `bus_name` and `%d`
    /// by the decimal index.
    pub fn bit_names(&self, bus_name: &str, style: &str) -> Vec<String> {
        let style = if style.is_empty() { "%s[%d]" } else { style };
        self.bit_indices()
            .into_iter()
            .map(|index| format_bit_name(style, bus_name, index))
            .collect()
    }
}

/// Format one bit name: `%s` becomes `bus_name`, `%d` the decimal index, in a
/// single pass so a bus name containing `%d` cannot be rewritten.
pub(crate) fn format_bit_name(style: &str, bus_name: &str, index: i64) -> String {
    let mut out = String::with_capacity(style.len() + bus_name.len() + 4);
    let mut chars = style.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '%' {
            match chars.peek() {
                Some('s') => {
                    chars.next();
                    out.push_str(bus_name);
                    continue;
                }
                Some('d') => {
                    chars.next();
                    out.push_str(&index.to_string());
                    continue;
                }
                _ => {}
            }
        }
        out.push(ch);
    }
    out
}

#[derive(Debug, Clone)]
pub struct TimingArcData {
    pub related_pin: Option<String>,
    pub timing_type: Option<String>,
    pub when: Option<String>,
    pub sdf_cond: Option<String>,
    pub timing_sense: Option<String>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
    pub tables: Vec<TimingTableData>,
    /// LVF `ocv_sigma_*` tables, in file order. Kept separate from `tables`
    /// so nominal lookups and exports do not see them.
    pub sigma_tables: Vec<TimingTableData>,
    pub ccsn_stages: Vec<CcsnStageData>,
}

/// An `electromigration` group on a pin, bus, or bundle.
#[derive(Debug, Clone, Default)]
pub struct ElectromigrationData {
    pub related_pin: Option<String>,
    pub related_bus_pins: Option<String>,
    pub when: Option<String>,
    /// Every simple/complex attribute of the group, in source order.
    pub attributes: Vec<(String, String)>,
    /// Nested limit tables (e.g. `em_max_toggle_rate`), template-resolved.
    pub tables: Vec<TimingTableData>,
}

#[derive(Debug, Clone, Copy)]
#[doc(hidden)]
pub struct CcsVectorEntry {
    /// `reference_time` when bit 3 of `flags_and_template` is set.
    pub reference_time: f64,
    /// Start index in [`CcsVectorSet::pool`] where
    /// `[index_1.., index_2.., index_3.., values..]` are laid out contiguously.
    pub data_start: u32,
    pub values_len: u32,
    pub index_1_len: u16,
    pub index_2_len: u16,
    pub index_3_len: u16,
    /// Bits 0..=2: `local_axes` (local `index_1`/`index_2`/`index_3` present).
    /// Bit 3: `has_reference_time`.
    /// Bits 4..=15: `template_slot` (`0` = `None`, `k` = `templates[k - 1]`).
    pub flags_and_template: u16,
}

/// Flat contiguous storage for CCS `vector` sub-tables (`output_current_*`,
/// `output_voltage_*`). Packs all vector floats into one `Vec<f64>`, all
/// descriptors into 24-byte `CcsVectorEntry` records, and deduplicates
/// template names / axis roles per wave container (~100x fewer heap
/// allocations than `Vec<TimingTableData>`).
#[derive(Debug, Clone, Default)]
#[doc(hidden)]
pub struct CcsVectorSet {
    pub pool: Vec<f64>,
    pub entries: Vec<CcsVectorEntry>,
    pub templates: Vec<CcsTemplate>,
    frozen: Option<Arc<FrozenWaves>>,
}

type CcsTemplate = (String, [Option<String>; 3], [Vec<f64>; 3]);

fn missing_ccs_axes(entries: &[CcsVectorEntry]) -> u16 {
    let mut missing = 0;
    for entry in entries {
        missing |= !entry.flags_and_template & 0x7;
        if missing == 0x7 {
            break;
        }
    }
    missing
}

impl CcsVectorSet {
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    #[inline]
    pub fn len(&self) -> usize {
        self.frozen
            .as_ref()
            .map_or(self.entries.len(), |waves| waves.len())
    }

    #[inline]
    pub(crate) fn intern_template(&mut self, name: &str) -> Option<u16> {
        for (i, (existing, _, _)) in self.templates.iter().enumerate() {
            if existing == name {
                return Some((i + 1) as u16);
            }
        }
        if self.templates.len() >= 4095 {
            return None;
        }
        self.templates.push((
            name.to_owned(),
            [None, None, None],
            [Vec::new(), Vec::new(), Vec::new()],
        ));
        Some(self.templates.len() as u16)
    }

    fn resolve_templates(
        &mut self,
        templates: &[(String, [Option<String>; 3])],
        template_axes: &[[Vec<f64>; 3]],
        index: &TemplateIndex<'_>,
    ) {
        let (wave_templates, missing_axes_mask) = if let Some(waves) = &mut self.frozen {
            // The gzip pipeline can discover additional templates after the
            // cell workers finish. Handles are published after resolution.
            Arc::get_mut(waves).unwrap().templates_for_resolution()
        } else {
            self.pool.shrink_to_fit();
            self.entries.shrink_to_fit();
            if self.templates.is_empty() {
                return;
            }
            (
                self.templates.as_mut_slice(),
                missing_ccs_axes(&self.entries),
            )
        };
        for (name, axis_vars, inherited_axes) in wave_templates {
            if let Some(pos) = index.get(name) {
                *axis_vars = templates[pos].1.clone();
                if missing_axes_mask != 0 {
                    for (axis_idx, dst) in inherited_axes.iter_mut().enumerate() {
                        if (missing_axes_mask & (1 << axis_idx)) != 0 {
                            dst.clone_from(&template_axes[pos][axis_idx]);
                        }
                    }
                }
            }
        }
    }

    pub fn materialize_one(&self, idx: usize) -> TimingTableData {
        if let Some(waves) = &self.frozen {
            let wave = WaveView::new(waves, idx);
            let [index_1, index_2, index_3] = [0, 1, 2].map(|axis| wave.axis(axis).to_vec());
            let (template, axis_vars) =
                wave.template().map_or((None, [None, None, None]), |data| {
                    (Some(data.0.clone()), data.1.clone())
                });
            return TimingTableData {
                name: String::from("vector"),
                sigma_type: None,
                index_1,
                index_2,
                index_3,
                values: wave.values().to_vec(),
                template,
                axis_vars,
                reference_time: wave.reference_time(),
                vectors: Vec::new(),
                compact_vectors: CcsVectorSet::default(),
                local_axes: wave.local_axes(),
                shared_text: None,
                shared_grid: None,
                encoding: None,
            };
        }
        let entry = self.entries[idx];
        let mut off = entry.data_start as usize;
        let n1 = entry.index_1_len as usize;
        let n2 = entry.index_2_len as usize;
        let n3 = entry.index_3_len as usize;
        let nv = entry.values_len as usize;
        let mut index_1 = self.pool[off..off + n1].to_vec();
        off += n1;
        let mut index_2 = self.pool[off..off + n2].to_vec();
        off += n2;
        let mut index_3 = self.pool[off..off + n3].to_vec();
        off += n3;
        let values = self.pool[off..off + nv].to_vec();

        let local_axes = [
            (entry.flags_and_template & 0x1) != 0,
            (entry.flags_and_template & 0x2) != 0,
            (entry.flags_and_template & 0x4) != 0,
        ];
        let reference_time = if (entry.flags_and_template & 0x8) != 0 {
            Some(entry.reference_time)
        } else {
            None
        };
        let slot = (entry.flags_and_template >> 4) as usize;
        let (template, axis_vars) = if slot > 0 {
            let (tname, avars, taxes) = &self.templates[slot - 1];
            if !local_axes[0] {
                index_1.clone_from(&taxes[0]);
            }
            if !local_axes[1] {
                index_2.clone_from(&taxes[1]);
            }
            if !local_axes[2] {
                index_3.clone_from(&taxes[2]);
            }
            (Some(tname.clone()), avars.clone())
        } else {
            (None, [None, None, None])
        };

        TimingTableData {
            name: String::from("vector"),
            sigma_type: None,
            index_1,
            index_2,
            index_3,
            values,
            template,
            axis_vars,
            reference_time,
            vectors: Vec::new(),
            compact_vectors: CcsVectorSet::default(),
            local_axes,
            shared_text: None,
            shared_grid: None,
            encoding: None,
        }
    }

    #[doc(hidden)]
    pub fn view_one(&self, idx: usize) -> TimingTableData {
        let Some(waves) = &self.frozen else {
            return self.materialize_one(idx);
        };
        let wave = WaveView::new(waves, idx);
        TimingTableData {
            name: String::new(),
            sigma_type: None,
            index_1: Vec::new(),
            index_2: Vec::new(),
            index_3: Vec::new(),
            values: Vec::new(),
            template: None,
            axis_vars: [None, None, None],
            reference_time: wave.reference_time(),
            vectors: Vec::new(),
            compact_vectors: CcsVectorSet::default(),
            local_axes: wave.local_axes(),
            shared_text: None,
            shared_grid: None,
            encoding: Some(Box::new(TableEncoding::Wave(wave))),
        }
    }

    pub fn materialize_all(&self) -> Vec<TimingTableData> {
        (0..self.len()).map(|i| self.materialize_one(i)).collect()
    }
}

#[derive(Debug, Clone)]
pub struct CcsnStageData {
    pub name: String,
    pub is_inverting: Option<String>,
    pub is_needed: Option<String>,
    pub is_pass_gate: Option<String>,
    pub stage_type: Option<String>,
    pub miller_cap_rise: Option<f64>,
    pub miller_cap_fall: Option<f64>,
    pub when: Option<String>,
    pub mode: Option<String>,
    pub dc_current: Option<TimingTableData>,
    pub output_voltage_rise: Vec<TimingTableData>,
    pub output_voltage_fall: Vec<TimingTableData>,
    #[doc(hidden)]
    pub compact_output_voltage_rise: CcsVectorSet,
    #[doc(hidden)]
    pub compact_output_voltage_fall: CcsVectorSet,
}

#[derive(Debug, Clone)]
pub struct TimingTableData {
    pub name: String,
    /// LVF `sigma_type` (`early`, `late`, `early_and_late`); `None` for a
    /// nominal table. Sigma tables default to `early_and_late` when the
    /// attribute is absent.
    pub sigma_type: Option<String>,
    pub index_1: Vec<f64>,
    pub index_2: Vec<f64>,
    pub index_3: Vec<f64>,
    pub values: Vec<f64>,
    pub template: Option<String>,
    /// Axis variable names resolved from the table's template:
    /// [index_1 role, index_2 role, index_3 role].
    pub axis_vars: [Option<String>; 3],
    pub reference_time: Option<f64>,
    pub vectors: Vec<TimingTableData>,
    #[doc(hidden)]
    pub compact_vectors: CcsVectorSet,
    local_axes: [bool; 3],
    shared_text: Option<Arc<table_storage::TableText>>,
    shared_grid: Option<Arc<table_storage::Grid>>,
    encoding: Option<Box<TableEncoding>>,
}

#[derive(Debug, Clone)]
enum TableEncoding {
    Samples(Arc<PackedValues>),
    Wave(WaveView),
}

impl TimingTableData {
    #[doc(hidden)]
    pub fn table_name(&self) -> &str {
        if matches!(self.encoding.as_deref(), Some(TableEncoding::Wave(_))) {
            return "vector";
        }
        self.shared_text
            .as_ref()
            .map_or(&self.name, |text| &text.name)
    }

    #[doc(hidden)]
    pub fn table_sigma_type(&self) -> Option<&str> {
        self.shared_text
            .as_ref()
            .map_or(&self.sigma_type, |text| &text.sigma_type)
            .as_deref()
    }

    #[doc(hidden)]
    pub fn table_template(&self) -> Option<&str> {
        if let Some(TableEncoding::Wave(wave)) = self.encoding.as_deref() {
            return wave.template().map(|template| template.0.as_str());
        }
        self.shared_text
            .as_ref()
            .map_or(&self.template, |text| &text.template)
            .as_deref()
    }

    #[doc(hidden)]
    pub fn table_axis_vars(&self) -> &[Option<String>; 3] {
        if let Some(TableEncoding::Wave(wave)) = self.encoding.as_deref() {
            return wave
                .template()
                .map_or(&self.axis_vars, |template| &template.1);
        }
        self.shared_text
            .as_ref()
            .map_or(&self.axis_vars, |text| &text.axis_vars)
    }

    #[doc(hidden)]
    pub fn table_axes(&self) -> [&[f64]; 3] {
        if let Some(TableEncoding::Wave(wave)) = self.encoding.as_deref() {
            return [0, 1, 2].map(|axis| wave.axis(axis));
        }
        match &self.shared_grid {
            Some(grid) => grid.each_ref().map(|axis| axis.as_ref()),
            None => [&self.index_1, &self.index_2, &self.index_3],
        }
    }

    #[doc(hidden)]
    pub fn table_axis(&self, axis: usize) -> &[f64] {
        if let Some(TableEncoding::Wave(wave)) = self.encoding.as_deref() {
            return wave.axis(axis);
        }
        self.table_axes()[axis]
    }

    #[doc(hidden)]
    pub fn table_axis_lengths(&self) -> [usize; 3] {
        if let Some(TableEncoding::Wave(wave)) = self.encoding.as_deref() {
            return wave.axis_lengths();
        }
        self.table_axes().map(<[f64]>::len)
    }

    #[doc(hidden)]
    pub fn table_values(&self) -> FloatValues<'_> {
        match self.encoding.as_deref() {
            Some(TableEncoding::Samples(values)) => FloatValues::Packed(&**values),
            Some(TableEncoding::Wave(wave)) => wave.values(),
            None => FloatValues::Raw(&self.values),
        }
    }

    #[inline]
    #[doc(hidden)]
    pub fn has_vectors(&self) -> bool {
        !self.vectors.is_empty() || !self.compact_vectors.is_empty()
    }

    pub(crate) fn materialize_compact_vectors(&mut self) {
        if !self.compact_vectors.is_empty() {
            self.vectors = self.compact_vectors.materialize_all();
            self.compact_vectors = CcsVectorSet::default();
        }
        for v in &mut self.vectors {
            v.materialize_compact_vectors();
        }
    }
}

impl CellData {
    pub(crate) fn materialize_compact_vectors(&mut self) {
        fn mat_stages(stages: &mut [CcsnStageData]) {
            for stage in stages {
                if let Some(dc) = stage.dc_current.as_mut() {
                    dc.materialize_compact_vectors();
                }
                if !stage.compact_output_voltage_rise.is_empty() {
                    stage.output_voltage_rise = stage.compact_output_voltage_rise.materialize_all();
                    stage.compact_output_voltage_rise = CcsVectorSet::default();
                }
                if !stage.compact_output_voltage_fall.is_empty() {
                    stage.output_voltage_fall = stage.compact_output_voltage_fall.materialize_all();
                    stage.compact_output_voltage_fall = CcsVectorSet::default();
                }
            }
        }
        fn mat_arcs(arcs: &mut [TimingArcData]) {
            for arc in arcs {
                for t in &mut arc.tables {
                    t.materialize_compact_vectors();
                }
                for t in &mut arc.sigma_tables {
                    t.materialize_compact_vectors();
                }
                mat_stages(&mut arc.ccsn_stages);
            }
        }
        fn mat_pins(pins: &mut [PinData]) {
            for pin in pins {
                mat_arcs(&mut pin.timing_arcs);
                mat_stages(&mut pin.ccsn_stages);
            }
        }
        mat_pins(&mut self.pins);
        for bus in &mut self.buses {
            mat_pins(&mut bus.pins);
            mat_arcs(&mut bus.timing_arcs);
        }
        for bundle in &mut self.bundles {
            mat_pins(&mut bundle.pins);
            mat_arcs(&mut bundle.timing_arcs);
        }
        if let Some(tc) = self.test_cell.as_mut() {
            mat_pins(&mut tc.pins);
        }
    }
}

/// Minimum decompressed input size before engaging parallel cell parsing.
const PARALLEL_MIN_BYTES: usize = 64 * 1024;
/// Minimum selected cells before dispatching cell parsing to the thread pool.
const PARALLEL_MIN_CELLS: usize = 2;

#[doc(hidden)]
pub enum CellFilter {
    Names(HashSet<String>),
    Regex(Regex),
    WidenedRegex {
        regex: Regex,
        original: String,
        widened: String,
    },
}

fn lookaround_prefix_len(rest: &str) -> Option<usize> {
    if rest.starts_with("(?=") || rest.starts_with("(?!") {
        Some(3)
    } else if rest.starts_with("(?<=") || rest.starts_with("(?<!") {
        Some(4)
    } else {
        None
    }
}

fn skip_char_class(pattern: &str, start: usize) -> Option<usize> {
    let bytes = pattern.as_bytes();
    let mut i = start + 1;
    if i < bytes.len() && bytes[i] == b'^' {
        i += 1;
    }
    if i < bytes.len() && bytes[i] == b']' {
        i += 1;
    }
    let mut depth = 1usize;
    while i < bytes.len() {
        match bytes[i] {
            b'\\' => {
                i += 1;
                if i < bytes.len() {
                    let ch = pattern[i..].chars().next()?;
                    i += ch.len_utf8();
                }
            }
            b'[' => {
                depth += 1;
                i += 1;
            }
            b']' => {
                depth -= 1;
                i += 1;
                if depth == 0 {
                    return Some(i);
                }
            }
            _ => {
                let ch = pattern[i..].chars().next()?;
                i += ch.len_utf8();
            }
        }
    }
    None
}

fn lookaround_group_end(pattern: &str, body_start: usize) -> Option<usize> {
    let bytes = pattern.as_bytes();
    let mut i = body_start;
    let mut depth = 1usize;
    while i < bytes.len() {
        match bytes[i] {
            b'\\' => {
                i += 1;
                if i < bytes.len() {
                    let ch = pattern[i..].chars().next()?;
                    i += ch.len_utf8();
                }
            }
            b'[' => {
                i = skip_char_class(pattern, i)?;
            }
            b'(' => {
                depth += 1;
                i += 1;
            }
            b')' => {
                depth -= 1;
                i += 1;
                if depth == 0 {
                    return Some(i);
                }
            }
            _ => {
                let ch = pattern[i..].chars().next()?;
                i += ch.len_utf8();
            }
        }
    }
    None
}

/// Skip a repetition operator attached to a removed look-around group. A
/// leftover quantifier would bind to the preceding atom and could narrow the
/// widened regex.
fn skip_quantifier(pattern: &str, start: usize) -> usize {
    let bytes = pattern.as_bytes();
    let Some(&first) = bytes.get(start) else {
        return start;
    };
    if matches!(first, b'*' | b'+' | b'?') {
        let mut end = start + 1;
        if bytes.get(end).is_some_and(|b| matches!(b, b'?' | b'+')) {
            end += 1;
        }
        return end;
    }
    if first != b'{' {
        return start;
    }
    let mut i = start + 1;
    let mut digits = 0usize;
    while let Some(&byte) = bytes.get(i) {
        if byte.is_ascii_digit() {
            digits += 1;
            i += 1;
        } else if byte == b',' {
            i += 1;
        } else {
            break;
        }
    }
    if digits == 0 || bytes.get(i) != Some(&b'}') {
        return start;
    }
    let mut end = i + 1;
    if bytes.get(end).is_some_and(|b| matches!(b, b'?' | b'+')) {
        end += 1;
    }
    end
}

/// Remove look-around groups from a pattern. Removing an assertion only widens
/// what the remaining regex matches, so the result is a safe prefilter for the
/// original Python `re` pattern. Returns `None` when there is nothing to remove
/// or the pattern's groups are unbalanced.
fn strip_lookaround(pattern: &str) -> Option<String> {
    let bytes = pattern.as_bytes();
    let mut out = String::with_capacity(pattern.len());
    let mut i = 0;
    let mut changed = false;
    while i < bytes.len() {
        match bytes[i] {
            b'\\' => {
                let start = i;
                i += 1;
                if i < bytes.len() {
                    let ch = pattern[i..].chars().next()?;
                    i += ch.len_utf8();
                }
                out.push_str(&pattern[start..i]);
            }
            b'[' => {
                let end = skip_char_class(pattern, i)?;
                out.push_str(&pattern[i..end]);
                i = end;
            }
            b'(' => {
                if let Some(prefix_len) = lookaround_prefix_len(&pattern[i..]) {
                    i = lookaround_group_end(pattern, i + prefix_len)?;
                    i = skip_quantifier(pattern, i);
                    changed = true;
                } else {
                    out.push('(');
                    i += 1;
                }
            }
            _ => {
                let ch = pattern[i..].chars().next()?;
                out.push(ch);
                i += ch.len_utf8();
            }
        }
    }
    changed.then_some(out)
}

impl CellFilter {
    pub fn regex(pattern: &str) -> Result<Self, regex::Error> {
        match Regex::new(pattern) {
            Ok(regex) => Ok(Self::Regex(regex)),
            Err(err) if err.to_string().contains("look-around") => {
                let widened = strip_lookaround(pattern).ok_or(err)?;
                let regex = Regex::new(&widened)?;
                Ok(Self::WidenedRegex {
                    regex,
                    original: pattern.to_string(),
                    widened,
                })
            }
            Err(err) => Err(err),
        }
    }

    /// `(original, widened)` when unsupported look-around was removed.
    pub fn widened_patterns(&self) -> Option<(&str, &str)> {
        match self {
            Self::WidenedRegex {
                original, widened, ..
            } => Some((original, widened)),
            _ => None,
        }
    }

    fn matches(&self, name: &str) -> bool {
        match self {
            Self::Names(names) => names.contains(name),
            Self::Regex(regex) | Self::WidenedRegex { regex, .. } => regex.is_match(name),
        }
    }
}

#[doc(hidden)]
pub fn parse_file_document(
    path: &str,
    filter: Option<HashSet<String>>,
    skip_tables: bool,
) -> Result<Document, ParseLoadError> {
    parse_file_document_with_progress(path, filter, skip_tables, None)
}

#[doc(hidden)]
pub fn parse_file_document_with_progress(
    path: &str,
    filter: Option<HashSet<String>>,
    skip_tables: bool,
    progress: Option<&ParseProgress>,
) -> Result<Document, ParseLoadError> {
    parse_file_document_filtered(
        path,
        filter.map(CellFilter::Names).as_ref(),
        skip_tables,
        progress,
    )
}

#[doc(hidden)]
pub fn parse_file_document_filtered(
    path: &str,
    filter: Option<&CellFilter>,
    skip_tables: bool,
    progress: Option<&ParseProgress>,
) -> Result<Document, ParseLoadError> {
    parse_file_document_inner(
        path,
        filter,
        TableLoading::new(skip_tables, false),
        progress,
        true,
        None,
        MemoryMode::Fast,
        None,
    )
}

#[doc(hidden)]
pub fn parse_file_document_for_binding(
    path: &str,
    filter: Option<&CellFilter>,
    skip_tables: bool,
    progress: Option<&ParseProgress>,
) -> Result<Document, ParseLoadError> {
    parse_file_document_for_binding_with_limit(path, filter, skip_tables, progress, None)
}

#[doc(hidden)]
pub fn parse_file_document_for_binding_with_limit(
    path: &str,
    filter: Option<&CellFilter>,
    skip_tables: bool,
    progress: Option<&ParseProgress>,
    max_memory_bytes: Option<usize>,
) -> Result<Document, ParseLoadError> {
    parse_file_document_for_binding_with_options(
        path,
        filter,
        skip_tables,
        None,
        progress,
        max_memory_bytes,
    )
}

#[doc(hidden)]
pub fn parse_file_document_for_binding_with_options(
    path: &str,
    filter: Option<&CellFilter>,
    skip_tables: bool,
    skip_kinds: Option<Vec<String>>,
    progress: Option<&ParseProgress>,
    max_memory_bytes: Option<usize>,
) -> Result<Document, ParseLoadError> {
    parse_file_document_for_binding_with_mode(
        path,
        filter,
        skip_tables,
        skip_kinds,
        progress,
        max_memory_bytes,
        MemoryMode::Fast,
        None,
    )
}

/// `parse_file_document_for_binding_with_options` with a [`MemoryMode`] and
/// an optional cell-range index directory.
#[doc(hidden)]
pub fn parse_file_document_for_binding_with_mode(
    path: &str,
    filter: Option<&CellFilter>,
    skip_tables: bool,
    skip_kinds: Option<Vec<String>>,
    progress: Option<&ParseProgress>,
    max_memory_bytes: Option<usize>,
    memory: MemoryMode,
    index_dir: Option<&Path>,
) -> Result<Document, ParseLoadError> {
    let requested = match skip_kinds.as_deref() {
        Some(kinds) => Some(TableSkip::from_kinds(kinds).map_err(ParseLoadError::SkipKinds)?),
        None => None,
    };
    let tables = if skip_tables {
        TableLoading::new(true, true)
    } else {
        TableLoading::with_skip(requested.unwrap_or_default(), true)
    };
    parse_file_document_inner(
        path,
        filter,
        tables,
        progress,
        true,
        max_memory_bytes,
        memory,
        index_dir,
    )
}

const SKIP_KIND_ALIASES: &[&str] = &[
    "ccsn",
    "output_current",
    "ccst",
    "ccsp",
    "driver_waveform",
    "internal_power",
    "constraint",
    "ocv_sigma",
    "cell_delay",
    "transition",
    "retaining",
    "receiver_capacitance",
    "electromigration",
    "dynamic_current",
];

fn sigma_kind_base(kind: &str) -> Option<&str> {
    [
        "ocv_sigma_",
        "ocv_mean_shift_",
        "ocv_std_dev_",
        "ocv_skewness_",
    ]
    .iter()
    .find_map(|prefix| kind.strip_prefix(prefix))
}

fn is_known_skip_kind(kind: &str) -> bool {
    SKIP_KIND_ALIASES.contains(&kind)
        || is_timing_table_group(kind)
        || is_power_table_group(kind)
        || is_ccsn_stage_group(kind)
        || matches!(
            kind,
            "dc_current"
                | "output_voltage_rise"
                | "output_voltage_fall"
                | "propagated_noise_high"
                | "propagated_noise_low"
                | "normalized_driver_waveform"
                | "vector"
                | "em_max_toggle_rate"
                | "em_max_capacitance"
                | "em_max_transition"
        )
        || sigma_kind_base(kind).is_some_and(|base| {
            !base.is_empty()
                && (is_timing_table_group(base)
                    || is_power_table_group(base)
                    || is_ccsn_stage_group(base)
                    || matches!(
                        base,
                        "dc_current"
                            | "output_voltage_rise"
                            | "output_voltage_fall"
                            | "propagated_noise_high"
                            | "propagated_noise_low"
                    ))
        })
}

/// Which Liberty table groups are skipped, by family alias or exact group name.
/// The skipped group bodies are byte-skipped while their structural containers
/// (arcs, internal_power groups, CCSN stage metadata) remain, matching
/// `skip_tables=True` when every kind is skipped.
#[doc(hidden)]
#[derive(Clone, Debug, Default)]
pub struct TableSkip {
    skip_all: bool,
    cell_delay: bool,
    transition: bool,
    constraint: bool,
    output_current: bool,
    ccst: bool,
    ccsp: bool,
    retaining: bool,
    receiver_capacitance: bool,
    internal_power: bool,
    ocv_sigma: bool,
    ccsn: bool,
    driver_waveform: bool,
    dynamic_current: bool,
    electromigration: bool,
    names: Option<Arc<HashSet<String>>>,
}

impl TableSkip {
    pub fn all() -> Self {
        Self {
            skip_all: true,
            ..Self::default()
        }
    }

    pub fn from_kinds(kinds: &[String]) -> Result<Self, String> {
        let mut skip = Self::default();
        let mut names = HashSet::new();
        for kind in kinds {
            match kind.as_str() {
                "cell_delay" => skip.cell_delay = true,
                "transition" => skip.transition = true,
                "constraint" => skip.constraint = true,
                "output_current" => skip.output_current = true,
                "ccst" => skip.ccst = true,
                "ccsp" => skip.ccsp = true,
                "retaining" => skip.retaining = true,
                "receiver_capacitance" => skip.receiver_capacitance = true,
                "internal_power" => skip.internal_power = true,
                "ocv_sigma" => skip.ocv_sigma = true,
                "ccsn" => skip.ccsn = true,
                "driver_waveform" => skip.driver_waveform = true,
                "dynamic_current" => skip.dynamic_current = true,
                "electromigration" => skip.electromigration = true,
                _ if is_known_skip_kind(kind) => {
                    names.insert(kind.clone());
                }
                _ => {
                    return Err(format!(
                        "unknown skip kind {kind:?}; valid family aliases are: {}; \
                         exact table group names (including ocv_* and em_* groups) \
                         are also accepted",
                        SKIP_KIND_ALIASES.join(", ")
                    ));
                }
            }
        }
        if !names.is_empty() {
            skip.names = Some(Arc::new(names));
        }
        Ok(skip)
    }

    #[inline]
    fn has_name(&self, name: &str) -> bool {
        self.names
            .as_ref()
            .is_some_and(|names| names.contains(name))
    }

    #[inline]
    pub(super) fn skips_all(&self) -> bool {
        self.skip_all
    }

    #[inline]
    fn skip_timing_table(&self, name: &str) -> bool {
        if self.skip_all {
            return true;
        }
        let family = match name {
            "cell_rise" | "cell_fall" => self.cell_delay,
            "rise_transition" | "fall_transition" => self.transition,
            "rise_constraint" | "fall_constraint" => self.constraint,
            "output_current_rise" | "output_current_fall" => self.output_current,
            "ccst_rise" | "ccst_fall" => self.ccst,
            "ccsp_rise" | "ccsp_fall" => self.ccsp,
            "retaining_rise" | "retaining_fall" | "retain_rise_slew" | "retain_fall_slew" => {
                self.retaining
            }
            "receiver_capacitance1_rise"
            | "receiver_capacitance1_fall"
            | "receiver_capacitance2_rise"
            | "receiver_capacitance2_fall" => self.receiver_capacitance,
            _ => false,
        };
        family || self.has_name(name)
    }

    #[inline]
    fn skip_sigma_table(&self, name: &str, inside_internal_power: bool) -> bool {
        self.skip_all
            || self.ocv_sigma
            || (inside_internal_power && self.internal_power)
            || self.has_name(name)
    }

    #[inline]
    fn skip_power_table(&self, name: &str) -> bool {
        self.skip_all || self.internal_power || self.has_name(name)
    }

    #[inline]
    fn skip_ccsn_leaf(&self, stage: &str, leaf: &str) -> bool {
        self.skip_all || self.ccsn || self.has_name(stage) || self.has_name(leaf)
    }

    #[inline]
    fn skip_driver_waveform(&self) -> bool {
        self.skip_all || self.driver_waveform || self.has_name("normalized_driver_waveform")
    }

    #[inline]
    fn skip_dynamic_current_vector(&self) -> bool {
        self.skip_all
            || self.dynamic_current
            || self.has_name("vector")
            || self.has_name("dynamic_current")
    }

    #[inline]
    fn skip_vector_group(&self) -> bool {
        self.skip_all || self.has_name("vector")
    }

    #[inline]
    fn skip_electromigration_table(&self, name: &str) -> bool {
        self.skip_all || self.electromigration || self.has_name(name)
    }
}

#[derive(Clone)]
struct TableLoading {
    skip: TableSkip,
    compact: bool,
}

impl TableLoading {
    fn new(skip_tables: bool, compact: bool) -> Self {
        if skip_tables {
            Self::with_skip(TableSkip::all(), false)
        } else {
            Self::with_skip(TableSkip::default(), compact)
        }
    }

    fn with_skip(skip: TableSkip, compact: bool) -> Self {
        Self { skip, compact }
    }

    fn skip(&self) -> &TableSkip {
        &self.skip
    }

    fn compact(&self) -> bool {
        self.compact
    }

    #[cfg(test)]
    fn raw() -> Self {
        Self::new(false, false)
    }

    #[cfg(test)]
    fn skip_all() -> Self {
        Self::new(true, false)
    }
}

fn parse_file_document_inner(
    path: &str,
    filter: Option<&CellFilter>,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
    max_memory_bytes: Option<usize>,
    memory: MemoryMode,
    index_dir: Option<&Path>,
) -> Result<Document, ParseLoadError> {
    let memory = match (memory, max_memory_bytes) {
        (MemoryMode::Auto, Some(limit)) => {
            let floor = input_info(Path::new(path))
                .ok()
                .and_then(|info| info.floor_bytes());
            let room = (limit as u64).saturating_sub(process_rss_bytes().unwrap_or(0) as u64);
            if floor.is_some_and(|floor| floor > room) {
                MemoryMode::Low
            } else {
                MemoryMode::Fast
            }
        }
        (MemoryMode::Auto, None) => MemoryMode::Fast,
        (mode, _) => mode,
    };
    let result = parse_file_document_limited(
        path,
        filter,
        tables,
        progress,
        digest,
        max_memory_bytes,
        memory,
        index_dir,
    );
    // A large parse (or one stopped at its memory ceiling) frees far more
    // than it keeps: hand that back to the OS instead of leaving it resident.
    let large = std::fs::metadata(path)
        .is_ok_and(|meta| meta.len() >= crate::alloc::RELEASE_AFTER_INPUT_BYTES);
    if large {
        crate::alloc::release_free_memory();
    }
    result
}

fn parse_file_document_limited(
    path: &str,
    filter: Option<&CellFilter>,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
    max_memory_bytes: Option<usize>,
    memory: MemoryMode,
    index_dir: Option<&Path>,
) -> Result<Document, ParseLoadError> {
    let Some(limit) = max_memory_bytes else {
        return parse_file_document_unlimited(
            path, filter, tables, progress, digest, memory, index_dir,
        );
    };
    let owned_progress;
    let progress = match progress {
        Some(progress) => progress,
        None => {
            owned_progress = ParseProgress::default();
            &owned_progress
        }
    };
    memory::parse_with_limit(limit, progress, || {
        parse_file_document_unlimited(
            path,
            filter,
            tables,
            Some(progress),
            digest,
            memory,
            index_dir,
        )
    })
}

fn parse_file_document_unlimited(
    path: &str,
    filter: Option<&CellFilter>,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
    memory: MemoryMode,
    index_dir: Option<&Path>,
) -> Result<Document, ParseLoadError> {
    let indexed = match (index_dir, filter) {
        (Some(dir), Some(filter)) => range_index::parse_indexed(
            Path::new(path),
            filter,
            tables.clone(),
            progress,
            digest,
            dir,
        )?
        .map(|(document, _)| document),
        _ => None,
    };
    if indexed.is_some() || memory == MemoryMode::Low {
        let mut document = match indexed {
            Some(document) => document,
            None => streaming::parse_streaming(
                Path::new(path),
                filter,
                tables.clone(),
                progress,
                digest,
            )?,
        };
        if tables.compact() {
            document
                .share_table_storage(progress)
                .map_err(ParseLoadError::Parse)?;
        }
        document.source_path = Some(path.to_string());
        return Ok(document);
    }
    let parallel = crate::threads::budget() > 1;
    let file_path = Path::new(path);
    let loaded = read_file_classified(file_path, progress, digest).map_err(ParseLoadError::Io)?;
    let parse_slice = |data: &[u8], hash_source| {
        parse_slice_document(
            data,
            filter,
            tables.clone(),
            parallel,
            progress,
            hash_source,
        )
        .map_err(ParseLoadError::Parse)
    };
    let check = || ParseProgress::check_io(progress).map_err(ParseLoadError::Io);
    let parse_gzip = |compressed: &[u8]| {
        if parallel
            && let Some(document) =
                gzip_pipe::try_parse_gzip_pipelined(compressed, filter, tables.clone(), progress)?
        {
            return Ok(document);
        }
        check()?;
        if let Some(p) = progress {
            // The speculative gzip pipeline may have processed a prefix.
            p.source_len.store(0, Relaxed);
            p.scanned.store(0, Relaxed);
            p.parsed.store(0, Relaxed);
        }
        let data =
            gzip_pipe::decompress_gzip_slice(compressed, progress).map_err(ParseLoadError::Io)?;
        parse_slice(&data, true)
    };
    let mut document = match loaded {
        LoadedFile::Plain(data, Some(digest)) => {
            let mut document = parse_slice(&data, false)?;
            document.digest = Some(digest);
            document
        }
        LoadedFile::Plain(data, None) if digest => {
            let (mut document, digest) =
                crate::input::with_digest(&data, || parse_slice(&data, false), check)?;
            document.digest = Some(digest);
            document
        }
        LoadedFile::Gzip(data) if digest => {
            let (mut document, digest) =
                crate::input::with_digest(&data, || parse_gzip(&data), check)?;
            document.digest = Some(digest);
            document
        }
        LoadedFile::Plain(data, None) => parse_slice(&data, true)?,
        LoadedFile::Gzip(data) => parse_gzip(&data)?,
    };
    if tables.compact() {
        document
            .share_table_storage(progress)
            .map_err(ParseLoadError::Parse)?;
    }
    document.source_path = Some(path.to_string());
    Ok(document)
}

fn parse_slice_document(
    data: &[u8],
    filter: Option<&CellFilter>,
    tables: TableLoading,
    parallel: bool,
    progress: Option<&ParseProgress>,
    hash_source: bool,
) -> Result<Document, ParseError> {
    ParseProgress::check_parse(progress)?;
    if let Some(p) = progress {
        p.source_len.store(data.len(), Relaxed);
    }
    if !parallel || data.len() < PARALLEL_MIN_BYTES {
        let mut parser = Parser::from_slice_with_skip(data, filter, tables.skip().clone())?;
        parser.pack_cell_tables = tables.compact();
        if let Some(p) = progress {
            p.scanned.store(data.len(), Relaxed);
            parser.lexer.progress = Some(ProgressCursor::new(p, &p.parsed, 0));
        }
        let mut document = parser.parse_document()?;
        document.source_len = data.len();
        document.source_hash = hash_source.then(|| simd_scan::fast_source_hash(data, false));
        return Ok(document);
    }

    let mut parser = Parser::from_slice_with_skip(data, filter, tables.skip().clone())?;
    if let Some(p) = progress {
        parser.lexer.progress = Some(ProgressCursor::new(p, &p.scanned, 0));
    }
    parser.deferred_cells = Some(Vec::new());
    parser.deferred_scaled_cells = Some(Vec::new());
    let mut document = parser.parse_document()?;
    let deferred = parser.deferred_cells.take().unwrap_or_default();
    let deferred_scaled = parser.deferred_scaled_cells.take().unwrap_or_default();
    document.cell_spans = deferred
        .iter()
        .map(|cell| (cell.name.clone(), cell.item_start, cell.body_end))
        .collect();
    document.source_len = data.len();

    let units = document.units;
    let templates = &document.templates;
    let template_axes = &document.template_axes;
    let template_index = TemplateIndex::new(templates);

    if deferred.len() + deferred_scaled.len() < PARALLEL_MIN_CELLS {
        document.source_hash = hash_source.then(|| simd_scan::fast_source_hash(data, true));
        let mut cells = Vec::with_capacity(deferred.len());
        for cell in deferred {
            cells.push(parse_deferred_cell(
                data,
                cell,
                tables.clone(),
                units,
                templates,
                template_axes,
                &template_index,
                progress,
            )?);
        }
        document.cells = cells;
        let mut scaled_cells = Vec::with_capacity(deferred_scaled.len());
        for cell in deferred_scaled {
            scaled_cells.push(parse_deferred_scaled_cell(
                data,
                cell,
                tables.clone(),
                units,
                templates,
                template_axes,
                &template_index,
                progress,
            )?);
        }
        document.scaled_cells = scaled_cells;
        let style = document.bus_naming_style();
        let library_bus_types = document.bus_types.clone();
        resolve_bus_types(&mut document.cells, &library_bus_types, &style);
        resolve_bus_types_in(
            document.scaled_cells.iter_mut().map(|(_, cell)| cell),
            &library_bus_types,
            &style,
        );
        return Ok(document);
    }

    let (source_hash, (cell_results, scaled_results)) = crate::threads::install(|| {
        rayon::join(
            || hash_source.then(|| simd_scan::fast_source_hash(data, true)),
            || {
                rayon::join(
                    || {
                        deferred
                            .into_par_iter()
                            .map(|cell| {
                                parse_deferred_cell(
                                    data,
                                    cell,
                                    tables.clone(),
                                    units,
                                    templates,
                                    template_axes,
                                    &template_index,
                                    progress,
                                )
                            })
                            .collect::<Vec<Result<CellData, ParseError>>>()
                    },
                    || {
                        deferred_scaled
                            .into_par_iter()
                            .map(|cell| {
                                parse_deferred_scaled_cell(
                                    data,
                                    cell,
                                    tables.clone(),
                                    units,
                                    templates,
                                    template_axes,
                                    &template_index,
                                    progress,
                                )
                            })
                            .collect::<Vec<Result<(String, CellData), ParseError>>>()
                    },
                )
            },
        )
    });

    let mut cells = Vec::with_capacity(cell_results.len());
    for result in cell_results {
        cells.push(result?);
    }
    document.cells = cells;
    let mut scaled_cells = Vec::with_capacity(scaled_results.len());
    for result in scaled_results {
        scaled_cells.push(result?);
    }
    document.scaled_cells = scaled_cells;
    document.source_hash = source_hash;
    let style = document.bus_naming_style();
    let library_bus_types = document.bus_types.clone();
    resolve_bus_types(&mut document.cells, &library_bus_types, &style);
    resolve_bus_types_in(
        document.scaled_cells.iter_mut().map(|(_, cell)| cell),
        &library_bus_types,
        &style,
    );
    Ok(document)
}

fn parse_deferred_cell(
    data: &[u8],
    cell: DeferredCell,
    tables: TableLoading,
    units: UnitContext,
    templates: &[(String, [Option<String>; 3])],
    template_axes: &[[Vec<f64>; 3]],
    template_index: &TemplateIndex<'_>,
    progress: Option<&ParseProgress>,
) -> Result<CellData, ParseError> {
    ParseProgress::check_parse(progress)?;
    let mut parser = Parser::from_subslice_with_skip(
        data,
        cell.body_start,
        cell.body_end,
        tables.skip().clone(),
    )?;
    if let Some(p) = progress {
        parser.lexer.progress = Some(ProgressCursor::new(p, &p.parsed, cell.body_start));
    }
    let (mut parsed, _) = parser.parse_cell_body(cell.name)?;
    if let Some(cursor) = parser.lexer.progress.as_mut() {
        cursor.publish(cell.body_end)?;
    }
    apply_units(std::slice::from_mut(&mut parsed), units);
    resolve_table_templates_indexed(
        std::slice::from_mut(&mut parsed),
        templates,
        template_axes,
        template_index,
    );
    if tables.compact() {
        table_storage::pack_cell(&mut parsed, progress)?;
    }
    Ok(parsed)
}

fn parse_deferred_scaled_cell(
    data: &[u8],
    cell: DeferredScaledCell,
    tables: TableLoading,
    units: UnitContext,
    templates: &[(String, [Option<String>; 3])],
    template_axes: &[[Vec<f64>; 3]],
    template_index: &TemplateIndex<'_>,
    progress: Option<&ParseProgress>,
) -> Result<(String, CellData), ParseError> {
    let operating_condition = cell.operating_condition;
    let parsed = parse_deferred_cell(
        data,
        DeferredCell {
            name: cell.name,
            item_start: 0,
            body_start: cell.body_start,
            body_end: cell.body_end,
        },
        tables.clone(),
        units,
        templates,
        template_axes,
        template_index,
        progress,
    )?;
    Ok((operating_condition, parsed))
}

/// Return the sequential classification of the first group per name in file order.
#[doc(hidden)]
pub fn sequential_flags(path: &str) -> Result<Vec<(String, bool)>, ParseLoadError> {
    let reader = open_input(path).map_err(ParseLoadError::Io)?;
    let mut parser = Parser::new(reader, None, true).map_err(ParseLoadError::Parse)?;
    parser.project_cells = true;
    let doc = parser.parse_document().map_err(ParseLoadError::Parse)?;
    let mut seen = HashSet::new();
    Ok(doc
        .cells
        .into_iter()
        .filter_map(|cell| {
            seen.insert(cell.name.clone())
                .then(|| (cell.name, !cell.ffs.is_empty() || !cell.latches.is_empty()))
        })
        .collect())
}

/// Encode the lexer's token stream as strings (`W<value>` for words, `S<char>`
/// for symbols). Comments and whitespace are not tokens, so two files with
/// equal token streams parse identically — the basis for `liberty-format`'s
/// functional-transparency guarantee.
#[doc(hidden)]
pub fn lex_all(reader: Box<dyn Read + '_>) -> Result<Vec<String>, ParseError> {
    let mut lexer = Lexer::new(reader)?;
    let mut out = Vec::new();
    while let Some(tok) = lexer.next_token()? {
        match tok.kind {
            TokenKind::Word(v) => out.push(format!("W{v}")),
            TokenKind::Borrowed(b) => out.push(format!("W{}", String::from_utf8_lossy(b))),
            TokenKind::Symbol(b) => out.push(format!("S{}", b as char)),
        }
    }
    Ok(out)
}

/// Compare token kinds and text without retaining the two token streams.
#[doc(hidden)]
pub fn compare_token_streams(
    before: Box<dyn Read + '_>,
    after: Box<dyn Read + '_>,
) -> Result<(bool, usize, usize), ParseError> {
    let mut before = Lexer::new(before)?;
    let mut after = Lexer::new(after)?;
    let mut after = std::iter::from_fn(|| after.next_token().transpose()).fuse();
    let mut equal = true;
    let (mut before_count, mut after_count) = (0, 0);
    let mut after_error = None;
    while let Some(left) = before.next_token()? {
        before_count += 1;
        if after_error.is_none() {
            match after.next() {
                Some(Ok(right)) => {
                    after_count += 1;
                    equal = equal && left.kind == right.kind;
                }
                Some(Err(err)) => after_error = Some(err),
                None => equal = false,
            }
        }
    }
    // The original verification tokenized the whole input first. A malformed
    // input therefore takes precedence over any error in the reindented text.
    if let Some(err) = after_error {
        return Err(err);
    }
    for token in after {
        token?;
        after_count += 1;
        equal = false;
    }
    Ok((equal, before_count, after_count))
}

#[doc(hidden)]
pub fn table_position(table: &TimingTableData, idx: usize) -> (usize, usize, usize) {
    table_position_for_axes(table.table_axes(), idx)
}

#[inline]
#[doc(hidden)]
pub fn table_position_for_axes(
    [axis_1, axis_2, axis_3]: [&[f64]; 3],
    idx: usize,
) -> (usize, usize, usize) {
    if !axis_3.is_empty() {
        let n3 = axis_3.len();
        let n2 = axis_2.len().max(1);
        let plane = n2 * n3;
        (idx / plane, (idx % plane) / n3, idx % n3)
    } else if !axis_2.is_empty() {
        let n2 = axis_2.len();
        (idx / n2, idx % n2, 0)
    } else if !axis_1.is_empty() {
        (idx, 0, 0)
    } else {
        (0, idx, 0)
    }
}

#[doc(hidden)]
pub fn matches_opt(filter: Option<&str>, actual: &str) -> bool {
    filter.map_or(true, |value| value == actual)
}

#[doc(hidden)]
pub fn matches_opt_opt(filter: Option<&str>, actual: Option<&str>) -> bool {
    filter.map_or(true, |value| actual == Some(value))
}

#[doc(hidden)]
pub struct WhenFilter {
    query: Option<BoolExpr>,
    cache: Mutex<HashMap<String, bool>>,
}

impl WhenFilter {
    pub fn new(query: Option<&str>) -> Result<Self, String> {
        let query = query
            .map(parse_bool_expr)
            .transpose()
            .map_err(|err| format!("invalid when expression: {err}"))?;
        Ok(Self {
            query,
            cache: Mutex::new(HashMap::new()),
        })
    }

    pub fn matches(&self, actual: Option<&str>) -> bool {
        let Some(query) = &self.query else {
            return true;
        };
        let Some(actual) = actual else {
            return false;
        };
        let mut cache = self
            .cache
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Some(&result) = cache.get(actual) {
            return result;
        }
        let result = parse_bool_expr(actual).is_ok_and(|expr| bool_implies(&expr, query));
        cache.insert(actual.to_owned(), result);
        result
    }
}

#[derive(Clone, Debug)]
#[doc(hidden)]
pub enum BoolExpr<V = String> {
    Var(V),
    Const(bool),
    Not(Box<BoolExpr<V>>),
    And(Box<BoolExpr<V>>, Box<BoolExpr<V>>),
    Or(Box<BoolExpr<V>>, Box<BoolExpr<V>>),
    Xor(Box<BoolExpr<V>>, Box<BoolExpr<V>>),
}

impl<V> BoolExpr<V> {
    fn evaluate(&self, value_of: &impl Fn(&V) -> bool) -> bool {
        match self {
            Self::Var(name) => value_of(name),
            Self::Const(value) => *value,
            Self::Not(expr) => !expr.evaluate(value_of),
            Self::And(left, right) => left.evaluate(value_of) && right.evaluate(value_of),
            Self::Or(left, right) => left.evaluate(value_of) || right.evaluate(value_of),
            Self::Xor(left, right) => left.evaluate(value_of) ^ right.evaluate(value_of),
        }
    }

    fn map_vars<U>(&self, convert: &impl Fn(&V) -> U) -> BoolExpr<U> {
        let map_child = |expr: &Self| Box::new(expr.map_vars(convert));
        match self {
            Self::Var(name) => BoolExpr::Var(convert(name)),
            Self::Const(value) => BoolExpr::Const(*value),
            Self::Not(expr) => BoolExpr::Not(map_child(expr)),
            Self::And(left, right) => BoolExpr::And(map_child(left), map_child(right)),
            Self::Or(left, right) => BoolExpr::Or(map_child(left), map_child(right)),
            Self::Xor(left, right) => BoolExpr::Xor(map_child(left), map_child(right)),
        }
    }
}

impl BoolExpr {
    pub fn eval(&self, true_vars: &HashSet<String>) -> bool {
        self.evaluate(&|name| true_vars.contains(name))
    }

    pub fn collect_vars(&self, vars: &mut Vec<String>) {
        match self {
            BoolExpr::Var(name) => {
                if !vars.iter().any(|item| item == name) {
                    vars.push(name.clone());
                }
            }
            BoolExpr::Const(_) => {}
            BoolExpr::Not(expr) => expr.collect_vars(vars),
            BoolExpr::And(left, right) | BoolExpr::Or(left, right) | BoolExpr::Xor(left, right) => {
                left.collect_vars(vars);
                right.collect_vars(vars);
            }
        }
    }
}

#[doc(hidden)]
pub fn bool_implies(actual: &BoolExpr, query: &BoolExpr) -> bool {
    let mut vars = Vec::new();
    actual.collect_vars(&mut vars);
    query.collect_vars(&mut vars);
    let assignment_count = 1usize.checked_shl(vars.len() as u32).unwrap_or(0);
    if assignment_count == 0 {
        return false;
    }

    let position = |name: &String| 1usize << vars.iter().position(|item| item == name).unwrap();
    let actual = actual.map_vars(&position);
    let query = query.map_vars(&position);
    (0..assignment_count).all(|mask| {
        let value_of = |bit: &usize| mask & bit != 0;
        !actual.evaluate(&value_of) || query.evaluate(&value_of)
    })
}

#[doc(hidden)]
pub fn parse_bool_expr(input: &str) -> Result<BoolExpr, String> {
    let mut parser = BoolParser::new(input);
    let expr = parser.parse_or()?;
    parser.skip_ws();
    if parser.is_eof() {
        Ok(expr)
    } else {
        Err(format!("unexpected token at byte {}", parser.pos))
    }
}

pub(crate) struct BoolParser<'a> {
    input: &'a str,
    pos: usize,
}

impl<'a> BoolParser<'a> {
    pub fn new(input: &'a str) -> Self {
        Self { input, pos: 0 }
    }

    pub fn parse_or(&mut self) -> Result<BoolExpr, String> {
        let mut expr = self.parse_and()?;
        loop {
            self.skip_ws();
            if self.consume('|') || self.consume('+') {
                let right = self.parse_and()?;
                expr = BoolExpr::Or(Box::new(expr), Box::new(right));
            } else {
                return Ok(expr);
            }
        }
    }

    pub fn parse_xor(&mut self) -> Result<BoolExpr, String> {
        let mut expr = self.parse_not()?;
        loop {
            self.skip_ws();
            if self.consume('^') {
                let right = self.parse_not()?;
                expr = BoolExpr::Xor(Box::new(expr), Box::new(right));
            } else {
                return Ok(expr);
            }
        }
    }

    pub fn parse_and(&mut self) -> Result<BoolExpr, String> {
        let mut expr = self.parse_xor()?;
        loop {
            self.skip_ws();
            if self.consume('&') || self.consume('*') {
                let right = self.parse_xor()?;
                expr = BoolExpr::And(Box::new(expr), Box::new(right));
            } else if self.at_primary_start() {
                // Liberty Table 7-4: a space is AND, so `A B` == `A & B`. The
                // suffix `'` is excluded below, so `A'B` parses as Not(A) & B.
                let right = self.parse_xor()?;
                expr = BoolExpr::And(Box::new(expr), Box::new(right));
            } else {
                return Ok(expr);
            }
        }
    }

    /// True if the next non-whitespace char can begin a primary/`not` term,
    /// i.e. an implicit (juxtaposition) AND should be inserted here. False for
    /// the binary/suffix operators and `)` (which terminate an AND chain) and
    /// for end-of-input.
    pub fn at_primary_start(&self) -> bool {
        let mut probe = self.pos;
        while let Some(ch) = self.input[probe..].chars().next() {
            if ch.is_whitespace() {
                probe += ch.len_utf8();
            } else {
                return !matches!(ch, '|' | '+' | '^' | '&' | '*' | '\'' | ')');
            }
        }
        false
    }

    pub fn parse_not(&mut self) -> Result<BoolExpr, String> {
        self.skip_ws();
        if self.consume('!') || self.consume('~') {
            Ok(BoolExpr::Not(Box::new(self.parse_not()?)))
        } else {
            let mut expr = self.parse_primary()?;
            loop {
                self.skip_ws();
                if self.consume('\'') {
                    expr = BoolExpr::Not(Box::new(expr));
                } else {
                    return Ok(expr);
                }
            }
        }
    }

    pub fn parse_primary(&mut self) -> Result<BoolExpr, String> {
        self.skip_ws();
        if self.consume('(') {
            let expr = self.parse_or()?;
            self.skip_ws();
            if !self.consume(')') {
                return Err(format!("expected ')' at byte {}", self.pos));
            }
            return Ok(expr);
        }
        let ident = self.parse_ident()?;
        match ident.as_str() {
            "1" | "true" | "TRUE" => Ok(BoolExpr::Const(true)),
            "0" | "false" | "FALSE" => Ok(BoolExpr::Const(false)),
            _ => Ok(BoolExpr::Var(ident)),
        }
    }

    pub fn parse_ident(&mut self) -> Result<String, String> {
        self.skip_ws();
        let start = self.pos;
        while let Some(ch) = self.peek() {
            if ch.is_whitespace()
                || matches!(
                    ch,
                    '!' | '~' | '&' | '*' | '|' | '+' | '^' | '\'' | '(' | ')'
                )
            {
                break;
            }
            self.pos += ch.len_utf8();
        }
        if self.pos == start {
            Err(format!("expected identifier at byte {}", self.pos))
        } else {
            Ok(self.input[start..self.pos].to_string())
        }
    }

    pub fn skip_ws(&mut self) {
        while matches!(self.peek(), Some(ch) if ch.is_whitespace()) {
            self.pos += self.peek().unwrap().len_utf8();
        }
    }

    pub fn consume(&mut self, expected: char) -> bool {
        if self.peek() == Some(expected) {
            self.pos += expected.len_utf8();
            true
        } else {
            false
        }
    }

    pub fn peek(&self) -> Option<char> {
        self.input[self.pos..].chars().next()
    }

    pub fn is_eof(&self) -> bool {
        self.pos >= self.input.len()
    }
}

// ---- canonical / minimized boolean forms -----------------------------------
//
// Enumeration is over the *mentioned* variables (support discovery needs the
// full truth table), so the 2^n cost is bounded by this cap rather than the
// support size. Real Liberty `function`/`when` expressions use a handful of
// variables; 12 is a generous ceiling and keeps both the truth-table and the
// Quine-McCluskey minimizer fast.
#[doc(hidden)]
pub const BOOL_VAR_CAP: usize = 12;

/// Render one product term: literals sorted alphabetically by variable name,
/// each as `VAR` or `!VAR`, joined by `*`.
pub(crate) fn render_term(mut lits: Vec<(String, bool)>) -> String {
    lits.sort_by(|a, b| a.0.cmp(&b.0));
    lits.into_iter()
        .map(|(name, neg)| if neg { format!("!{name}") } else { name })
        .collect::<Vec<_>>()
        .join("*")
}

/// Canonical sum-of-minterms over the expression's *support* (vacuous variables
/// eliminated, so `A & (B | !B)` canonicalizes to `A`). Returns the sorted
/// support, the sorted product-term strings, and their `+`-joined canonical
/// string. Tautology -> "1", contradiction -> "0". `mentioned` must be the
/// sorted, cap-checked list of variables the expression names.
#[doc(hidden)]
pub fn canonical_minterm_parts(
    expr: &BoolExpr,
    mentioned: &[String],
) -> (Vec<String>, Vec<String>, String) {
    let n = mentioned.len();
    let rows = 1usize << n;

    // Full truth table over mentioned vars; mentioned[0] is the MSB.
    let mut outputs = vec![false; rows];
    for (mask, out) in outputs.iter_mut().enumerate() {
        let mut true_vars = HashSet::new();
        for (i, name) in mentioned.iter().enumerate() {
            if (mask >> (n - 1 - i)) & 1 == 1 {
                true_vars.insert(name.clone());
            }
        }
        *out = expr.eval(&true_vars);
    }

    // Support: a var is kept iff flipping only it changes the output somewhere.
    let mut in_support = vec![false; n];
    for (j, sup) in in_support.iter_mut().enumerate() {
        let jbit = n - 1 - j;
        for mask in 0..rows {
            if (mask >> jbit) & 1 == 0 && outputs[mask] != outputs[mask | (1 << jbit)] {
                *sup = true;
                break;
            }
        }
    }
    let support: Vec<String> = mentioned
        .iter()
        .zip(&in_support)
        .filter(|&(_, &keep)| keep)
        .map(|(name, _)| name.clone())
        .collect();

    if !outputs.iter().any(|&b| b) {
        return (support, Vec::new(), "0".to_string());
    }
    if outputs.iter().all(|&b| b) {
        return (support, Vec::new(), "1".to_string());
    }

    // One product term per ON row of the support-only truth table.
    let k = support.len();
    let support_bits: Vec<usize> = support
        .iter()
        .map(|name| n - 1 - mentioned.iter().position(|m| m == name).unwrap())
        .collect();
    let mut parts: Vec<String> = Vec::new();
    for srow in 0..(1usize << k) {
        let mut mask = 0usize;
        for (s, &bitpos) in support_bits.iter().enumerate() {
            if (srow >> (k - 1 - s)) & 1 == 1 {
                mask |= 1 << bitpos;
            }
        }
        if !outputs[mask] {
            continue;
        }
        let lits: Vec<(String, bool)> = support
            .iter()
            .enumerate()
            .map(|(s, name)| (name.clone(), (srow >> (k - 1 - s)) & 1 == 0))
            .collect();
        parts.push(render_term(lits));
    }
    parts.sort();
    let canonical = parts.join(" + ");
    (support, parts, canonical)
}

/// Convert our `BoolExpr` into the minimizer crate's `Bool`, mapping variable
/// names to indices by their position in `mentioned` (XOR is expanded since the
/// crate has no XOR node).
pub(crate) fn boolexpr_to_qmc(expr: &BoolExpr, mentioned: &[String]) -> quine_mc_cluskey::Bool {
    use quine_mc_cluskey::Bool;
    match expr {
        BoolExpr::Const(true) => Bool::True,
        BoolExpr::Const(false) => Bool::False,
        BoolExpr::Var(name) => Bool::Term(mentioned.iter().position(|m| m == name).unwrap() as u8),
        BoolExpr::Not(e) => Bool::Not(Box::new(boolexpr_to_qmc(e, mentioned))),
        BoolExpr::And(l, r) => Bool::And(vec![
            boolexpr_to_qmc(l, mentioned),
            boolexpr_to_qmc(r, mentioned),
        ]),
        BoolExpr::Or(l, r) => Bool::Or(vec![
            boolexpr_to_qmc(l, mentioned),
            boolexpr_to_qmc(r, mentioned),
        ]),
        BoolExpr::Xor(l, r) => Bool::Or(vec![
            Bool::And(vec![
                boolexpr_to_qmc(l, mentioned),
                Bool::Not(Box::new(boolexpr_to_qmc(r, mentioned))),
            ]),
            Bool::And(vec![
                Bool::Not(Box::new(boolexpr_to_qmc(l, mentioned))),
                boolexpr_to_qmc(r, mentioned),
            ]),
        ]),
    }
}

pub(crate) fn collect_qmc_literals(
    b: &quine_mc_cluskey::Bool,
    mentioned: &[String],
    out: &mut Vec<(String, bool)>,
) {
    use quine_mc_cluskey::Bool;
    match b {
        Bool::Term(i) => out.push((mentioned[*i as usize].clone(), false)),
        Bool::Not(inner) => {
            if let Bool::Term(i) = inner.as_ref() {
                out.push((mentioned[*i as usize].clone(), true));
            }
        }
        Bool::And(items) => items
            .iter()
            .for_each(|it| collect_qmc_literals(it, mentioned, out)),
        _ => {}
    }
}

pub(crate) fn render_qmc_sop(b: &quine_mc_cluskey::Bool, mentioned: &[String]) -> String {
    use quine_mc_cluskey::Bool;
    match b {
        Bool::True => "1".to_string(),
        Bool::False => "0".to_string(),
        Bool::Or(terms) => {
            let mut parts: Vec<String> = terms
                .iter()
                .map(|t| {
                    let mut lits = Vec::new();
                    collect_qmc_literals(t, mentioned, &mut lits);
                    render_term(lits)
                })
                .collect();
            parts.sort();
            parts.join(" + ")
        }
        other => {
            let mut lits = Vec::new();
            collect_qmc_literals(other, mentioned, &mut lits);
            render_term(lits)
        }
    }
}

/// Minimized sum-of-products (Quine-McCluskey). `simplify()` can return several
/// equally-minimal covers; render each and pick the lexicographically smallest
/// so the result is deterministic. Constants short-circuit via `canonical`.
#[doc(hidden)]
pub fn minimized_sop(expr: &BoolExpr, mentioned: &[String], canonical: &str) -> String {
    if canonical == "0" || canonical == "1" {
        return canonical.to_string();
    }
    let mut rendered: Vec<String> = boolexpr_to_qmc(expr, mentioned)
        .simplify()
        .iter()
        .map(|sol| render_qmc_sop(sol, mentioned))
        .collect();
    rendered.sort();
    rendered
        .into_iter()
        .next()
        .unwrap_or_else(|| canonical.to_string())
}

#[doc(hidden)]
pub fn open_input(path: &str) -> io::Result<Box<dyn Read>> {
    open_input_path(Path::new(path))
}

fn open_input_path(path: &Path) -> io::Result<Box<dyn Read>> {
    Ok(crate::input::open(path)?)
}

// ---- byte-offset cell indexing (lazy-parse backend) ------------------------
//
// Scan the whole (decompressed) file once, recording the byte range of every
// top-level `cell (...) {...}` group, so the viewer can list cells and parse one
// at a time instead of parsing the entire file up front. The scanner is lexer-
// faithful about strings/comments but does *not* build any AST.

enum LoadedFile {
    Plain(Vec<u8>, Option<String>),
    Gzip(Vec<u8>),
}

// By hashing power-of-two, aligned ranges, each read worker can compute a
// complete BLAKE3 subtree. Only the rightmost range may be shorter.
#[cfg(unix)]
fn finish_digest(subtrees: &[blake3::hazmat::ChainingValue]) -> String {
    use blake3::hazmat::{ChainingValue, Mode, merge_subtrees_non_root, merge_subtrees_root};

    fn children(parts: &[ChainingValue]) -> (ChainingValue, ChainingValue) {
        fn merge(parts: &[ChainingValue]) -> ChainingValue {
            if let [only] = parts {
                return *only;
            }
            let (left, right) = children(parts);
            merge_subtrees_non_root(&left, &right, Mode::Hash)
        }
        let (left, right) = parts.split_at(parts.len().next_power_of_two() / 2);
        (merge(left), merge(right))
    }

    let (left, right) = children(subtrees);
    crate::input::format_digest(merge_subtrees_root(&left, &right, Mode::Hash))
}

/// Read `path` into memory, distinguishing local gzip files (returned still
/// compressed so `parse_file_document` can run the streaming gunzip -> parallel
/// cell pipeline or parallel BGZF decoder) from plain / custom-opener files.
fn read_file_classified(
    path: &Path,
    progress: Option<&ParseProgress>,
    digest: bool,
) -> io::Result<LoadedFile> {
    ParseProgress::check_io(progress)?;
    if let Some(mut reader) = crate::input::open_custom(path)? {
        let mut buf = Vec::new();
        read_to_end_with_progress(&mut reader, &mut buf, progress)?;
        return Ok(LoadedFile::Plain(buf, None));
    }
    let mut file = File::open(path)?;
    let meta = file.metadata().ok();
    let file_len = meta.as_ref().map(|m| m.len() as usize).unwrap_or(0);
    let is_regular = meta.as_ref().is_some_and(|m| m.is_file());
    let mut header = [0u8; 2];
    let mut header_len = 0;
    while header_len < header.len() {
        match file.read(&mut header[header_len..]) {
            Ok(0) => break,
            Ok(count) => header_len += count,
            Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
            Err(err) => return Err(err),
        }
    }
    if let Some(p) = progress {
        p.read_len.store(file_len, Relaxed);
        p.read.store(header_len, Relaxed);
        if file_len > 0 {
            p.check_memory_room(file_len.saturating_add(1))?;
        }
    }
    if crate::input::has_gzip_magic(&header[..header_len]) {
        let mut compressed = Vec::with_capacity(file_len.saturating_add(1).max(header_len));
        compressed.extend_from_slice(&header[..header_len]);
        read_to_end_with_progress(&mut file, &mut compressed, progress)?;
        Ok(LoadedFile::Gzip(compressed))
    } else {
        #[cfg(unix)]
        {
            const PARALLEL_READ_MIN_BYTES: usize = 8 * 1024 * 1024;
            const PARALLEL_READ_CHUNK: usize = 4 * 1024 * 1024;
            if is_regular && file_len >= PARALLEL_READ_MIN_BYTES && crate::threads::budget() > 1 {
                if digest {
                    return read_hashed_plain(&mut file, &header[..header_len], file_len, progress);
                }
                use std::os::unix::fs::FileExt;
                // On Linux glibc, `vec![0u8; file_len]` for large sizes uses
                // `mmap(MAP_ANONYMOUS)`, so pages are faulted in parallel by
                // each worker thread alongside `pread` from the page cache.
                let mut buf = vec![0u8; file_len];
                buf[..header_len].copy_from_slice(&header[..header_len]);
                let results: Vec<io::Result<usize>> = crate::threads::install(|| {
                    buf[header_len..]
                        .par_chunks_mut(PARALLEL_READ_CHUNK)
                        .enumerate()
                        .map(|(chunk_idx, slot)| {
                            let base_offset = (header_len + chunk_idx * PARALLEL_READ_CHUNK) as u64;
                            let mut filled = 0usize;
                            while filled < slot.len() {
                                ParseProgress::check_io(progress)?;
                                match file.read_at(&mut slot[filled..], base_offset + filled as u64)
                                {
                                    Ok(0) => break,
                                    Ok(n) => {
                                        filled += n;
                                        if let Some(p) = progress {
                                            p.read.fetch_add(n, Relaxed);
                                        }
                                    }
                                    Err(err) if err.kind() == io::ErrorKind::Interrupted => {
                                        continue;
                                    }
                                    Err(err) => return Err(err),
                                }
                            }
                            Ok(filled)
                        })
                        .collect()
                });
                let mut total = header_len;
                for res in results {
                    total += res?;
                }
                buf.truncate(total);
                return Ok(LoadedFile::Plain(buf, None));
            }
        }
        // +1 spare byte prevents `read_to_end` from growing/reallocating the
        // entire buffer just to probe EOF after reading `file_len` bytes.
        let mut buf = Vec::with_capacity(file_len.saturating_add(1).max(header_len));
        buf.extend_from_slice(&header[..header_len]);
        read_to_end_with_progress(&mut file, &mut buf, progress)?;
        Ok(LoadedFile::Plain(buf, None))
    }
}

/// Compute the digest of each range before it leaves the reading core's cache.
#[cfg(unix)]
fn read_hashed_plain(
    file: &mut File,
    prefix: &[u8],
    file_len: usize,
    progress: Option<&ParseProgress>,
) -> io::Result<LoadedFile> {
    use blake3::hazmat::HasherExt;
    use std::os::unix::fs::FileExt;

    const CHUNK: usize = 512 * 1024;
    let mut buf = vec![0; file_len];
    buf[..prefix.len()].copy_from_slice(prefix);
    let results = crate::threads::install(|| {
        buf.par_chunks_mut(CHUNK)
            .enumerate()
            .map(|(index, slot)| {
                ParseProgress::check_io(progress)?;
                let offset = index * CHUNK;
                let skip = if index == 0 { prefix.len() } else { 0 };
                file.read_exact_at(&mut slot[skip..], (offset + skip) as u64)?;
                if let Some(p) = progress {
                    p.read.fetch_add(slot.len() - skip, Relaxed);
                }
                ParseProgress::check_io(progress)?;
                Ok(blake3::Hasher::new()
                    .set_input_offset(offset as u64)
                    .update(slot)
                    .finalize_non_root())
            })
            .collect::<io::Result<Vec<_>>>()
    })?;
    ParseProgress::check_io(progress)?;
    if file.read_at(&mut [0], file_len as u64)? != 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Liberty input grew while reading",
        ));
    }
    Ok(LoadedFile::Plain(buf, Some(finish_digest(&results))))
}

fn read_to_end_with_progress(
    reader: &mut impl Read,
    buf: &mut Vec<u8>,
    progress: Option<&ParseProgress>,
) -> io::Result<()> {
    let Some(p) = progress else {
        reader.read_to_end(buf)?;
        return Ok(());
    };
    const CHUNK: u64 = 1024 * 1024;
    loop {
        ParseProgress::check_io(progress)?;
        let read = reader.take(CHUNK).read_to_end(buf)?;
        p.read.store(buf.len(), Relaxed);
        if read < CHUNK as usize {
            return Ok(());
        }
    }
}

pub(crate) fn read_to_memory(path: &Path) -> io::Result<Vec<u8>> {
    read_source_bytes(path, false).map(|(bytes, _)| bytes)
}

fn read_source_bytes(path: &Path, digest: bool) -> io::Result<(Vec<u8>, Option<String>)> {
    match read_file_classified(path, None, digest)? {
        LoadedFile::Plain(bytes, digest) => Ok((bytes, digest)),
        LoadedFile::Gzip(compressed) => {
            Ok((gzip_pipe::decompress_gzip_slice(&compressed, None)?, None))
        }
    }
}

pub(crate) fn is_index_symbol(b: u8) -> bool {
    matches!(b, b'(' | b')' | b'{' | b'}' | b':' | b';' | b',')
}

/// Skip whitespace, `#`/`//`/`* */` comments, and `\`+newline continuations.
pub(crate) fn skip_trivia(d: &[u8], mut i: usize) -> usize {
    let n = d.len();
    loop {
        while i < n && d[i].is_ascii_whitespace() {
            i += 1;
        }
        if i + 1 < n && d[i] == b'\\' && (d[i + 1] == b'\n' || d[i + 1] == b'\r') {
            i += 2;
        } else if i < n && d[i] == b'#' {
            while i < n && d[i] != b'\n' {
                i += 1;
            }
        } else if i + 1 < n && d[i] == b'/' && d[i + 1] == b'/' {
            while i < n && d[i] != b'\n' {
                i += 1;
            }
        } else if i + 1 < n && d[i] == b'/' && d[i + 1] == b'*' {
            i += 2;
            while i + 1 < n && !(d[i] == b'*' && d[i + 1] == b'/') {
                i += 1;
            }
            i = (i + 2).min(n);
        } else {
            break;
        }
    }
    i
}

/// Consume a quoted string starting at `d[i] == quote`; return index after the
/// closing quote, honoring backslash escapes.
pub(crate) fn skip_quoted(d: &[u8], mut i: usize) -> usize {
    let quote = d[i];
    i += 1;
    while i < d.len() {
        let Some(offset) = memchr::memchr2(quote, b'\\', &d[i..]) else {
            return d.len();
        };
        i += offset;
        if d[i] == quote {
            return i + 1;
        }
        i += 2;
    }
    i.min(d.len())
}

/// Read one token (bare word or quoted string) at `i`; return (value, next).
pub(crate) fn read_token(d: &[u8], i: usize) -> (String, usize) {
    let n = d.len();
    if i < n && (d[i] == b'"' || d[i] == b'\'') {
        let end = skip_quoted(d, i);
        let inner = &d[i + 1..end.saturating_sub(1).max(i + 1)];
        return (String::from_utf8_lossy(inner).into_owned(), end);
    }
    let start = i;
    let j = if i < n && !d[i].is_ascii_whitespace() && !is_index_symbol(d[i]) {
        skip_bare_word(d, start, is_index_symbol)
    } else {
        i
    };
    (String::from_utf8_lossy(&d[start..j]).into_owned(), j)
}

/// At `d[i] == '('`, read the comma-separated args (quotes stripped); return
/// (args, index after the matching ')').
pub(crate) fn read_paren_args(d: &[u8], mut i: usize) -> (Vec<String>, usize) {
    let n = d.len();
    i += 1; // past '('
    let mut args = Vec::new();
    let mut cur = String::new();
    let mut has_value = false;
    while i < n {
        i = skip_trivia(d, i);
        if i >= n {
            break;
        }
        match d[i] {
            b')' => {
                i += 1;
                break;
            }
            b',' => {
                args.push(std::mem::take(&mut cur));
                has_value = false;
                i += 1;
            }
            b'"' | b'\'' => {
                let end = skip_quoted(d, i);
                let inner = &d[i + 1..end.saturating_sub(1).max(i + 1)];
                if inner.contains(&b'\\') {
                    // Use the parser's decoding rules for escaped quotes and
                    // line continuations while retaining the original offsets.
                    if let Ok(mut lexer) = Lexer::new(Box::new(&d[i..end]))
                        && let Ok(Some(Token {
                            kind: TokenKind::Word(value),
                            ..
                        })) = lexer.next_token()
                    {
                        cur.push_str(&value);
                    }
                } else {
                    cur.push_str(&String::from_utf8_lossy(inner));
                }
                has_value = true;
                i = end;
            }
            _ => {
                let end = skip_index_token(d, i);
                append_bare_word(&mut cur, &d[i..end]);
                has_value = true;
                i = end;
            }
        }
    }
    if has_value {
        args.push(cur);
    }
    (args, i)
}

fn append_bare_word(output: &mut String, word: &[u8]) {
    // The lexer keeps non-continuation escapes verbatim in a bare word.
    let mut start = 0;
    let mut cursor = 1;
    while let Some(offset) = memchr::memchr(b'\\', &word[cursor..]) {
        let escape = cursor + offset;
        cursor = (escape + 2).min(word.len());
        match word.get(escape + 1) {
            Some(b'\r') if word.get(cursor) == Some(&b'\n') => cursor += 1,
            Some(b'\r' | b'\n') => {}
            _ => continue,
        }
        output.push_str(&String::from_utf8_lossy(&word[start..escape]));
        start = cursor;
    }
    output.push_str(&String::from_utf8_lossy(&word[start..]));
}

/// Return the end of a token after trivia, with no allocation.
fn skip_index_token(d: &[u8], start: usize) -> usize {
    match d[start] {
        b'"' | b'\'' => skip_quoted(d, start),
        byte if is_symbol(byte) => start + 1,
        _ => skip_bare_word(d, start, is_symbol),
    }
}

#[inline]
fn skip_bare_word(d: &[u8], start: usize, symbol: impl Fn(u8) -> bool) -> usize {
    let mut i = start + 1;
    while let Some(&byte) = d.get(i) {
        if byte.is_ascii_whitespace()
            || symbol(byte)
            || (byte == b'/' && matches!(d.get(i + 1), Some(b'*' | b'/')))
        {
            break;
        }
        i += 1;
        if byte == b'\\' && i < d.len() {
            if d[i] == b'\r' && d.get(i + 1) == Some(&b'\n') {
                i += 1;
            }
            i += 1;
        }
    }
    i
}

/// At `d[i] == '{'`, return the index just past the matching `}`.
pub(crate) fn match_braces(d: &[u8], i: usize) -> usize {
    if d.get(i) != Some(&b'{') {
        return i;
    }
    simd_scan::skip_braces_fast(d, i + 1, d.len(), 1).unwrap_or(d.len())
}

pub(crate) fn skip_to_semicolon(d: &[u8], mut i: usize) -> usize {
    loop {
        i = skip_trivia(d, i);
        match d.get(i) {
            Some(b';') => return i + 1,
            Some(_) => i = skip_index_token(d, i),
            None => return i,
        }
    }
}

/// The top-level structure of a Liberty file, found by a byte-level scan.
pub(crate) struct LibraryScan {
    /// Name of the library group.
    pub name: String,
    /// Byte range of the library body before the first cell group.
    pub preamble: (usize, usize),
    /// Byte ranges of the top-level items that follow the first cell group
    /// (units, templates, operating conditions, …), in source order.
    pub late_items: Vec<(usize, usize)>,
    /// (cell name, start, end) of every cell group.
    pub cells: Vec<(String, usize, usize)>,
}

/// Index every top-level `cell` group. Lenient: a stray `}` that drops
/// depth early does not stop cell discovery.
///
/// The scan also records the top-level items that follow the first cell:
/// a library may declare its units or its lookup-table templates *after*
/// the cells that use them, and `parse_file` resolves them there too.
pub(crate) fn index_cells(d: &[u8]) -> LibraryScan {
    let n = d.len();
    let mut i = skip_trivia(d, 0);
    let (_kw, j) = read_token(d, i);
    i = skip_trivia(d, j);
    let mut lib_name = String::new();
    if i < n && d[i] == b'(' {
        let (args, k) = read_paren_args(d, i);
        lib_name = args.into_iter().next().unwrap_or_default();
        i = skip_trivia(d, k);
    }
    if i < n && d[i] == b'{' {
        i += 1;
    }
    let body_start = i;
    let mut cells = Vec::new();
    // Byte ranges of the top-level items that are not cells.
    let mut items: Vec<(usize, usize)> = Vec::new();
    let mut first_cell: Option<usize> = None;
    let mut first_close: Option<usize> = None;
    while i < n {
        i = skip_trivia(d, i);
        if i >= n {
            break;
        }
        if d[i] == b'}' {
            first_close.get_or_insert(i);
            i += 1; // library close or stray — keep scanning
            continue;
        }
        let tok_start = i;
        if crate::threads::budget() > 1
            && n.saturating_sub(tok_start) >= simd_scan::PARALLEL_SCAN_MIN_BYTES
            && tok_start + 4 <= n
            && &d[tok_start..tok_start + 4] == b"cell"
            && (tok_start + 4 == n
                || !(d[tok_start + 4].is_ascii_alphanumeric() || d[tok_start + 4] == b'_'))
        {
            let (scanned, end_pos) =
                simd_scan::parallel_scan_deferred_cells(d, tok_start, n, None, None);
            if end_pos > tok_start {
                if !scanned.is_empty() && first_cell.is_none() {
                    first_cell = Some(tok_start);
                }
                for cell in scanned {
                    cells.push((cell.name, cell.item_start, cell.body_end));
                }
                i = end_pos;
                continue;
            }
        }
        let (name, j) = read_token(d, i);
        if name.is_empty() {
            i += 1;
            continue;
        }
        i = skip_trivia(d, j);
        if i < n && d[i] == b'(' {
            let (args, k) = read_paren_args(d, i);
            i = skip_trivia(d, k);
            if i < n && d[i] == b'{' {
                let end = match_braces(d, i);
                let is_cell = name == "cell";
                if is_cell {
                    if first_cell.is_none() {
                        first_cell = Some(tok_start);
                    }
                    cells.push((args.into_iter().next().unwrap_or_default(), tok_start, end));
                }
                i = end;
                let s = skip_trivia(d, i);
                if s < n && d[s] == b';' {
                    i = s + 1;
                }
                if !is_cell {
                    items.push((tok_start, i));
                }
            } else if i < n && d[i] == b';' {
                i += 1;
                items.push((tok_start, i));
            }
        } else if i < n && d[i] == b':' {
            i = skip_to_semicolon(d, i + 1);
            items.push((tok_start, i));
        } else {
            i += 1;
        }
    }
    let header_end = first_cell.or(first_close).unwrap_or(i);
    // The items before the first cell are part of the preamble already; only
    // the ones after it have to be collected separately.
    let late_items = match first_cell {
        Some(start) => items
            .into_iter()
            .filter(|(item_start, _)| *item_start >= start)
            .collect(),
        None => Vec::new(),
    };
    LibraryScan {
        name: lib_name,
        preamble: (body_start, header_end),
        late_items,
        cells,
    }
}

pub(crate) fn parse_slice_as_library(
    name: &str,
    body: &[u8],
    skip_tables: bool,
) -> Result<Document, ParseError> {
    library_slice_parser(name, body, skip_tables)?.parse_document()
}

fn library_slice_parser(
    name: &str,
    body: &[u8],
    skip_tables: bool,
) -> Result<Parser<'static>, ParseError> {
    let mut buf = Vec::with_capacity(body.len() + 32);
    buf.extend_from_slice(b"library (\"");
    for byte in name.bytes() {
        if matches!(byte, b'\\' | b'"') {
            buf.push(b'\\');
        }
        buf.push(byte);
    }
    buf.extend_from_slice(b"\") {\n");
    buf.extend_from_slice(body);
    buf.extend_from_slice(b"\n}\n");
    Parser::new(Box::new(io::Cursor::new(buf)), None, skip_tables)
}

/// Cell-offset index over an in-memory Liberty file: list cells cheaply, parse
/// one cell at a time. Built for multi-GB files where a full parse is too slow.
pub struct LibraryIndex {
    pub(crate) data: Vec<u8>,
    pub(crate) library_name: String,
    pub(crate) order: Vec<String>,
    pub(crate) ranges: HashMap<String, (usize, usize)>,
    pub(crate) header: Document,
}

impl fmt::Debug for LibraryIndex {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LibraryIndex")
            .field("library", &self.library_name)
            .field("cells", &self.order.len())
            .finish_non_exhaustive()
    }
}

impl LibraryIndex {
    /// The library's lookup-table templates in declaration order (used by the
    /// Python bindings).
    #[doc(hidden)]
    pub fn templates_in_order(&self) -> &[(String, [Option<String>; 3])] {
        &self.header.templates
    }

    fn parse_cell_by_name(&self, name: &str, compact: bool) -> Result<Cell, CellLookupError> {
        let &(start, end) = self
            .ranges
            .get(name)
            .ok_or_else(|| CellLookupError::Unknown(name.to_string()))?;
        let mut parser =
            Parser::from_subslice(&self.data, start, end, false).map_err(CellLookupError::Parse)?;
        let group = parser.take_word().map_err(CellLookupError::Parse)?;
        if group != "cell" {
            return Err(CellLookupError::Empty(name.to_string()));
        }
        parser.expect_symbol(b'(').map_err(CellLookupError::Parse)?;
        let cell_name = parser
            .read_args(&group)
            .map_err(CellLookupError::Parse)?
            .into_iter()
            .next()
            .unwrap_or_default();
        parser.expect_symbol(b'{').map_err(CellLookupError::Parse)?;
        let (mut cell, _) = parser
            .parse_cell_body(cell_name)
            .map_err(CellLookupError::Parse)?;
        apply_units(std::slice::from_mut(&mut cell), self.header.units);
        resolve_table_templates(
            std::slice::from_mut(&mut cell),
            &self.header.templates,
            &self.header.template_axes,
        );
        let style = self.header.bus_naming_style();
        resolve_bus_types(
            std::slice::from_mut(&mut cell),
            &self.header.bus_types,
            &style,
        );
        if compact {
            table_storage::compact_cell(&mut cell);
        } else {
            cell.materialize_compact_vectors();
        }
        Ok(cell)
    }

    pub(crate) fn cell_source_by_name(&self, name: &str) -> Result<String, CellSourceError> {
        let &(start, end) = self
            .ranges
            .get(name)
            .ok_or_else(|| CellSourceError::Unknown(name.to_string()))?;
        Ok(String::from_utf8_lossy(&self.data[start..end]).into_owned())
    }
}

#[doc(hidden)]
pub fn open_library_index(path: &str) -> Result<LibraryIndex, ParseLoadError> {
    let data = read_to_memory(Path::new(path)).map_err(ParseLoadError::Io)?;
    let scan = index_cells(&data);
    // The library header is the preamble *and* the top-level items that
    // follow the first cell: a library may declare its units or its
    // lookup-table templates after the cells that use them, and the full
    // parser resolves them there too.
    let mut header_bytes = Vec::new();
    header_bytes.extend_from_slice(&data[scan.preamble.0..scan.preamble.1]);
    for (start, end) in &scan.late_items {
        if !header_bytes.ends_with(b"\n") {
            header_bytes.push(b'\n');
        }
        header_bytes.extend_from_slice(&data[*start..*end]);
    }
    let header =
        parse_slice_as_library(&scan.name, &header_bytes, false).map_err(ParseLoadError::Parse)?;
    let mut order = Vec::with_capacity(scan.cells.len());
    let mut ranges = HashMap::with_capacity(scan.cells.len());
    for (name, start, end) in scan.cells {
        if !ranges.contains_key(&name) {
            order.push(name.clone());
        }
        ranges.insert(name, (start, end));
    }
    Ok(LibraryIndex {
        data,
        library_name: scan.name,
        order,
        ranges,
        header,
    })
}

#[derive(Debug, Clone)]
pub(crate) enum TokenKind<'a> {
    /// Zero-copy borrowed ASCII/UTF-8 word directly from an in-memory slice.
    Borrowed(&'a [u8]),
    Word(String),
    Symbol(u8),
}

impl<'a> TokenKind<'a> {
    #[inline]
    fn word_bytes(&self) -> Option<&[u8]> {
        match self {
            TokenKind::Borrowed(b) => Some(b),
            TokenKind::Word(s) => Some(s.as_bytes()),
            TokenKind::Symbol(_) => None,
        }
    }

    #[inline]
    fn into_word_cow(self) -> Option<Cow<'a, str>> {
        match self {
            TokenKind::Borrowed(b) => Some(match std::str::from_utf8(b) {
                Ok(s) => Cow::Borrowed(s),
                Err(_) => String::from_utf8_lossy(b),
            }),
            TokenKind::Word(s) => Some(Cow::Owned(s)),
            TokenKind::Symbol(_) => None,
        }
    }

    #[inline]
    fn word_cow(&self) -> Option<Cow<'_, str>> {
        match self {
            TokenKind::Borrowed(b) => Some(match std::str::from_utf8(b) {
                Ok(s) => Cow::Borrowed(s),
                Err(_) => String::from_utf8_lossy(b),
            }),
            TokenKind::Word(s) => Some(Cow::Borrowed(s.as_str())),
            TokenKind::Symbol(_) => None,
        }
    }
}

impl PartialEq for TokenKind<'_> {
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (TokenKind::Symbol(a), TokenKind::Symbol(b)) => a == b,
            _ => match (self.word_bytes(), other.word_bytes()) {
                (Some(a), Some(b)) => a == b,
                _ => false,
            },
        }
    }
}

impl Eq for TokenKind<'_> {}

#[derive(Debug, Clone)]
pub(crate) struct Token<'a> {
    kind: TokenKind<'a>,
    line: usize,
    column: usize,
    /// Byte offset of the first byte of the token in the (decompressed) source.
    start: usize,
    /// Byte offset just past the last byte of the token.
    end: usize,
}

enum LexerBacking<'a> {
    Stream {
        reader: Box<dyn Read + 'a>,
        buffer: Box<[u8]>,
        end: usize,
        eof: bool,
    },
    Slice {
        /// Full input slice so lazy line/column computation on error reports
        /// exact file positions even when lexing a cell subslice.
        full: &'a [u8],
        /// Exclusive end offset of this lexer's subslice inside `full`.
        limit: usize,
    },
}

pub(crate) struct Lexer<'a> {
    backing: LexerBacking<'a>,
    progress: Option<ProgressCursor<'a>>,
    cursor: usize,
    line: usize,
    column: usize,
    /// Byte offset of the next byte to consume in stream mode.
    offset: usize,
    /// FNV-1a hash over every byte consumed so far in stream mode. Used to
    /// detect that the source file changed underneath a parsed document before
    /// writing it back.
    hash: u64,
}

fn line_col_at(bytes: &[u8], pos: usize) -> (usize, usize) {
    let prefix = &bytes[..pos.min(bytes.len())];
    let mut line = 1usize;
    let mut last_nl = None;
    for idx in memchr::memchr_iter(b'\n', prefix) {
        line += 1;
        last_nl = Some(idx);
    }
    let col = match last_nl {
        Some(idx) => prefix.len() - idx,
        None => prefix.len() + 1,
    };
    (line, col)
}

fn skip_ws_and_comments_slice(bytes: &[u8], mut pos: usize, limit: usize) -> Result<usize, usize> {
    loop {
        while pos < limit {
            let b = bytes[pos];
            if b.is_ascii_whitespace() {
                pos += 1;
            } else if b == b'\\' && pos + 1 < limit && matches!(bytes[pos + 1], b'\n' | b'\r') {
                pos += 2;
                if bytes[pos - 1] == b'\r' && pos < limit && bytes[pos] == b'\n' {
                    pos += 1;
                }
            } else {
                break;
            }
        }
        if pos >= limit {
            return Ok(pos);
        }
        match bytes[pos] {
            b'#' => {
                pos = match memchr::memchr(b'\n', &bytes[pos..limit]) {
                    Some(off) => pos + off + 1,
                    None => limit,
                };
            }
            b'/' if pos + 1 < limit && bytes[pos + 1] == b'/' => {
                pos += 2;
                pos = match memchr::memchr(b'\n', &bytes[pos..limit]) {
                    Some(off) => pos + off + 1,
                    None => limit,
                };
            }
            b'/' if pos + 1 < limit && bytes[pos + 1] == b'*' => {
                let comment_start = pos;
                pos += 2;
                let mut closed = false;
                while pos < limit {
                    let Some(off) = memchr::memchr(b'*', &bytes[pos..limit]) else {
                        break;
                    };
                    pos += off + 1;
                    if pos < limit && bytes[pos] == b'/' {
                        pos += 1;
                        closed = true;
                        break;
                    }
                }
                if !closed {
                    return Err(comment_start);
                }
            }
            _ => return Ok(pos),
        }
    }
}

fn read_quoted_slice<'a>(
    full: &'a [u8],
    mut pos: usize,
    limit: usize,
    quote: u8,
    quote_start: usize,
) -> Result<(TokenKind<'a>, usize), ParseError> {
    let Some(off) = memchr::memchr2(quote, b'\\', &full[pos..limit]) else {
        let (line, column) = line_col_at(full, quote_start);
        return Err(ParseError::new(line, column, "unterminated quoted string"));
    };
    if full[pos + off] == quote {
        return Ok((TokenKind::Borrowed(&full[pos..pos + off]), pos + off + 1));
    }
    let mut value = Vec::with_capacity(off + 16);
    loop {
        let Some(off) = memchr::memchr2(quote, b'\\', &full[pos..limit]) else {
            let (line, column) = line_col_at(full, quote_start);
            return Err(ParseError::new(line, column, "unterminated quoted string"));
        };
        value.extend_from_slice(&full[pos..pos + off]);
        pos += off;
        if full[pos] == quote {
            return Ok((
                TokenKind::Word(String::from_utf8_lossy(&value).into_owned()),
                pos + 1,
            ));
        }
        pos += 1;
        let Some(&esc) = full.get(pos).filter(|_| pos < limit) else {
            let (line, column) = line_col_at(full, quote_start);
            return Err(ParseError::new(line, column, "unterminated quoted string"));
        };
        pos += 1;
        match esc {
            b'\n' => {}
            b'\r' => {
                if pos < limit && full[pos] == b'\n' {
                    pos += 1;
                }
            }
            other => value.push(other),
        }
    }
}

pub(crate) const FNV_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
pub(crate) const FNV_PRIME: u64 = 0x0000_0100_0000_01b3;

impl<'a> Lexer<'a> {
    pub fn new(reader: Box<dyn Read + 'a>) -> Result<Self, ParseError> {
        Ok(Self {
            backing: LexerBacking::Stream {
                reader,
                buffer: vec![0; 32 * 1024].into_boxed_slice(),
                end: 0,
                eof: false,
            },
            progress: None,
            cursor: 0,
            line: 1,
            column: 1,
            offset: 0,
            hash: FNV_OFFSET,
        })
    }

    pub fn from_subslice(full: &'a [u8], start: usize, limit: usize) -> Self {
        Self {
            backing: LexerBacking::Slice { full, limit },
            progress: None,
            cursor: start,
            line: 1,
            column: 1,
            offset: start,
            hash: FNV_OFFSET,
        }
    }

    pub fn offset(&self) -> usize {
        match self.backing {
            LexerBacking::Slice { .. } => self.cursor,
            LexerBacking::Stream { .. } => self.offset,
        }
    }

    pub fn position_of(&self, token: &Token<'_>) -> (usize, usize) {
        self.position_at(token.start, token.line, token.column)
    }

    pub fn position_at(&self, start: usize, line: usize, column: usize) -> (usize, usize) {
        match self.backing {
            LexerBacking::Slice { full, .. } => line_col_at(full, start),
            LexerBacking::Stream { .. } => (line, column),
        }
    }

    pub fn current_position(&self) -> (usize, usize) {
        match self.backing {
            LexerBacking::Slice { full, .. } => line_col_at(full, self.cursor),
            LexerBacking::Stream { .. } => (self.line, self.column),
        }
    }

    #[inline]
    fn slice_backing(&self) -> Option<(&'a [u8], usize)> {
        match self.backing {
            LexerBacking::Slice { full, limit } => Some((full, limit)),
            LexerBacking::Stream { .. } => None,
        }
    }

    #[inline]
    fn set_slice_cursor(&mut self, pos: usize) {
        self.cursor = pos;
    }

    fn next_token_slice(
        &mut self,
        full: &'a [u8],
        limit: usize,
    ) -> Result<Option<Token<'a>>, ParseError> {
        let pos = skip_ws_and_comments_slice(full, self.cursor, limit).map_err(|err_pos| {
            let (line, column) = line_col_at(full, err_pos);
            ParseError::new(line, column, "unterminated block comment")
        })?;
        if pos >= limit {
            self.cursor = limit;
            return Ok(None);
        }

        let start = pos;
        let byte = full[pos];
        let mut pos = pos + 1;
        if is_symbol(byte) {
            self.cursor = pos;
            return Ok(Some(Token {
                kind: TokenKind::Symbol(byte),
                line: 0,
                column: 0,
                start,
                end: pos,
            }));
        }
        if byte == b'"' || byte == b'\'' {
            let (kind, end) = read_quoted_slice(full, pos, limit, byte, start)?;
            self.cursor = end;
            return Ok(Some(Token {
                kind,
                line: 0,
                column: 0,
                start,
                end,
            }));
        }

        while pos < limit {
            let next = full[pos];
            if next.is_ascii_whitespace()
                || is_symbol(next)
                || next == b'\\'
                || (next == b'/' && pos + 1 < limit && matches!(full[pos + 1], b'*' | b'/'))
            {
                break;
            }
            pos += 1;
        }
        if pos < limit && full[pos] == b'\\' {
            let mut value = Vec::with_capacity((pos - start) + 16);
            value.extend_from_slice(&full[start..pos]);
            while pos < limit {
                let next = full[pos];
                if next.is_ascii_whitespace()
                    || is_symbol(next)
                    || (next == b'/' && pos + 1 < limit && matches!(full[pos + 1], b'*' | b'/'))
                {
                    break;
                }
                if next == b'\\' {
                    pos += 1;
                    match full.get(pos).filter(|_| pos < limit) {
                        Some(&b'\n') => {
                            pos += 1;
                        }
                        Some(&b'\r') => {
                            pos += 1;
                            if pos < limit && full[pos] == b'\n' {
                                pos += 1;
                            }
                        }
                        Some(&escaped) => {
                            value.push(b'\\');
                            value.push(escaped);
                            pos += 1;
                        }
                        None => value.push(b'\\'),
                    }
                    continue;
                }
                value.push(next);
                pos += 1;
            }
            self.cursor = pos;
            return Ok(Some(Token {
                kind: TokenKind::Word(String::from_utf8_lossy(&value).into_owned()),
                line: 0,
                column: 0,
                start,
                end: pos,
            }));
        }

        self.cursor = pos;
        Ok(Some(Token {
            kind: TokenKind::Borrowed(&full[start..pos]),
            line: 0,
            column: 0,
            start,
            end: pos,
        }))
    }

    pub fn next_token(&mut self) -> Result<Option<Token<'a>>, ParseError> {
        if let LexerBacking::Slice { full, limit } = self.backing {
            if let Some(cursor) = self.progress.as_mut() {
                cursor.checkpoint(self.cursor)?;
            }
            return self.next_token_slice(full, limit);
        }
        self.skip_ws_and_comments()?;
        if self.peek()?.is_none() {
            return Ok(None);
        }

        let line = self.line;
        let column = self.column;
        let start = self.offset;
        let byte = self.bump()?.unwrap();
        if is_symbol(byte) {
            return Ok(Some(Token {
                kind: TokenKind::Symbol(byte),
                line,
                column,
                start,
                end: self.offset,
            }));
        }
        if byte == b'"' || byte == b'\'' {
            let value = self.read_quoted(byte, line, column)?;
            return Ok(Some(Token {
                kind: TokenKind::Word(value),
                line,
                column,
                start,
                end: self.offset,
            }));
        }

        let mut value = Vec::new();
        value.push(byte);
        while let Some(next) = self.peek()? {
            if next.is_ascii_whitespace() || is_symbol(next) {
                break;
            }
            if next == b'/' && matches!(self.peek_next()?, Some(b'*' | b'/')) {
                break;
            }
            if next == b'\\' {
                self.bump()?;
                match self.peek()? {
                    Some(b'\n') => {
                        self.bump()?;
                    }
                    Some(b'\r') => {
                        self.bump()?;
                        if self.peek()? == Some(b'\n') {
                            self.bump()?;
                        }
                    }
                    Some(escaped) => {
                        value.push(b'\\');
                        value.push(escaped);
                        self.bump()?;
                    }
                    None => value.push(b'\\'),
                }
                continue;
            }
            value.push(self.bump()?.unwrap());
        }

        Ok(Some(Token {
            kind: TokenKind::Word(String::from_utf8_lossy(&value).into_owned()),
            line,
            column,
            start,
            end: self.offset,
        }))
    }

    pub fn read_quoted(
        &mut self,
        quote: u8,
        start_line: usize,
        start_column: usize,
    ) -> Result<String, ParseError> {
        let mut value = Vec::new();
        let mut escaped = false;
        while let Some(byte) = self.bump()? {
            if escaped {
                match byte {
                    b'\n' => {}
                    b'\r' => {
                        if self.peek()? == Some(b'\n') {
                            self.bump()?;
                        }
                    }
                    _ => value.push(byte),
                }
                escaped = false;
                continue;
            }
            if byte == b'\\' {
                escaped = true;
                continue;
            }
            if byte == quote {
                return Ok(String::from_utf8_lossy(&value).into_owned());
            }
            value.push(byte);
        }
        Err(ParseError::new(
            start_line,
            start_column,
            "unterminated quoted string",
        ))
    }

    pub fn skip_ws_and_comments(&mut self) -> Result<(), ParseError> {
        loop {
            loop {
                if matches!(self.peek()?, Some(byte) if byte.is_ascii_whitespace()) {
                    self.bump()?;
                } else if self.peek()? == Some(b'\\')
                    && matches!(self.peek_next()?, Some(b'\n' | b'\r'))
                {
                    self.bump()?;
                    if self.peek()? == Some(b'\r') {
                        self.bump()?;
                        if self.peek()? == Some(b'\n') {
                            self.bump()?;
                        }
                    } else {
                        self.bump()?;
                    }
                } else {
                    break;
                }
            }
            match self.peek()? {
                Some(b'#') => self.skip_line()?,
                Some(b'/') if self.peek_next()? == Some(b'/') => {
                    self.bump()?;
                    self.bump()?;
                    self.skip_line()?;
                }
                Some(b'/') if self.peek_next()? == Some(b'*') => {
                    let line = self.line;
                    let column = self.column;
                    self.bump()?;
                    self.bump()?;
                    self.skip_block_comment(line, column)?;
                }
                _ => return Ok(()),
            }
        }
    }

    pub fn skip_line(&mut self) -> Result<(), ParseError> {
        while let Some(byte) = self.bump()? {
            if byte == b'\n' {
                break;
            }
        }
        Ok(())
    }

    pub fn skip_block_comment(&mut self, line: usize, column: usize) -> Result<(), ParseError> {
        let mut prev = 0;
        while let Some(byte) = self.bump()? {
            if prev == b'*' && byte == b'/' {
                return Ok(());
            }
            prev = byte;
        }
        Err(ParseError::new(line, column, "unterminated block comment"))
    }

    /// Skip bytes until the brace nesting level in `depth` reaches zero.
    ///
    /// Strings and comments are honored so a brace inside `"..."` or a comment
    /// does not change the depth. This is the fast path for table bodies: it
    /// hashes and positions every byte but allocates no tokens or values.
    pub fn skip_braces(&mut self, mut depth: usize) -> Result<(), ParseError> {
        if let LexerBacking::Slice { full, limit } = self.backing {
            self.cursor = simd_scan::skip_braces_with_progress(
                full,
                self.cursor,
                limit,
                depth,
                self.progress.as_mut(),
            )?;
            return Ok(());
        }
        while depth > 0 {
            self.skip_ws_and_comments()?;
            let (line, column) = (self.line, self.column);
            let Some(byte) = self.bump()? else {
                return Err(ParseError::new(
                    line,
                    column,
                    "unexpected end of file while skipping group",
                ));
            };
            match byte {
                b'{' => depth += 1,
                b'}' => depth -= 1,
                b'"' | b'\'' => self.skip_quoted_bytes(byte, line, column)?,
                other if is_symbol(other) => {}
                _ => {
                    while let Some(next) = self.peek()? {
                        if next.is_ascii_whitespace()
                            || is_symbol(next)
                            || (next == b'/' && matches!(self.peek_next()?, Some(b'*' | b'/')))
                        {
                            break;
                        }
                        self.bump()?;
                        if next == b'\\'
                            && self.bump()? == Some(b'\r')
                            && self.peek()? == Some(b'\n')
                        {
                            self.bump()?;
                        }
                    }
                }
            }
        }
        Ok(())
    }

    fn skip_quoted_bytes(
        &mut self,
        quote: u8,
        line: usize,
        column: usize,
    ) -> Result<(), ParseError> {
        while let Some(byte) = self.bump()? {
            match byte {
                b'\\' => {
                    self.bump()?;
                }
                byte if byte == quote => return Ok(()),
                _ => {}
            }
        }
        Err(ParseError::new(line, column, "unterminated quoted string"))
    }

    pub fn bump(&mut self) -> Result<Option<u8>, ParseError> {
        self.fill_peek(1)?;
        let byte = match &self.backing {
            LexerBacking::Stream { buffer, end, .. } => {
                if self.cursor == *end {
                    return Ok(None);
                }
                buffer[self.cursor]
            }
            LexerBacking::Slice { full, limit } => {
                if self.cursor >= *limit {
                    return Ok(None);
                }
                full[self.cursor]
            }
        };
        self.cursor += 1;
        if byte == b'\n' {
            self.line += 1;
            self.column = 1;
        } else {
            self.column += 1;
        }
        self.offset += 1;
        self.hash ^= byte as u64;
        self.hash = self.hash.wrapping_mul(FNV_PRIME);
        Ok(Some(byte))
    }

    pub fn peek(&mut self) -> Result<Option<u8>, ParseError> {
        self.fill_peek(1)?;
        Ok(match &self.backing {
            LexerBacking::Stream { buffer, end, .. } => {
                (self.cursor < *end).then(|| buffer[self.cursor])
            }
            LexerBacking::Slice { full, limit } => {
                (self.cursor < *limit).then(|| full[self.cursor])
            }
        })
    }

    pub fn peek_next(&mut self) -> Result<Option<u8>, ParseError> {
        self.fill_peek(2)?;
        Ok(match &self.backing {
            LexerBacking::Stream { buffer, end, .. } => {
                (self.cursor + 1 < *end).then(|| buffer[self.cursor + 1])
            }
            LexerBacking::Slice { full, limit } => {
                (self.cursor + 1 < *limit).then(|| full[self.cursor + 1])
            }
        })
    }

    pub fn fill_peek(&mut self, len: usize) -> Result<(), ParseError> {
        let LexerBacking::Stream {
            reader,
            buffer,
            end,
            eof,
        } = &mut self.backing
        else {
            return Ok(());
        };
        if *end - self.cursor >= len || *eof {
            return Ok(());
        }
        buffer.copy_within(self.cursor..*end, 0);
        *end -= self.cursor;
        self.cursor = 0;
        while !*eof && *end < len {
            match reader.read(&mut buffer[*end..]) {
                Ok(0) => *eof = true,
                Ok(count) => *end += count,
                Err(err) if err.kind() == io::ErrorKind::Interrupted => {}
                Err(err) => return Err(err.into()),
            }
        }
        Ok(())
    }
}

struct DeferredCell {
    name: String,
    item_start: usize,
    body_start: usize,
    body_end: usize,
}

struct DeferredScaledCell {
    name: String,
    operating_condition: String,
    body_start: usize,
    body_end: usize,
}

#[derive(Default)]
pub(crate) struct LibraryUnits {
    voltage: Option<String>,
    current: Option<String>,
    time: Option<String>,
    capacitive_load: Option<String>,
    capacitive_load_multiplier: Option<f64>,
    leakage_power: Option<String>,
    templates: Vec<(String, [Option<String>; 3])>,
    template_axes: Vec<[Vec<f64>; 3]>,
    attributes: Vec<(String, String)>,
    operating_conditions: Vec<(String, Vec<(String, String)>)>,
    driver_waveforms: Vec<TimingTableData>,
    voltage_maps: Vec<(String, f64)>,
    wire_loads: Vec<WireLoadData>,
    wire_load_selections: Vec<WireLoadSelectionData>,
    wire_load_tables: Vec<WireLoadTableData>,
    input_voltages: Vec<VoltageGroupData>,
    output_voltages: Vec<VoltageGroupData>,
    power_supply: Option<PowerSupplyData>,
    scaled_cells: Vec<CellData>,
    scaled_conditions: Vec<String>,
}

pub(crate) struct Parser<'a> {
    lexer: Lexer<'a>,
    current: Option<Token<'a>>,
    cell_filter: Option<&'a CellFilter>,
    /// Skip selected floating-point table/group bodies without materializing
    /// them. Structural metadata (pins, arcs, scalars) is kept.
    table_skip: TableSkip,
    /// Freeze each cell before accumulating the rest of a sequential parse.
    pack_cell_tables: bool,
    /// Validate nested groups while retaining only direct cell attributes.
    project_cells: bool,
    /// End offset of the most recently consumed token. `advance()` overwrites
    /// it, so it is only meaningful right after a token has been consumed.
    previous_end: usize,
    /// Byte span (start, end) of every parsed cell group, in source order.
    cell_spans: Vec<(String, usize, usize)>,
    /// When `Some`, top-level `cell` groups are recorded as byte spans and
    /// skipped during the header/structure pass so they can be parsed in parallel.
    deferred_cells: Option<Vec<DeferredCell>>,
    /// Same deferred recording for top-level `scaled_cell` groups.
    deferred_scaled_cells: Option<Vec<DeferredScaledCell>>,
}

fn keep_nested<T>(project_cells: bool, target: &mut Vec<T>, item: T) {
    if !project_cells {
        target.push(item);
    }
}

/// Fill a bus/bundle child pin's `direction`, `three_state` and
/// `power_down_function` from the container when the pin does not declare
/// its own. Runs after the whole container body is read, so the container's
/// attributes may appear after the pins (or after `members(...)`). An
/// inherited value is also recorded in the pin's attributes when absent, so
/// `get()` agrees with the typed field.
fn inherit_bus_pin_fields(
    pins: &mut [PinData],
    direction: &Option<String>,
    three_state: &Option<String>,
    power_down_function: &Option<String>,
) {
    for pin in pins {
        if pin.direction.is_none()
            && let Some(value) = direction
        {
            pin.direction = Some(value.clone());
            if attribute_value(&pin.attributes, "direction").is_none() {
                pin.attributes
                    .push(("direction".to_string(), value.clone()));
            }
        }
        if pin.three_state.is_none()
            && let Some(value) = three_state
        {
            pin.three_state = Some(value.clone());
            if attribute_value(&pin.attributes, "three_state").is_none() {
                pin.attributes
                    .push(("three_state".to_string(), value.clone()));
            }
        }
        if pin.power_down_function.is_none()
            && let Some(value) = power_down_function
        {
            pin.power_down_function = Some(value.clone());
            if attribute_value(&pin.attributes, "power_down_function").is_none() {
                pin.attributes
                    .push(("power_down_function".to_string(), value.clone()));
            }
        }
    }
}

impl<'a> Parser<'a> {
    pub fn new(
        reader: Box<dyn Read + 'a>,
        cell_filter: Option<&'a CellFilter>,
        skip_tables: bool,
    ) -> Result<Self, ParseError> {
        let skip = if skip_tables {
            TableSkip::all()
        } else {
            TableSkip::default()
        };
        Self::new_with_skip(reader, cell_filter, skip)
    }

    fn new_with_skip(
        reader: Box<dyn Read + 'a>,
        cell_filter: Option<&'a CellFilter>,
        table_skip: TableSkip,
    ) -> Result<Self, ParseError> {
        let mut parser = Self {
            lexer: Lexer::new(reader)?,
            current: None,
            cell_filter,
            table_skip,
            pack_cell_tables: false,
            project_cells: false,
            previous_end: 0,
            cell_spans: Vec::new(),
            deferred_cells: None,
            deferred_scaled_cells: None,
        };
        parser.advance()?;
        Ok(parser)
    }

    #[cfg(test)]
    fn from_slice(
        data: &'a [u8],
        cell_filter: Option<&'a CellFilter>,
        skip_tables: bool,
    ) -> Result<Self, ParseError> {
        let skip = if skip_tables {
            TableSkip::all()
        } else {
            TableSkip::default()
        };
        Self::from_slice_with_skip(data, cell_filter, skip)
    }

    fn from_slice_with_skip(
        data: &'a [u8],
        cell_filter: Option<&'a CellFilter>,
        table_skip: TableSkip,
    ) -> Result<Self, ParseError> {
        let mut parser = Self {
            lexer: Lexer::from_subslice(data, 0, data.len()),
            current: None,
            cell_filter,
            table_skip,
            pack_cell_tables: false,
            project_cells: false,
            previous_end: 0,
            cell_spans: Vec::new(),
            deferred_cells: None,
            deferred_scaled_cells: None,
        };
        parser.advance()?;
        Ok(parser)
    }

    fn from_subslice(
        data: &'a [u8],
        start: usize,
        end: usize,
        skip_tables: bool,
    ) -> Result<Self, ParseError> {
        let skip = if skip_tables {
            TableSkip::all()
        } else {
            TableSkip::default()
        };
        Self::from_subslice_with_skip(data, start, end, skip)
    }

    fn from_subslice_with_skip(
        data: &'a [u8],
        start: usize,
        end: usize,
        table_skip: TableSkip,
    ) -> Result<Self, ParseError> {
        let mut parser = Self {
            lexer: Lexer::from_subslice(data, start, end),
            current: None,
            cell_filter: None,
            table_skip,
            pack_cell_tables: false,
            project_cells: false,
            previous_end: start,
            cell_spans: Vec::new(),
            deferred_cells: None,
            deferred_scaled_cells: None,
        };
        parser.advance()?;
        Ok(parser)
    }

    pub fn parse_document(&mut self) -> Result<Document, ParseError> {
        let mut library_name = String::new();
        let mut cells = Vec::new();
        let mut bus_types = Vec::new();
        let mut units = LibraryUnits::default();

        while self.current.is_some() {
            // A '}' here has no matching open group at top level: the file has
            // unbalanced braces (e.g. the ASAP7 SIMPLE group ships a spurious
            // '}' that closes `library` early). Report it instead of failing
            // later with a cryptic "expected identifier" at the next token.
            if let Some(
                token @ Token {
                    kind: TokenKind::Symbol(b'}'),
                    ..
                },
            ) = &self.current
            {
                let (line, column) = self.lexer.position_of(token);
                return Err(ParseError::new(
                    line,
                    column,
                    "unexpected '}': unbalanced braces (a group has an extra \
                     closing brace, or an opening brace is missing earlier)",
                ));
            }
            let name_pos = self.current_position();
            let name = self.take_word()?;
            let args = if self.consume_symbol(b'(')? {
                self.read_args(&name)?
            } else {
                Vec::new()
            };
            self.expect_symbol(b'{')?;
            if name == "library" {
                library_name = args.first().cloned().unwrap_or_default();
                self.parse_library_body(&mut cells, &mut bus_types, &mut units)?;
            } else {
                // The only valid top-level group is `library`. Anything else
                // here (commonly a `cell` left orphaned by a premature library
                // close) signals unbalanced braces.
                let (line, column) = name_pos;
                return Err(ParseError::new(
                    line,
                    column,
                    &format!(
                        "unexpected top-level {name:?} group: expected a single \
                         'library' group (unbalanced braces may have closed it early)"
                    ),
                ));
            }
            self.consume_symbol(b';')?;
        }

        if library_name.is_empty() {
            return Err(self.error_here("missing top-level library group"));
        }
        let offset = self.lexer.offset();
        if let Some(cursor) = self.lexer.progress.as_mut() {
            cursor.publish(offset)?;
        }

        // The library header is only fully known once the body has been read
        // (units and templates may be declared after the cells that use them),
        // so resolve them now.
        let unit_context = UnitContext::from_library(
            units.voltage.as_deref(),
            units.current.as_deref(),
            units.time.as_deref(),
            units.capacitive_load_multiplier,
            units.capacitive_load.as_deref(),
            units.leakage_power.as_deref(),
        );
        let progress = self.lexer.progress.as_ref().map(|cursor| cursor.progress);
        let style = bus_naming_style_of(&units.attributes);
        let template_index = TemplateIndex::new(&units.templates);
        let batch_size = if progress.is_some() { 32 } else { usize::MAX };
        for batch in cells
            .chunks_mut(batch_size)
            .chain(units.scaled_cells.chunks_mut(batch_size))
        {
            ParseProgress::check_parse(progress)?;
            apply_units(batch, unit_context);
            resolve_table_templates_indexed(
                batch,
                &units.templates,
                &units.template_axes,
                &template_index,
            );
            resolve_bus_types(batch, &bus_types, &style);
        }
        let scaled_cells: Vec<(String, CellData)> = units
            .scaled_conditions
            .into_iter()
            .zip(units.scaled_cells.into_iter())
            .collect();
        resolve_table_templates_in(
            &mut units.driver_waveforms,
            &units.templates,
            &units.template_axes,
        );

        Ok(Document {
            library_name,
            voltage_unit: units.voltage,
            current_unit: units.current,
            time_unit: units.time,
            capacitive_load_unit: units.capacitive_load,
            templates: units.templates,
            template_axes: units.template_axes,
            attributes: units.attributes,
            operating_conditions: units.operating_conditions,
            capacitive_load_multiplier: units.capacitive_load_multiplier,
            leakage_power_unit: units.leakage_power,
            driver_waveforms: units.driver_waveforms,
            cells,
            scaled_cells,
            voltage_maps: units.voltage_maps,
            wire_loads: units.wire_loads,
            wire_load_selections: units.wire_load_selections,
            wire_load_tables: units.wire_load_tables,
            input_voltages: units.input_voltages,
            output_voltages: units.output_voltages,
            power_supply: units.power_supply,
            bus_types,
            source_path: None,
            digest: None,
            source_len: self.lexer.offset(),
            source_hash: Some(self.lexer.hash),
            cell_spans: std::mem::take(&mut self.cell_spans),
            edits: Arc::new(Mutex::new(Vec::new())),
            units: unit_context,
        })
    }

    pub fn parse_library_body(
        &mut self,
        cells: &mut Vec<CellData>,
        bus_types: &mut Vec<BusTypeData>,
        units: &mut LibraryUnits,
    ) -> Result<(), ParseError> {
        while !self.consume_symbol(b'}')? {
            let item_start = self.current_offset();
            if self.deferred_cells.is_some()
                && crate::threads::budget() > 1
                && matches!(
                    self.current,
                    Some(Token {
                        kind: TokenKind::Borrowed(b"cell"),
                        ..
                    })
                )
                && let Some((full, limit)) = self.lexer.slice_backing()
                && limit.saturating_sub(item_start) >= simd_scan::PARALLEL_SCAN_MIN_BYTES
            {
                if let Some(cursor) = self.lexer.progress.as_mut() {
                    cursor.publish(item_start)?;
                }
                let (scanned, end_pos) = simd_scan::parallel_scan_deferred_cells(
                    full,
                    item_start,
                    limit,
                    self.cell_filter,
                    self.lexer.progress.as_ref().map(|cursor| cursor.progress),
                );
                ParseProgress::check_parse(self.lexer.progress.as_ref().map(|c| c.progress))?;
                if end_pos > item_start {
                    if let Some(cursor) = self.lexer.progress.as_mut() {
                        cursor.resume_at(end_pos);
                    }
                    if let Some(deferred) = self.deferred_cells.as_mut() {
                        deferred.extend(scanned);
                    }
                    self.lexer.set_slice_cursor(end_pos);
                    self.previous_end = end_pos;
                    self.current = self.lexer.next_token()?;
                    continue;
                }
            }
            let name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&name)?;
                if self.consume_symbol(b'{')? {
                    match name.as_str() {
                        "cell" => {
                            let cell_name = args.first().cloned().unwrap_or_default();
                            if self
                                .cell_filter
                                .is_none_or(|filter| filter.matches(&cell_name))
                            {
                                if self.deferred_cells.is_some() {
                                    let body_start = self.previous_end;
                                    self.skip_group_body_fast()?;
                                    let body_end = self.previous_end;
                                    if let Some(deferred) = self.deferred_cells.as_mut() {
                                        deferred.push(DeferredCell {
                                            name: cell_name,
                                            item_start,
                                            body_start,
                                            body_end,
                                        });
                                    }
                                } else {
                                    let (cell, _) = self.parse_cell_body(cell_name.clone())?;
                                    cells.push(cell);
                                    // `previous_end` is the end of the cell's closing
                                    // brace: the group text is [item_start, end).
                                    self.cell_spans.push((
                                        cell_name,
                                        item_start,
                                        self.previous_end,
                                    ));
                                }
                            } else {
                                self.skip_group_body_fast()?;
                            }
                        }
                        "scaled_cell" => {
                            let cell_name = args.first().cloned().unwrap_or_default();
                            let operating_condition = args.get(1).cloned().unwrap_or_default();
                            if self
                                .cell_filter
                                .is_none_or(|filter| filter.matches(&cell_name))
                            {
                                if self.deferred_scaled_cells.is_some() {
                                    let body_start = self.previous_end;
                                    self.skip_group_body_fast()?;
                                    let body_end = self.previous_end;
                                    if let Some(deferred) = self.deferred_scaled_cells.as_mut() {
                                        deferred.push(DeferredScaledCell {
                                            name: cell_name,
                                            operating_condition,
                                            body_start,
                                            body_end,
                                        });
                                    }
                                } else {
                                    let (cell, _) = self.parse_cell_body(cell_name)?;
                                    units.scaled_cells.push(cell);
                                    units.scaled_conditions.push(operating_condition);
                                }
                            } else {
                                self.skip_group_body_fast()?;
                            }
                        }
                        "wire_load" => {
                            units.wire_loads.push(
                                self.parse_wire_load_body(
                                    args.first().cloned().unwrap_or_default(),
                                )?,
                            );
                        }
                        "wire_load_selection" => {
                            units
                                .wire_load_selections
                                .push(self.parse_wire_load_selection_body(
                                    args.first().cloned().unwrap_or_default(),
                                )?);
                        }
                        "wire_load_table" => {
                            units.wire_load_tables.push(WireLoadTableData {
                                name: args.first().cloned().unwrap_or_default(),
                                attributes: self.parse_attribute_body()?,
                            });
                        }
                        "input_voltage" => {
                            units.input_voltages.push(VoltageGroupData {
                                name: args.first().cloned().unwrap_or_default(),
                                attributes: self.parse_attribute_body()?,
                            });
                        }
                        "output_voltage" => {
                            units.output_voltages.push(VoltageGroupData {
                                name: args.first().cloned().unwrap_or_default(),
                                attributes: self.parse_attribute_body()?,
                            });
                        }
                        "power_supply" => {
                            units.power_supply = Some(self.parse_power_supply_body()?);
                        }
                        "type" => {
                            bus_types.push(
                                self.parse_bus_type_body(
                                    args.first().cloned().unwrap_or_default(),
                                )?,
                            );
                        }
                        "operating_conditions" => {
                            let oc_name = args.first().cloned().unwrap_or_default();
                            let attrs = self.parse_operating_conditions_body()?;
                            units.operating_conditions.push((oc_name, attrs));
                        }
                        "lu_table_template"
                        | "power_lut_template"
                        | "output_current_template"
                        | "ocv_table_template"
                        | "iv_table_template"
                        | "propagation_lut_template"
                        | "em_lut_template"
                        | "compact_lut_template" => {
                            let tmpl_name = args.first().cloned().unwrap_or_default();
                            let (vars, axes) = self.parse_template_body()?;
                            units.templates.push((tmpl_name, vars));
                            units.template_axes.push(axes);
                        }
                        "normalized_driver_waveform" => {
                            let tmpl = args.first().cloned();
                            if self.table_skip.skip_driver_waveform() {
                                self.skip_group_body_fast()?;
                            } else {
                                units
                                    .driver_waveforms
                                    .push(self.parse_timing_table_body(String::new(), tmpl)?);
                            }
                        }
                        _ => {
                            self.skip_group_body()?;
                        }
                    }
                    self.consume_symbol(b';')?;
                } else {
                    // Complex attribute, e.g. `capacitive_load_unit (1, ff)`.
                    if name == "capacitive_load_unit" {
                        units.capacitive_load = args.get(1).cloned();
                        units.capacitive_load_multiplier =
                            args.first().and_then(|value| parse_number(value));
                    }
                    if name == "voltage_map"
                        && args.len() >= 2
                        && let Some(voltage) = parse_number(&args[1])
                    {
                        units.voltage_maps.push((args[0].clone(), voltage));
                    }
                    units.attributes.push((name, args.join(", ")));
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match name.as_str() {
                    "voltage_unit" => units.voltage = Some(value.clone()),
                    "current_unit" => units.current = Some(value.clone()),
                    "time_unit" => units.time = Some(value.clone()),
                    "leakage_power_unit" => units.leakage_power = Some(value.clone()),
                    _ => {}
                }
                units.attributes.push((name, value));
            } else {
                return Err(self.error_here("expected '(' or ':' after library item name"));
            }
        }
        Ok(())
    }

    /// Parse a cell and report whether it contains a Liberty `memory` group.
    pub fn parse_cell_body(&mut self, name: String) -> Result<(CellData, bool), ParseError> {
        let mut area = None;
        let mut pins = Vec::new();
        let mut buses = Vec::new();
        let mut bundles = Vec::new();
        let mut attributes = Vec::new();
        let mut dynamic_currents = Vec::new();
        let mut ffs = Vec::new();
        let mut latches = Vec::new();
        let mut memory = false;
        let mut memory_data = None;
        let mut statetable = None;
        let mut test_cell = None;
        let mut mode_definitions = Vec::new();
        let mut leakage_powers = Vec::new();
        let mut pg_pins = Vec::new();
        let mut bus_types = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    match item_name.as_str() {
                        "pin" => {
                            // `pin (A, B, C) { ... }` shares one body across
                            // every name; parse it once, then clone only for
                            // extra names beyond the first.
                            let first =
                                self.parse_pin_body(args.first().cloned().unwrap_or_default())?;
                            if !self.project_cells {
                                let base = pins.len();
                                pins.push(first);
                                for extra in args.iter().skip(1) {
                                    let mut clone = pins[base].clone();
                                    clone.name = extra.clone();
                                    pins.push(clone);
                                }
                            }
                        }
                        "type" => {
                            keep_nested(
                                self.project_cells,
                                &mut bus_types,
                                self.parse_bus_type_body(
                                    args.first().cloned().unwrap_or_default(),
                                )?,
                            );
                        }
                        "bus" => {
                            keep_nested(
                                self.project_cells,
                                &mut buses,
                                self.parse_bus_body(args.first().cloned().unwrap_or_default())?,
                            );
                        }
                        "bundle" => {
                            keep_nested(
                                self.project_cells,
                                &mut bundles,
                                self.parse_bundle_body(args.first().cloned().unwrap_or_default())?,
                            );
                        }
                        "dynamic_current" => {
                            keep_nested(
                                self.project_cells,
                                &mut dynamic_currents,
                                self.parse_dynamic_current_body()?,
                            );
                        }
                        // `ff_bank`/`latch_bank` reuse the same parser; the
                        // third header arg is the bank width. Every group is
                        // kept in file order (multi-bit flops declare one
                        // per bit): `ff`/`latch` below mirror the first.
                        // `statetable` is a tabular state-transition group,
                        // not a boolean expression, so it stays skipped.
                        "ff" | "ff_bank" => {
                            ffs.push(self.parse_ff_body(&args)?);
                        }
                        "latch" | "latch_bank" => {
                            latches.push(self.parse_latch_body(&args)?);
                        }
                        "memory" => {
                            memory = true;
                            memory_data = Some(self.parse_memory_body()?);
                        }
                        "statetable" => {
                            statetable = Some(self.parse_statetable_body(&args)?);
                        }
                        "test_cell" => {
                            test_cell = Some(self.parse_test_cell_body()?);
                        }
                        "mode_definition" => {
                            mode_definitions.push(self.parse_mode_definition_body(
                                args.first().cloned().unwrap_or_default(),
                            )?);
                        }
                        "leakage_power" => {
                            keep_nested(
                                self.project_cells,
                                &mut leakage_powers,
                                self.parse_leakage_power_body()?,
                            );
                        }
                        "pg_pin" => {
                            let first =
                                self.parse_pg_pin_body(args.first().cloned().unwrap_or_default())?;
                            if !self.project_cells {
                                let base = pg_pins.len();
                                pg_pins.push(first);
                                for extra in args.iter().skip(1) {
                                    let mut clone = pg_pins[base].clone();
                                    clone.name = extra.clone();
                                    pg_pins.push(clone);
                                }
                            }
                        }
                        _ => {
                            self.skip_group_body()?;
                        }
                    }
                    self.consume_symbol(b';')?;
                } else {
                    attributes.push((item_name, args.join(", ")));
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                if item_name == "area" {
                    area = parse_number(&value);
                }
                attributes.push((item_name, value));
            } else {
                return Err(self.error_here("expected '(' or ':' after cell item name"));
            }
        }
        let mut cell = CellData {
            name,
            area,
            pins,
            buses,
            bundles,
            bus_types,
            attributes,
            dynamic_currents,
            ff: ffs.first().cloned(),
            latch: latches.first().cloned(),
            ffs,
            latches,
            memory: memory_data,
            statetable,
            test_cell,
            mode_definitions,
            leakage_powers,
            pg_pins,
            units: UnitContext::default(),
        };
        if self.pack_cell_tables {
            table_storage::pack_cell(&mut cell, self.lexer.progress.as_ref().map(|c| c.progress))?;
        }
        Ok((cell, memory))
    }

    /// Parse a body of only simple/complex attributes (unknown groups are
    /// skipped whole), for `memory`, `memory_read`/`memory_write`,
    /// `wire_load_table`, and voltage groups.
    pub fn parse_attribute_body(&mut self) -> Result<Vec<(String, String)>, ParseError> {
        let mut attributes = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                if !self.project_cells {
                    attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in attribute group"));
            }
        }
        Ok(attributes)
    }

    /// Parse a `memory () { ... }` body.
    pub fn parse_memory_body(&mut self) -> Result<MemoryData, ParseError> {
        Ok(MemoryData {
            attributes: self.parse_attribute_body()?,
        })
    }

    /// Parse a `memory_read` / `memory_write` body.
    pub fn parse_memory_port_body(&mut self) -> Result<MemoryPortData, ParseError> {
        Ok(MemoryPortData {
            attributes: self.parse_attribute_body()?,
        })
    }

    /// Parse a `statetable (inputs, internal) { table : "..."; }` body.
    /// `args` are the header arguments.
    pub fn parse_statetable_body(&mut self, args: &[String]) -> Result<StateTableData, ParseError> {
        let mut table_data = StateTableData {
            input_nodes: args
                .first()
                .map(|arg| members_from_args(std::slice::from_ref(arg)))
                .unwrap_or_default(),
            internal_nodes: args
                .get(1)
                .map(|arg| members_from_args(std::slice::from_ref(arg)))
                .unwrap_or_default(),
            ..StateTableData::default()
        };
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let inner = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        table_data.attributes.push((item_name, inner.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                if item_name == "table" {
                    table_data.table = Some(value.clone());
                }
                if !self.project_cells {
                    table_data.attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in statetable group"));
            }
        }
        if let Some(table) = &table_data.table {
            table_data.rows = parse_statetable_rows(table);
        }
        Ok(table_data)
    }

    /// Parse one `mode_value` body. `name` is the header argument.
    pub fn parse_mode_value_body(&mut self, name: String) -> Result<ModeValueData, ParseError> {
        let mut value = ModeValueData {
            name,
            ..ModeValueData::default()
        };
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        value.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let attr_value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "when" => value.when = Some(attr_value.clone()),
                    "sdf_cond" => value.sdf_cond = Some(attr_value.clone()),
                    _ => {}
                }
                if !self.project_cells {
                    value.attributes.push((item_name, attr_value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in mode_value group"));
            }
        }
        Ok(value)
    }

    /// Parse a `mode_definition (name) { mode_value (...) {...} ... }` body.
    pub fn parse_mode_definition_body(
        &mut self,
        name: String,
    ) -> Result<ModeDefinitionData, ParseError> {
        let mut definition = ModeDefinitionData {
            name,
            ..ModeDefinitionData::default()
        };
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    if item_name == "mode_value" {
                        definition.values.push(
                            self.parse_mode_value_body(args.first().cloned().unwrap_or_default())?,
                        );
                    } else {
                        self.skip_group_body()?;
                    }
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        definition.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let attr_value = self.read_simple_attribute_value()?;
                if !self.project_cells {
                    definition.attributes.push((item_name, attr_value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in mode_definition group"));
            }
        }
        Ok(definition)
    }

    /// Parse a cell-level `test_cell () { ... }` body, reusing the pin, bus,
    /// bundle, ff/latch, and statetable parsers.
    pub fn parse_test_cell_body(&mut self) -> Result<TestCellData, ParseError> {
        let mut test_cell = TestCellData::default();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    match item_name.as_str() {
                        "pin" => {
                            let first =
                                self.parse_pin_body(args.first().cloned().unwrap_or_default())?;
                            if !self.project_cells {
                                let base = test_cell.pins.len();
                                test_cell.pins.push(first);
                                for extra in args.iter().skip(1) {
                                    let mut clone = test_cell.pins[base].clone();
                                    clone.name = extra.clone();
                                    test_cell.pins.push(clone);
                                }
                            }
                        }
                        "bus" => {
                            keep_nested(
                                self.project_cells,
                                &mut test_cell.buses,
                                self.parse_bus_body(args.first().cloned().unwrap_or_default())?,
                            );
                        }
                        "bundle" => {
                            keep_nested(
                                self.project_cells,
                                &mut test_cell.bundles,
                                self.parse_bundle_body(args.first().cloned().unwrap_or_default())?,
                            );
                        }
                        "ff" | "ff_bank" => {
                            test_cell.ffs.push(self.parse_ff_body(&args)?);
                        }
                        "latch" | "latch_bank" => {
                            test_cell.latches.push(self.parse_latch_body(&args)?);
                        }
                        "statetable" => {
                            test_cell.statetable = Some(self.parse_statetable_body(&args)?);
                        }
                        _ => {
                            self.skip_group_body()?;
                        }
                    }
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        test_cell.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let attr_value = self.read_simple_attribute_value()?;
                if !self.project_cells {
                    test_cell.attributes.push((item_name, attr_value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in test_cell group"));
            }
        }
        Ok(test_cell)
    }

    /// Parse a library-level `wire_load (name) { ... }` body.
    pub fn parse_wire_load_body(&mut self, name: String) -> Result<WireLoadData, ParseError> {
        let mut wire_load = WireLoadData {
            name,
            ..WireLoadData::default()
        };
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if item_name == "fanout_length"
                        && let (Some(fanout), Some(length)) = (
                            args.first().and_then(|v| parse_number(v)),
                            args.get(1).and_then(|v| parse_number(v)),
                        )
                    {
                        wire_load.fanout_lengths.push((fanout, length));
                    }
                    if !self.project_cells {
                        wire_load.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "resistance" => wire_load.resistance = parse_number(&value),
                    "capacitance" => wire_load.capacitance = parse_number(&value),
                    "area" => wire_load.area = parse_number(&value),
                    "slope" => wire_load.slope = parse_number(&value),
                    _ => {}
                }
                if !self.project_cells {
                    wire_load.attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in wire_load group"));
            }
        }
        Ok(wire_load)
    }

    /// Parse a library-level `wire_load_selection (name) { ... }` body.
    pub fn parse_wire_load_selection_body(
        &mut self,
        name: String,
    ) -> Result<WireLoadSelectionData, ParseError> {
        let mut selection = WireLoadSelectionData {
            name,
            ..WireLoadSelectionData::default()
        };
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if item_name == "wire_load_from_area"
                        && let (Some(min), Some(max)) = (
                            args.first().and_then(|v| parse_number(v)),
                            args.get(1).and_then(|v| parse_number(v)),
                        )
                    {
                        selection
                            .areas
                            .push((min, max, args.get(2).cloned().unwrap_or_default()));
                    }
                    if !self.project_cells {
                        selection.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                if !self.project_cells {
                    selection.attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in wire_load_selection group"));
            }
        }
        Ok(selection)
    }

    /// Parse the library-level `power_supply () { ... }` body.
    pub fn parse_power_supply_body(&mut self) -> Result<PowerSupplyData, ParseError> {
        let mut supply = PowerSupplyData::default();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if item_name == "power_rail"
                        && let (Some(rail), Some(voltage)) = (
                            args.first().cloned(),
                            args.get(1).and_then(|v| parse_number(v)),
                        )
                    {
                        supply.power_rails.push((rail, voltage));
                    }
                    if !self.project_cells {
                        supply.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                if item_name == "default_power_rail" {
                    supply.default_power_rail = Some(value.clone());
                }
                if !self.project_cells {
                    supply.attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in power_supply group"));
            }
        }
        Ok(supply)
    }

    /// Parse an `electromigration () { ... }` body: typed simple attributes
    /// plus any nested table groups.
    pub fn parse_electromigration_body(&mut self) -> Result<ElectromigrationData, ParseError> {
        let mut em = ElectromigrationData::default();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    if self.table_skip.skip_electromigration_table(&item_name) {
                        self.skip_group_body_fast()?;
                    } else {
                        let template = args.first().cloned();
                        em.tables
                            .push(self.parse_timing_table_body(item_name, template)?);
                    }
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        em.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "related_pin" => em.related_pin = Some(value.clone()),
                    "related_bus_pins" => em.related_bus_pins = Some(value.clone()),
                    "when" => em.when = Some(value.clone()),
                    _ => {}
                }
                if !self.project_cells {
                    em.attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in electromigration group"));
            }
        }
        Ok(em)
    }

    pub fn parse_pg_pin_body(&mut self, name: String) -> Result<PgPinData, ParseError> {
        let mut attributes = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let _args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                }
                self.consume_symbol(b';')?;
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                keep_nested(self.project_cells, &mut attributes, (item_name, value));
            } else {
                return Err(self.error_here("expected '(' or ':' in pg_pin"));
            }
        }
        Ok(PgPinData { name, attributes })
    }

    /// Parse a `leakage_power` body: a `value` plus optional `when` /
    /// `related_pg_pin`. Any nested groups are skipped.
    pub fn parse_leakage_power_body(&mut self) -> Result<LeakagePowerData, ParseError> {
        let mut leak = LeakagePowerData::default();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let _args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                }
                self.consume_symbol(b';')?;
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "value" => leak.value = parse_number(&value),
                    "when" => leak.when = Some(value),
                    "related_pg_pin" => leak.related_pg_pin = Some(value),
                    _ => {}
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in leakage_power"));
            }
        }
        Ok(leak)
    }

    /// Parse an `ff` / `ff_bank` body. `args` are the header arguments; the
    /// first two are the state-variable names and a third (on `ff_bank`) is
    /// the bank width.
    pub fn parse_ff_body(&mut self, args: &[String]) -> Result<FfData, ParseError> {
        let mut ff = FfData {
            variable1: args.first().cloned(),
            variable2: args.get(1).cloned(),
            bank_width: args
                .get(2)
                .and_then(|value| value.trim().parse::<usize>().ok()),
            ..FfData::default()
        };
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        ff.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "next_state" => ff.next_state = Some(value.clone()),
                    "clocked_on" => ff.clocked_on = Some(value.clone()),
                    "clocked_on_also" => ff.clocked_on_also = Some(value.clone()),
                    "clear" => ff.clear = Some(value.clone()),
                    "preset" => ff.preset = Some(value.clone()),
                    "clear_preset_var1" => ff.clear_preset_var1 = Some(value.clone()),
                    "clear_preset_var2" => ff.clear_preset_var2 = Some(value.clone()),
                    "power_down_function" => ff.power_down_function = Some(value.clone()),
                    _ => {}
                }
                if !self.project_cells {
                    ff.attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in ff group"));
            }
        }
        Ok(ff)
    }

    /// Parse a `latch` / `latch_bank` body. `args` are the header arguments;
    /// the first two are the state-variable names and a third (on
    /// `latch_bank`) is the bank width.
    pub fn parse_latch_body(&mut self, args: &[String]) -> Result<LatchData, ParseError> {
        let mut latch = LatchData {
            variable1: args.first().cloned(),
            variable2: args.get(1).cloned(),
            bank_width: args
                .get(2)
                .and_then(|value| value.trim().parse::<usize>().ok()),
            ..LatchData::default()
        };
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                    self.consume_symbol(b';')?;
                } else {
                    if !self.project_cells {
                        latch.attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "enable" => latch.enable = Some(value.clone()),
                    "enable_also" => latch.enable_also = Some(value.clone()),
                    "data_in" => latch.data_in = Some(value.clone()),
                    "clear" => latch.clear = Some(value.clone()),
                    "preset" => latch.preset = Some(value.clone()),
                    "clear_preset_var1" => latch.clear_preset_var1 = Some(value.clone()),
                    "clear_preset_var2" => latch.clear_preset_var2 = Some(value.clone()),
                    "power_down_function" => latch.power_down_function = Some(value.clone()),
                    _ => {}
                }
                if !self.project_cells {
                    latch.attributes.push((item_name, value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in latch group"));
            }
        }
        Ok(latch)
    }

    pub fn parse_dynamic_current_body(&mut self) -> Result<DynamicCurrentData, ParseError> {
        let mut related_inputs = None;
        let mut related_outputs = None;
        let mut when = None;
        let mut switching_groups = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let _args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    if item_name == "switching_group" {
                        keep_nested(
                            self.project_cells,
                            &mut switching_groups,
                            self.parse_switching_group_body()?,
                        );
                    } else {
                        self.skip_group_body()?;
                    }
                    self.consume_symbol(b';')?;
                } else {
                    // Complex attr (e.g. typical_capacitances) — ignored.
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "related_inputs" => related_inputs = Some(value),
                    "related_outputs" => related_outputs = Some(value),
                    "when" => when = Some(value),
                    _ => {}
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in dynamic_current"));
            }
        }
        Ok(DynamicCurrentData {
            related_inputs,
            related_outputs,
            when,
            switching_groups,
        })
    }

    pub fn parse_switching_group_body(&mut self) -> Result<SwitchingGroupData, ParseError> {
        let mut input_switching_condition = None;
        let mut output_switching_condition = None;
        let mut pg_currents = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    if item_name == "pg_current" {
                        keep_nested(
                            self.project_cells,
                            &mut pg_currents,
                            self.parse_pg_current_body(args.first().cloned())?,
                        );
                    } else {
                        self.skip_group_body()?;
                    }
                    self.consume_symbol(b';')?;
                } else {
                    // `input_switching_condition (rise)` etc. are complex attrs.
                    match item_name.as_str() {
                        "input_switching_condition" => {
                            input_switching_condition = args.first().cloned();
                        }
                        "output_switching_condition" => {
                            output_switching_condition = args.first().cloned();
                        }
                        _ => {}
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let _ = self.read_simple_attribute_value()?;
            } else {
                return Err(self.error_here("expected '(' or ':' in switching_group"));
            }
        }
        Ok(SwitchingGroupData {
            input_switching_condition,
            output_switching_condition,
            pg_currents,
        })
    }

    pub fn parse_pg_current_body(
        &mut self,
        pg_pin: Option<String>,
    ) -> Result<PgCurrentData, ParseError> {
        let mut vectors = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    if item_name == "vector" {
                        if self.table_skip.skip_dynamic_current_vector() {
                            self.skip_group_body_fast()?;
                        } else {
                            let tmpl = args.first().cloned();
                            vectors.push(self.parse_timing_table_body("vector".to_string(), tmpl)?);
                        }
                    } else {
                        self.skip_group_body()?;
                    }
                    self.consume_symbol(b';')?;
                } else {
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let _ = self.read_simple_attribute_value()?;
            } else {
                return Err(self.error_here("expected '(' or ':' in pg_current"));
            }
        }
        Ok(PgCurrentData { pg_pin, vectors })
    }

    pub fn parse_pin_body(&mut self, name: String) -> Result<PinData, ParseError> {
        let mut direction = None;
        let mut function = None;
        let mut three_state = None;
        let mut power_down_function = None;
        let mut timing_arcs = Vec::new();
        let mut internal_powers = Vec::new();
        let mut ccsn_stages = Vec::new();
        let mut receiver_capacitances = Vec::new();
        let mut memory_read = None;
        let mut memory_write = None;
        let mut electromigrations = Vec::new();
        let mut attributes = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word_cow()?;
            if self.consume_symbol(b'(')? {
                match item_name.as_ref() {
                    "timing" => {
                        let _ = self.read_single_optional_arg()?;
                        if self.consume_symbol(b'{')? {
                            keep_nested(
                                self.project_cells,
                                &mut timing_arcs,
                                self.parse_timing_body()?,
                            );
                        }
                        self.consume_symbol(b';')?;
                    }
                    "internal_power" => {
                        let _ = self.read_single_optional_arg()?;
                        if self.consume_symbol(b'{')? {
                            keep_nested(
                                self.project_cells,
                                &mut internal_powers,
                                self.parse_internal_power_body()?,
                            );
                        }
                        self.consume_symbol(b';')?;
                    }
                    name if is_ccsn_stage_group(name) => {
                        let _ = self.read_single_optional_arg()?;
                        if self.consume_symbol(b'{')? {
                            keep_nested(
                                self.project_cells,
                                &mut ccsn_stages,
                                self.parse_ccsn_stage_body(item_name.into_owned())?,
                            );
                        }
                        self.consume_symbol(b';')?;
                    }
                    "receiver_capacitance" => {
                        let _ = self.read_single_optional_arg()?;
                        if self.consume_symbol(b'{')? {
                            let mut nested = self.parse_receiver_capacitance_body()?;
                            if !self.project_cells {
                                receiver_capacitances.append(&mut nested);
                            }
                        }
                        self.consume_symbol(b';')?;
                    }
                    _ => {
                        let args = self.read_args(&item_name)?;
                        if self.consume_symbol(b'{')? {
                            if item_name.as_ref() == "memory_read" {
                                let port = self.parse_memory_port_body()?;
                                if !self.project_cells {
                                    memory_read = Some(port);
                                }
                            } else if item_name.as_ref() == "memory_write" {
                                let port = self.parse_memory_port_body()?;
                                if !self.project_cells {
                                    memory_write = Some(port);
                                }
                            } else if item_name.as_ref() == "electromigration" {
                                let em = self.parse_electromigration_body()?;
                                if !self.project_cells {
                                    electromigrations.push(em);
                                }
                            } else {
                                self.skip_group_body_fast()?;
                            }
                            self.consume_symbol(b';')?;
                        } else {
                            // Complex attribute, e.g. `rise_capacitance_range (0.55, 0.74)`.
                            if !self.project_cells {
                                attributes.push((item_name.into_owned(), args.join(", ")));
                            }
                            self.consume_symbol(b';')?;
                        }
                    }
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_ref() {
                    "direction" => direction = Some(value.clone()),
                    "function" => function = Some(value.clone()),
                    "three_state" => three_state = Some(value.clone()),
                    "power_down_function" => power_down_function = Some(value.clone()),
                    _ => {}
                }
                if !self.project_cells {
                    attributes.push((item_name.into_owned(), value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' after pin item name"));
            }
        }
        Ok(PinData {
            name,
            direction,
            function,
            three_state,
            power_down_function,
            timing_arcs,
            internal_powers,
            ccsn_stages,
            receiver_capacitances,
            memory_read,
            memory_write,
            electromigrations,
            attributes,
            units: UnitContext::default(),
        })
    }

    pub fn parse_internal_power_body(&mut self) -> Result<InternalPowerData, ParseError> {
        let mut related_pin = None;
        let mut related_pg_pin = None;
        let mut when = None;
        let mut attributes = Vec::new();
        let mut tables = Vec::new();
        let mut sigma_tables = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word_cow()?;
            if self.consume_symbol(b'(')? {
                if is_power_table_group(&item_name) {
                    let template = self.read_single_optional_arg()?;
                    if self.consume_symbol(b'{')? {
                        if self.table_skip.skip_power_table(&item_name) {
                            self.skip_group_body_fast()?;
                        } else {
                            tables.push(
                                self.parse_timing_table_body(item_name.into_owned(), template)?,
                            );
                        }
                    } else if !self.project_cells {
                        attributes.push((item_name.into_owned(), template.unwrap_or_default()));
                    }
                    self.consume_symbol(b';')?;
                } else if is_sigma_table_group(&item_name) {
                    let template = self.read_single_optional_arg()?;
                    if self.consume_symbol(b'{')? {
                        if self.table_skip.skip_sigma_table(&item_name, true) {
                            self.skip_group_body_fast()?;
                        } else {
                            let mut table =
                                self.parse_timing_table_body(item_name.into_owned(), template)?;
                            if table.sigma_type.is_none() {
                                table.sigma_type = Some("early_and_late".to_string());
                            }
                            sigma_tables.push(table);
                        }
                    } else if !self.project_cells {
                        attributes.push((item_name.into_owned(), template.unwrap_or_default()));
                    }
                    self.consume_symbol(b';')?;
                } else {
                    let args = self.read_args(&item_name)?;
                    if self.consume_symbol(b'{')? {
                        self.skip_group_body_fast()?;
                        self.consume_symbol(b';')?;
                    } else {
                        if !self.project_cells {
                            attributes.push((item_name.into_owned(), args.join(", ")));
                        }
                        self.consume_symbol(b';')?;
                    }
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_ref() {
                    "related_pin" => related_pin = Some(value.clone()),
                    "related_pg_pin" => related_pg_pin = Some(value.clone()),
                    "when" => when = Some(value.clone()),
                    _ => {}
                }
                if !self.project_cells {
                    attributes.push((item_name.into_owned(), value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' after internal_power item name"));
            }
        }
        Ok(InternalPowerData {
            related_pin,
            related_pg_pin,
            when,
            attributes,
            tables,
            sigma_tables,
        })
    }

    pub fn parse_bus_body(&mut self, name: String) -> Result<BusData, ParseError> {
        let mut direction = None;
        let mut function = None;
        let mut three_state = None;
        let mut power_down_function = None;
        let mut bus_type = None;
        let mut pins = Vec::new();
        let mut timing_arcs = Vec::new();
        let mut internal_powers = Vec::new();
        let mut memory_read = None;
        let mut memory_write = None;
        let mut electromigrations = Vec::new();
        let mut attributes = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    match item_name.as_str() {
                        "pin" => {
                            let first =
                                self.parse_pin_body(args.first().cloned().unwrap_or_default())?;
                            if !self.project_cells {
                                let base = pins.len();
                                pins.push(first);
                                for extra in args.iter().skip(1) {
                                    let mut clone = pins[base].clone();
                                    clone.name = extra.clone();
                                    pins.push(clone);
                                }
                            }
                        }
                        "timing" => {
                            keep_nested(
                                self.project_cells,
                                &mut timing_arcs,
                                self.parse_timing_body()?,
                            );
                        }
                        "internal_power" => {
                            keep_nested(
                                self.project_cells,
                                &mut internal_powers,
                                self.parse_internal_power_body()?,
                            );
                        }
                        "memory_read" => {
                            let port = self.parse_memory_port_body()?;
                            if !self.project_cells {
                                memory_read = Some(port);
                            }
                        }
                        "memory_write" => {
                            let port = self.parse_memory_port_body()?;
                            if !self.project_cells {
                                memory_write = Some(port);
                            }
                        }
                        "electromigration" => {
                            let em = self.parse_electromigration_body()?;
                            if !self.project_cells {
                                electromigrations.push(em);
                            }
                        }
                        _ => {
                            self.skip_group_body()?;
                        }
                    }
                    self.consume_symbol(b';')?;
                } else {
                    if item_name == "members" {
                        // The member pins inherit from the bus after the
                        // whole body is read, so `direction` need not come
                        // before `members(...)`.
                        pins.extend(members_from_args(&args).into_iter().map(|name| PinData {
                            name,
                            direction: None,
                            function: None,
                            three_state: None,
                            power_down_function: None,
                            timing_arcs: Vec::new(),
                            internal_powers: Vec::new(),
                            ccsn_stages: Vec::new(),
                            receiver_capacitances: Vec::new(),
                            memory_read: None,
                            memory_write: None,
                            electromigrations: Vec::new(),
                            attributes: Vec::new(),
                            units: UnitContext::default(),
                        }));
                    }
                    if !self.project_cells {
                        attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "direction" => direction = Some(value.clone()),
                    "function" => function = Some(value.clone()),
                    "three_state" => three_state = Some(value.clone()),
                    "power_down_function" => power_down_function = Some(value.clone()),
                    "bus_type" => bus_type = Some(value.clone()),
                    _ => {}
                }
                keep_nested(self.project_cells, &mut attributes, (item_name, value));
            } else {
                return Err(self.error_here("expected '(' or ':' after bus item name"));
            }
        }
        inherit_bus_pin_fields(&mut pins, &direction, &three_state, &power_down_function);
        Ok(BusData {
            name,
            direction,
            function,
            three_state,
            power_down_function,
            bus_type,
            pins,
            timing_arcs,
            internal_powers,
            memory_read,
            memory_write,
            electromigrations,
            attributes,
            units: UnitContext::default(),
            resolved_bit_names: Vec::new(),
        })
    }

    pub fn parse_bundle_body(&mut self, name: String) -> Result<BundleData, ParseError> {
        let mut direction = None;
        let mut function = None;
        let mut three_state = None;
        let mut power_down_function = None;
        let mut members = Vec::new();
        let mut pins = Vec::new();
        let mut timing_arcs = Vec::new();
        let mut internal_powers = Vec::new();
        let mut memory_read = None;
        let mut memory_write = None;
        let mut electromigrations = Vec::new();
        let mut attributes = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    match item_name.as_str() {
                        "pin" => {
                            let first =
                                self.parse_pin_body(args.first().cloned().unwrap_or_default())?;
                            if !self.project_cells {
                                let base = pins.len();
                                pins.push(first);
                                for extra in args.iter().skip(1) {
                                    let mut clone = pins[base].clone();
                                    clone.name = extra.clone();
                                    pins.push(clone);
                                }
                            }
                        }
                        "timing" => {
                            keep_nested(
                                self.project_cells,
                                &mut timing_arcs,
                                self.parse_timing_body()?,
                            );
                        }
                        "internal_power" => {
                            keep_nested(
                                self.project_cells,
                                &mut internal_powers,
                                self.parse_internal_power_body()?,
                            );
                        }
                        "memory_read" => {
                            let port = self.parse_memory_port_body()?;
                            if !self.project_cells {
                                memory_read = Some(port);
                            }
                        }
                        "memory_write" => {
                            let port = self.parse_memory_port_body()?;
                            if !self.project_cells {
                                memory_write = Some(port);
                            }
                        }
                        "electromigration" => {
                            let em = self.parse_electromigration_body()?;
                            if !self.project_cells {
                                electromigrations.push(em);
                            }
                        }
                        _ => {
                            self.skip_group_body()?;
                        }
                    }
                    self.consume_symbol(b';')?;
                } else {
                    if item_name == "members" {
                        members = members_from_args(&args);
                    }
                    if !self.project_cells {
                        attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_str() {
                    "direction" => direction = Some(value.clone()),
                    "function" => function = Some(value.clone()),
                    "three_state" => three_state = Some(value.clone()),
                    "power_down_function" => power_down_function = Some(value.clone()),
                    _ => {}
                }
                keep_nested(self.project_cells, &mut attributes, (item_name, value));
            } else {
                return Err(self.error_here("expected '(' or ':' after bundle item name"));
            }
        }
        inherit_bus_pin_fields(&mut pins, &direction, &three_state, &power_down_function);
        Ok(BundleData {
            name,
            direction,
            function,
            three_state,
            power_down_function,
            members,
            pins,
            timing_arcs,
            internal_powers,
            memory_read,
            memory_write,
            electromigrations,
            attributes,
            units: UnitContext::default(),
        })
    }

    pub fn parse_bus_type_body(&mut self, name: String) -> Result<BusTypeData, ParseError> {
        let mut attributes = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                keep_nested(self.project_cells, &mut attributes, (item_name, value));
            } else if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                } else {
                    if !self.project_cells {
                        attributes.push((item_name, args.join(", ")));
                    }
                    self.consume_symbol(b';')?;
                }
            } else {
                return Err(self.error_here("expected '(' or ':' after type item name"));
            }
        }
        Ok(BusTypeData { name, attributes })
    }

    /// Parse an `operating_conditions` body: its simple/complex attributes
    /// (`nom_voltage`, `nom_temperature`, `process`, …). Nested groups are
    /// skipped.
    pub fn parse_operating_conditions_body(&mut self) -> Result<Vec<(String, String)>, ParseError> {
        let mut attributes = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                }
                if !self.project_cells {
                    attributes.push((item_name, args.join(", ")));
                }
                self.consume_symbol(b';')?;
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                keep_nested(self.project_cells, &mut attributes, (item_name, value));
            } else {
                return Err(self.error_here("expected '(' or ':' in operating_conditions"));
            }
        }
        Ok(attributes)
    }

    /// Read the roles and default coordinates of a lookup-table template.
    fn parse_template_body(&mut self) -> Result<([Option<String>; 3], [Vec<f64>; 3]), ParseError> {
        let mut vars: [Option<String>; 3] = [None, None, None];
        let mut axes = [Vec::new(), Vec::new(), Vec::new()];
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word_cow()?;
            if !self.table_skip.skips_all()
                && matches!(item_name.as_ref(), "index_1" | "index_2" | "index_3")
                && let Some(vals) = self.try_parse_float_parens()?
            {
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                } else {
                    match item_name.as_ref() {
                        "index_1" => axes[0] = vals,
                        "index_2" => axes[1] = vals,
                        "index_3" => axes[2] = vals,
                        _ => {}
                    }
                }
                self.consume_symbol(b';')?;
            } else if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    self.skip_group_body()?;
                } else if !self.table_skip.skips_all() {
                    match item_name.as_ref() {
                        "index_1" => axes[0] = parse_float_list(args.first()),
                        "index_2" => axes[1] = parse_float_list(args.first()),
                        "index_3" => axes[2] = parse_float_list(args.first()),
                        _ => {}
                    }
                }
                self.consume_symbol(b';')?;
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_ref() {
                    "variable_1" => vars[0] = Some(value),
                    "variable_2" => vars[1] = Some(value),
                    "variable_3" => vars[2] = Some(value),
                    _ => {}
                }
            } else {
                return Err(self.error_here("expected '(' or ':' in template body"));
            }
        }
        Ok((vars, axes))
    }

    /// Parse a `receiver_capacitance () { ... }` wrapper body: the nested
    /// `receiver_capacitance1/2_rise/fall` tables, in file order. Unknown
    /// nested groups and simple attributes are skipped; with `skip_tables`
    /// the table bodies are byte-skipped and the result is empty.
    pub fn parse_receiver_capacitance_body(&mut self) -> Result<Vec<TimingTableData>, ParseError> {
        let mut tables = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word()?;
            if self.consume_symbol(b'(')? {
                let args = self.read_args(&item_name)?;
                if self.consume_symbol(b'{')? {
                    let is_receiver_table = matches!(
                        item_name.as_str(),
                        "receiver_capacitance1_rise"
                            | "receiver_capacitance1_fall"
                            | "receiver_capacitance2_rise"
                            | "receiver_capacitance2_fall"
                    );
                    if is_receiver_table {
                        if self.table_skip.skip_timing_table(&item_name) {
                            self.skip_group_body_fast()?;
                        } else {
                            let template = args.first().cloned();
                            tables.push(self.parse_timing_table_body(item_name, template)?);
                        }
                    } else {
                        self.skip_group_body()?;
                    }
                    self.consume_symbol(b';')?;
                } else {
                    self.consume_symbol(b';')?;
                }
            } else if self.consume_symbol(b':')? {
                let _ = self.read_simple_attribute_value()?;
            } else {
                return Err(self.error_here("expected '(' or ':' in receiver_capacitance group"));
            }
        }
        Ok(tables)
    }

    pub fn parse_timing_body(&mut self) -> Result<TimingArcData, ParseError> {
        let mut related_pin = None;
        let mut timing_type = None;
        let mut when = None;
        let mut sdf_cond = None;
        let mut timing_sense = None;
        let mut attributes = Vec::new();
        let mut tables = Vec::new();
        let mut sigma_tables = Vec::new();
        let mut ccsn_stages = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word_cow()?;
            if self.consume_symbol(b'(')? {
                if is_ccsn_stage_group(&item_name) {
                    let _ = self.read_single_optional_arg()?;
                    if self.consume_symbol(b'{')? {
                        keep_nested(
                            self.project_cells,
                            &mut ccsn_stages,
                            self.parse_ccsn_stage_body(item_name.into_owned())?,
                        );
                    }
                    self.consume_symbol(b';')?;
                } else if is_sigma_table_group(&item_name) {
                    let template = self.read_single_optional_arg()?;
                    if self.consume_symbol(b'{')? {
                        if self.table_skip.skip_sigma_table(&item_name, false) {
                            self.skip_group_body_fast()?;
                        } else {
                            let mut table =
                                self.parse_timing_table_body(item_name.into_owned(), template)?;
                            if table.sigma_type.is_none() {
                                table.sigma_type = Some("early_and_late".to_string());
                            }
                            sigma_tables.push(table);
                        }
                    }
                    self.consume_symbol(b';')?;
                } else if is_timing_table_group(&item_name) {
                    let template = self.read_single_optional_arg()?;
                    if self.consume_symbol(b'{')? {
                        if self.table_skip.skip_timing_table(&item_name) {
                            self.skip_group_body_fast()?;
                        } else {
                            tables.push(
                                self.parse_timing_table_body(item_name.into_owned(), template)?,
                            );
                        }
                    }
                    self.consume_symbol(b';')?;
                } else if item_name.as_ref() == "receiver_capacitance" {
                    let _ = self.read_single_optional_arg()?;
                    if self.consume_symbol(b'{')? {
                        let mut nested = self.parse_receiver_capacitance_body()?;
                        tables.append(&mut nested);
                    }
                    self.consume_symbol(b';')?;
                } else {
                    let args = self.read_args(&item_name)?;
                    if self.consume_symbol(b'{')? {
                        self.skip_group_body_fast()?;
                        self.consume_symbol(b';')?;
                    } else {
                        if !self.project_cells {
                            attributes.push((item_name.into_owned(), args.join(", ")));
                        }
                        self.consume_symbol(b';')?;
                    }
                }
            } else if self.consume_symbol(b':')? {
                let value = self.read_simple_attribute_value()?;
                match item_name.as_ref() {
                    "related_pin" => related_pin = Some(value.clone()),
                    "timing_type" => timing_type = Some(value.clone()),
                    "when" => when = Some(value.clone()),
                    "sdf_cond" => sdf_cond = Some(value.clone()),
                    "timing_sense" => timing_sense = Some(value.clone()),
                    _ => {}
                }
                if !self.project_cells {
                    attributes.push((item_name.into_owned(), value));
                }
            } else {
                return Err(self.error_here("expected '(' or ':' after timing item name"));
            }
        }
        Ok(TimingArcData {
            related_pin,
            timing_type,
            when,
            sdf_cond,
            timing_sense,
            attributes,
            tables,
            sigma_tables,
            ccsn_stages,
        })
    }

    pub fn parse_ccsn_stage_body(&mut self, name: String) -> Result<CcsnStageData, ParseError> {
        let mut is_inverting = None;
        let mut is_needed = None;
        let mut is_pass_gate = None;
        let mut stage_type = None;
        let mut miller_cap_rise = None;
        let mut miller_cap_fall = None;
        let mut when = None;
        let mut mode = None;
        let mut dc_current = None;
        let mut output_voltage_rise = Vec::new();
        let mut output_voltage_fall = Vec::new();
        let mut compact_output_voltage_rise = CcsVectorSet::default();
        let mut compact_output_voltage_fall = CcsVectorSet::default();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word_cow()?;
            if self.consume_symbol(b'(')? {
                match item_name.as_ref() {
                    "dc_current" => {
                        let template = self.read_single_optional_arg()?;
                        if self.consume_symbol(b'{')? {
                            if self.table_skip.skip_ccsn_leaf(&name, "dc_current") {
                                self.skip_group_body_fast()?;
                            } else {
                                dc_current = Some(
                                    self.parse_timing_table_body(item_name.into_owned(), template)?,
                                );
                            }
                            self.consume_symbol(b';')?;
                        } else {
                            self.consume_symbol(b';')?;
                        }
                    }
                    "output_voltage_rise" => {
                        let _ = self.read_single_optional_arg()?;
                        if self.consume_symbol(b'{')? {
                            if self.table_skip.skip_ccsn_leaf(&name, "output_voltage_rise") {
                                self.skip_group_body_fast()?;
                            } else {
                                let table = self.parse_timing_table_body(String::new(), None)?;
                                output_voltage_rise = table.vectors;
                                compact_output_voltage_rise = table.compact_vectors;
                            }
                            self.consume_symbol(b';')?;
                        } else {
                            self.consume_symbol(b';')?;
                        }
                    }
                    "output_voltage_fall" => {
                        let _ = self.read_single_optional_arg()?;
                        if self.consume_symbol(b'{')? {
                            if self.table_skip.skip_ccsn_leaf(&name, "output_voltage_fall") {
                                self.skip_group_body_fast()?;
                            } else {
                                let table = self.parse_timing_table_body(String::new(), None)?;
                                output_voltage_fall = table.vectors;
                                compact_output_voltage_fall = table.compact_vectors;
                            }
                            self.consume_symbol(b';')?;
                        } else {
                            self.consume_symbol(b';')?;
                        }
                    }
                    "propagated_noise_high" | "propagated_noise_low" => {
                        let _ = self.read_args(&item_name)?;
                        if self.consume_symbol(b'{')? {
                            // TODO: deferred 4D propagated-noise parsing.
                            self.skip_group_body_fast()?;
                        }
                        self.consume_symbol(b';')?;
                    }
                    _ => {
                        let args = self.read_args(&item_name)?;
                        if self.consume_symbol(b'{')? {
                            self.skip_group_body_fast()?;
                            self.consume_symbol(b';')?;
                        } else {
                            self.consume_symbol(b';')?;
                            if item_name == "mode" {
                                mode = Some(args.join(", "));
                            }
                        }
                    }
                }
            } else if self.consume_symbol(b':')? {
                match item_name.as_ref() {
                    "miller_cap_rise" => miller_cap_rise = self.read_simple_f64()?,
                    "miller_cap_fall" => miller_cap_fall = self.read_simple_f64()?,
                    "is_inverting" => is_inverting = Some(self.read_simple_attribute_value()?),
                    "is_needed" => is_needed = Some(self.read_simple_attribute_value()?),
                    "is_pass_gate" => is_pass_gate = Some(self.read_simple_attribute_value()?),
                    "stage_type" => stage_type = Some(self.read_simple_attribute_value()?),
                    "when" => when = Some(self.read_simple_attribute_value()?),
                    _ => {
                        self.skip_simple_attribute_value()?;
                    }
                }
            } else {
                return Err(self.error_here("expected '(' or ':' after ccsn stage item name"));
            }
        }
        Ok(CcsnStageData {
            name,
            is_inverting,
            is_needed,
            is_pass_gate,
            stage_type,
            miller_cap_rise,
            miller_cap_fall,
            when,
            mode,
            dc_current,
            output_voltage_rise,
            output_voltage_fall,
            compact_output_voltage_rise,
            compact_output_voltage_fall,
        })
    }

    pub fn parse_timing_table_body(
        &mut self,
        mut name: String,
        mut template: Option<String>,
    ) -> Result<TimingTableData, ParseError> {
        if !self.table_skip.has_name("vector")
            && let Some((full, limit)) = self.lexer.slice_backing()
        {
            let start = self.current_offset();
            match simd_scan::try_parse_timing_table_slice(full, start, limit, name, template) {
                Ok((table, after_close)) => {
                    self.lexer.set_slice_cursor(after_close);
                    self.previous_end = after_close;
                    self.current = self.lexer.next_token()?;
                    return Ok(table);
                }
                Err((returned_name, returned_template)) => {
                    name = returned_name;
                    template = returned_template;
                }
            }
        }
        let mut axes = [None, None, None];
        let mut sigma_type = None;
        let mut values = Vec::new();
        let mut reference_time = None;
        let mut vectors = Vec::new();
        while !self.consume_symbol(b'}')? {
            let item_name = self.take_word_cow()?;
            if matches!(
                item_name.as_ref(),
                "index_1" | "index_2" | "index_3" | "values"
            ) && let Some(parsed_vals) = self.try_parse_float_parens()?
            {
                if self.consume_symbol(b'{')? {
                    self.skip_group_body_fast()?;
                } else {
                    match item_name.as_ref() {
                        "index_1" => axes[0] = Some(parsed_vals),
                        "index_2" => axes[1] = Some(parsed_vals),
                        "index_3" => axes[2] = Some(parsed_vals),
                        "values" => values = parsed_vals,
                        _ => {}
                    }
                }
                self.consume_symbol(b';')?;
            } else if self.consume_symbol(b'(')? {
                if item_name.as_ref() == "vector" {
                    let vtemplate = self.read_single_optional_arg()?;
                    if self.consume_symbol(b'{')? {
                        if self.table_skip.skip_vector_group() {
                            self.skip_group_body_fast()?;
                        } else {
                            if vectors.is_empty() {
                                vectors.reserve(16);
                            }
                            vectors.push(
                                self.parse_timing_table_body(item_name.into_owned(), vtemplate)?,
                            );
                        }
                    }
                    self.consume_symbol(b';')?;
                } else {
                    let args = self.read_args(&item_name)?;
                    if self.consume_symbol(b'{')? {
                        self.skip_group_body_fast()?;
                        self.consume_symbol(b';')?;
                    } else {
                        self.consume_symbol(b';')?;
                        match item_name.as_ref() {
                            "index_1" => axes[0] = Some(parse_float_list(args.first())),
                            "index_2" => axes[1] = Some(parse_float_list(args.first())),
                            "index_3" => axes[2] = Some(parse_float_list(args.first())),
                            "values" => values = parse_float_args(&args),
                            _ => {}
                        }
                    }
                }
            } else if self.consume_symbol(b':')? {
                match item_name.as_ref() {
                    "reference_time" => reference_time = self.read_simple_f64()?,
                    "sigma_type" => sigma_type = Some(self.read_simple_attribute_value()?),
                    "driver_waveform_name" => {
                        // normalized_driver_waveform groups name themselves here, not
                        // in the group header (which holds the template name).
                        name = self.read_simple_attribute_value()?;
                    }
                    _ => {
                        self.skip_simple_attribute_value()?;
                    }
                }
            } else {
                return Err(self.error_here("expected '(' or ':' after table item name"));
            }
        }
        let local_axes = axes.each_ref().map(Option::is_some);
        let [index_1, index_2, index_3] = axes.map(Option::unwrap_or_default);
        Ok(TimingTableData {
            name,
            sigma_type,
            index_1,
            index_2,
            index_3,
            values,
            template,
            axis_vars: [None, None, None],
            reference_time,
            vectors,
            compact_vectors: CcsVectorSet::default(),
            local_axes,
            shared_text: None,
            shared_grid: None,
            encoding: None,
        })
    }

    pub fn skip_group_body(&mut self) -> Result<(), ParseError> {
        self.skip_group_body_fast()
    }

    /// Skip a group at the byte level instead of tokenizing its body.
    ///
    /// The parser has already consumed the opening `{`, so `current` is the
    /// first body token. It accounts for that token, then lets the lexer skip
    /// the remaining bytes while handling strings, comments and escapes.
    pub fn skip_group_body_fast(&mut self) -> Result<(), ParseError> {
        let Some(token) = self.current.take() else {
            return Err(self.error_here("unexpected end of file while skipping group"));
        };
        let mut depth = 1usize;
        match token.kind {
            TokenKind::Symbol(b'{') => depth += 1,
            TokenKind::Symbol(b'}') => depth -= 1,
            _ => {}
        }
        if depth > 0 {
            self.lexer.skip_braces(depth)?;
            self.previous_end = self.lexer.offset();
        } else {
            self.previous_end = token.end;
        }
        self.current = self.lexer.next_token()?;
        Ok(())
    }

    pub fn read_args(&mut self, name: &str) -> Result<Vec<String>, ParseError> {
        let mut args = Vec::new();
        // These lists accept space-separated names as well as comma-separated
        // ones (`members (A B)`, `pin (A, B)`, …); a comma is still consumed
        // when present.
        let allow_spaces = matches!(
            name,
            "input_switching_condition"
                | "output_switching_condition"
                | "members"
                | "pin"
                | "pg_pin"
                | "bus"
                | "bundle"
        );
        while !self.consume_symbol(b')')? {
            args.push(self.read_value()?);
            if self.consume_symbol(b')')? {
                break;
            }
            if !allow_spaces {
                self.expect_symbol(b',')?;
            } else {
                self.consume_symbol(b',')?;
            }
        }
        Ok(args)
    }

    pub fn read_value(&mut self) -> Result<String, ParseError> {
        let base = self.take_word()?;
        if !self.consume_symbol(b'[')? {
            return Ok(base);
        }
        let first = self.take_word()?;
        // A slice name `D[7:0]` carries both bounds inside the brackets.
        let index = if self.consume_symbol(b':')? {
            let second = self.take_word()?;
            self.expect_symbol(b']')?;
            format!("{first}:{second}")
        } else {
            self.expect_symbol(b']')?;
            first
        };
        Ok(indexed_value(&base, Some(&index)))
    }

    /// Fast path for `index_1/2/3 (...)` and `values (...)` in slice mode:
    /// parses floats straight from `&[u8]` without allocating any `String` or
    /// `Vec<String>`. Returns `Ok(None)` when the next token is not `(` or when
    /// running on a streaming reader.
    fn try_parse_float_parens(&mut self) -> Result<Option<Vec<f64>>, ParseError> {
        let Some((full, limit)) = self.lexer.slice_backing() else {
            return Ok(None);
        };
        let Some(Token {
            kind: TokenKind::Symbol(b'('),
            end: open_end,
            ..
        }) = self.current
        else {
            return Ok(None);
        };
        let (vals, after_close) = simd_scan::parse_float_parens_slice(full, open_end, limit)?;
        self.lexer.set_slice_cursor(after_close);
        self.previous_end = after_close;
        self.current = self.lexer.next_token()?;
        Ok(Some(vals))
    }

    /// Read `(arg)` or `()` returning the first argument without allocating a
    /// `Vec<String>` when there are 0 or 1 arguments (the common case for
    /// `vector (template) { ... }`).
    fn read_single_optional_arg(&mut self) -> Result<Option<String>, ParseError> {
        if self.consume_symbol(b')')? {
            return Ok(None);
        }
        let first = self.read_value()?;
        if self.consume_symbol(b')')? {
            return Ok(Some(first));
        }
        while !self.consume_symbol(b')')? {
            self.expect_symbol(b',')?;
            let _ = self.read_value()?;
        }
        Ok(Some(first))
    }

    /// Parse a single-token scalar float attribute up to `;` without allocating
    /// a `String` on the common slice fast path.
    fn read_simple_f64(&mut self) -> Result<Option<f64>, ParseError> {
        if let Some(Token {
            kind: TokenKind::Borrowed(bytes),
            ..
        }) = self.current
        {
            self.advance()?;
            if self.consume_symbol(b';')? {
                return Ok(simd_scan::parse_ascii_f64(bytes));
            }
            while !self.consume_symbol(b';')? {
                if self.current.is_none() {
                    return Err(self.error_here("unexpected end of file in attribute value"));
                }
                self.advance()?;
            }
            return Ok(None);
        }
        let value = self.read_simple_attribute_value()?;
        Ok(parse_number(&value))
    }

    /// Skip an unused simple attribute value up to `;` without allocating.
    fn skip_simple_attribute_value(&mut self) -> Result<(), ParseError> {
        while !self.consume_symbol(b';')? {
            if self.current.is_none() {
                return Err(self.error_here("unexpected end of file in attribute value"));
            }
            self.advance()?;
        }
        Ok(())
    }

    pub fn read_simple_attribute_value(&mut self) -> Result<String, ParseError> {
        if self.consume_symbol(b';')? {
            return Ok(String::new());
        }
        if self.current.is_none() {
            return Err(self.error_here("unexpected end of file in attribute value"));
        }
        let first = self.token_to_string()?;
        self.advance()?;
        if self.consume_symbol(b';')? {
            return Ok(first);
        }
        let mut out = first;
        while !self.consume_symbol(b';')? {
            if self.current.is_none() {
                return Err(self.error_here("unexpected end of file in attribute value"));
            }
            out.push(' ');
            self.append_token_to_string(&mut out)?;
            self.advance()?;
        }
        Ok(out)
    }

    fn take_word_cow(&mut self) -> Result<Cow<'a, str>, ParseError> {
        match self.current.take() {
            Some(token) => {
                let Token {
                    kind,
                    line,
                    column,
                    start,
                    end,
                } = token;
                if let Some(word) = kind.into_word_cow() {
                    self.previous_end = end;
                    self.current = self.lexer.next_token()?;
                    Ok(word)
                } else {
                    let (line, column) = self.lexer.position_at(start, line, column);
                    Err(ParseError::new(
                        line,
                        column,
                        "expected identifier or value",
                    ))
                }
            }
            None => Err(self.error_here("unexpected end of file")),
        }
    }

    pub fn take_word(&mut self) -> Result<String, ParseError> {
        self.take_word_cow().map(Cow::into_owned)
    }

    fn append_token_to_string(&self, out: &mut String) -> Result<(), ParseError> {
        match &self.current {
            Some(Token { kind, .. }) => {
                if let Some(word) = kind.word_cow() {
                    out.push_str(&word);
                } else if let TokenKind::Symbol(byte) = kind {
                    out.push(*byte as char);
                }
                Ok(())
            }
            None => Err(self.error_here("unexpected end of file")),
        }
    }

    pub fn token_to_string(&self) -> Result<String, ParseError> {
        match &self.current {
            Some(Token { kind, .. }) => {
                if let Some(word) = kind.word_cow() {
                    Ok(word.into_owned())
                } else if let TokenKind::Symbol(byte) = kind {
                    Ok((*byte as char).to_string())
                } else {
                    unreachable!()
                }
            }
            None => Err(self.error_here("unexpected end of file")),
        }
    }

    pub fn consume_symbol(&mut self, symbol: u8) -> Result<bool, ParseError> {
        if matches!(
            self.current,
            Some(Token {
                kind: TokenKind::Symbol(current),
                ..
            }) if current == symbol
        ) {
            self.advance()?;
            Ok(true)
        } else {
            Ok(false)
        }
    }

    pub fn expect_symbol(&mut self, symbol: u8) -> Result<(), ParseError> {
        if self.consume_symbol(symbol)? {
            Ok(())
        } else {
            Err(self.error_here(&format!("expected '{}'", symbol as char)))
        }
    }

    pub fn advance(&mut self) -> Result<(), ParseError> {
        if let Some(token) = &self.current {
            self.previous_end = token.end;
        }
        self.current = self.lexer.next_token()?;
        Ok(())
    }

    /// Byte offset of the first byte of the current token.
    pub fn current_offset(&self) -> usize {
        match &self.current {
            Some(token) => token.start,
            None => self.lexer.offset(),
        }
    }

    pub fn current_position(&self) -> (usize, usize) {
        match &self.current {
            Some(token) => self.lexer.position_of(token),
            None => self.lexer.current_position(),
        }
    }

    pub fn error_here(&self, message: &str) -> ParseError {
        let (line, column) = self.current_position();
        ParseError::new(line, column, message)
    }
}

pub(crate) fn is_symbol(byte: u8) -> bool {
    matches!(
        byte,
        b',' | b'{' | b'}' | b'(' | b')' | b'[' | b']' | b';' | b':'
    )
}

/// Reassemble a value that carries an index suffix. The lexer splits
/// `A[0]` into the words `A` and `0` and the symbols `[` and `]`; the value
/// is put back together the same way everywhere.
pub(crate) fn indexed_value(base: &str, index: Option<&str>) -> String {
    match index {
        Some(index) => format!("{base}[{index}]"),
        None => base.to_string(),
    }
}

/// LVF sigma and moment tables are named `ocv_sigma_*`,
/// `ocv_mean_shift_*`, `ocv_std_dev_*`, or `ocv_skewness_*` (cell delay,
/// transition, constraint, power, and future variants). They share the
/// timing-table body and live in `sigma_tables`, never in nominal `tables`.
pub(crate) fn is_sigma_table_group(name: &str) -> bool {
    name.starts_with("ocv_sigma_")
        || name.starts_with("ocv_mean_shift_")
        || name.starts_with("ocv_std_dev_")
        || name.starts_with("ocv_skewness_")
}

pub(crate) fn is_timing_table_group(name: &str) -> bool {
    matches!(
        name,
        "cell_rise"
            | "cell_fall"
            | "rise_transition"
            | "fall_transition"
            | "rise_constraint"
            | "fall_constraint"
            | "cell_degradation"
            | "retaining_rise"
            | "retaining_fall"
            | "retain_rise_slew"
            | "retain_fall_slew"
            | "output_current_rise"
            | "output_current_fall"
            | "ccst_rise"
            | "ccst_fall"
            | "ccsp_rise"
            | "ccsp_fall"
            | "receiver_capacitance1_rise"
            | "receiver_capacitance1_fall"
            | "receiver_capacitance2_rise"
            | "receiver_capacitance2_fall"
    )
}

pub(crate) fn is_ccsn_stage_group(name: &str) -> bool {
    matches!(
        name,
        "ccsn_first_stage"
            | "ccsn_last_stage"
            | "ccsn_rise_first_stage"
            | "ccsn_rise_last_stage"
            | "ccsn_fall_first_stage"
            | "ccsn_fall_last_stage"
    )
}

pub(crate) fn is_power_table_group(name: &str) -> bool {
    matches!(name, "rise_power" | "fall_power" | "power")
}

/// Parse a Liberty unit string (e.g. "1mA", "1ps", "1V") into its SI scale.
/// Returns magnitude * SI-prefix factor; "1mA" -> 1e-3, "1ps" -> 1e-12.
#[doc(hidden)]
pub fn unit_scale(value: &str) -> Option<f64> {
    let value = value.trim();
    let split = value.find(|ch: char| ch.is_ascii_alphabetic())?;
    let (number, unit) = value.split_at(split);
    let magnitude: f64 = number.trim().parse().unwrap_or(1.0);
    // A multi-char unit (e.g. "mA", "ps") carries an SI prefix; "V"/"A"/"s" do not.
    let prefix_factor = if unit.len() >= 2 {
        match unit.chars().next()? {
            'f' => 1e-15,
            'p' => 1e-12,
            'n' => 1e-9,
            'u' => 1e-6,
            'm' => 1e-3,
            'k' => 1e3,
            'M' => 1e6,
            'G' => 1e9,
            _ => 1.0,
        }
    } else {
        1.0
    };
    Some(magnitude * prefix_factor)
}

pub(crate) fn parse_number(value: &str) -> Option<f64> {
    simd_scan::parse_ascii_f64(value.as_bytes())
}

/// Position of a coordinate on an axis, allowing for floating point noise.
/// Returns None when the coordinate is not on the axis.
#[doc(hidden)]
pub fn find_axis_position(values: &[f64], target: f64) -> Option<usize> {
    values
        .iter()
        .position(|&value| value == target)
        .or_else(|| {
            values.iter().position(|value| {
                let tolerance = 1e-12 + 1e-9 * value.abs().max(target.abs());
                (value - target).abs() <= tolerance
            })
        })
}

/// Flat position of a grid point in the flat `values` list: `index_3` varies
/// fastest, then `index_2`, then `index_1`.
#[doc(hidden)]
pub fn flat_index(
    index_1: usize,
    index_2: usize,
    index_3: usize,
    len_2: usize,
    len_3: usize,
) -> usize {
    let len_2 = len_2.max(1);
    let len_3 = len_3.max(1);
    index_1 * len_2 * len_3 + index_2 * len_3 + index_3
}

/// The axis-variable names a keyword belongs to. Two names in the same group
/// mean the same physical quantity, so a load axis named
/// `output_capacitance` matches one named `total_output_net_capacitance`.
pub(crate) fn role_synonyms(name: &str) -> &'static [&'static str] {
    match name {
        "load"
        | "cap"
        | "capacitance"
        | "output_cap"
        | "output_capacitance"
        | "total_output_net_capacitance"
        | "output_net_capacitance" => &[
            "total_output_net_capacitance",
            "output_net_capacitance",
            "output_capacitance",
            "capacitance",
        ],
        "transition"
        | "slew"
        | "input_slew"
        | "input_transition"
        | "input_net_transition"
        | "input_transition_time" => &[
            "input_net_transition",
            "input_transition",
            "input_transition_time",
        ],
        "time" => &["time"],
        "voltage" | "vin" | "input_voltage" => &["input_voltage", "voltage"],
        "current" | "iout" | "output_current" => &["output_current", "current"],
        _ => &[],
    }
}

/// Does an axis role answer to the given keyword? Accepts the exact template
/// variable name, its synonyms and the usual shorthands (`load`, `transition`,
/// `slew`, …).
#[doc(hidden)]
pub fn role_matches_role(role: &str, keyword: &str) -> bool {
    if role == keyword {
        return true;
    }
    let group = role_synonyms(keyword);
    !group.is_empty() && group.contains(&role)
}

/// Value of an attribute list entry, or None if the key is absent.
#[doc(hidden)]
pub fn attribute_value(attributes: &[(String, String)], key: &str) -> Option<String> {
    attributes
        .iter()
        .find(|(name, _)| name == key)
        .map(|(_, value)| value.clone())
}

/// Parse the first number of an attribute value. Complex attributes are stored
/// as `"1.0, 2.0"`; the leading value is the one that carries the meaning for
/// the scalar accessors.
#[doc(hidden)]
pub fn parse_first_number(value: &str) -> Option<f64> {
    value
        .split(',')
        .next()
        .and_then(|item| item.trim().parse::<f64>().ok())
}

// ---- writer ---------------------------------------------------------------
//
// The writer is *surgical*: it keeps the original source text and rewrites only
// the attributes that were changed through `Cell::set_attribute` /
// `Pin::set_attribute`. Everything else — comments, spacing, unknown groups —
// survives byte for byte.

impl Document {
    /// The value of a library-group attribute, if present.
    pub fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// SI scale (joules) for `internal_power` energy values: voltage * current *
    /// time unit. ASAP7 (1V, 1mA, 1ps) -> 1e-15 = femtojoules.
    pub fn energy_unit_joules(&self) -> Option<f64> {
        Some(
            unit_scale(self.voltage_unit.as_deref()?)?
                * unit_scale(self.current_unit.as_deref()?)?
                * unit_scale(self.time_unit.as_deref()?)?,
        )
    }

    /// Ordered library-group simple/complex attributes (technology, delay_model,
    /// nom_*, default_*, thresholds, …).
    pub fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// `normalized_driver_waveform` tables.
    pub fn driver_waveforms(&self) -> Vec<TimingTableData> {
        self.driver_waveforms.clone()
    }

    /// The library `bus_naming_style` format string (e.g. `"%s[%d]"`), or
    /// `"%s[%d]"` when the library declares none.
    pub fn bus_naming_style(&self) -> String {
        bus_naming_style_of(&self.attributes)
    }

    /// Voltage of the `voltage_map` rail `name`, if declared.
    pub fn voltage_map(&self, name: &str) -> Option<f64> {
        self.voltage_maps
            .iter()
            .find(|(rail, _)| rail == name)
            .map(|(_, voltage)| *voltage)
    }

    /// The operating condition used for the `nom_*` accessors: the group named
    /// by the library attribute `default_operating_conditions`, else the group
    /// named "default", else the first group.
    pub fn default_operating_condition(&self) -> Option<&Vec<(String, String)>> {
        let named = self.get("default_operating_conditions");
        self.operating_conditions
            .iter()
            .find(|(name, _)| Some(name.as_str()) == named.as_deref())
            .or_else(|| {
                self.operating_conditions
                    .iter()
                    .find(|(name, _)| name == "default")
            })
            .or_else(|| self.operating_conditions.first())
            .map(|(_, attributes)| attributes)
    }

    /// The source text with the pending edits applied.
    ///
    /// Pure Rust — no Python token is involved — so the caller can run it
    /// with the GIL released.
    pub fn render_source_text(&self) -> Result<String, WriteError> {
        let source = read_source_text(
            self.source_path.as_deref(),
            self.source_len,
            self.source_hash,
            self.digest.as_deref(),
        )?;
        let edits = self.edits.lock().map_err(|_| WriteError::Poisoned)?;
        apply_edits_to_source(source, &self.cell_spans, &edits)
    }

    /// Write the rendered document to `path` (gzip-compressed when the path
    /// ends in `.gz`).
    ///
    /// Pure Rust — no Python token is involved — so the caller can run it
    /// with the GIL released.
    pub fn write_to_path(&self, path: &str) -> Result<(), WriteError> {
        write_source_text(path, &self.render_source_text()?)
    }
}

/// Write `text` to `path` (gzip-compressed when the path ends in `.gz`).
///
/// Pure Rust — no Python token is involved — so the caller can run it with
/// the GIL released.
#[doc(hidden)]
pub fn write_source_text(path: &str, text: &str) -> Result<(), WriteError> {
    let bytes = text.as_bytes();
    if path.ends_with(".gz") {
        let file = File::create(path).map_err(|err| WriteError::Io(err.to_string()))?;
        let mut encoder = GzEncoder::new(file, flate2::Compression::default());
        encoder
            .write_all(bytes)
            .map_err(|err| WriteError::Io(err.to_string()))?;
        encoder
            .finish()
            .map_err(|err| WriteError::Io(err.to_string()))?;
    } else {
        std::fs::write(path, bytes).map_err(|err| WriteError::Io(err.to_string()))?;
    }
    Ok(())
}

/// Read the original source text of a document, verifying that the file has
/// not changed since it was parsed.
///
/// Pure Rust: it takes no Python token, so the caller can run it with the GIL
/// released.
#[doc(hidden)]
pub fn read_source_text(
    source_path: Option<&str>,
    source_len: usize,
    source_hash: Option<u64>,
    digest: Option<&str>,
) -> Result<String, WriteError> {
    let path = source_path.ok_or(WriteError::NoSource)?;
    let (data, read_digest) = read_source_bytes(Path::new(path), source_hash.is_none())
        .map_err(|err| WriteError::Io(err.to_string()))?;
    let matches = data.len() == source_len
        && match source_hash {
            Some(hash) => simd_scan::fast_source_hash(&data, false) == hash,
            None => digest.is_some_and(|expected| {
                read_digest.unwrap_or_else(|| crate::input::format_digest(blake3::hash(&data)))
                    == expected
            }),
        };
    if !matches {
        return Err(WriteError::Changed(format!(
            "source file {path:?} changed since it was parsed; re-parse it before writing"
        )));
    }
    String::from_utf8(data).map_err(|err| WriteError::Io(err.to_string()))
}

/// Apply the pending attribute edits to the source text of a document.
///
/// Only the cells that were edited are re-written; every other byte of the
/// source is kept as it is.
///
/// Pure Rust: it takes no Python token, so the caller can run it with the GIL
/// released.
#[doc(hidden)]
pub fn apply_edits_to_source(
    source: String,
    cell_spans: &[(String, usize, usize)],
    edits: &[AttrEdit],
) -> Result<String, WriteError> {
    if edits.is_empty() {
        return Ok(source);
    }
    // Only the last edit of an attribute counts: applying two edits to the
    // same span would make the second one land in the middle of the
    // first one's text. The surviving edits keep the order they were made
    // in, so the written file is deterministic.
    let mut chosen: Vec<&AttrEdit> = Vec::new();
    {
        // Walk the log backwards and keep the first occurrence of every
        // key; that is the last edit of the attribute. Reversing afterwards
        // puts the survivors back in the order the edits were made in.
        let mut seen = HashSet::new();
        for edit in edits.iter().rev() {
            let key = (
                edit.cell.as_str(),
                edit.pin.as_deref(),
                edit.container.as_ref(),
                edit.key.as_str(),
            );
            if seen.insert(key) {
                chosen.push(edit);
            }
        }
        chosen.reverse();
    }
    let mut by_cell: HashMap<&str, Vec<&AttrEdit>> = HashMap::new();
    for edit in chosen {
        by_cell.entry(edit.cell.as_str()).or_default().push(edit);
    }
    // Consume each edited name at its first source occurrence, just as
    // Document::cell does. Copy each untouched interval once.
    let mut text = String::with_capacity(source.len());
    let mut copied = 0;
    let mut patch_error = None;
    for (name, start, end) in cell_spans {
        let Some(edits) = by_cell.remove(name.as_str()) else {
            continue;
        };
        let cell_text = source.get(*start..*end).ok_or_else(|| {
            WriteError::Invalid(format!("cell {name:?} is outside the source text"))
        })?;
        let unchanged = source.get(copied..*start).ok_or_else(|| {
            WriteError::Invalid(format!("cell {name:?} has an overlapping source span"))
        })?;
        match patch_cell_text(cell_text, name, &edits) {
            Ok(patched) if patch_error.is_none() => {
                text.push_str(unchanged);
                text.push_str(&patched);
            }
            Ok(_) => {}
            // Back-to-front patching reported the last source cell's error first.
            Err(err) => patch_error = Some(err),
        }
        copied = *end;
        if by_cell.is_empty() {
            break;
        }
    }
    if let Some(name) = edits
        .iter()
        .find(|edit| by_cell.contains_key(edit.cell.as_str()))
    {
        return Err(WriteError::Invalid(format!(
            "cell {:?} is not in the source text; its edits cannot be written back",
            name.cell
        )));
    }
    if let Some(err) = patch_error {
        return Err(err);
    }
    text.push_str(&source[copied..]);
    Ok(text)
}

/// Replace an attribute's value in an ordered attribute list, or append it
/// when the key is not present yet.
#[doc(hidden)]
pub fn set_attribute_in(attributes: &mut Vec<(String, String)>, key: &str, value: &str) {
    if let Some(entry) = attributes.iter_mut().find(|(name, _)| name == key) {
        entry.1 = value.to_string();
    } else {
        attributes.push((key.to_string(), value.to_string()));
    }
}

/// A group header found in a cell's source text.
pub(crate) struct SourceGroup {
    keyword: String,
    arg: Option<String>,
    /// Byte offset of the group's header (its keyword).
    start: usize,
    /// Byte offset of the group's closing brace.
    close: usize,
}

/// The first argument of a group header, reassembled the way the parser does
/// it: `A[0]` is lexed as the words `A` and `0` and the symbols `[` and `]`.
pub(crate) fn group_argument(tokens: &[Token<'_>], first: usize) -> Option<String> {
    let base = tokens
        .get(first)
        .and_then(|token| token.kind.word_cow())?
        .into_owned();
    let index = match tokens.get(first + 1).map(|token| &token.kind) {
        Some(TokenKind::Symbol(b'[')) => {
            if let Some(index) = tokens.get(first + 2).and_then(|t| t.kind.word_cow()) {
                // A slice argument `D[7:0]` carries its second bound after a
                // ':' token; reassemble it so the full name can resolve.
                let second = match tokens.get(first + 3).map(|token| &token.kind) {
                    Some(TokenKind::Symbol(b':')) => tokens
                        .get(first + 4)
                        .and_then(|t| t.kind.word_cow())
                        .map(Cow::into_owned),
                    _ => None,
                };
                Some(match second {
                    Some(second) => format!("{index}:{second}"),
                    None => index.into_owned(),
                })
            } else {
                None
            }
        }
        _ => None,
    };
    Some(indexed_value(&base, index.as_deref()))
}

/// A simple or complex attribute found in a cell's source text.
pub(crate) struct SourceAttribute {
    /// Index into the group stack.
    group: usize,
    key: String,
    /// Byte range of the whole attribute (name through value).
    start: usize,
    end: usize,
    complex: bool,
}

/// Scan one cell group's source text and return its groups and attributes.
pub(crate) fn scan_source_groups(
    text: &str,
) -> Result<(Vec<SourceGroup>, Vec<SourceAttribute>), ParseError> {
    let mut lexer = Lexer::from_subslice(text.as_bytes(), 0, text.len());
    let mut tokens = Vec::new();
    while let Some(token) = lexer.next_token()? {
        tokens.push(token);
    }
    if tokens.is_empty() {
        return Ok((Vec::new(), Vec::new()));
    }
    let mut groups: Vec<SourceGroup> = Vec::new();
    let mut attributes: Vec<SourceAttribute> = Vec::new();
    // Indices of the currently open groups, outermost first.
    let mut open: Vec<usize> = Vec::new();
    let mut index = 0usize;
    while index < tokens.len() {
        if matches!(tokens[index].kind, TokenKind::Symbol(b'}')) {
            if let Some(group) = open.pop() {
                groups[group].close = tokens[index].start;
            }
            index += 1;
        } else if let Some(word) = tokens[index].kind.word_cow() {
            let word = word.into_owned();
            let is_paren = matches!(
                tokens.get(index + 1).map(|token| &token.kind),
                Some(TokenKind::Symbol(b'('))
            );
            if is_paren {
                // Find the matching ')'.
                let mut depth = 0i32;
                let mut cursor = index + 1;
                let mut close = tokens.len().saturating_sub(1);
                while cursor < tokens.len() {
                    match tokens[cursor].kind {
                        TokenKind::Symbol(b'(') => depth += 1,
                        TokenKind::Symbol(b')') => {
                            depth -= 1;
                            if depth == 0 {
                                close = cursor;
                                break;
                            }
                        }
                        _ => {}
                    }
                    cursor += 1;
                }
                let opens_group = matches!(
                    tokens.get(close + 1).map(|token| &token.kind),
                    Some(TokenKind::Symbol(b'{'))
                );
                if opens_group {
                    let arg = group_argument(&tokens, index + 2);
                    groups.push(SourceGroup {
                        keyword: word,
                        arg,
                        start: tokens[index].start,
                        close: 0,
                    });
                    open.push(groups.len() - 1);
                    index = close + 2;
                    continue;
                }
                attributes.push(SourceAttribute {
                    group: open.last().copied().unwrap_or(0),
                    key: word,
                    start: tokens[index].start,
                    end: tokens[close].end,
                    complex: true,
                });
                index = close + 1;
                continue;
            }
            let is_colon = matches!(
                tokens.get(index + 1).map(|token| &token.kind),
                Some(TokenKind::Symbol(b':'))
            );
            if is_colon {
                // Simple attribute: the value runs to the ';'.
                let mut cursor = index + 2;
                let mut end = tokens[index].end;
                while cursor < tokens.len() {
                    if matches!(tokens[cursor].kind, TokenKind::Symbol(b';')) {
                        break;
                    }
                    end = tokens[cursor].end;
                    cursor += 1;
                }
                attributes.push(SourceAttribute {
                    group: open.last().copied().unwrap_or(0),
                    key: word,
                    start: tokens[index].start,
                    end,
                    complex: false,
                });
                index = cursor;
                continue;
            }
            index += 1;
        } else {
            index += 1;
        }
    }
    Ok((groups, attributes))
}

/// Render an attribute value so that reading the file back yields exactly
/// this value.
///
/// A value is written unquoted only when it cannot confuse the lexer: it must
/// be non-empty and consist of letters, digits and `_`, `+`, `.`, `-` only.
/// Every other value is written as a quoted string, where `\` becomes `\\` and
/// `"` becomes `\"` — the inverse of what the lexer's `read_quoted` does.
/// Quoting by a safe pattern rather than by a blacklist of dangerous
/// characters keeps the rule closed: a value with a `:`, a bracket or any
/// other punctuation in it still parses back to itself.
pub(crate) fn render_attribute_value(value: &str) -> String {
    let is_plain = !value.is_empty()
        && value
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '+' | '.' | '-'));
    if is_plain {
        return value.to_string();
    }
    let mut rendered = String::with_capacity(value.len() + 2);
    rendered.push('"');
    for ch in value.chars() {
        match ch {
            '\\' => rendered.push_str("\\\\"),
            '"' => rendered.push_str("\\\""),
            _ => rendered.push(ch),
        }
    }
    rendered.push('"');
    rendered
}

/// Render the arguments of a complex attribute, keeping it complex: a value of
/// "0.1, 0.2" becomes `(0.1, 0.2)`, not a single quoted string. Each part is
/// quoted with the same rule as a simple value, so that the arguments parse
/// back to the same parts.
pub(crate) fn render_complex_attribute_value(value: &str) -> String {
    let parts: Vec<String> = value
        .split(',')
        .map(|part| render_attribute_value(part.trim()))
        .collect();
    parts.join(", ")
}

/// The group an edit's pin refers to.
///
/// A pin edit that names its container (the bus or bundle the pin was taken
/// from) is patched in the pin group inside that container. A pin edit
/// without a container is patched in the only pin group of that name in the
/// cell: when the name matches more than one group the write fails instead
/// of patching an arbitrary one.
pub(crate) fn resolve_pin_group(
    groups: &[SourceGroup],
    cell_name: &str,
    pin: &str,
    container: Option<&(ContainerKind, String)>,
) -> Result<usize, String> {
    let candidates: Vec<usize> = groups
        .iter()
        .enumerate()
        .filter(|(_, group)| group.keyword == "pin" && group.arg.as_deref() == Some(pin))
        .map(|(index, _)| index)
        .collect();
    let Some((kind, container_name)) = container else {
        return match candidates.len() {
            1 => Ok(candidates[0]),
            0 => Err(format!("cell {cell_name:?} has no pin {pin:?} to edit")),
            _ => Err(format!(
                "cell {cell_name:?} has {} pins named {pin:?} ({}); the edit does not say \
                 which one to patch",
                candidates.len(),
                describe_pin_locations(groups, &candidates)
            )),
        };
    };
    let container_group = groups
        .iter()
        .position(|group| {
            group.keyword == kind.keyword() && group.arg.as_deref() == Some(container_name.as_str())
        })
        .ok_or_else(|| {
            format!(
                "cell {cell_name:?} has no {} {container_name:?} to edit",
                kind.keyword()
            )
        })?;
    let inside: Vec<usize> = candidates
        .iter()
        .copied()
        .filter(|&index| {
            groups[index].start > groups[container_group].start
                && groups[index].close <= groups[container_group].close
        })
        .collect();
    match inside.len() {
        1 => Ok(inside[0]),
        0 => Err(format!(
            "cell {cell_name:?} has no pin {pin:?} in {} {container_name:?} to edit",
            kind.keyword()
        )),
        _ => Err(format!(
            "cell {cell_name:?} has {} pins named {pin:?} in {} {container_name:?}; the edit \
             does not say which one to patch",
            inside.len(),
            kind.keyword()
        )),
    }
}

/// The `bus`/`bundle` group an edit targets when the edit addresses the
/// container itself (`pin: None` with a container): the first group of that
/// keyword and name, matching how a repeated name resolves elsewhere.
pub(crate) fn resolve_container_group(
    groups: &[SourceGroup],
    cell_name: &str,
    kind: ContainerKind,
    name: &str,
) -> Result<usize, String> {
    groups
        .iter()
        .position(|group| group.keyword == kind.keyword() && group.arg.as_deref() == Some(name))
        .ok_or_else(|| {
            format!(
                "cell {cell_name:?} has no {} {name:?} to edit",
                kind.keyword()
            )
        })
}

/// Where the candidate pin groups live, for the ambiguity message: the
/// innermost group that contains them (`bus (A)`, `bundle (B)`, …).
pub(crate) fn describe_pin_locations(groups: &[SourceGroup], candidates: &[usize]) -> String {
    candidates
        .iter()
        .map(|&index| {
            groups
                .iter()
                .filter(|group| {
                    group.start < groups[index].start && group.close >= groups[index].close
                })
                .max_by_key(|group| group.start)
                .and_then(|group| {
                    group
                        .arg
                        .as_deref()
                        .map(|arg| format!("{} ({arg})", group.keyword))
                })
                .unwrap_or_else(|| "the cell".to_string())
        })
        .collect::<Vec<_>>()
        .join(", ")
}

/// Apply attribute edits to one cell group's source text.
///
/// Every edit is turned into a `(start, end, text)` range against the
/// original text. Forward assembly copies unchanged byte ranges and emits
/// insertions at the same byte offset in winning edit order.
pub(crate) fn patch_cell_text(
    cell_text: &str,
    cell_name: &str,
    edits: &[&AttrEdit],
) -> Result<String, WriteError> {
    let (groups, attributes) = scan_source_groups(cell_text).map_err(WriteError::Parse)?;

    let cell_group = groups
        .iter()
        .position(|group| group.keyword == "cell")
        .ok_or_else(|| {
            WriteError::Invalid(format!(
                "cell {cell_name:?} has no cell group in the source"
            ))
        })?;

    // (start, end, replacement, order) against the original text.
    let mut patches: Vec<(usize, usize, String, usize)> = Vec::new();

    for (order, edit) in edits.iter().enumerate() {
        let target_group = match &edit.pin {
            // No pin: a cell-level edit, or — with a container — an edit of
            // the bus/bundle group itself, patched directly inside it and
            // never in a nested pin group.
            None => match &edit.container {
                None => cell_group,
                Some((kind, container_name)) => {
                    resolve_container_group(&groups, cell_name, *kind, container_name)
                        .map_err(WriteError::Invalid)?
                }
            },
            Some(pin) => resolve_pin_group(&groups, cell_name, pin, edit.container.as_ref())
                .map_err(WriteError::Invalid)?,
        };
        let existing = attributes
            .iter()
            .find(|attribute| attribute.group == target_group && attribute.key == edit.key);
        match existing {
            Some(attribute) => {
                let rendered = if attribute.complex {
                    format!(
                        "{} ({})",
                        edit.key,
                        render_complex_attribute_value(&edit.value)
                    )
                } else {
                    format!("{} : {}", edit.key, render_attribute_value(&edit.value))
                };
                patches.push((attribute.start, attribute.end, rendered, order));
            }
            None => {
                // Add a new attribute to the group.
                let group = &groups[target_group];
                let line_start = cell_text[..group.close]
                    .rfind('\n')
                    .map(|position| position + 1)
                    .unwrap_or(0);
                let before_brace = &cell_text[line_start..group.close];
                let brace_alone_on_line = before_brace.trim().is_empty();
                let closing_indent: String = before_brace
                    .chars()
                    .take_while(|ch| ch.is_whitespace())
                    .collect();
                let rendered = format!("{} : {};", edit.key, render_attribute_value(&edit.value));
                let newline = if cell_text.contains("\r\n") {
                    "\r\n"
                } else {
                    "\n"
                };
                if brace_alone_on_line {
                    // The group ends on a line of its own: add the attribute
                    // as a new line above it, one level deeper.
                    let indent = attributes
                        .iter()
                        .find(|attribute| attribute.group == target_group)
                        .and_then(|attribute| {
                            let start = cell_text[..attribute.start]
                                .rfind('\n')
                                .map(|position| position + 1)
                                .unwrap_or(0);
                            let line = &cell_text[start..attribute.start];
                            let whitespace: String =
                                line.chars().take_while(|ch| ch.is_whitespace()).collect();
                            if whitespace.len() == line.len() && !whitespace.is_empty() {
                                Some(whitespace)
                            } else {
                                None
                            }
                        })
                        .unwrap_or_else(|| format!("{closing_indent}  "));
                    patches.push((
                        line_start,
                        line_start,
                        format!("{indent}{rendered}{newline}"),
                        order,
                    ));
                } else {
                    // The group is written on one line: keep it that way and
                    // add the attribute in front of the closing brace.
                    let separator = if cell_text[..group.close]
                        .chars()
                        .next_back()
                        .map(|ch| ch.is_whitespace())
                        .unwrap_or(false)
                    {
                        ""
                    } else {
                        " "
                    };
                    patches.push((
                        group.close,
                        group.close,
                        format!("{separator}{rendered} "),
                        order,
                    ));
                }
            }
        }
    }

    patches.sort_by_key(|(start, _, _, order)| (*start, *order));
    let mut text = String::with_capacity(cell_text.len());
    let mut copied = 0;
    for (start, end, rendered, _) in patches {
        let unchanged = cell_text.get(copied..start).ok_or_else(|| {
            WriteError::Invalid(format!(
                "cell {cell_name:?} has overlapping attribute edits"
            ))
        })?;
        text.push_str(unchanged);
        text.push_str(&rendered);
        copied = end;
    }
    text.push_str(&cell_text[copied..]);
    Ok(text)
}

/// Attach the library's unit scales to every cell and pin, so that scalar
/// accessors can report values with their scale attached.
pub(crate) fn apply_units(cells: &mut [CellData], ctx: UnitContext) {
    for cell in cells {
        cell.units = ctx;
        for pin in &mut cell.pins {
            pin.units = ctx;
        }
        for bus in &mut cell.buses {
            bus.units = ctx;
            for pin in &mut bus.pins {
                pin.units = ctx;
            }
        }
        for bundle in &mut cell.bundles {
            bundle.units = ctx;
            for pin in &mut bundle.pins {
                pin.units = ctx;
            }
        }
        if let Some(test_cell) = cell.test_cell.as_mut() {
            for pin in &mut test_cell.pins {
                pin.units = ctx;
            }
            for bus in &mut test_cell.buses {
                bus.units = ctx;
                for pin in &mut bus.pins {
                    pin.units = ctx;
                }
            }
            for bundle in &mut test_cell.bundles {
                bundle.units = ctx;
                for pin in &mut bundle.pins {
                    pin.units = ctx;
                }
            }
        }
    }
}

/// The library `bus_naming_style` format string, defaulting to `"%s[%d]"`.
pub(crate) fn bus_naming_style_of(attributes: &[(String, String)]) -> String {
    attribute_value(attributes, "bus_naming_style")
        .filter(|style| !style.is_empty())
        .unwrap_or_else(|| "%s[%d]".to_string())
}

/// Resolve every bus's bit names from its `bus_type`: the cell-local `type`
/// definitions win over the library-level ones, and `style` is the library's
/// `bus_naming_style`. A bus with no `bus_type`, or an undefined one, keeps
/// an empty list. Runs as a post-pass (like `apply_units` and template
/// resolution) so `type` groups declared after the cells still resolve, and
/// so the indexed single-cell parse resolves exactly like a full parse.
pub(crate) fn resolve_bus_types(
    cells: &mut [CellData],
    library_bus_types: &[BusTypeData],
    style: &str,
) {
    resolve_bus_types_in(cells.iter_mut(), library_bus_types, style);
}

/// `resolve_bus_types` over an arbitrary cell iterator (used for the
/// `(operating_condition, cell)` scaled-cell list). Buses inside a
/// `test_cell` resolve against the host cell's types, then the library's.
pub(crate) fn resolve_bus_types_in<'a>(
    cells: impl Iterator<Item = &'a mut CellData>,
    library_bus_types: &[BusTypeData],
    style: &str,
) {
    fn resolve_one(
        bus: &mut BusData,
        cell_types: &[BusTypeData],
        library_bus_types: &[BusTypeData],
        style: &str,
    ) {
        bus.resolved_bit_names.clear();
        let Some(type_name) = bus.bus_type.as_deref() else {
            return;
        };
        let definition = cell_types
            .iter()
            .find(|definition| definition.name == type_name)
            .or_else(|| {
                library_bus_types
                    .iter()
                    .find(|definition| definition.name == type_name)
            });
        if let Some(definition) = definition {
            bus.resolved_bit_names = definition.bit_names(&bus.name, style);
        }
    }
    for cell in cells {
        let cell_types = cell.bus_types.clone();
        for bus in &mut cell.buses {
            resolve_one(bus, &cell_types, library_bus_types, style);
        }
        if let Some(test_cell) = cell.test_cell.as_mut() {
            for bus in &mut test_cell.buses {
                resolve_one(bus, &cell_types, library_bus_types, style);
            }
        }
    }
}

/// A pin name of the form `BASE[IDX]` split into base and integer index.
pub(crate) fn parse_indexed_name(name: &str) -> Option<(&str, i64)> {
    let open = name.find('[')?;
    let inner = name.get(open + 1..)?.strip_suffix(']')?;
    let index = inner.trim().parse::<i64>().ok()?;
    Some((name.get(..open)?, index))
}

/// A pin name of the form `BASE[HI:LO]` (either order) split into base and
/// the two bounds.
pub(crate) fn parse_slice_name(name: &str) -> Option<(&str, i64, i64)> {
    let open = name.find('[')?;
    let inner = name.get(open + 1..)?.strip_suffix(']')?;
    let (first, second) = inner.split_once(':')?;
    Some((
        name.get(..open)?,
        first.trim().parse::<i64>().ok()?,
        second.trim().parse::<i64>().ok()?,
    ))
}

/// Index of the pin `name` in `pins`: an exact name match always wins;
/// otherwise a `BASE[IDX]` query matches a slice pin `BASE[HI:LO]` (either
/// bound order) whose inclusive range contains `IDX`.
#[doc(hidden)]
pub fn pin_index_for_name(pins: &[PinData], name: &str) -> Option<usize> {
    if let Some(index) = pins.iter().position(|pin| pin.name == name) {
        return Some(index);
    }
    let (base, wanted) = parse_indexed_name(name)?;
    pins.iter().position(|pin| {
        let Some((pin_base, first, second)) = parse_slice_name(&pin.name) else {
            return false;
        };
        pin_base == base && wanted >= first.min(second) && wanted <= first.max(second)
    })
}

/// O(1) lookup index over a library's templates (first-declaration wins,
/// matching `templates.iter().position(...)`).
struct TemplateIndex<'a> {
    by_name: HashMap<&'a str, usize>,
}

impl<'a> TemplateIndex<'a> {
    fn new(templates: &'a [(String, [Option<String>; 3])]) -> Self {
        let mut by_name = HashMap::with_capacity(templates.len());
        for (idx, (name, _)) in templates.iter().enumerate() {
            by_name.entry(name.as_str()).or_insert(idx);
        }
        Self { by_name }
    }

    #[inline]
    fn get(&self, name: &str) -> Option<usize> {
        self.by_name.get(name).copied()
    }
}

/// Resolve roles and inherited coordinates, including CCS vector sub-tables.
fn resolve_table_templates_in_indexed(
    tables: &mut [TimingTableData],
    templates: &[(String, [Option<String>; 3])],
    template_axes: &[[Vec<f64>; 3]],
    index: &TemplateIndex<'_>,
) {
    for table in tables {
        if let Some(name) = &table.template
            && let Some(position) = index.get(name)
        {
            table.axis_vars = templates[position].1.clone();
            // A wave container's coordinates belong to its individual vectors.
            let wave_container = table.has_vectors()
                || (table.name.starts_with("output_current_")
                    && table.table_values().is_empty()
                    && !table.local_axes.contains(&true));
            if !wave_container {
                let axes = [&mut table.index_1, &mut table.index_2, &mut table.index_3];
                for (axis_idx, axis) in axes.into_iter().enumerate() {
                    if !table.local_axes[axis_idx] {
                        axis.clone_from(&template_axes[position][axis_idx]);
                    }
                }
            }
        }
        table.index_1.shrink_to_fit();
        table.index_2.shrink_to_fit();
        table.index_3.shrink_to_fit();
        table.values.shrink_to_fit();
        if !table.vectors.is_empty() {
            resolve_table_templates_in_indexed(&mut table.vectors, templates, template_axes, index);
        }
        if !table.compact_vectors.is_empty() {
            table
                .compact_vectors
                .resolve_templates(templates, template_axes, index);
        }
    }
}

fn resolve_table_templates_in(
    tables: &mut [TimingTableData],
    templates: &[(String, [Option<String>; 3])],
    template_axes: &[[Vec<f64>; 3]],
) {
    let index = TemplateIndex::new(templates);
    resolve_table_templates_in_indexed(tables, templates, template_axes, &index);
}

/// Resolve the template of every table reachable from the cells.
fn resolve_table_templates(
    cells: &mut [CellData],
    templates: &[(String, [Option<String>; 3])],
    template_axes: &[[Vec<f64>; 3]],
) {
    let index = TemplateIndex::new(templates);
    resolve_table_templates_indexed(cells, templates, template_axes, &index);
}

fn resolve_table_templates_indexed(
    cells: &mut [CellData],
    templates: &[(String, [Option<String>; 3])],
    template_axes: &[[Vec<f64>; 3]],
    index: &TemplateIndex<'_>,
) {
    visit_cell_tables(
        cells,
        &mut |tables| resolve_table_templates_in_indexed(tables, templates, template_axes, index),
        &mut |pool| pool.resolve_templates(templates, template_axes, index),
    );
}

fn visit_cell_tables(
    cells: &mut [CellData],
    visit: &mut impl FnMut(&mut [TimingTableData]),
    visit_noise: &mut impl FnMut(&mut CcsVectorSet),
) {
    fn stages(
        stages: &mut [CcsnStageData],
        visit: &mut impl FnMut(&mut [TimingTableData]),
        visit_noise: &mut impl FnMut(&mut CcsVectorSet),
    ) {
        for stage in stages {
            visit(stage.dc_current.as_mut_slice());
            visit(&mut stage.output_voltage_rise);
            visit(&mut stage.output_voltage_fall);
            visit_noise(&mut stage.compact_output_voltage_rise);
            visit_noise(&mut stage.compact_output_voltage_fall);
        }
    }
    fn groups(
        timing: &mut [TimingArcData],
        power: &mut [InternalPowerData],
        electromigration: &mut [ElectromigrationData],
        visit: &mut impl FnMut(&mut [TimingTableData]),
        visit_noise: &mut impl FnMut(&mut CcsVectorSet),
    ) {
        for arc in timing {
            visit(&mut arc.tables);
            visit(&mut arc.sigma_tables);
            stages(&mut arc.ccsn_stages, visit, visit_noise);
        }
        for group in power {
            visit(&mut group.tables);
            visit(&mut group.sigma_tables);
        }
        for group in electromigration {
            visit(&mut group.tables);
        }
    }
    fn pins(
        pins: &mut [PinData],
        visit: &mut impl FnMut(&mut [TimingTableData]),
        visit_noise: &mut impl FnMut(&mut CcsVectorSet),
    ) {
        for pin in pins {
            groups(
                &mut pin.timing_arcs,
                &mut pin.internal_powers,
                &mut pin.electromigrations,
                visit,
                visit_noise,
            );
            stages(&mut pin.ccsn_stages, visit, visit_noise);
            visit(&mut pin.receiver_capacitances);
        }
    }
    fn containers(
        buses: &mut [BusData],
        bundles: &mut [BundleData],
        visit: &mut impl FnMut(&mut [TimingTableData]),
        visit_noise: &mut impl FnMut(&mut CcsVectorSet),
    ) {
        for bus in buses {
            groups(
                &mut bus.timing_arcs,
                &mut bus.internal_powers,
                &mut bus.electromigrations,
                visit,
                visit_noise,
            );
            pins(&mut bus.pins, visit, visit_noise);
        }
        for bundle in bundles {
            groups(
                &mut bundle.timing_arcs,
                &mut bundle.internal_powers,
                &mut bundle.electromigrations,
                visit,
                visit_noise,
            );
            pins(&mut bundle.pins, visit, visit_noise);
        }
    }
    for cell in cells {
        pins(&mut cell.pins, visit, visit_noise);
        containers(&mut cell.buses, &mut cell.bundles, visit, visit_noise);
        if let Some(test) = cell.test_cell.as_mut() {
            pins(&mut test.pins, visit, visit_noise);
            containers(&mut test.buses, &mut test.bundles, visit, visit_noise);
        }
        for dynamic in &mut cell.dynamic_currents {
            for group in &mut dynamic.switching_groups {
                for current in &mut group.pg_currents {
                    visit(&mut current.vectors);
                }
            }
        }
    }
}

pub(crate) fn parse_float_list(value: Option<&String>) -> Vec<f64> {
    value
        .map(|items| {
            items
                .split(',')
                .filter_map(|item| item.trim().parse::<f64>().ok())
                .collect()
        })
        .unwrap_or_default()
}

pub(crate) fn parse_float_args(values: &[String]) -> Vec<f64> {
    values
        .iter()
        .flat_map(|items| items.split(','))
        .filter_map(|item| item.trim().parse::<f64>().ok())
        .collect()
}

/// Parse a statetable `table` string into rows of
/// `(inputs, current_state, next_state)`: split on commas or newlines, trim
/// each non-empty segment, split on `:` into three whitespace-token parts,
/// and ignore empty trailing segments (and segments without three parts).
pub(crate) fn parse_statetable_rows(table: &str) -> Vec<(Vec<String>, Vec<String>, Vec<String>)> {
    table
        .split(|ch: char| ch == ',' || ch == '\n')
        .map(str::trim)
        .filter(|segment| !segment.is_empty())
        .filter_map(|segment| {
            let mut parts = segment.split(':').map(|part| {
                part.split_whitespace()
                    .map(ToOwned::to_owned)
                    .collect::<Vec<String>>()
            });
            let (Some(inputs), Some(current), Some(next)) =
                (parts.next(), parts.next(), parts.next())
            else {
                return None;
            };
            Some((inputs, current, next))
        })
        .collect()
}

pub(crate) fn members_from_args(args: &[String]) -> Vec<String> {
    args.iter()
        .flat_map(|arg| arg.split(|ch: char| ch == ',' || ch.is_whitespace()))
        .map(str::trim)
        .filter(|item| !item.is_empty())
        .map(ToOwned::to_owned)
        .collect()
}

#[derive(Debug)]
pub struct ParseError {
    pub line: usize,
    pub column: usize,
    pub message: String,
}

impl ParseError {
    pub fn new(line: usize, column: usize, message: &str) -> Self {
        Self {
            line,
            column,
            message: message.to_string(),
        }
    }
}

#[derive(Debug)]
#[non_exhaustive]
pub enum ParseLoadError {
    Io(io::Error),
    Parse(ParseError),
    Memory { limit: usize, observed: usize },
    SkipKinds(String),
}

impl fmt::Display for ParseError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "Liberty parse error at line {}, column {}: {}",
            self.line, self.column, self.message
        )
    }
}

impl std::error::Error for ParseError {}

impl fmt::Display for ParseLoadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ParseLoadError::Io(err) => write!(f, "{err}"),
            ParseLoadError::Parse(err) => write!(f, "{err}"),
            ParseLoadError::Memory { limit, observed } => write!(
                f,
                "Liberty parse memory limit exceeded: observed {observed} bytes > limit {limit} bytes"
            ),
            ParseLoadError::SkipKinds(message) => f.write_str(message),
        }
    }
}

/// `Display` prints the wrapped error, so `source()` skips it and returns the
/// wrapped error's own source (no doubled text in an error chain).
impl std::error::Error for ParseLoadError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            ParseLoadError::Io(err) => err.source(),
            ParseLoadError::Parse(err) => err.source(),
            ParseLoadError::Memory { .. } | ParseLoadError::SkipKinds(_) => None,
        }
    }
}

#[derive(Debug)]
#[non_exhaustive]
pub enum CellLookupError {
    Unknown(String),
    Parse(ParseError),
    Empty(String),
}

impl fmt::Display for CellLookupError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            CellLookupError::Unknown(name) => write!(f, "unknown cell {name:?}"),
            CellLookupError::Parse(err) => write!(f, "{err}"),
            CellLookupError::Empty(name) => write!(f, "failed to parse cell {name:?}"),
        }
    }
}

impl std::error::Error for CellLookupError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            CellLookupError::Parse(err) => err.source(),
            _ => None,
        }
    }
}

#[derive(Debug)]
#[non_exhaustive]
pub enum CellSourceError {
    Unknown(String),
}

impl fmt::Display for CellSourceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            CellSourceError::Unknown(name) => write!(f, "unknown cell {name:?}"),
        }
    }
}

impl std::error::Error for CellSourceError {}

/// Failure of the writer path.
///
/// The writer runs with the GIL released, so it cannot build a `PyErr`
/// itself: it reports the failure with this plain enum and the caller
/// converts it to a `PyErr` outside the detached closure.
#[derive(Debug)]
#[doc(hidden)]
#[non_exhaustive]
pub enum WriteError {
    /// The document was not parsed from a file.
    NoSource,
    /// The source file could not be read or written.
    Io(String),
    /// The source file changed since the document was parsed.
    Changed(String),
    /// The document's edit log is poisoned.
    Poisoned,
    /// An edit does not apply to the source text.
    Invalid(String),
    /// The source text could not be lexed.
    Parse(ParseError),
}

impl fmt::Display for WriteError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            WriteError::NoSource => write!(
                f,
                "this document has no source file; only documents parsed from a \
                 file can be written back"
            ),
            WriteError::Io(message)
            | WriteError::Changed(message)
            | WriteError::Invalid(message) => write!(f, "{message}"),
            WriteError::Poisoned => write!(f, "document edit log is poisoned"),
            WriteError::Parse(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for WriteError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            WriteError::Parse(err) => err.source(),
            _ => None,
        }
    }
}

impl From<io::Error> for ParseError {
    fn from(value: io::Error) -> Self {
        Self::new(0, 0, &value.to_string())
    }
}

/// Public aliases matching the issue #12 API sketch; the canonical data names
/// keep their `Data` suffix internally.
pub type Cell = CellData;

// ---------------------------------------------------------------------------
// Public Rust API (issue #12): attribute-only Liberty + indexed cell access.
// ---------------------------------------------------------------------------

/// Cell-level attributes for `is_seq` classification: the cell's simple
/// attributes plus whether it has an `ff` or `latch` group.
#[derive(Clone, Debug, PartialEq)]
pub struct CellAttributes {
    pub name: String,
    pub attributes: Vec<(String, String)>,
    pub is_sequential: bool,
}

/// Owning, lazy attribute scan: the index (file bytes) is held inside the
/// iterator and cells parse one at a time with `skip_tables=true`, so a
/// multi-GB library never holds every cell's attributes at once.
pub struct CellAttributesIter {
    index: LibraryIndex,
    position: usize,
}

impl fmt::Debug for CellAttributesIter {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("CellAttributesIter")
            .field("index", &self.index)
            .field("position", &self.position)
            .finish_non_exhaustive()
    }
}

impl CellAttributesIter {
    pub fn open(path: &Path) -> Result<Self, ParseLoadError> {
        Ok(Self {
            index: LibraryIndex::open(path)?,
            position: 0,
        })
    }
}

impl Iterator for CellAttributesIter {
    type Item = Result<CellAttributes, CellLookupError>;

    fn next(&mut self) -> Option<Self::Item> {
        let name = self.index.order.get(self.position)?.clone();
        self.position += 1;
        Some(self.index.cell_attributes(&name))
    }
}

/// Iterate every cell's attributes with table bodies skipped.
pub fn cell_attributes(path: &Path) -> Result<CellAttributesIter, ParseLoadError> {
    CellAttributesIter::open(path)
}

impl LibraryIndex {
    /// Index an in-memory Liberty file: `path` may be plain or `.gz`. A
    /// non-UTF-8 path is an error — never silently a different file.
    pub fn open(path: &Path) -> Result<Self, ParseLoadError> {
        let path = path.to_str().ok_or_else(|| {
            ParseLoadError::Io(io::Error::new(
                io::ErrorKind::InvalidData,
                "library path is not valid UTF-8",
            ))
        })?;
        open_library_index(path)
    }

    pub fn library_name(&self) -> &str {
        &self.library_name
    }

    pub fn cell_names(&self) -> Vec<String> {
        self.order.clone()
    }

    pub fn num_cells(&self) -> usize {
        self.order.len()
    }

    /// Parse one cell fully (pins, arcs, tables), resolving the library
    /// header's units and templates.
    pub fn cell(&self, name: &str) -> Result<Cell, CellLookupError> {
        self.parse_cell_by_name(name, false)
    }

    #[doc(hidden)]
    pub fn cell_for_binding(&self, name: &str) -> Result<Cell, CellLookupError> {
        self.parse_cell_by_name(name, true)
    }

    /// Parse one cell structurally only (`skip_tables`): simple attributes and
    /// `ff`/`latch` presence, no table bodies materialized.
    pub fn cell_attributes(&self, name: &str) -> Result<CellAttributes, CellLookupError> {
        let &(start, end) = self
            .ranges
            .get(name)
            .ok_or_else(|| CellLookupError::Unknown(name.to_string()))?;
        let mut parser = library_slice_parser(&self.library_name, &self.data[start..end], true)
            .map_err(CellLookupError::Parse)?;
        parser.project_cells = true;
        let doc = parser.parse_document().map_err(CellLookupError::Parse)?;
        let cell = doc
            .cells
            .into_iter()
            .next()
            .ok_or_else(|| CellLookupError::Empty(name.to_string()))?;
        Ok(CellAttributes {
            name: cell.name.clone(),
            is_sequential: !cell.ffs.is_empty() || !cell.latches.is_empty(),
            attributes: cell.attributes,
        })
    }

    /// Raw Liberty source text of one cell, sliced from the in-memory buffer.
    /// O(cell size) — independent of the total file size.
    pub fn cell_source(&self, name: &str) -> Result<String, CellSourceError> {
        self.cell_source_by_name(name)
    }

    // -- library header pass-throughs (parsed once at open) --
    pub fn voltage_unit(&self) -> Option<String> {
        self.header.voltage_unit.clone()
    }

    pub fn current_unit(&self) -> Option<String> {
        self.header.current_unit.clone()
    }

    pub fn time_unit(&self) -> Option<String> {
        self.header.time_unit.clone()
    }

    pub fn capacitive_load_unit(&self) -> Option<String> {
        self.header.capacitive_load_unit.clone()
    }

    pub fn energy_unit_joules(&self) -> Option<f64> {
        self.header.energy_unit_joules()
    }

    /// Lookup-table templates: name -> per-axis variables, `None` slots kept.
    pub fn templates(&self) -> HashMap<String, Vec<Option<String>>> {
        self.header.templates()
    }

    pub fn attributes(&self) -> Vec<(String, String)> {
        self.header.attributes()
    }

    /// `normalized_driver_waveform` tables of the library header (used by the
    /// Python bindings).
    #[doc(hidden)]
    pub fn driver_waveforms(&self) -> Vec<TimingTableData> {
        self.header.driver_waveforms()
    }

    /// Names of the library-level `type` bus definitions, in file order.
    pub fn bus_types(&self) -> Vec<String> {
        self.header
            .bus_types
            .iter()
            .map(|definition| definition.name.clone())
            .collect()
    }

    /// The library-level `type` bus definition named `name`, if any.
    pub fn bus_type(&self, name: &str) -> Option<BusTypeData> {
        self.header
            .bus_types
            .iter()
            .find(|definition| definition.name == name)
            .cloned()
    }

    /// The library `bus_naming_style` format string (see
    /// [Document::bus_naming_style]).
    pub fn bus_naming_style(&self) -> String {
        self.header.bus_naming_style()
    }

    /// `voltage_map` entries of the library header, in file order.
    pub fn voltage_maps(&self) -> Vec<(String, f64)> {
        self.header.voltage_maps.clone()
    }

    /// Voltage of the `voltage_map` rail `name`, if declared.
    pub fn voltage_map(&self, name: &str) -> Option<f64> {
        self.header.voltage_map(name)
    }

    /// Names of the library `wire_load` groups, in file order.
    pub fn wire_loads(&self) -> Vec<String> {
        self.header
            .wire_loads
            .iter()
            .map(|group| group.name.clone())
            .collect()
    }

    /// The library `wire_load` group named `name`, if any.
    pub fn wire_load(&self, name: &str) -> Option<WireLoadData> {
        self.header
            .wire_loads
            .iter()
            .find(|group| group.name == name)
            .cloned()
    }

    /// Names of the library `wire_load_selection` groups, in file order.
    pub fn wire_load_selections(&self) -> Vec<String> {
        self.header
            .wire_load_selections
            .iter()
            .map(|group| group.name.clone())
            .collect()
    }

    /// The library `wire_load_selection` group named `name`, if any.
    pub fn wire_load_selection(&self, name: &str) -> Option<WireLoadSelectionData> {
        self.header
            .wire_load_selections
            .iter()
            .find(|group| group.name == name)
            .cloned()
    }

    /// Names of the library `wire_load_table` groups, in file order.
    pub fn wire_load_tables(&self) -> Vec<String> {
        self.header
            .wire_load_tables
            .iter()
            .map(|group| group.name.clone())
            .collect()
    }

    /// The library `wire_load_table` group named `name`, if any.
    pub fn wire_load_table(&self, name: &str) -> Option<WireLoadTableData> {
        self.header
            .wire_load_tables
            .iter()
            .find(|group| group.name == name)
            .cloned()
    }

    /// Names of the library `input_voltage` groups, in file order.
    pub fn input_voltages(&self) -> Vec<String> {
        self.header
            .input_voltages
            .iter()
            .map(|group| group.name.clone())
            .collect()
    }

    /// The library `input_voltage` group named `name`, if any.
    pub fn input_voltage(&self, name: &str) -> Option<VoltageGroupData> {
        self.header
            .input_voltages
            .iter()
            .find(|group| group.name == name)
            .cloned()
    }

    /// Names of the library `output_voltage` groups, in file order.
    pub fn output_voltages(&self) -> Vec<String> {
        self.header
            .output_voltages
            .iter()
            .map(|group| group.name.clone())
            .collect()
    }

    /// The library `output_voltage` group named `name`, if any.
    pub fn output_voltage(&self, name: &str) -> Option<VoltageGroupData> {
        self.header
            .output_voltages
            .iter()
            .find(|group| group.name == name)
            .cloned()
    }

    /// The library `power_supply` group, if any.
    pub fn power_supply(&self) -> Option<PowerSupplyData> {
        self.header.power_supply.clone()
    }
}

impl Document {
    /// Lookup-table templates: name -> [variable_1, variable_2, variable_3],
    /// with `None` slots preserved so 2-axis templates stay 3 wide.
    pub fn templates(&self) -> HashMap<String, Vec<Option<String>>> {
        self.templates
            .iter()
            .map(|(name, vars)| (name.clone(), vars.to_vec()))
            .collect()
    }
}

#[cfg(test)]
mod lexer_read_tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    struct ShortReader {
        bytes: io::Cursor<Vec<u8>>,
        max_request: Arc<AtomicUsize>,
        chunk: usize,
        error_at_end: bool,
    }

    impl Read for ShortReader {
        fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
            self.max_request.fetch_max(out.len(), Ordering::Relaxed);
            let size = out.len().min(self.chunk);
            self.chunk = self.chunk % 5 + 1;
            let count = self.bytes.read(&mut out[..size])?;
            if count == 0 && self.error_at_end {
                return Err(io::Error::other("injected read failure"));
            }
            Ok(count)
        }
    }

    #[test]
    fn block_reads_preserve_tokens_positions_and_hash_with_short_reads() {
        let input = b"/* comment */library (x) {\r\n key : \"a\\\r\nb\"; // tail\n p:A'; }";
        let max_request = Arc::new(AtomicUsize::new(0));
        let mut short = Lexer::new(Box::new(ShortReader {
            bytes: io::Cursor::new(input.to_vec()),
            max_request: Arc::clone(&max_request),
            chunk: 1,
            error_at_end: false,
        }))
        .unwrap();
        let mut normal = Lexer::new(Box::new(io::Cursor::new(input))).unwrap();
        loop {
            let token = short.next_token().unwrap();
            assert_eq!(
                format!("{token:?}"),
                format!("{:?}", normal.next_token().unwrap())
            );
            if token.is_none() {
                break;
            }
        }
        assert_eq!(short.offset, input.len());
        assert_eq!(
            short.hash,
            input.iter().fold(FNV_OFFSET, |hash, &byte| {
                (hash ^ u64::from(byte)).wrapping_mul(FNV_PRIME)
            })
        );
        assert!(max_request.load(Ordering::Relaxed) >= 32 * 1024);
    }

    #[test]
    fn line_comments_propagate_io_errors() {
        let mut lexer = Lexer::new(Box::new(ShortReader {
            bytes: io::Cursor::new(b"// comment".to_vec()),
            max_request: Arc::new(AtomicUsize::new(0)),
            chunk: 5,
            error_at_end: true,
        }))
        .unwrap();
        assert!(
            lexer
                .next_token()
                .unwrap_err()
                .to_string()
                .contains("injected read failure")
        );
    }

    #[test]
    fn slice_lexer_matches_stream_lexer_on_tricky_tokens_and_errors() {
        let input = b"/* comment } */library (x) {\r\n # hash }\n key : \"a\\\r\nb\\\"c\"; // tail {\n p:A'; q:foo\\{bar; r:a\\\nb; }";
        let mut stream = Lexer::new(Box::new(io::Cursor::new(input))).unwrap();
        let mut slice = Lexer::from_subslice(input, 0, input.len());
        loop {
            let a = stream.next_token().unwrap();
            let b = slice.next_token().unwrap();
            match (&a, &b) {
                (Some(ta), Some(tb)) => {
                    assert_eq!(ta.kind, tb.kind);
                    assert_eq!(ta.start, tb.start);
                    assert_eq!(ta.end, tb.end);
                    assert_eq!(stream.position_of(ta), slice.position_of(tb));
                }
                (None, None) => break,
                _ => panic!("token mismatch: stream={a:?} slice={b:?}"),
            }
        }
        assert_eq!(stream.offset(), slice.offset());

        for malformed in [
            &b"library (x) {\n  key : \"unterminated"[..],
            &b"library (x) {\n  /* unterminated"[..],
        ] {
            let mut stream = Lexer::new(Box::new(io::Cursor::new(malformed))).unwrap();
            let mut slice = Lexer::from_subslice(malformed, 0, malformed.len());
            let mut err_stream = None;
            while err_stream.is_none() {
                match stream.next_token() {
                    Ok(Some(_)) => {}
                    Ok(None) => break,
                    Err(err) => err_stream = Some(err),
                }
            }
            let mut err_slice = None;
            while err_slice.is_none() {
                match slice.next_token() {
                    Ok(Some(_)) => {}
                    Ok(None) => break,
                    Err(err) => err_slice = Some(err),
                }
            }
            let es = err_stream.expect("stream should error");
            let el = err_slice.expect("slice should error");
            assert_eq!(
                (es.line, es.column, es.message),
                (el.line, el.column, el.message)
            );
        }
    }
}

#[cfg(test)]
mod bus_bundle_tests {
    use super::*;

    fn parse_str(text: &str) -> Document {
        Parser::from_slice(text.as_bytes(), None, false)
            .unwrap()
            .parse_document()
            .unwrap()
    }

    fn bus_type(attrs: &[(&str, &str)]) -> BusTypeData {
        BusTypeData {
            name: "t".to_string(),
            attributes: attrs
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect(),
        }
    }

    #[test]
    fn bus_type_bit_indices_and_names() {
        let descending = bus_type(&[
            ("base_type", "array"),
            ("data_type", "bit"),
            ("bit_width", "2"),
            ("bit_from", "1"),
            ("bit_to", "0"),
            ("downto", "true"),
        ]);
        assert_eq!(descending.base_type(), Some("array"));
        assert_eq!(descending.data_type(), Some("bit"));
        assert_eq!(descending.bit_width(), Some(2));
        assert_eq!(descending.bit_from(), Some(1));
        assert_eq!(descending.bit_to(), Some(0));
        assert_eq!(descending.downto(), Some(true));
        assert_eq!(descending.bit_indices(), vec![1, 0]);
        assert_eq!(descending.bit_names("A", "%s[%d]"), vec!["A[1]", "A[0]"]);
        assert_eq!(descending.bit_names("A", ""), vec!["A[1]", "A[0]"]);
        assert_eq!(descending.bit_names("A", "%s_%d"), vec!["A_1", "A_0"]);

        let upto = bus_type(&[("bit_width", "3"), ("downto", "FALSE")]);
        assert_eq!(upto.downto(), Some(false));
        assert_eq!(upto.bit_indices(), vec![0, 1, 2]);

        let downto_width = bus_type(&[("bit_width", "4"), ("downto", "True")]);
        assert_eq!(downto_width.bit_indices(), vec![3, 2, 1, 0]);

        let ascending = bus_type(&[("bit_from", "0"), ("bit_to", "2")]);
        assert_eq!(ascending.bit_indices(), vec![0, 1, 2]);

        let undetermined = bus_type(&[("base_type", "group")]);
        assert!(undetermined.bit_indices().is_empty());
        assert_eq!(undetermined.downto(), None);

        let huge = bus_type(&[("bit_width", "70000")]);
        assert_eq!(huge.bit_indices().len(), MAX_BUS_BITS);
        let huge_range = bus_type(&[("bit_from", "0"), ("bit_to", "70000")]);
        assert_eq!(huge_range.bit_indices().len(), MAX_BUS_BITS);
    }

    #[test]
    fn bus_and_bundle_carry_attributes_units_and_internal_power() {
        let doc = parse_str(
            r#"library (t) {
  voltage_unit : "1V";
  current_unit : "1mA";
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  power_lut_template (pwr) {
    variable_1 : input_transition_time;
    index_1 ("0.1, 0.2");
  }
  cell (RAM) {
    bus (A) {
      direction : input;
      three_state : "EN";
      power_down_function : "PD";
      capacitance : 0.01;
      rise_capacitance_range (0.55, 0.74);
      internal_power () {
        related_pin : "CLK";
        rise_power (pwr) { values ("1.0, 2.0"); }
      }
      pin (A[0]) { direction : input; }
    }
    bundle (CTRL) {
      direction : input;
      power_down_function : "PD2";
      internal_power () {
        rise_power (pwr) { values ("3.0, 4.0"); }
      }
      pin (CS) { direction : input; }
    }
  }
}
"#,
        );
        let cell = &doc.cells[0];
        let bus = &cell.buses[0];
        assert_eq!(bus.three_state.as_deref(), Some("EN"));
        assert_eq!(bus.power_down_function.as_deref(), Some("PD"));
        assert_eq!(
            attribute_value(&bus.attributes, "capacitance").as_deref(),
            Some("0.01")
        );
        assert_eq!(
            attribute_value(&bus.attributes, "rise_capacitance_range").as_deref(),
            Some("0.55, 0.74")
        );
        assert_eq!(bus.units.capacitance, Some(1e-15));
        assert_eq!(bus.units.time, Some(1e-9));
        assert_eq!(bus.internal_powers.len(), 1);
        assert_eq!(bus.internal_powers[0].related_pin.as_deref(), Some("CLK"));
        // Template roles resolve on bus internal power too.
        assert_eq!(
            bus.internal_powers[0].tables[0].axis_vars[0].as_deref(),
            Some("input_transition_time")
        );

        let bundle = &cell.bundles[0];
        assert_eq!(bundle.power_down_function.as_deref(), Some("PD2"));
        assert_eq!(bundle.units.capacitance, Some(1e-15));
        assert_eq!(bundle.internal_powers.len(), 1);
        assert_eq!(
            bundle.internal_powers[0].tables[0].axis_vars[0].as_deref(),
            Some("input_transition_time")
        );
    }

    #[test]
    fn cell_local_types_and_naming_style_resolve_bit_names() {
        let doc = parse_str(
            r#"library (t) {
  bus_naming_style : "%s_%d";
  type (addr_t) {
    base_type : array;
    data_type : bit;
    bit_width : 2;
    bit_from : 1;
    bit_to : 0;
  }
  cell (RAM) {
    type (local_t) {
      base_type : array;
      data_type : bit;
      bit_width : 4;
      downto : true;
    }
    bus (A) {
      bus_type : addr_t;
      direction : input;
      pin (A[0]) { direction : input; }
    }
    bus (D) {
      bus_type : local_t;
      direction : output;
    }
    bus (U) {
      bus_type : missing_t;
      direction : input;
    }
    bus (N) {
      direction : input;
    }
  }
}
"#,
        );
        assert_eq!(doc.bus_naming_style(), "%s_%d");
        let cell = &doc.cells[0];
        assert_eq!(cell.bus_types.len(), 1);
        assert_eq!(cell.bus_types[0].name, "local_t");
        assert_eq!(cell.buses[0].resolved_bit_names, vec!["A_1", "A_0"]);
        assert_eq!(
            cell.buses[1].resolved_bit_names,
            vec!["D_3", "D_2", "D_1", "D_0"]
        );
        assert!(cell.buses[2].resolved_bit_names.is_empty());
        assert!(cell.buses[3].resolved_bit_names.is_empty());

        // Without a declared style the default applies.
        let plain = parse_str(
            r#"library (t) {
  type (w_t) { bit_width : 2; }
  cell (C) { bus (W) { bus_type : w_t; direction : input; } }
}
"#,
        );
        assert_eq!(plain.bus_naming_style(), "%s[%d]");
        assert_eq!(
            plain.cells[0].buses[0].resolved_bit_names,
            vec!["W[0]", "W[1]"]
        );
    }

    #[test]
    fn child_pins_inherit_after_members_and_explicit_values_win() {
        let doc = parse_str(
            r#"library (t) {
  cell (RAM) {
    bus (M) {
      members ("Q0, Q1, Q2");
      direction : input;
      three_state : "EN";
      power_down_function : "PD";
      pin (Y) { }
      pin (Z) { direction : output; }
    }
    bundle (CTRL) {
      pin (CS) { }
      members ("CS, WE, OE");
      direction : input;
      three_state : "T";
    }
  }
}
"#,
        );
        let cell = &doc.cells[0];
        let bus = &cell.buses[0];
        let names: Vec<&str> = bus.pins.iter().map(|pin| pin.name.as_str()).collect();
        assert_eq!(names, vec!["Q0", "Q1", "Q2", "Y", "Z"]);
        for pin in &bus.pins[..4] {
            assert_eq!(pin.direction.as_deref(), Some("input"), "{}", pin.name);
            assert_eq!(pin.three_state.as_deref(), Some("EN"), "{}", pin.name);
            assert_eq!(
                pin.power_down_function.as_deref(),
                Some("PD"),
                "{}",
                pin.name
            );
            assert_eq!(
                attribute_value(&pin.attributes, "direction").as_deref(),
                Some("input"),
                "{}",
                pin.name
            );
        }
        // The explicit direction wins; the missing fields still inherit.
        let z = &bus.pins[4];
        assert_eq!(z.direction.as_deref(), Some("output"));
        assert_eq!(z.three_state.as_deref(), Some("EN"));

        let bundle = &cell.bundles[0];
        assert_eq!(bundle.members, vec!["CS", "WE", "OE"]);
        assert_eq!(bundle.pins[0].direction.as_deref(), Some("input"));
        assert_eq!(bundle.pins[0].three_state.as_deref(), Some("T"));
    }

    fn named_pin(name: &str) -> PinData {
        PinData {
            name: name.to_string(),
            direction: None,
            function: None,
            three_state: None,
            power_down_function: None,
            timing_arcs: Vec::new(),
            internal_powers: Vec::new(),
            ccsn_stages: Vec::new(),
            receiver_capacitances: Vec::new(),
            memory_read: None,
            memory_write: None,
            electromigrations: Vec::new(),
            attributes: Vec::new(),
            units: UnitContext::default(),
        }
    }

    #[test]
    fn slice_pin_lookup_prefers_exact_then_range() {
        let pins = vec![named_pin("D[7:0]"), named_pin("D[3]"), named_pin("E[0:3]")];
        // An exact name always wins over the slice that contains it.
        assert_eq!(pin_index_for_name(&pins, "D[3]"), Some(1));
        assert_eq!(pin_index_for_name(&pins, "D[7:0]"), Some(0));
        assert_eq!(pin_index_for_name(&pins, "D[5]"), Some(0));
        assert_eq!(pin_index_for_name(&pins, "D[0]"), Some(0));
        assert_eq!(pin_index_for_name(&pins, "D[8]"), None);
        assert_eq!(pin_index_for_name(&pins, "E[2]"), Some(2));
        assert_eq!(pin_index_for_name(&pins, "E[4]"), None);
        assert_eq!(pin_index_for_name(&pins, "X[1]"), None);
        assert_eq!(pin_index_for_name(&pins, "E"), None);

        // A slice pin declared in a bus parses as one pin with that name.
        let doc = parse_str(
            r#"library (t) {
  cell (C) {
    bus (D) {
      direction : input;
      pin (D[7:0]) { capacitance : 0.01; }
    }
  }
}
"#,
        );
        let bus = &doc.cells[0].buses[0];
        assert_eq!(bus.pins.len(), 1);
        assert_eq!(bus.pins[0].name, "D[7:0]");
        assert_eq!(pin_index_for_name(&bus.pins, "D[3]"), Some(0));
    }

    #[test]
    fn pin_lists_expand_to_one_pin_per_name() {
        let doc = parse_str(
            r#"library (t) {
  cell (RAM) {
    pin (P, Q) {
      direction : input;
      capacitance : 0.003;
    }
    pg_pin (VDD, VSS) { pg_type : primary_power; }
    bus (A) {
      pin (A[0], A[1]) { direction : input; }
    }
    bundle (CTRL) {
      pin (CS, WE) { direction : input; }
    }
  }
}
"#,
        );
        let cell = &doc.cells[0];
        let pin_names: Vec<&str> = cell.pins.iter().map(|pin| pin.name.as_str()).collect();
        assert_eq!(pin_names, vec!["P", "Q"]);
        assert_eq!(
            attribute_value(&cell.pins[1].attributes, "capacitance").as_deref(),
            Some("0.003")
        );
        let pg_names: Vec<&str> = cell.pg_pins.iter().map(|pin| pin.name.as_str()).collect();
        assert_eq!(pg_names, vec!["VDD", "VSS"]);
        assert_eq!(
            cell.pg_pins[1].attributes,
            vec![("pg_type".to_string(), "primary_power".to_string())]
        );
        let bus_pin_names: Vec<&str> = cell.buses[0]
            .pins
            .iter()
            .map(|pin| pin.name.as_str())
            .collect();
        assert_eq!(bus_pin_names, vec!["A[0]", "A[1]"]);
        let bundle_pin_names: Vec<&str> = cell.bundles[0]
            .pins
            .iter()
            .map(|pin| pin.name.as_str())
            .collect();
        assert_eq!(bundle_pin_names, vec!["CS", "WE"]);
    }

    #[test]
    fn bus_and_bundle_edits_patch_the_container_only() {
        static COUNTER: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "open_eda_bus_writer_{}_{}",
            std::process::id(),
            COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("w.lib");
        std::fs::write(
            &path,
            r#"library (w) {
  cell (RAM) {
    bus (A) {
      direction : input;
      capacitance : 0.01;
      pin (A[0]) { direction : input; capacitance : 0.001; }
    }
    bundle (CTRL) {
      direction : input;
      pin (CS) { direction : input; }
    }
  }
}
"#,
        )
        .unwrap();
        let path_str = path.to_str().unwrap();
        let doc = parse_file_document(path_str, None, false).unwrap();
        let mut edits = doc.edits.lock().unwrap();
        edits.push(AttrEdit {
            cell: "RAM".to_string(),
            pin: None,
            container: Some((ContainerKind::Bus, "A".to_string())),
            key: "direction".to_string(),
            value: "output".to_string(),
        });
        edits.push(AttrEdit {
            cell: "RAM".to_string(),
            pin: None,
            container: Some((ContainerKind::Bundle, "CTRL".to_string())),
            key: "capacitance".to_string(),
            value: "0.5".to_string(),
        });
        edits.push(AttrEdit {
            cell: "RAM".to_string(),
            pin: Some("A[0]".to_string()),
            container: Some((ContainerKind::Bus, "A".to_string())),
            key: "capacitance".to_string(),
            value: "0.009".to_string(),
        });
        drop(edits);

        let rendered = doc.render_source_text().unwrap();
        // The bus edit lands on the bus direction line, before the pin
        // group; the pin's own direction is untouched.
        let bus_at = rendered.find("bus (A)").unwrap();
        let pin_at = rendered.find("pin (A[0])").unwrap();
        let bus_head = &rendered[bus_at..pin_at];
        assert!(bus_head.contains("direction : output;"), "{bus_head}");
        assert!(!bus_head.contains("direction : input;"), "{bus_head}");
        assert!(rendered.contains("direction : input; capacitance : 0.009;"));
        // The added bundle attribute lands inside the bundle group.
        assert!(rendered.contains("capacitance : 0.5;"), "{rendered}");

        std::fs::write(&path, &rendered).unwrap();
        let written = parse_file_document(path_str, None, false).unwrap();
        let cell = &written.cells[0];
        assert_eq!(cell.buses[0].direction.as_deref(), Some("output"));
        assert_eq!(
            attribute_value(&cell.buses[0].pins[0].attributes, "capacitance").as_deref(),
            Some("0.009")
        );
        assert_eq!(
            attribute_value(&cell.bundles[0].attributes, "capacitance").as_deref(),
            Some("0.5")
        );
        assert_eq!(cell.bundles[0].pins[0].direction.as_deref(), Some("input"));
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn multi_bit_ff_and_latch_lists_keep_every_group() {
        let doc = parse_str(
            r#"library (t) {
  cell (FF2) {
    pin (D0) { direction : input; }
    pin (Q0) { direction : output; }
    ff (IQ0, IQN0) {
      next_state : D0;
      clocked_on : CK0;
      clear_preset_var1 : "CLR";
      custom_ff_attr : hello;
    }
    ff_bank (IQ1, IQN1, 4) {
      next_state : D1;
      clocked_on : CK1;
      clocked_on_also : CK0;
    }
    latch (LQ, LQN) {
      enable : CK1;
      enable_also : CK0;
      data_in : D0;
      power_down_function : PD;
    }
    latch_bank (LQ2, LQN2, 2) {
      enable : CK0;
    }
  }
  cell (COMB) {
    pin (A) { direction : input; }
  }
}
"#,
        );
        let cell = &doc.cells[0];
        assert_eq!(cell.ffs.len(), 2);
        // Back-compat singular fields mirror the first group.
        assert_eq!(
            cell.ff.as_ref().map(|ff| ff.variable1.as_deref()),
            Some(Some("IQ0"))
        );
        assert_eq!(cell.ffs[0].bank_width, None);
        assert_eq!(cell.ffs[1].bank_width, Some(4));
        assert_eq!(cell.ffs[1].clocked_on.as_deref(), Some("CK1"));
        assert_eq!(cell.ffs[1].clocked_on_also.as_deref(), Some("CK0"));
        assert_eq!(cell.ffs[0].clear_preset_var1.as_deref(), Some("CLR"));
        assert_eq!(
            cell.ff.as_ref().unwrap().clear_preset_var1.as_deref(),
            Some("CLR")
        );
        assert_eq!(
            attribute_value(&cell.ffs[0].attributes, "custom_ff_attr").as_deref(),
            Some("hello")
        );
        assert_eq!(
            attribute_value(&cell.ffs[0].attributes, "clocked_on").as_deref(),
            Some("CK0")
        );
        assert_eq!(cell.latches.len(), 2);
        assert_eq!(
            cell.latch.as_ref().map(|l| l.variable1.as_deref()),
            Some(Some("LQ"))
        );
        assert_eq!(cell.latches[0].enable_also.as_deref(), Some("CK0"));
        assert_eq!(cell.latches[0].power_down_function.as_deref(), Some("PD"));
        assert_eq!(cell.latches[1].bank_width, Some(2));
        assert_eq!(
            attribute_value(&cell.latches[0].attributes, "enable_also").as_deref(),
            Some("CK0")
        );
        assert!(doc.cells[1].ffs.is_empty() && doc.cells[1].latches.is_empty());
        assert!(doc.cells[1].ff.is_none() && doc.cells[1].latch.is_none());
    }

    #[test]
    fn sequential_flags_see_later_ff_and_latch_groups() {
        static COUNTER: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "open_eda_seqflags_{}_{}",
            std::process::id(),
            COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("seq.lib");
        std::fs::write(
            &path,
            r#"library (t) {
  cell (FF2) {
    ff (A, B) { clocked_on : CK; }
    ff (C, D) { clocked_on : CK; }
  }
  cell (LAT) {
    latch (A, B) { enable : CK; }
    latch (C, D) { enable : CK; }
  }
  cell (COMB) { pin (A) { direction : input; } }
}
"#,
        )
        .unwrap();
        let flags = sequential_flags(path.to_str().unwrap()).unwrap();
        assert_eq!(
            flags,
            vec![
                ("FF2".to_string(), true),
                ("LAT".to_string(), true),
                ("COMB".to_string(), false),
            ]
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn timing_and_power_attributes_sigma_and_receiver_tables() {
        let doc = parse_str(
            r#"library (t) {
  lu_table_template (delay_t) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.1, 0.2");
    index_2 ("1.0, 2.0");
  }
  power_lut_template (pwr_t) {
    variable_1 : input_transition_time;
    index_1 ("0.1, 0.2");
  }
  ocv_table_template (ocv_t) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.1, 0.2");
    index_2 ("1.0, 2.0");
  }
  cell (BUF) {
    pin (A) { direction : input; }
    pin (Z) {
      direction : output;
      timing () {
        related_pin : "A";
        mode : fast;
        equal_or_opposite_output : ZN;
        cell_rise (delay_t) { values ("1.0, 2.0", "3.0, 4.0"); }
        ocv_sigma_cell_rise (ocv_t) { values ("0.1, 0.2", "0.3, 0.4"); }
        ocv_std_dev_cell_rise (ocv_t) {
          sigma_type : early;
          values ("0.5, 0.6", "0.7, 0.8");
        }
        receiver_capacitance () {
          receiver_capacitance2_fall (delay_t) { values ("0.05, 0.06", "0.07, 0.08"); }
        }
      }
      internal_power () {
        related_pin : "A";
        mode : fast;
        rise_power (pwr_t) { values ("1.0, 2.0"); }
        ocv_sigma_rise_power (pwr_t) {
          sigma_type : early;
          values ("0.1, 0.2");
        }
        ocv_sigma_rise_power (pwr_t) {
          sigma_type : late;
          values ("0.3, 0.4");
        }
        ocv_mean_shift_rise_power (pwr_t) { values ("0.9, 1.0"); }
        ocv_skewness_rise_power (pwr_t) { values ("1.1, 1.2"); }
      }
    }
    pin (Q) {
      direction : output;
      ccsn_first_stage () {
        is_inverting : true;
        dc_current (delay_t) {
          index_1 ("0.0, 1.0");
          index_2 ("0.0, 1.0");
          values ("0.1, 0.2", "0.3, 0.4");
        }
      }
      receiver_capacitance () {
        receiver_capacitance1_rise (delay_t) {
          values ("0.01, 0.02", "0.03, 0.04");
        }
      }
    }
  }
}
"#,
        );
        // The extra template keyword registers like the classic three.
        assert!(doc.templates.iter().any(|(name, _)| name == "ocv_t"));
        assert_eq!(
            doc.templates.iter().find(|(n, _)| n == "ocv_t").unwrap().1[0].as_deref(),
            Some("input_net_transition")
        );

        let cell = &doc.cells[0];
        let arc = &cell.pins[1].timing_arcs[0];
        assert_eq!(
            attribute_value(&arc.attributes, "mode").as_deref(),
            Some("fast")
        );
        assert_eq!(
            attribute_value(&arc.attributes, "equal_or_opposite_output").as_deref(),
            Some("ZN")
        );
        assert_eq!(
            attribute_value(&arc.attributes, "related_pin").as_deref(),
            Some("A")
        );
        let nominal: Vec<&str> = arc.tables.iter().map(|t| t.name.as_str()).collect();
        assert_eq!(nominal, vec!["cell_rise", "receiver_capacitance2_fall"]);
        let sigma: Vec<&str> = arc.sigma_tables.iter().map(|t| t.name.as_str()).collect();
        assert_eq!(sigma, vec!["ocv_sigma_cell_rise", "ocv_std_dev_cell_rise"]);
        assert_eq!(
            arc.sigma_tables[0].sigma_type.as_deref(),
            Some("early_and_late")
        );
        assert_eq!(arc.sigma_tables[1].sigma_type.as_deref(), Some("early"));
        // The sigma template resolved on the moment tables too.
        assert_eq!(
            arc.sigma_tables[0].axis_vars[0].as_deref(),
            Some("input_net_transition")
        );

        let power = &cell.pins[1].internal_powers[0];
        assert_eq!(
            attribute_value(&power.attributes, "mode").as_deref(),
            Some("fast")
        );
        let nominal: Vec<&str> = power.tables.iter().map(|t| t.name.as_str()).collect();
        assert_eq!(nominal, vec!["rise_power"]);
        let sigma: Vec<&str> = power.sigma_tables.iter().map(|t| t.name.as_str()).collect();
        assert_eq!(
            sigma,
            vec![
                "ocv_sigma_rise_power",
                "ocv_sigma_rise_power",
                "ocv_mean_shift_rise_power",
                "ocv_skewness_rise_power",
            ]
        );
        assert_eq!(power.sigma_tables[0].sigma_type.as_deref(), Some("early"));
        assert_eq!(power.sigma_tables[1].sigma_type.as_deref(), Some("late"));
        assert_eq!(
            power.sigma_tables[2].sigma_type.as_deref(),
            Some("early_and_late")
        );

        let q = &cell.pins[2];
        assert_eq!(q.ccsn_stages.len(), 1);
        assert_eq!(q.ccsn_stages[0].name, "ccsn_first_stage");
        assert_eq!(q.ccsn_stages[0].is_inverting.as_deref(), Some("true"));
        let dc = q.ccsn_stages[0].dc_current.as_ref().unwrap();
        assert_eq!(dc.values, vec![0.1, 0.2, 0.3, 0.4]);
        assert_eq!(q.receiver_capacitances.len(), 1);
        assert_eq!(
            q.receiver_capacitances[0].name,
            "receiver_capacitance1_rise"
        );
        assert_eq!(
            q.receiver_capacitances[0].axis_vars[0].as_deref(),
            Some("input_net_transition")
        );
    }

    #[test]
    fn memory_ports_statetable_and_modes() {
        let doc = parse_str(
            r#"library (t) {
  cell (SRAM) {
    memory () {
      type : ram;
      address_width : 10;
      word_width : 32;
    }
    mode_definition (MODES) {
      mode_value (FAIL) {
        when : "TEST";
        sdf_cond : "MODE==1";
      }
      mode_value (PASS) { when : "!TEST"; }
    }
    pin (ADDR) {
      direction : input;
      memory_read () {
        address : "ADDR";
        clocked_on : CK;
      }
    }
    pin (Q) {
      direction : output;
      memory_write () {
        address : "ADDR";
        enable : WE;
      }
    }
    statetable ("IN1 IN2", "S1 S2") {
      table : "L L : S1 : S2 , H H : S2 : S1 ,";
    }
  }
}
"#,
        );
        let cell = &doc.cells[0];
        let memory = cell.memory.as_ref().expect("memory group");
        assert_eq!(memory.memory_type(), Some("ram"));
        assert_eq!(memory.address_width(), Some(10));
        assert_eq!(memory.word_width(), Some(32));
        assert_eq!(
            attribute_value(&memory.attributes, "type").as_deref(),
            Some("ram")
        );
        assert_eq!(
            cell.pins[0].memory_read.as_ref().unwrap().address(),
            Some("ADDR")
        );
        assert_eq!(
            cell.pins[0].memory_read.as_ref().unwrap().clocked_on(),
            Some("CK")
        );
        assert_eq!(
            cell.pins[1].memory_write.as_ref().unwrap().enable(),
            Some("WE")
        );
        assert!(cell.pins[0].memory_write.is_none());

        let statetable = cell.statetable.as_ref().expect("statetable");
        assert_eq!(statetable.input_nodes, vec!["IN1", "IN2"]);
        assert_eq!(statetable.internal_nodes, vec!["S1", "S2"]);
        assert_eq!(
            statetable.rows,
            vec![
                (
                    vec!["L".to_string(), "L".to_string()],
                    vec!["S1".to_string()],
                    vec!["S2".to_string()]
                ),
                (
                    vec!["H".to_string(), "H".to_string()],
                    vec!["S2".to_string()],
                    vec!["S1".to_string()]
                ),
            ]
        );

        assert_eq!(cell.mode_definitions.len(), 1);
        let definition = &cell.mode_definitions[0];
        assert_eq!(definition.name, "MODES");
        assert_eq!(definition.values.len(), 2);
        assert_eq!(definition.values[0].name, "FAIL");
        assert_eq!(definition.values[0].when.as_deref(), Some("TEST"));
        assert_eq!(definition.values[0].sdf_cond.as_deref(), Some("MODE==1"));
        assert_eq!(definition.values[1].when.as_deref(), Some("!TEST"));
        assert!(definition.values[1].sdf_cond.is_none());
    }

    #[test]
    fn test_cell_reuses_parsers_and_resolves() {
        let doc = parse_str(
            r#"library (t) {
  voltage_unit : "1V";
  current_unit : "1mA";
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  type (addr_t) { bit_width : 2; }
  cell (FF) {
    type (tc_t) { bit_width : 3; downto : true; }
    pin (CK) { direction : input; }
    test_cell () {
      pin (SE) { direction : input; capacitance : 0.005; }
      pin (SO, SI) { direction : output; }
      bus (tb) {
        bus_type : tc_t;
        direction : input;
      }
      ff (TIQ, TIQN) {
        next_state : SE;
        clocked_on : CK;
      }
    }
  }
}
"#,
        );
        let test_cell = doc.cells[0].test_cell.as_ref().expect("test_cell");
        let pin_names: Vec<&str> = test_cell.pins.iter().map(|p| p.name.as_str()).collect();
        assert_eq!(pin_names, vec!["SE", "SO", "SI"]);
        assert_eq!(test_cell.pins[0].units.capacitance, Some(1e-15));
        assert_eq!(test_cell.buses[0].units.capacitance, Some(1e-15));
        // The host cell's own type resolves the test bus's bit names.
        assert_eq!(
            test_cell.buses[0].resolved_bit_names,
            vec!["tb[2]", "tb[1]", "tb[0]"]
        );
        assert_eq!(test_cell.ffs.len(), 1);
        assert_eq!(test_cell.ffs[0].variable1.as_deref(), Some("TIQ"));
    }

    #[test]
    fn library_groups_and_voltage_map() {
        let doc = parse_str(
            r#"library (t) {
  voltage_map (VDD, 0.8);
  voltage_map (VSS, 0.0);
  wire_load (wl1) {
    resistance : 0.5;
    capacitance : 0.2;
    area : 0.1;
    slope : 1.5;
    fanout_length (1, 100);
    fanout_length (2, 200);
  }
  wire_load_selection (sel1) {
    wire_load_from_area (0.0, 10.0, wl1);
  }
  wire_load_table (wlt1) { capacitance : 0.3; }
  input_voltage (vin) { vil : 0.3; vih : 0.6; }
  output_voltage (vout) { vol : 0.1; voh : 0.8; }
  power_supply () {
    default_power_rail : VDD;
    power_rail (VDD, 0.8);
    power_rail (VSS, 0.0);
  }
  cell (BUF) { pin (A) { direction : input; } }
}
"#,
        );
        assert_eq!(
            doc.voltage_maps,
            vec![("VDD".to_string(), 0.8), ("VSS".to_string(), 0.0)]
        );
        assert_eq!(doc.voltage_map("VDD"), Some(0.8));
        assert_eq!(doc.voltage_map("NOPE"), None);
        // The pre-existing attribute rendering is preserved.
        assert_eq!(
            attribute_value(&doc.attributes, "voltage_map").as_deref(),
            Some("VDD, 0.8")
        );
        assert_eq!(doc.wire_loads.len(), 1);
        let wl = &doc.wire_loads[0];
        assert_eq!(wl.name, "wl1");
        assert_eq!(wl.resistance, Some(0.5));
        assert_eq!(wl.capacitance, Some(0.2));
        assert_eq!(wl.area, Some(0.1));
        assert_eq!(wl.slope, Some(1.5));
        assert_eq!(wl.fanout_lengths, vec![(1.0, 100.0), (2.0, 200.0)]);
        assert_eq!(
            doc.wire_load_selections[0].areas,
            vec![(0.0, 10.0, "wl1".to_string())]
        );
        assert_eq!(doc.wire_load_tables[0].name, "wlt1");
        assert_eq!(
            attribute_value(&doc.wire_load_tables[0].attributes, "capacitance").as_deref(),
            Some("0.3")
        );
        assert_eq!(doc.input_voltages[0].name, "vin");
        assert_eq!(doc.output_voltages[0].name, "vout");
        let supply = doc.power_supply.as_ref().expect("power supply");
        assert_eq!(supply.default_power_rail.as_deref(), Some("VDD"));
        assert_eq!(
            supply.power_rails,
            vec![("VDD".to_string(), 0.8), ("VSS".to_string(), 0.0)]
        );
    }

    #[test]
    fn electromigration_tables_resolve_and_skip() {
        let text = r#"library (t) {
  voltage_unit : "1V";
  current_unit : "1mA";
  time_unit : "1ns";
  capacitive_load_unit (1, ff);
  lu_table_template (delay_t) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("0.1, 0.2");
    index_2 ("1.0, 2.0");
  }
  cell (BUF) {
    pin (Q) {
      direction : output;
      electromigration () {
        related_pin : "Q";
        when : "CLK";
        em_max_toggle_rate (delay_t) {
          values ("10.0, 20.0", "30.0, 40.0");
        }
      }
    }
    bus (DQ) {
      direction : inout;
      electromigration () {
        related_bus_pins : "DQ";
        em_max_toggle_rate (delay_t) { values ("1.0, 2.0", "3.0, 4.0"); }
      }
    }
  }
}
"#;
        let doc = parse_str(text);
        let cell = &doc.cells[0];
        let em = &cell.pins[0].electromigrations[0];
        assert_eq!(em.related_pin.as_deref(), Some("Q"));
        assert_eq!(em.when.as_deref(), Some("CLK"));
        assert_eq!(em.tables[0].values, vec![10.0, 20.0, 30.0, 40.0]);
        assert_eq!(
            em.tables[0].axis_vars[0].as_deref(),
            Some("input_net_transition")
        );
        assert_eq!(
            cell.buses[0].electromigrations[0]
                .related_bus_pins
                .as_deref(),
            Some("DQ")
        );

        let skipped = Parser::from_slice(text.as_bytes(), None, true)
            .unwrap()
            .parse_document()
            .unwrap();
        let em = &skipped.cells[0].pins[0].electromigrations[0];
        assert_eq!(em.related_pin.as_deref(), Some("Q"));
        assert!(em.tables.is_empty());
    }

    #[test]
    fn scaled_cells_stay_out_of_cells_and_respect_filter() {
        let text = r#"library (t) {
  cell (SRAM) {
    pin (A) { direction : input; }
  }
  scaled_cell (SRAM, slow) {
    pin (A) { direction : input; capacitance : 0.02; }
  }
  scaled_cell (SRAM, fast) {
    pin (A) { direction : input; capacitance : 0.03; }
  }
}
"#;
        let doc = parse_str(text);
        assert_eq!(doc.cells.len(), 1);
        assert_eq!(doc.cells[0].name, "SRAM");
        assert_eq!(doc.scaled_cells.len(), 2);
        assert_eq!(doc.scaled_cells[0].0, "slow");
        assert_eq!(doc.scaled_cells[0].1.name, "SRAM");
        assert_eq!(
            attribute_value(&doc.scaled_cells[1].1.pins[0].attributes, "capacitance").as_deref(),
            Some("0.03")
        );

        // The cell filter selects normal cells only; scaled cells of an
        // unselected name are excluded too.
        let filter = CellFilter::Names(["OTHER".to_string()].into_iter().collect());
        let filtered = Parser::from_slice(text.as_bytes(), Some(&filter), false)
            .unwrap()
            .parse_document()
            .unwrap();
        assert!(filtered.cells.is_empty());
        assert!(filtered.scaled_cells.is_empty());
    }
}

#[cfg(test)]
mod parallel_parse_tests {
    use super::*;
    use std::fmt::Write as _;

    struct ThreadLimitGuard;
    impl Drop for ThreadLimitGuard {
        fn drop(&mut self) {
            let _ = crate::threads::set_threads(None);
        }
    }

    fn build_large_test_library(num_cells: usize) -> String {
        let mut out = String::with_capacity(num_cells * 600);
        out.push_str(
            "library (parallel_test) {\n\
             \x20\x20delay_model : table_lookup;\n\
             \x20\x20voltage_unit : \"1V\";\n\
             \x20\x20current_unit : \"1mA\";\n\
             \x20\x20capacitive_load_unit (1, ff);\n\
             \x20\x20operating_conditions (typ) { voltage : 1.0; temperature : 25; }\n\
             \x20\x20type (bus2) { base_type : array; data_type : bit; bit_width : 2; bit_from : 1; bit_to : 0; }\n\
             \x20\x20cell (EMPTY) {}\n",
        );
        for idx in 0..num_cells {
            let _ = writeln!(
                out,
                "  /* cell comment with }} brace */ cell (CELL_{idx:04}) {{\n\
                 \x20\x20\x20\x20area : {area:.3};\n\
                 \x20\x20\x20\x20pg_pin (VDD) {{ pg_type : primary_power; }}\n\
                 \x20\x20\x20\x20leakage_power () {{ value : 0.125; when : A'; }}\n\
                 \x20\x20\x20\x20pin (A) {{\n\
                 \x20\x20\x20\x20\x20\x20direction : input;\n\
                 \x20\x20\x20\x20\x20\x20capacitance : 1.5;\n\
                 \x20\x20\x20\x20\x20\x20internal_power () {{\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20rise_power (pwr_1d) {{ index_1 (\"0.1, 0.2\"); values (\"1.0, 2.0\"); }}\n\
                 \x20\x20\x20\x20\x20\x20}}\n\
                 \x20\x20\x20\x20}}\n\
                 \x20\x20\x20\x20pin (Y) {{\n\
                 \x20\x20\x20\x20\x20\x20direction : output;\n\
                 \x20\x20\x20\x20\x20\x20function : \"A'\";\n\
                 \x20\x20\x20\x20\x20\x20timing () {{\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20related_pin : \"A\";\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20timing_sense : negative_unate;\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20cell_rise (late_tmpl) {{\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20\x20\x20index_1 (\"0.05, 0.10\");\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20\x20\x20index_2 (\"1.0, 2.0\");\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20\x20\x20values (\"{v0:.4}, {v1:.4}\", \"{v2:.4}, {v3:.4}\");\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20}}\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20ocv_sigma_cell_rise (late_tmpl) {{\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20\x20\x20sigma_type : late;\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20\x20\x20values (\"0.01, 0.02\", \"0.03, 0.04\");\n\
                 \x20\x20\x20\x20\x20\x20\x20\x20}}\n\
                 \x20\x20\x20\x20\x20\x20}}\n\
                 \x20\x20\x20\x20}}\n\
                 \x20\x20}}",
                area = 1.0 + idx as f64 * 0.25,
                v0 = 0.01 + idx as f64 * 0.0001,
                v1 = 0.02 + idx as f64 * 0.0001,
                v2 = 0.03 + idx as f64 * 0.0001,
                v3 = 0.04 + idx as f64 * 0.0001,
            );
        }
        // Late-declared units and templates after cells.
        out.push_str(
            "  time_unit : \"1ps\";\n\
             \x20\x20lu_table_template (late_tmpl) {\n\
             \x20\x20\x20\x20variable_1 : input_net_transition;\n\
             \x20\x20\x20\x20variable_2 : total_output_net_capacitance;\n\
             \x20\x20\x20\x20index_1 (\"0.05, 0.10\");\n\
             \x20\x20\x20\x20index_2 (\"1.0, 2.0\");\n\
             \x20\x20}\n\
             \x20\x20power_lut_template (pwr_1d) {\n\
             \x20\x20\x20\x20variable_1 : input_transition_time;\n\
             \x20\x20}\n\
             }\n",
        );
        out
    }

    fn assert_documents_equal(a: &Document, b: &Document) {
        assert_eq!(a.library_name, b.library_name);
        assert_eq!(a.voltage_unit, b.voltage_unit);
        assert_eq!(a.current_unit, b.current_unit);
        assert_eq!(a.time_unit, b.time_unit);
        assert_eq!(a.capacitive_load_unit, b.capacitive_load_unit);
        assert_eq!(a.capacitive_load_multiplier, b.capacitive_load_multiplier);
        assert_eq!(a.leakage_power_unit, b.leakage_power_unit);
        assert_eq!(a.templates, b.templates);
        assert_eq!(a.template_axes, b.template_axes);
        assert_eq!(a.attributes, b.attributes);
        assert_eq!(a.operating_conditions, b.operating_conditions);
        assert_eq!(a.source_len, b.source_len);
        assert_eq!(a.source_hash, b.source_hash);
        assert_eq!(a.cell_spans, b.cell_spans);
        assert_eq!(format!("{:?}", a.bus_types), format!("{:?}", b.bus_types));
        assert_eq!(
            format!("{:?}", a.driver_waveforms),
            format!("{:?}", b.driver_waveforms)
        );
        assert_eq!(format!("{:?}", a.units), format!("{:?}", b.units));
        assert_eq!(a.cells.len(), b.cells.len());
        for (ca, cb) in a.cells.iter().zip(b.cells.iter()) {
            assert_eq!(format!("{ca:?}"), format!("{cb:?}"));
        }
    }

    #[test]
    fn parallel_parse_matches_sequential_across_modes() {
        let _serial = crate::threads::TEST_LIMIT_LOCK
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let _guard = ThreadLimitGuard;

        let text = build_large_test_library(200);
        assert!(text.len() > PARALLEL_MIN_BYTES);

        let dir =
            std::env::temp_dir().join(format!("open_eda_parallel_lib_test_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let plain_path = dir.join("test.lib");
        let gz_path = dir.join("test.lib.gz");
        std::fs::write(&plain_path, text.as_bytes()).unwrap();
        write_source_text(gz_path.to_str().unwrap(), &text).unwrap();

        let plain_str = plain_path.to_str().unwrap();
        let gz_str = gz_path.to_str().unwrap();

        let filter: HashSet<String> = ["EMPTY", "CELL_0005", "CELL_0150", "CELL_0199"]
            .into_iter()
            .map(String::from)
            .collect();

        for (path, cell_filter, skip_tables) in [
            (plain_str, None, false),
            (plain_str, Some(filter.clone()), false),
            (plain_str, None, true),
            (plain_str, Some(filter.clone()), true),
            (gz_str, None, false),
        ] {
            crate::threads::set_threads(Some(1)).unwrap();
            let seq = parse_file_document(path, cell_filter.clone(), skip_tables).unwrap();

            crate::threads::set_threads(Some(4)).unwrap();
            let par = parse_file_document(path, cell_filter, skip_tables).unwrap();

            assert_documents_equal(&seq, &par);

            // Verify surgical writer produces identical edited output.
            let edit = AttrEdit {
                cell: "CELL_0005".to_string(),
                pin: None,
                container: None,
                key: "area".to_string(),
                value: "42.5".to_string(),
            };
            seq.edits.lock().unwrap().push(edit.clone());
            par.edits.lock().unwrap().push(edit);
            assert_eq!(
                seq.render_source_text().unwrap(),
                par.render_source_text().unwrap()
            );
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn parallel_parse_reports_errors_with_matching_positions() {
        let _serial = crate::threads::TEST_LIMIT_LOCK
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let _guard = ThreadLimitGuard;

        let base = build_large_test_library(150);
        assert!(base.len() > PARALLEL_MIN_BYTES);

        let dir =
            std::env::temp_dir().join(format!("open_eda_parallel_lib_err_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();

        // 1. Spurious closing brace followed by orphaned cell (ASAP7-style defect)
        let stray_close = base.replacen("cell (CELL_0100)", "}\n  cell (CELL_0100)", 1);
        // 2. Syntax error inside a cell body (missing ':' or '(')
        let bad_cell = base.replacen("area : 26.000;", "area 26.000;", 1);
        // 3. Unterminated quoted string inside a cell body
        let bad_string = base.replacen("related_pin : \"A\";", "related_pin : \"A;", 1);

        for (idx, content) in [stray_close, bad_cell, bad_string].into_iter().enumerate() {
            let path = dir.join(format!("err_{idx}.lib"));
            std::fs::write(&path, content.as_bytes()).unwrap();
            let path_str = path.to_str().unwrap();

            crate::threads::set_threads(Some(1)).unwrap();
            let seq_err = parse_file_document(path_str, None, false)
                .unwrap_err()
                .to_string();

            crate::threads::set_threads(Some(4)).unwrap();
            let par_err = parse_file_document(path_str, None, false)
                .unwrap_err()
                .to_string();

            assert_eq!(seq_err, par_err, "error mismatch for case {idx}");
        }

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn parallel_parse_matches_sequential_with_buses_bundles_and_types() {
        let _serial = crate::threads::TEST_LIMIT_LOCK
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let _guard = ThreadLimitGuard;

        // A >64 KiB library whose cells carry buses, bundles, cell-local
        // types, bus internal power, pin lists and slice pins; the library
        // type and the power template are declared after the cells.
        let mut text = String::from(
            "library (bus_par) {\n\
             \x20\x20voltage_unit : \"1V\";\n\
             \x20\x20current_unit : \"1mA\";\n\
             \x20\x20time_unit : \"1ns\";\n\
             \x20\x20capacitive_load_unit (1, ff);\n\
             \x20\x20bus_naming_style : \"%s_%d\";\n",
        );
        for idx in 0..200 {
            let _ = writeln!(
                text,
                "  cell (CELL_{idx:04}) {{\n\
                 \x20\x20\x20\x20area : 1.0;\n\
                 \x20\x20\x20\x20type (local_t) {{ base_type : array; data_type : bit; bit_width : 4; downto : true; }}\n\
                 \x20\x20\x20\x20bus (A) {{\n\
                 \x20\x20\x20\x20\x20\x20bus_type : addr_t;\n\
                 \x20\x20\x20\x20\x20\x20direction : input;\n\
                 \x20\x20\x20\x20\x20\x20three_state : \"EN\";\n\
                 \x20\x20\x20\x20\x20\x20capacitance : 0.01;\n\
                 \x20\x20\x20\x20\x20\x20internal_power () {{ related_pin : \"CLK\"; rise_power (pwr) {{ values (\"1.0, 2.0\"); }} }}\n\
                 \x20\x20\x20\x20\x20\x20pin (A[0], A[1]) {{ }}\n\
                 \x20\x20\x20\x20\x20\x20pin (D[7:0]) {{ }}\n\
                 \x20\x20\x20\x20}}\n\
                 \x20\x20\x20\x20bus (L) {{ bus_type : local_t; direction : output; }}\n\
                 \x20\x20\x20\x20bundle (CTRL) {{\n\
                 \x20\x20\x20\x20\x20\x20members (\"CS, WE\");\n\
                 \x20\x20\x20\x20\x20\x20direction : input;\n\
                 \x20\x20\x20\x20\x20\x20pin (CS, WE) {{ }}\n\
                 \x20\x20\x20\x20\x20\x20internal_power () {{ rise_power (pwr) {{ values (\"3.0, 4.0\"); }} }}\n\
                 \x20\x20\x20\x20}}\n\
                 \x20\x20\x20\x20pin (P, Q) {{ direction : input; }}\n\
                 \x20\x20\x20\x20pg_pin (VDD, VSS) {{ pg_type : primary_power; }}\n\
                 \x20\x20}}",
            );
        }
        text.push_str(
            "  type (addr_t) { base_type : array; data_type : bit; bit_width : 2; bit_from : 1; bit_to : 0; }\n\
             \x20\x20power_lut_template (pwr) {\n\
             \x20\x20\x20\x20variable_1 : input_transition_time;\n\
             \x20\x20\x20\x20index_1 (\"0.1, 0.2\");\n\
             \x20\x20}\n\
             }\n",
        );
        assert!(
            text.len() > PARALLEL_MIN_BYTES,
            "library is {} bytes",
            text.len()
        );

        let dir =
            std::env::temp_dir().join(format!("open_eda_bus_par_test_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("bus.lib");
        std::fs::write(&path, &text).unwrap();
        let path_str = path.to_str().unwrap();

        crate::threads::set_threads(Some(1)).unwrap();
        let seq = parse_file_document(path_str, None, false).unwrap();
        crate::threads::set_threads(Some(4)).unwrap();
        let par = parse_file_document(path_str, None, false).unwrap();

        assert_documents_equal(&seq, &par);
        for doc in [&seq, &par] {
            assert_eq!(doc.bus_naming_style(), "%s_%d");
            let cell = &doc.cells[1];
            assert_eq!(cell.buses[0].resolved_bit_names, vec!["A_1", "A_0"]);
            assert_eq!(
                cell.buses[1].resolved_bit_names,
                vec!["L_3", "L_2", "L_1", "L_0"]
            );
            assert_eq!(cell.buses[0].internal_powers.len(), 1);
            assert_eq!(
                cell.buses[0].internal_powers[0].tables[0].axis_vars[0].as_deref(),
                Some("input_transition_time")
            );
            assert_eq!(cell.bundles[0].internal_powers.len(), 1);
            assert_eq!(cell.pins.len(), 2);
            assert_eq!(cell.buses[0].pins[0].direction.as_deref(), Some("input"));
        }

        // skip_tables keeps the same structure on both paths.
        crate::threads::set_threads(Some(1)).unwrap();
        let seq = parse_file_document(path_str, None, true).unwrap();
        crate::threads::set_threads(Some(4)).unwrap();
        let par = parse_file_document(path_str, None, true).unwrap();
        assert_documents_equal(&seq, &par);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn cell_filter_strips_lookaround_and_keeps_classes_escapes_and_nesting() {
        let filter = CellFilter::regex(r"^(?=X)X[A()](?=(?:B|C))B(?<=Y)Y$").unwrap();
        let (original, widened) = filter.widened_patterns().unwrap();
        assert_eq!(original, r"^(?=X)X[A()](?=(?:B|C))B(?<=Y)Y$");
        assert_eq!(widened, r"^X[A()]BY$");
        assert!(filter.matches("X(BY"));
        assert!(filter.matches("X)BY"));
        assert!(!filter.matches("XZBY"));

        let filter = CellFilter::regex(r"^X\((?=Y)Y\)$").unwrap();
        assert_eq!(filter.widened_patterns().unwrap().1, r"^X\(Y\)$");
        assert!(filter.matches("X(Y)"));

        let filter = CellFilter::regex(r"^[(?=)](?!Z)$").unwrap();
        assert_eq!(filter.widened_patterns().unwrap().1, r"^[(?=)]$");
        assert!(filter.matches("("));
        assert!(!filter.matches("A"));

        let filter = CellFilter::regex(r"^A(?!B(?!C)D)E$").unwrap();
        assert_eq!(filter.widened_patterns().unwrap().1, r"^AE$");
        assert!(filter.matches("AE"));

        let filter = CellFilter::regex(r"^a(?=b){2}.$").unwrap();
        assert_eq!(filter.widened_patterns().unwrap().1, r"^a.$");
        assert!(filter.matches("ab"));
        assert!(filter.matches("ac"));

        let filter = CellFilter::regex(r"^(?=a)+a$").unwrap();
        assert_eq!(filter.widened_patterns().unwrap().1, r"^a$");
        assert!(filter.matches("a"));
    }

    #[test]
    fn skip_kinds_validate_and_match_families_and_exact_groups() {
        let skip = TableSkip::from_kinds(&[
            "cell_delay".to_string(),
            "rise_power".to_string(),
            "ocv_sigma_cell_rise".to_string(),
        ])
        .unwrap();
        assert!(skip.skip_timing_table("cell_rise"));
        assert!(skip.skip_timing_table("cell_fall"));
        assert!(!skip.skip_timing_table("rise_transition"));
        assert!(skip.skip_power_table("rise_power"));
        assert!(!skip.skip_power_table("fall_power"));
        assert!(skip.skip_sigma_table("ocv_sigma_cell_rise", false));
        assert!(!skip.skip_sigma_table("ocv_std_dev_cell_rise", false));
        assert!(TableSkip::from_kinds(&["not_a_kind".to_string()]).is_err());
        assert!(TableSkip::all().skip_timing_table("cell_rise"));
        let internal = TableSkip::from_kinds(&["internal_power".to_string()]).unwrap();
        assert!(internal.skip_sigma_table("ocv_sigma_rise_power", true));
        assert!(!internal.skip_sigma_table("ocv_sigma_cell_rise", false));
    }

    #[test]
    fn parallel_parse_matches_sequential_with_scaled_cells_and_library_groups() {
        let _serial = crate::threads::TEST_LIMIT_LOCK
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let _guard = ThreadLimitGuard;

        let mut text = String::from(
            "library (scaled_par) {\n\
             \x20\x20voltage_unit : \"1V\";\n\
             \x20\x20current_unit : \"1mA\";\n\
             \x20\x20time_unit : \"1ns\";\n\
             \x20\x20capacitive_load_unit (1, ff);\n\
             \x20\x20lu_table_template (delay_t) {\n\
             \x20\x20\x20\x20variable_1 : input_net_transition;\n\
             \x20\x20\x20\x20variable_2 : total_output_net_capacitance;\n\
             \x20\x20\x20\x20index_1 (\"0.1, 0.2\");\n\
             \x20\x20\x20\x20index_2 (\"1.0, 2.0\");\n\
             \x20\x20}\n",
        );
        for idx in 0..400 {
            let _ = writeln!(
                text,
                "  cell (CELL_{idx:04}) {{\n\
                 \x20\x20\x20\x20pin (A) {{ direction : input; }}\n\
                 \x20\x20\x20\x20pin (Z) {{\n\
                 \x20\x20\x20\x20\x20\x20direction : output;\n\
                 \x20\x20\x20\x20\x20\x20timing () {{ related_pin : \"A\"; cell_rise (delay_t) {{ values (\"1.0, 2.0\", \"3.0, 4.0\"); }} }}\n\
                 \x20\x20\x20\x20}}\n\
                 \x20\x20}}",
            );
        }
        text.push_str(
            "  scaled_cell (CELL_0001, slow) {\n\
             \x20\x20\x20\x20pin (A) { direction : input; capacitance : 0.02; }\n\
             \x20\x20\x20\x20pin (Z) { direction : output; }\n\
             \x20\x20\x20\x20memory () { type : ram; }\n\
             \x20\x20}\n\
             \x20\x20scaled_cell (CELL_0002, fast) {\n\
             \x20\x20\x20\x20pin (A) { direction : input; capacitance : 0.03; }\n\
             \x20\x20}\n\
             \x20\x20voltage_map (VDD, 0.8);\n\
             \x20\x20wire_load (wl1) { resistance : 0.5; capacitance : 0.2; fanout_length (1, 100); }\n\
             \x20\x20wire_load_selection (sel1) { wire_load_from_area (0.0, 10.0, wl1); }\n\
             }\n",
        );
        assert!(
            text.len() > PARALLEL_MIN_BYTES,
            "library is {} bytes",
            text.len()
        );

        let dir =
            std::env::temp_dir().join(format!("open_eda_scaled_par_test_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("scaled.lib");
        std::fs::write(&path, &text).unwrap();
        let path_str = path.to_str().unwrap();

        crate::threads::set_threads(Some(1)).unwrap();
        let seq = parse_file_document(path_str, None, false).unwrap();
        crate::threads::set_threads(Some(4)).unwrap();
        let par = parse_file_document(path_str, None, false).unwrap();

        assert_documents_equal(&seq, &par);
        for doc in [&seq, &par] {
            assert_eq!(doc.cells.len(), 400);
            assert_eq!(doc.scaled_cells.len(), 2);
            assert_eq!(doc.scaled_cells[0].0, "slow");
            assert_eq!(doc.scaled_cells[0].1.name, "CELL_0001");
            assert_eq!(
                attribute_value(&doc.scaled_cells[0].1.pins[0].attributes, "capacitance")
                    .as_deref(),
                Some("0.02")
            );
            assert!(doc.scaled_cells[0].1.memory.is_some());
            assert_eq!(doc.scaled_cells[1].0, "fast");
            assert_eq!(doc.voltage_map("VDD"), Some(0.8));
            assert_eq!(doc.wire_loads.len(), 1);
            assert_eq!(doc.wire_loads[0].fanout_lengths, vec![(1.0, 100.0)]);
            assert_eq!(doc.wire_load_selections.len(), 1);
        }

        let _ = std::fs::remove_dir_all(&dir);
    }
}
