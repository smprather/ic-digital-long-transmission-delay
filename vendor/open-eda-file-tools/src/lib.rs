pub mod def;
pub mod lef;
mod liberty_data;
mod liberty_rows;
pub mod nutmeg;
pub mod otd;
pub mod pex;
mod sdc;
pub mod spice;
mod table_interpolation;
pub mod threads;
use liberty_data::Shared;
use liberty_rows::{TableIpc, TableRows};
use pyo3::exceptions::{
    PyIndexError, PyKeyError, PyMemoryError, PyRuntimeError, PyUserWarning, PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use std::collections::{HashMap, HashSet};
use std::ops::Deref;
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use table_interpolation::InterpolationGrid;

use open_eda_file_tools_core::liberty;
use open_eda_file_tools_core::liberty::*;

/// What an attribute edit addresses inside its cell: the cell group itself,
/// one pin (optionally inside a bus/bundle), or a bus/bundle group itself.
#[derive(Clone, PartialEq, Eq, Hash)]
enum EditTarget {
    Cell,
    Pin {
        pin: String,
        container: Option<(ContainerKind, String)>,
    },
    Container {
        kind: ContainerKind,
        name: String,
    },
}

#[derive(Default)]
struct PendingEdits {
    ordered: Vec<AttrEdit>,
    by_cell: HashMap<String, HashMap<EditTarget, Vec<usize>>>,
}

impl PendingEdits {
    fn push(&mut self, edit: AttrEdit) {
        let target = match (&edit.pin, &edit.container) {
            (None, None) => EditTarget::Cell,
            (None, Some((kind, name))) => EditTarget::Container {
                kind: *kind,
                name: name.clone(),
            },
            (Some(pin), container) => EditTarget::Pin {
                pin: pin.clone(),
                container: container.clone(),
            },
        };
        self.by_cell
            .entry(edit.cell.clone())
            .or_default()
            .entry(target)
            .or_default()
            .push(self.ordered.len());
        self.ordered.push(edit);
    }

    fn for_target(
        &self,
        cell: &str,
        target: &EditTarget,
    ) -> impl Iterator<Item = &AttrEdit> + use<'_> {
        self.by_cell
            .get(cell)
            .and_then(|pins| pins.get(target))
            .into_iter()
            .flatten()
            .map(|&index| &self.ordered[index])
    }
}

#[pyclass(from_py_object)]
#[derive(Clone)]
struct Document {
    #[pyo3(get)]
    library_name: String,
    #[pyo3(get)]
    voltage_unit: Option<String>,
    #[pyo3(get)]
    current_unit: Option<String>,
    #[pyo3(get)]
    time_unit: Option<String>,
    /// Second arg of `capacitive_load_unit (1, ff)` -> "ff".
    #[pyo3(get)]
    capacitive_load_unit: Option<String>,
    /// template name -> [variable_1, variable_2, variable_3] from
    /// `lu_table_template` / `power_lut_template` / `output_current_template`.
    templates: Vec<(String, [Option<String>; 3])>,
    /// Ordered library-group simple/complex attributes (technology, delay_model,
    /// nom_*, default_*, thresholds, …) — everything that isn't a sub-group.
    attributes: Vec<(String, String)>,
    /// `operating_conditions` groups: name -> simple/complex attributes.
    operating_conditions: Vec<(String, Vec<(String, String)>)>,
    /// First arg of `capacitive_load_unit (1, ff)` -> the "1" multiplier.
    capacitive_load_multiplier: Option<f64>,
    /// `leakage_power_unit` (e.g. "1pW"), the unit of leakage power values.
    leakage_power_unit: Option<String>,
    /// `normalized_driver_waveform` tables: index_1 = input slew, index_2 =
    /// normalized voltage (0..1), values = time. `name` = driver_waveform_name.
    driver_waveforms: Vec<TimingTableData>,
    cells: Vec<Shared<CellData>>,
    scaled_cells: Vec<(String, Shared<CellData>)>,
    first_cell: HashMap<String, usize>,
    bus_types: Vec<BusTypeData>,
    voltage_maps: Vec<(String, f64)>,
    wire_loads: Vec<WireLoadData>,
    wire_load_selections: Vec<WireLoadSelectionData>,
    wire_load_tables: Vec<WireLoadTableData>,
    input_voltages: Vec<VoltageGroupData>,
    output_voltages: Vec<VoltageGroupData>,
    power_supply: Option<PowerSupplyData>,
    /// Path the document was parsed from (None for synthetic documents).
    source_path: Option<String>,
    digest: String,
    /// Byte length of the source, used to detect a changed file before writing.
    source_len: usize,
    /// FNV-1a hash of the source bytes.
    source_hash: Option<u64>,
    /// Byte span of every parsed cell group: (name, start, end).
    cell_spans: Vec<(String, usize, usize)>,
    /// Pending attribute edits, shared with the `Cell`/`Pin` handles handed out
    /// by `Document::cell` / `Cell::pin` so that mutations survive the copy.
    edits: Arc<Mutex<PendingEdits>>,
}

#[pyclass(from_py_object)]
#[derive(Clone)]
struct Cell {
    data: Shared<CellData>,
    #[pyo3(get)]
    area: Option<f64>,
    attributes: Vec<(String, String)>,
    edits: Option<Arc<Mutex<PendingEdits>>>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct Pin {
    data: Shared<PinData>,
    #[pyo3(get)]
    direction: Option<String>,
    #[pyo3(get)]
    function: Option<String>,
    #[pyo3(get)]
    three_state: Option<String>,
    #[pyo3(get)]
    power_down_function: Option<String>,
    attributes: Vec<(String, String)>,
    edits: Option<Arc<Mutex<PendingEdits>>>,
    cell_name: Option<String>,
    container: Option<(ContainerKind, String)>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct InternalPower {
    data: Shared<InternalPowerData>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct Bus {
    data: Shared<BusData>,
    #[pyo3(get)]
    direction: Option<String>,
    #[pyo3(get)]
    function: Option<String>,
    #[pyo3(get)]
    three_state: Option<String>,
    #[pyo3(get)]
    power_down_function: Option<String>,
    #[pyo3(get)]
    bus_type: Option<String>,
    attributes: Vec<(String, String)>,
    edits: Option<Arc<Mutex<PendingEdits>>>,
    cell_name: Option<String>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct Bundle {
    data: Shared<BundleData>,
    #[pyo3(get)]
    direction: Option<String>,
    #[pyo3(get)]
    function: Option<String>,
    #[pyo3(get)]
    three_state: Option<String>,
    #[pyo3(get)]
    power_down_function: Option<String>,
    #[pyo3(get)]
    members: Vec<String>,
    attributes: Vec<(String, String)>,
    edits: Option<Arc<Mutex<PendingEdits>>>,
    cell_name: Option<String>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct BusType {
    data: BusTypeData,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct TimingArc {
    data: Shared<TimingArcData>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct CcsnStage {
    data: Shared<CcsnStageData>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct TimingTable {
    data: Shared<TimingTableData>,
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct PgPin {
    #[pyo3(get)]
    name: String,
    attributes: Vec<(String, String)>,
}
impl From<PgPinData> for PgPin {
    fn from(value: PgPinData) -> Self {
        Self {
            name: value.name,
            attributes: value.attributes,
        }
    }
}
#[pymethods]
impl PgPin {
    /// Ordered `(name, value)` simple attributes of the pg_pin group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct LeakagePower {
    #[pyo3(get)]
    value: Option<f64>,
    #[pyo3(get)]
    when: Option<String>,
    #[pyo3(get)]
    related_pg_pin: Option<String>,
}
impl From<LeakagePowerData> for LeakagePower {
    fn from(value: LeakagePowerData) -> Self {
        Self {
            value: value.value,
            when: value.when,
            related_pg_pin: value.related_pg_pin,
        }
    }
}
#[pymethods]
impl LeakagePower {
    /// The `when` condition as a parsed `BooleanExpression` (None if absent).
    fn when_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.when)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct Ff {
    #[pyo3(get)]
    variable1: Option<String>,
    #[pyo3(get)]
    variable2: Option<String>,
    #[pyo3(get)]
    bank_width: Option<usize>,
    #[pyo3(get)]
    next_state: Option<String>,
    #[pyo3(get)]
    clocked_on: Option<String>,
    #[pyo3(get)]
    clocked_on_also: Option<String>,
    #[pyo3(get)]
    clear: Option<String>,
    #[pyo3(get)]
    preset: Option<String>,
    #[pyo3(get)]
    clear_preset_var1: Option<String>,
    #[pyo3(get)]
    clear_preset_var2: Option<String>,
    #[pyo3(get)]
    power_down_function: Option<String>,
    attributes: Vec<(String, String)>,
}
impl From<FfData> for Ff {
    fn from(value: FfData) -> Self {
        Self {
            variable1: value.variable1,
            variable2: value.variable2,
            bank_width: value.bank_width,
            next_state: value.next_state,
            clocked_on: value.clocked_on,
            clocked_on_also: value.clocked_on_also,
            clear: value.clear,
            preset: value.preset,
            clear_preset_var1: value.clear_preset_var1,
            clear_preset_var2: value.clear_preset_var2,
            power_down_function: value.power_down_function,
            attributes: value.attributes,
        }
    }
}
#[pymethods]
impl Ff {
    fn next_state_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.next_state)
    }
    fn clocked_on_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.clocked_on)
    }
    fn clocked_on_also_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.clocked_on_also)
    }
    fn clear_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.clear)
    }
    fn preset_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.preset)
    }
    fn power_down_function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.power_down_function)
    }
    /// Ordered `(name, value)` attributes of the ff group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of an ff attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct Latch {
    #[pyo3(get)]
    variable1: Option<String>,
    #[pyo3(get)]
    variable2: Option<String>,
    #[pyo3(get)]
    bank_width: Option<usize>,
    #[pyo3(get)]
    enable: Option<String>,
    #[pyo3(get)]
    enable_also: Option<String>,
    #[pyo3(get)]
    data_in: Option<String>,
    #[pyo3(get)]
    clear: Option<String>,
    #[pyo3(get)]
    preset: Option<String>,
    #[pyo3(get)]
    clear_preset_var1: Option<String>,
    #[pyo3(get)]
    clear_preset_var2: Option<String>,
    #[pyo3(get)]
    power_down_function: Option<String>,
    attributes: Vec<(String, String)>,
}
impl From<LatchData> for Latch {
    fn from(value: LatchData) -> Self {
        Self {
            variable1: value.variable1,
            variable2: value.variable2,
            bank_width: value.bank_width,
            enable: value.enable,
            enable_also: value.enable_also,
            data_in: value.data_in,
            clear: value.clear,
            preset: value.preset,
            clear_preset_var1: value.clear_preset_var1,
            clear_preset_var2: value.clear_preset_var2,
            power_down_function: value.power_down_function,
            attributes: value.attributes,
        }
    }
}
#[pymethods]
impl Latch {
    fn enable_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.enable)
    }
    fn data_in_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.data_in)
    }
    fn clear_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.clear)
    }
    fn preset_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.preset)
    }
    fn enable_also_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.enable_also)
    }
    fn power_down_function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.power_down_function)
    }
    /// Ordered `(name, value)` attributes of the latch group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of a latch attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct Memory {
    data: MemoryData,
}
impl From<MemoryData> for Memory {
    fn from(data: MemoryData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl Memory {
    /// The `type` attribute (e.g. `ram`), if declared.
    #[getter]
    fn memory_type(&self) -> Option<String> {
        self.data.memory_type().map(str::to_string)
    }
    /// The `address_width` attribute, if declared.
    #[getter]
    fn address_width(&self) -> Option<usize> {
        self.data.address_width()
    }
    /// The `word_width` attribute, if declared.
    #[getter]
    fn word_width(&self) -> Option<usize> {
        self.data.word_width()
    }
    /// Ordered `(name, value)` attributes of the memory group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    /// Value of a memory attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct MemoryPort {
    data: MemoryPortData,
}
impl From<MemoryPortData> for MemoryPort {
    fn from(data: MemoryPortData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl MemoryPort {
    /// The `address` expression, if declared.
    #[getter]
    fn address(&self) -> Option<String> {
        self.data.address().map(str::to_string)
    }
    /// The `clocked_on` expression, if declared.
    #[getter]
    fn clocked_on(&self) -> Option<String> {
        self.data.clocked_on().map(str::to_string)
    }
    /// The `enable` expression, if declared.
    #[getter]
    fn enable(&self) -> Option<String> {
        self.data.enable().map(str::to_string)
    }
    /// Ordered `(name, value)` attributes of the port group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    /// Value of a port attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct StateTable {
    data: StateTableData,
}
impl From<StateTableData> for StateTable {
    fn from(data: StateTableData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl StateTable {
    #[getter]
    fn input_nodes(&self) -> Vec<String> {
        self.data.input_nodes.clone()
    }
    #[getter]
    fn internal_nodes(&self) -> Vec<String> {
        self.data.internal_nodes.clone()
    }
    #[getter]
    fn table(&self) -> Option<String> {
        self.data.table.clone()
    }
    /// Parsed rows: `(inputs, current_state, next_state)` token lists.
    #[getter]
    fn rows(&self) -> Vec<(Vec<String>, Vec<String>, Vec<String>)> {
        self.data.rows.clone()
    }
    /// Ordered `(name, value)` attributes of the statetable group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    /// Value of a statetable attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct ModeValue {
    data: ModeValueData,
}
impl From<ModeValueData> for ModeValue {
    fn from(data: ModeValueData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl ModeValue {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }
    #[getter]
    fn when(&self) -> Option<String> {
        self.data.when.clone()
    }
    #[getter]
    fn sdf_cond(&self) -> Option<String> {
        self.data.sdf_cond.clone()
    }
    /// The `when` condition as a parsed `BooleanExpression` (None if absent).
    fn when_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.data.when)
    }
    /// Ordered `(name, value)` attributes of the mode value.
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    /// Value of a mode-value attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct ModeDefinition {
    data: ModeDefinitionData,
}
impl From<ModeDefinitionData> for ModeDefinition {
    fn from(data: ModeDefinitionData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl ModeDefinition {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }
    fn values(&self) -> Vec<ModeValue> {
        self.data
            .values
            .iter()
            .cloned()
            .map(ModeValue::from)
            .collect()
    }
    fn value(&self, name: &str) -> PyResult<ModeValue> {
        self.data
            .values
            .iter()
            .find(|value| value.name == name)
            .cloned()
            .map(ModeValue::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown mode value {name:?}")))
    }
    /// Ordered `(name, value)` attributes of the mode definition.
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    /// Value of a mode-definition attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct TestCell {
    data: Shared<TestCellData>,
}
impl From<Shared<TestCellData>> for TestCell {
    fn from(data: Shared<TestCellData>) -> Self {
        Self { data }
    }
}
impl Deref for TestCell {
    type Target = TestCellData;
    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
#[pymethods]
impl TestCell {
    fn pins(&self) -> Vec<String> {
        self.pins.iter().map(|pin| pin.name.clone()).collect()
    }
    fn pin(&self, name: &str) -> PyResult<Pin> {
        pin_index_for_name(&self.data.pins, name)
            .map(|index| self.data.child(|data| &data.pins, index))
            .map(Pin::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown test-cell pin {name:?}")))
    }
    fn buses(&self) -> Vec<String> {
        self.buses.iter().map(|bus| bus.name.clone()).collect()
    }
    fn bus(&self, name: &str) -> PyResult<Bus> {
        self.buses
            .iter()
            .position(|bus| bus.name == name)
            .map(|index| self.data.child(|data| &data.buses, index))
            .map(Bus::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown test-cell bus {name:?}")))
    }
    fn bundles(&self) -> Vec<String> {
        self.bundles
            .iter()
            .map(|bundle| bundle.name.clone())
            .collect()
    }
    fn bundle(&self, name: &str) -> PyResult<Bundle> {
        self.bundles
            .iter()
            .position(|bundle| bundle.name == name)
            .map(|index| self.data.child(|data| &data.bundles, index))
            .map(Bundle::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown test-cell bundle {name:?}")))
    }
    fn ffs(&self) -> Vec<Ff> {
        self.ffs.iter().cloned().map(Ff::from).collect()
    }
    fn ff(&self) -> Option<Ff> {
        self.ffs.first().cloned().map(Ff::from)
    }
    fn latches(&self) -> Vec<Latch> {
        self.latches.iter().cloned().map(Latch::from).collect()
    }
    fn latch(&self) -> Option<Latch> {
        self.latches.first().cloned().map(Latch::from)
    }
    fn statetable(&self) -> Option<StateTable> {
        self.statetable.clone().map(StateTable::from)
    }
    /// Ordered `(name, value)` attributes of the test_cell group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }
    /// Value of a test_cell attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct WireLoad {
    data: WireLoadData,
}
impl From<WireLoadData> for WireLoad {
    fn from(data: WireLoadData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl WireLoad {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }
    #[getter]
    fn resistance(&self) -> Option<f64> {
        self.data.resistance
    }
    #[getter]
    fn capacitance(&self) -> Option<f64> {
        self.data.capacitance
    }
    #[getter]
    fn area(&self) -> Option<f64> {
        self.data.area
    }
    #[getter]
    fn slope(&self) -> Option<f64> {
        self.data.slope
    }
    #[getter]
    fn fanout_lengths(&self) -> Vec<(f64, f64)> {
        self.data.fanout_lengths.clone()
    }
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct WireLoadSelection {
    data: WireLoadSelectionData,
}
impl From<WireLoadSelectionData> for WireLoadSelection {
    fn from(data: WireLoadSelectionData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl WireLoadSelection {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }
    #[getter]
    fn areas(&self) -> Vec<(f64, f64, String)> {
        self.data.areas.clone()
    }
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct WireLoadTable {
    data: WireLoadTableData,
}
impl From<WireLoadTableData> for WireLoadTable {
    fn from(data: WireLoadTableData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl WireLoadTable {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct VoltageGroup {
    data: VoltageGroupData,
}
impl From<VoltageGroupData> for VoltageGroup {
    fn from(data: VoltageGroupData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl VoltageGroup {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
    #[getter]
    fn vil(&self) -> Option<f64> {
        self.get("vil").as_deref().and_then(parse_first_number)
    }
    #[getter]
    fn vih(&self) -> Option<f64> {
        self.get("vih").as_deref().and_then(parse_first_number)
    }
    #[getter]
    fn vimin(&self) -> Option<f64> {
        self.get("vimin").as_deref().and_then(parse_first_number)
    }
    #[getter]
    fn vimax(&self) -> Option<f64> {
        self.get("vimax").as_deref().and_then(parse_first_number)
    }
    #[getter]
    fn vol(&self) -> Option<f64> {
        self.get("vol").as_deref().and_then(parse_first_number)
    }
    #[getter]
    fn voh(&self) -> Option<f64> {
        self.get("voh").as_deref().and_then(parse_first_number)
    }
    #[getter]
    fn vomin(&self) -> Option<f64> {
        self.get("vomin").as_deref().and_then(parse_first_number)
    }
    #[getter]
    fn vomax(&self) -> Option<f64> {
        self.get("vomax").as_deref().and_then(parse_first_number)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct PowerSupply {
    data: PowerSupplyData,
}
impl From<PowerSupplyData> for PowerSupply {
    fn from(data: PowerSupplyData) -> Self {
        Self { data }
    }
}
#[pymethods]
impl PowerSupply {
    #[getter]
    fn default_power_rail(&self) -> Option<String> {
        self.data.default_power_rail.clone()
    }
    #[getter]
    fn power_rails(&self) -> Vec<(String, f64)> {
        self.data.power_rails.clone()
    }
    fn attributes(&self) -> Vec<(String, String)> {
        self.data.attributes.clone()
    }
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.data.attributes, key)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct Electromigration {
    data: Shared<ElectromigrationData>,
}
impl From<Shared<ElectromigrationData>> for Electromigration {
    fn from(data: Shared<ElectromigrationData>) -> Self {
        Self { data }
    }
}
impl Deref for Electromigration {
    type Target = ElectromigrationData;
    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
#[pymethods]
impl Electromigration {
    #[getter]
    fn related_pin(&self) -> Option<String> {
        self.data.related_pin.clone()
    }
    #[getter]
    fn related_bus_pins(&self) -> Option<String> {
        self.data.related_bus_pins.clone()
    }
    #[getter]
    fn when(&self) -> Option<String> {
        self.data.when.clone()
    }
    /// The `when` condition as a parsed `BooleanExpression` (None if absent).
    fn when_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.data.when)
    }
    /// Ordered `(name, value)` electromigration attributes.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }
    /// Value of an electromigration attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }
    fn tables(&self) -> Vec<String> {
        self.tables
            .iter()
            .map(|table| table.table_name().to_owned())
            .collect()
    }
    fn table(&self, name: &str) -> PyResult<TimingTable> {
        self.tables
            .iter()
            .position(|table| table.table_name() == name)
            .map(|index| self.data.child(|data| &data.tables, index))
            .map(TimingTable::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown electromigration table {name:?}")))
    }
}
impl From<Shared<CellData>> for Cell {
    fn from(data: Shared<CellData>) -> Self {
        Self {
            area: data.area,
            attributes: data.attributes.clone(),
            data,
            edits: None,
        }
    }
}

impl Deref for Cell {
    type Target = CellData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
impl From<Shared<PinData>> for Pin {
    fn from(data: Shared<PinData>) -> Self {
        Self {
            direction: data.direction.clone(),
            function: data.function.clone(),
            three_state: data.three_state.clone(),
            power_down_function: data.power_down_function.clone(),
            attributes: data.attributes.clone(),
            data,
            edits: None,
            cell_name: None,
            container: None,
        }
    }
}

impl Deref for Pin {
    type Target = PinData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
impl From<Shared<InternalPowerData>> for InternalPower {
    fn from(data: Shared<InternalPowerData>) -> Self {
        Self { data }
    }
}

impl Deref for InternalPower {
    type Target = InternalPowerData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
impl From<Shared<BusData>> for Bus {
    fn from(data: Shared<BusData>) -> Self {
        Self {
            direction: data.direction.clone(),
            function: data.function.clone(),
            three_state: data.three_state.clone(),
            power_down_function: data.power_down_function.clone(),
            bus_type: data.bus_type.clone(),
            attributes: data.attributes.clone(),
            data,
            edits: None,
            cell_name: None,
        }
    }
}

impl Deref for Bus {
    type Target = BusData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
impl From<Shared<BundleData>> for Bundle {
    fn from(data: Shared<BundleData>) -> Self {
        Self {
            direction: data.direction.clone(),
            function: data.function.clone(),
            three_state: data.three_state.clone(),
            power_down_function: data.power_down_function.clone(),
            members: data.members.clone(),
            attributes: data.attributes.clone(),
            data,
            edits: None,
            cell_name: None,
        }
    }
}

impl Deref for Bundle {
    type Target = BundleData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
impl From<BusTypeData> for BusType {
    fn from(value: BusTypeData) -> Self {
        Self { data: value }
    }
}
impl From<Shared<TimingArcData>> for TimingArc {
    fn from(data: Shared<TimingArcData>) -> Self {
        Self { data }
    }
}

impl Deref for TimingArc {
    type Target = TimingArcData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
impl From<Shared<CcsnStageData>> for CcsnStage {
    fn from(data: Shared<CcsnStageData>) -> Self {
        Self { data }
    }
}

impl Deref for CcsnStage {
    type Target = CcsnStageData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
impl From<Shared<TimingTableData>> for TimingTable {
    fn from(data: Shared<TimingTableData>) -> Self {
        Self { data }
    }
}

impl Deref for TimingTable {
    type Target = TimingTableData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
#[pymethods]
impl Document {
    #[getter]
    fn digest(&self) -> &str {
        &self.digest
    }

    fn cells(&self) -> Vec<String> {
        self.cells.iter().map(|cell| cell.name.clone()).collect()
    }

    fn bus_types(&self) -> Vec<String> {
        self.bus_types
            .iter()
            .map(|bus_type| bus_type.name.clone())
            .collect()
    }

    fn bus_type(&self, name: &str) -> PyResult<BusType> {
        self.bus_types
            .iter()
            .find(|bus_type| bus_type.name == name)
            .cloned()
            .map(BusType::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown bus type {name:?}")))
    }

    fn voltage_maps(&self) -> Vec<(String, f64)> {
        self.voltage_maps.clone()
    }
    fn voltage_map(&self, name: &str) -> Option<f64> {
        self.voltage_maps
            .iter()
            .find(|(rail, _)| rail == name)
            .map(|(_, voltage)| *voltage)
    }
    fn wire_loads(&self) -> Vec<String> {
        self.wire_loads.iter().map(|g| g.name.clone()).collect()
    }
    fn wire_load(&self, name: &str) -> PyResult<WireLoad> {
        self.wire_loads
            .iter()
            .find(|g| g.name == name)
            .cloned()
            .map(WireLoad::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown wire load {name:?}")))
    }
    fn wire_load_selections(&self) -> Vec<String> {
        self.wire_load_selections
            .iter()
            .map(|g| g.name.clone())
            .collect()
    }
    fn wire_load_selection(&self, name: &str) -> PyResult<WireLoadSelection> {
        self.wire_load_selections
            .iter()
            .find(|g| g.name == name)
            .cloned()
            .map(WireLoadSelection::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown wire load selection {name:?}")))
    }
    fn wire_load_tables(&self) -> Vec<String> {
        self.wire_load_tables
            .iter()
            .map(|g| g.name.clone())
            .collect()
    }
    fn wire_load_table(&self, name: &str) -> PyResult<WireLoadTable> {
        self.wire_load_tables
            .iter()
            .find(|g| g.name == name)
            .cloned()
            .map(WireLoadTable::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown wire load table {name:?}")))
    }
    fn input_voltages(&self) -> Vec<String> {
        self.input_voltages.iter().map(|g| g.name.clone()).collect()
    }
    fn input_voltage(&self, name: &str) -> PyResult<VoltageGroup> {
        self.input_voltages
            .iter()
            .find(|g| g.name == name)
            .cloned()
            .map(VoltageGroup::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown input voltage {name:?}")))
    }
    fn output_voltages(&self) -> Vec<String> {
        self.output_voltages
            .iter()
            .map(|g| g.name.clone())
            .collect()
    }
    fn output_voltage(&self, name: &str) -> PyResult<VoltageGroup> {
        self.output_voltages
            .iter()
            .find(|g| g.name == name)
            .cloned()
            .map(VoltageGroup::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown output voltage {name:?}")))
    }
    fn power_supply(&self) -> Option<PowerSupply> {
        self.power_supply.clone().map(PowerSupply::from)
    }
    /// `(operating_condition, cell name)` for every scaled cell.
    fn scaled_cells(&self) -> Vec<(String, String)> {
        self.scaled_cells
            .iter()
            .map(|(condition, cell)| (condition.clone(), cell.name.clone()))
            .collect()
    }
    /// The scaled cell `name` under operating condition `operating_condition`.
    fn scaled_cell(&self, name: &str, operating_condition: &str) -> PyResult<Cell> {
        self.scaled_cells
            .iter()
            .find(|(condition, cell)| condition == operating_condition && cell.name == name)
            .map(|(_, cell)| Cell::from(cell.clone()))
            .ok_or_else(|| {
                PyKeyError::new_err(format!(
                    "unknown scaled cell {name:?} under {operating_condition:?}"
                ))
            })
    }

    /// The `bus_naming_style` format string (e.g. `"%s[%d]"`), defaulting to
    /// `"%s[%d]"` when the library declares none.
    #[getter]
    fn bus_naming_style(&self) -> String {
        self.get("bus_naming_style")
            .filter(|style| !style.is_empty())
            .unwrap_or_else(|| "%s[%d]".to_string())
    }

    fn cell(&self, name: &str) -> PyResult<Cell> {
        self.first_cell
            .get(name)
            .map(|&index| self.cells[index].clone())
            .map(|data| {
                let mut cell = Cell::from(data);
                cell.edits = Some(self.edits.clone());
                cell.apply_edits();
                cell
            })
            .ok_or_else(|| PyKeyError::new_err(format!("unknown cell {name:?}")))
    }

    #[pyo3(signature = (cell=None, pin=None, related_pin=None, timing_type=None, when=None, table=None))]
    fn timing_tables<'py>(
        &self,
        py: Python<'py>,
        cell: Option<&str>,
        pin: Option<&str>,
        related_pin: Option<&str>,
        timing_type: Option<&str>,
        when: Option<&str>,
        table: Option<&str>,
    ) -> PyResult<Bound<'py, PyList>> {
        let filters = TableFilters {
            cell,
            pin,
            related_pin,
            category: timing_type,
            when,
            table,
        };
        let rows = PyList::empty(py);
        self.visit_tables(false, filters, |table| {
            table.append_dicts(py, &rows, "timing_type")
        })?;
        Ok(rows)
    }

    #[pyo3(signature = (cell=None, pin=None, related_pin=None, timing_type=None, when=None, table=None))]
    fn _timing_ipc<'py>(
        &self,
        py: Python<'py>,
        cell: Option<&str>,
        pin: Option<&str>,
        related_pin: Option<&str>,
        timing_type: Option<&str>,
        when: Option<&str>,
        table: Option<&str>,
    ) -> PyResult<Option<(Bound<'py, PyBytes>, u16)>> {
        let filters = TableFilters {
            cell,
            pin,
            related_pin,
            category: timing_type,
            when,
            table,
        };
        table_ipc(py, "timing_type", |emit| {
            self.visit_tables(false, filters, emit)
        })
    }

    /// SI scale (joules) for `internal_power` energy values: voltage * current *
    /// time unit. ASAP7 (1V, 1mA, 1ps) -> 1e-15 = femtojoules.
    fn energy_unit_joules(&self) -> Option<f64> {
        Some(
            unit_scale(self.voltage_unit.as_deref()?)?
                * unit_scale(self.current_unit.as_deref()?)?
                * unit_scale(self.time_unit.as_deref()?)?,
        )
    }

    /// Lookup-table templates: name -> [variable_1, variable_2, variable_3].
    /// Used to label table axes with their physical quantity.
    fn templates<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let map = PyDict::new(py);
        for (name, vars) in &self.templates {
            let list = PyList::empty(py);
            for v in vars {
                list.append(v.as_deref())?;
            }
            map.set_item(name, list)?;
        }
        Ok(map)
    }

    /// Ordered `(name, value)` library-group simple/complex attributes.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of a library-level simple/complex attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// `operating_conditions` groups: (name, attributes).
    fn operating_conditions(&self) -> Vec<(String, Vec<(String, String)>)> {
        self.operating_conditions.clone()
    }

    /// The attributes of one `operating_conditions` group.
    fn operating_condition(&self, name: &str) -> PyResult<Vec<(String, String)>> {
        self.operating_conditions
            .iter()
            .find(|(group, _)| group == name)
            .map(|(_, attributes)| attributes.clone())
            .ok_or_else(|| PyKeyError::new_err(format!("unknown operating condition {name:?}")))
    }

    /// The multiplier of `capacitive_load_unit (1, ff)` — the "1" in the
    /// example. Together with `capacitive_load_unit` it gives the farad
    /// scale of every capacitance value in the library.
    #[getter]
    fn capacitive_load_multiplier(&self) -> Option<f64> {
        self.capacitive_load_multiplier
    }

    /// `leakage_power_unit` (e.g. "1pW") — the unit of the leakage power
    /// values in the library.
    #[getter]
    fn leakage_power_unit(&self) -> Option<String> {
        self.leakage_power_unit.clone()
    }

    /// `default_max_transition` of the library group, in the library time unit.
    #[getter]
    fn default_max_transition(&self) -> Option<f64> {
        self.get("default_max_transition")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `default_fanout_load` of the library group (dimensionless).
    #[getter]
    fn default_fanout_load(&self) -> Option<f64> {
        self.get("default_fanout_load")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `nom_voltage` of the library, in the library voltage unit. Read from
    /// the library group when it declares one there, otherwise from the
    /// default operating condition (as `voltage`).
    #[getter]
    fn nom_voltage(&self) -> Option<f64> {
        self.get("nom_voltage")
            .or_else(|| {
                self.default_operating_condition().and_then(|attributes| {
                    attribute_value(attributes, "nom_voltage")
                        .or_else(|| attribute_value(attributes, "voltage"))
                })
            })
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `nom_temperature` of the library. Read from the library group when it
    /// declares one there, otherwise from the default operating condition (as
    /// `temperature`).
    #[getter]
    fn nom_temperature(&self) -> Option<f64> {
        self.get("nom_temperature")
            .or_else(|| {
                self.default_operating_condition().and_then(|attributes| {
                    attribute_value(attributes, "nom_temperature")
                        .or_else(|| attribute_value(attributes, "temperature"))
                })
            })
            .as_deref()
            .and_then(parse_first_number)
    }

    /// The Liberty source text of this document with every pending attribute
    /// edit applied. Unmodified regions are preserved byte for byte.
    ///
    /// Reading, hashing and lexing the source happens with the GIL released:
    /// on a multi-gigabyte library it would otherwise block every other
    /// Python thread.
    #[pyo3(name = "to_string")]
    fn liberty_to_string(&self, py: Python<'_>) -> PyResult<String> {
        py.detach(move || self.render_source_text())
            .map_err(write_error_to_py)
    }

    /// Write the document (with pending edits applied) to `path`. A path ending
    /// in `.gz` is written gzip-compressed.
    fn write(&self, py: Python<'_>, path: &str) -> PyResult<()> {
        let path = path.to_string();
        py.detach(move || self.write_to_path(&path))
            .map_err(write_error_to_py)
    }

    /// `normalized_driver_waveform` tables (index_1 = slew, index_2 = normalized
    /// voltage, values = time). `name` holds the driver_waveform_name.
    fn driver_waveforms(&self) -> Vec<TimingTable> {
        self.driver_waveforms
            .iter()
            .cloned()
            .map(Shared::new)
            .map(TimingTable::from)
            .collect()
    }

    #[pyo3(signature = (cell=None, pin=None, related_pin=None, related_pg_pin=None, when=None, table=None))]
    fn internal_power_tables<'py>(
        &self,
        py: Python<'py>,
        cell: Option<&str>,
        pin: Option<&str>,
        related_pin: Option<&str>,
        related_pg_pin: Option<&str>,
        when: Option<&str>,
        table: Option<&str>,
    ) -> PyResult<Bound<'py, PyList>> {
        let filters = TableFilters {
            cell,
            pin,
            related_pin,
            category: related_pg_pin,
            when,
            table,
        };
        let rows = PyList::empty(py);
        self.visit_tables(true, filters, |table| {
            table.append_dicts(py, &rows, "related_pg_pin")
        })?;
        Ok(rows)
    }

    #[pyo3(signature = (cell=None, pin=None, related_pin=None, related_pg_pin=None, when=None, table=None))]
    fn _power_ipc<'py>(
        &self,
        py: Python<'py>,
        cell: Option<&str>,
        pin: Option<&str>,
        related_pin: Option<&str>,
        related_pg_pin: Option<&str>,
        when: Option<&str>,
        table: Option<&str>,
    ) -> PyResult<Option<(Bound<'py, PyBytes>, u16)>> {
        let filters = TableFilters {
            cell,
            pin,
            related_pin,
            category: related_pg_pin,
            when,
            table,
        };
        table_ipc(py, "related_pg_pin", |emit| {
            self.visit_tables(true, filters, emit)
        })
    }
}

#[pymethods]
impl Cell {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }

    fn pins(&self) -> Vec<String> {
        self.pins.iter().map(|pin| pin.name.clone()).collect()
    }

    fn pin(&self, name: &str) -> PyResult<Pin> {
        self.pins
            .iter()
            .position(|pin| pin.name == name)
            .map(|index| self.data.child(|data| &data.pins, index))
            .map(|data| {
                let mut pin = Pin::from(data);
                pin.edits = self.edits.clone();
                pin.cell_name = Some(self.name.clone());
                pin.apply_edits();
                pin
            })
            .ok_or_else(|| PyKeyError::new_err(format!("unknown pin {name:?}")))
    }

    fn buses(&self) -> Vec<String> {
        self.buses.iter().map(|bus| bus.name.clone()).collect()
    }

    fn bus(&self, name: &str) -> PyResult<Bus> {
        self.buses
            .iter()
            .position(|bus| bus.name == name)
            .map(|index| self.data.child(|data| &data.buses, index))
            .map(|data| {
                let mut bus = Bus::from(data);
                bus.edits = self.edits.clone();
                bus.cell_name = Some(self.name.clone());
                bus.apply_edits();
                bus
            })
            .ok_or_else(|| PyKeyError::new_err(format!("unknown bus {name:?}")))
    }

    /// Names of this cell's own `type` bus definitions, in file order.
    fn bus_types(&self) -> Vec<String> {
        self.data
            .bus_types
            .iter()
            .map(|bus_type| bus_type.name.clone())
            .collect()
    }

    /// This cell's `type` bus definition named `name`. Raises `KeyError` if
    /// the cell declares none by that name (library-level types are on the
    /// document).
    fn bus_type(&self, name: &str) -> PyResult<BusType> {
        self.data
            .bus_types
            .iter()
            .find(|bus_type| bus_type.name == name)
            .cloned()
            .map(BusType::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown bus type {name:?}")))
    }

    fn bundles(&self) -> Vec<String> {
        self.bundles
            .iter()
            .map(|bundle| bundle.name.clone())
            .collect()
    }

    fn bundle(&self, name: &str) -> PyResult<Bundle> {
        self.bundles
            .iter()
            .position(|bundle| bundle.name == name)
            .map(|index| self.data.child(|data| &data.bundles, index))
            .map(|data| {
                let mut bundle = Bundle::from(data);
                bundle.edits = self.edits.clone();
                bundle.cell_name = Some(self.name.clone());
                bundle.apply_edits();
                bundle
            })
            .ok_or_else(|| PyKeyError::new_err(format!("unknown bundle {name:?}")))
    }

    /// Ordered `(name, value)` simple/complex attributes of the cell group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of a cell attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// Set (or add) a cell attribute. The change is recorded on the owning
    /// document and applied by `Document.write` / `Document.to_string`.
    fn set_attribute(&mut self, key: &str, value: &Bound<'_, PyAny>) -> PyResult<()> {
        let text = attribute_value_text(value)?;
        self.set_attribute_text(key, &text)
    }

    /// Set the cell `area` (the physical cell area, in library area units).
    fn set_area(&mut self, value: f64) -> PyResult<()> {
        self.set_attribute_text("area", &format!("{value}"))
    }

    /// `cell_leakage_power` in the library's power unit — the one declared by
    /// `leakage_power_unit`, or voltage × current when the library does not
    /// declare one.
    #[getter]
    fn cell_leakage_power(&self) -> Option<f64> {
        self.get("cell_leakage_power")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `cell_leakage_power` in watts.
    #[getter]
    fn cell_leakage_power_watts(&self) -> Option<f64> {
        let value = self.cell_leakage_power()?;
        Some(value * self.units.power?)
    }

    /// `cell_footprint` (the cell's footprint name), if the library declares one.
    #[getter]
    fn cell_footprint(&self) -> Option<String> {
        self.get("cell_footprint")
    }

    /// `dont_touch` (as written in the file, e.g. "true" / "false").
    #[getter]
    fn dont_touch(&self) -> Option<String> {
        self.get("dont_touch")
    }

    /// `dont_use` (as written in the file, e.g. "true" / "false").
    #[getter]
    fn dont_use(&self) -> Option<String> {
        self.get("dont_use")
    }

    /// CCS power (`dynamic_current`) groups.
    fn dynamic_currents(&self) -> Vec<DynamicCurrent> {
        self.data
            .children(|data| &data.dynamic_currents)
            .map(DynamicCurrent::from)
            .collect()
    }

    /// The flip-flop (`ff` / `ff_bank`) group, if the cell is sequential.
    fn ff(&self) -> Option<Ff> {
        self.ff.clone().map(Ff::from)
    }

    /// The latch (`latch` / `latch_bank`) group, if present.
    fn latch(&self) -> Option<Latch> {
        self.latch.clone().map(Latch::from)
    }

    /// Every `ff`/`ff_bank` group of the cell, in file order.
    fn ffs(&self) -> Vec<Ff> {
        self.data.ffs.iter().cloned().map(Ff::from).collect()
    }

    /// Every `latch`/`latch_bank` group of the cell, in file order.
    fn latches(&self) -> Vec<Latch> {
        self.data.latches.iter().cloned().map(Latch::from).collect()
    }

    /// The cell's SRAM/register-file `memory` group, if any.
    fn memory(&self) -> Option<Memory> {
        self.memory.clone().map(Memory::from)
    }

    /// The cell's `statetable` group, if any.
    fn statetable(&self) -> Option<StateTable> {
        self.statetable.clone().map(StateTable::from)
    }

    /// The cell's `test_cell` group, if any.
    fn test_cell(&self) -> Option<TestCell> {
        self.test_cell
            .clone()
            .map(|data| TestCell::from(Shared::new(data)))
    }

    /// The cell's `mode_definition` groups, in file order.
    fn mode_definitions(&self) -> Vec<ModeDefinition> {
        self.data
            .mode_definitions
            .iter()
            .cloned()
            .map(ModeDefinition::from)
            .collect()
    }

    /// The cell's `mode_definition` named `name`.
    fn mode_definition(&self, name: &str) -> PyResult<ModeDefinition> {
        self.data
            .mode_definitions
            .iter()
            .find(|definition| definition.name == name)
            .cloned()
            .map(ModeDefinition::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown mode definition {name:?}")))
    }

    /// `leakage_power` groups (state-dependent / default static leakage).
    fn leakage_powers(&self) -> Vec<LeakagePower> {
        self.leakage_powers
            .iter()
            .cloned()
            .map(LeakagePower::from)
            .collect()
    }

    /// `pg_pin` groups (power/ground rails).
    fn pg_pins(&self) -> Vec<PgPin> {
        self.pg_pins.iter().cloned().map(PgPin::from).collect()
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct DynamicCurrent {
    data: Shared<DynamicCurrentData>,
}
impl From<Shared<DynamicCurrentData>> for DynamicCurrent {
    fn from(data: Shared<DynamicCurrentData>) -> Self {
        Self { data }
    }
}

impl Deref for DynamicCurrent {
    type Target = DynamicCurrentData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
#[pymethods]
impl DynamicCurrent {
    #[getter]
    fn related_inputs(&self) -> Option<String> {
        self.data.related_inputs.clone()
    }

    #[getter]
    fn related_outputs(&self) -> Option<String> {
        self.data.related_outputs.clone()
    }

    #[getter]
    fn when(&self) -> Option<String> {
        self.data.when.clone()
    }

    fn switching_groups(&self) -> Vec<SwitchingGroup> {
        self.data
            .children(|data| &data.switching_groups)
            .map(SwitchingGroup::from)
            .collect()
    }

    /// The `when` condition as a parsed `BooleanExpression` (None if absent).
    fn when_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.when)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct SwitchingGroup {
    data: Shared<SwitchingGroupData>,
}
impl From<Shared<SwitchingGroupData>> for SwitchingGroup {
    fn from(data: Shared<SwitchingGroupData>) -> Self {
        Self { data }
    }
}

impl Deref for SwitchingGroup {
    type Target = SwitchingGroupData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
#[pymethods]
impl SwitchingGroup {
    #[getter]
    fn input_switching_condition(&self) -> Option<String> {
        self.data.input_switching_condition.clone()
    }

    #[getter]
    fn output_switching_condition(&self) -> Option<String> {
        self.data.output_switching_condition.clone()
    }

    fn pg_currents(&self) -> Vec<PgCurrent> {
        self.data
            .children(|data| &data.pg_currents)
            .map(PgCurrent::from)
            .collect()
    }

    /// `input_switching_condition` as a parsed `BooleanExpression` (None if absent).
    fn input_switching_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.input_switching_condition)
    }

    /// `output_switching_condition` as a parsed `BooleanExpression` (None if absent).
    fn output_switching_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.output_switching_condition)
    }
}
#[pyclass(from_py_object)]
#[derive(Clone)]
struct PgCurrent {
    data: Shared<PgCurrentData>,
}
impl From<Shared<PgCurrentData>> for PgCurrent {
    fn from(data: Shared<PgCurrentData>) -> Self {
        Self { data }
    }
}

impl Deref for PgCurrent {
    type Target = PgCurrentData;

    fn deref(&self) -> &Self::Target {
        &self.data
    }
}
#[pymethods]
impl PgCurrent {
    #[getter]
    fn pg_pin(&self) -> Option<String> {
        self.data.pg_pin.clone()
    }

    /// One `TimingTable` per (slew, cap) — a current-vs-time wave.
    fn vectors(&self) -> Vec<TimingTable> {
        self.data
            .children(|data| &data.vectors)
            .map(TimingTable::from)
            .collect()
    }
}
#[pymethods]
impl Pin {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }

    #[pyo3(signature = (related_pin=None, timing_type=None, when=None))]
    fn timing_arcs(
        &self,
        related_pin: Option<&str>,
        timing_type: Option<&str>,
        when: Option<&str>,
    ) -> PyResult<Vec<TimingArc>> {
        filter_timing_arcs(
            &self.data,
            |data| &data.timing_arcs,
            related_pin,
            timing_type,
            when,
        )
    }

    #[pyo3(signature = (related_pin=None, related_pg_pin=None, when=None))]
    fn internal_power(
        &self,
        related_pin: Option<&str>,
        related_pg_pin: Option<&str>,
        when: Option<&str>,
    ) -> PyResult<Vec<InternalPower>> {
        let when_filter = WhenFilter::new(when).map_err(PyValueError::new_err)?;
        Ok(self
            .internal_powers
            .iter()
            .enumerate()
            .filter(|(_, group)| {
                matches_opt_opt(related_pin, group.related_pin.as_deref())
                    && matches_opt_opt(related_pg_pin, group.related_pg_pin.as_deref())
                    && when_filter.matches(group.when.as_deref())
            })
            .map(|(index, _)| self.data.child(|data| &data.internal_powers, index))
            .map(InternalPower::from)
            .collect())
    }

    /// CCSN stages declared directly on this pin, in file order.
    fn ccsn_stages(&self) -> Vec<CcsnStage> {
        self.data
            .children(|data| &data.ccsn_stages)
            .map(CcsnStage::from)
            .collect()
    }

    /// Tables nested in a pin-level `receiver_capacitance () { ... }` group.
    fn receiver_capacitances(&self) -> Vec<TimingTable> {
        self.data
            .children(|data| &data.receiver_capacitances)
            .map(TimingTable::from)
            .collect()
    }

    /// The pin's `memory_read` port group, if any.
    fn memory_read(&self) -> Option<MemoryPort> {
        self.memory_read.clone().map(MemoryPort::from)
    }

    /// The pin's `memory_write` port group, if any.
    fn memory_write(&self) -> Option<MemoryPort> {
        self.memory_write.clone().map(MemoryPort::from)
    }

    /// `electromigration` groups declared on this pin.
    fn electromigrations(&self) -> Vec<Electromigration> {
        self.data
            .children(|data| &data.electromigrations)
            .map(Electromigration::from)
            .collect()
    }

    /// Ordered `(name, value)` simple/complex attributes of the pin group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of a pin attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// Set (or add) a pin attribute. The change is recorded on the owning
    /// document and applied by `Document.write` / `Document.to_string`.
    fn set_attribute(&mut self, key: &str, value: &Bound<'_, PyAny>) -> PyResult<()> {
        let text = attribute_value_text(value)?;
        self.set_attribute_text(key, &text)
    }

    /// `capacitance` in the library capacitive-load unit.
    #[getter]
    fn capacitance(&self) -> Option<f64> {
        self.get("capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `capacitance` in farads.
    #[getter]
    fn capacitance_farads(&self) -> Option<f64> {
        let value = self.capacitance()?;
        Some(value * self.units.capacitance?)
    }

    /// `rise_capacitance` in the library capacitive-load unit.
    #[getter]
    fn rise_capacitance(&self) -> Option<f64> {
        self.get("rise_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `rise_capacitance` in farads.
    #[getter]
    fn rise_capacitance_farads(&self) -> Option<f64> {
        let value = self.rise_capacitance()?;
        Some(value * self.units.capacitance?)
    }

    /// `fall_capacitance` in the library capacitive-load unit.
    #[getter]
    fn fall_capacitance(&self) -> Option<f64> {
        self.get("fall_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `fall_capacitance` in farads.
    #[getter]
    fn fall_capacitance_farads(&self) -> Option<f64> {
        let value = self.fall_capacitance()?;
        Some(value * self.units.capacitance?)
    }

    /// `max_capacitance` in the library capacitive-load unit.
    #[getter]
    fn max_capacitance(&self) -> Option<f64> {
        self.get("max_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `max_capacitance` in farads.
    #[getter]
    fn max_capacitance_farads(&self) -> Option<f64> {
        let value = self.max_capacitance()?;
        Some(value * self.units.capacitance?)
    }

    /// `min_capacitance` in the library capacitive-load unit.
    #[getter]
    fn min_capacitance(&self) -> Option<f64> {
        self.get("min_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `min_capacitance` in farads.
    #[getter]
    fn min_capacitance_farads(&self) -> Option<f64> {
        let value = self.min_capacitance()?;
        Some(value * self.units.capacitance?)
    }

    /// `max_transition` in the library time unit.
    #[getter]
    fn max_transition(&self) -> Option<f64> {
        self.get("max_transition")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `max_transition` in seconds.
    #[getter]
    fn max_transition_seconds(&self) -> Option<f64> {
        let value = self.max_transition()?;
        Some(value * self.units.time?)
    }

    /// `min_pulse_width_high` in the library time unit (the pin-attribute
    /// form of the minimum clock pulse width).
    #[getter]
    fn min_pulse_width_high(&self) -> Option<f64> {
        self.get("min_pulse_width_high")
            .or_else(|| self.get("min_capulse_width_high"))
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `min_pulse_width_high` in seconds.
    #[getter]
    fn min_pulse_width_high_seconds(&self) -> Option<f64> {
        let value = self.min_pulse_width_high()?;
        Some(value * self.units.time?)
    }

    /// `min_pulse_width_low` in the library time unit (the pin-attribute form
    /// of the minimum clock pulse width).
    #[getter]
    fn min_pulse_width_low(&self) -> Option<f64> {
        self.get("min_pulse_width_low")
            .or_else(|| self.get("min_capulse_width_low"))
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `min_pulse_width_low` in seconds.
    #[getter]
    fn min_pulse_width_low_seconds(&self) -> Option<f64> {
        let value = self.min_pulse_width_low()?;
        Some(value * self.units.time?)
    }

    /// The pin `function` as a parsed `BooleanExpression` (None if absent).
    fn function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.function)
    }

    /// The `three_state` condition as a parsed `BooleanExpression` (None if absent).
    fn three_state_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.three_state)
    }

    /// The `power_down_function` as a parsed `BooleanExpression` (None if absent).
    fn power_down_function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.power_down_function)
    }
}
#[pymethods]
impl InternalPower {
    #[getter]
    fn related_pin(&self) -> Option<String> {
        self.data.related_pin.clone()
    }

    #[getter]
    fn related_pg_pin(&self) -> Option<String> {
        self.data.related_pg_pin.clone()
    }

    #[getter]
    fn when(&self) -> Option<String> {
        self.data.when.clone()
    }

    fn tables(&self) -> Vec<String> {
        self.tables
            .iter()
            .map(|table| table.table_name().to_owned())
            .collect()
    }

    fn _table_shapes(&self) -> Vec<(&str, usize, bool)> {
        self.tables
            .iter()
            .map(|table| {
                let ndim = table
                    .table_axes()
                    .iter()
                    .rposition(|axis| !axis.is_empty())
                    .map_or(0, |idx| idx + 1);
                (table.table_name(), ndim, table.has_vectors())
            })
            .collect()
    }

    fn table(&self, name: &str) -> PyResult<TimingTable> {
        self.tables
            .iter()
            .position(|table| table.table_name() == name)
            .map(|index| self.data.child(|data| &data.tables, index))
            .map(TimingTable::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown power table {name:?}")))
    }

    /// Ordered `(name, value)` internal-power attributes.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of an internal-power attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// `related_bus_pins`, if declared on the group.
    #[getter]
    fn related_bus_pins(&self) -> Option<String> {
        self.get("related_bus_pins")
    }

    /// `mode`, if declared on the group.
    #[getter]
    fn mode(&self) -> Option<String> {
        self.get("mode")
    }

    /// `equal_or_opposite_output`, if declared on the group.
    #[getter]
    fn equal_or_opposite_output(&self) -> Option<String> {
        self.get("equal_or_opposite_output")
    }

    /// LVF sigma/moment tables of this power group, in source order.
    fn sigma_tables(&self) -> Vec<TimingTable> {
        self.data
            .children(|data| &data.sigma_tables)
            .map(TimingTable::from)
            .collect()
    }

    /// The power LVF table `name`, optionally narrowed by `sigma_type`.
    ///
    /// Early and late tables share a name, so without `sigma_type` a name
    /// matching more than one table raises `ValueError`; pass
    /// `sigma_type="early"` or `"late"` to select one side. A table with
    /// no declared `sigma_type` counts as `early_and_late` (the parser
    /// fills that default). Mirrors `TimingArc::sigma_table`.
    #[pyo3(signature = (name, sigma_type=None))]
    fn sigma_table(&self, name: &str, sigma_type: Option<&str>) -> PyResult<TimingTable> {
        let indices: Vec<usize> = self
            .sigma_tables
            .iter()
            .enumerate()
            .filter(|(_, table)| {
                table.table_name() == name
                    && sigma_type.is_none_or(|wanted| {
                        table
                            .table_sigma_type()
                            .is_some_and(|actual| actual.eq_ignore_ascii_case(wanted))
                    })
            })
            .map(|(index, _)| index)
            .collect();
        match indices.as_slice() {
            [] => {
                let available = self
                    .sigma_tables
                    .iter()
                    .map(|table| {
                        format!(
                            "{}:{}",
                            table.table_name(),
                            table.table_sigma_type().unwrap_or("")
                        )
                    })
                    .collect::<Vec<_>>()
                    .join(", ");
                Err(PyKeyError::new_err(format!(
                    "unknown power sigma table {name:?} (available: {available})"
                )))
            }
            [index] => Ok(TimingTable::from(
                self.data.child(|data| &data.sigma_tables, *index),
            )),
            _ => {
                let types = indices
                    .iter()
                    .filter_map(|&index| self.sigma_tables[index].table_sigma_type())
                    .collect::<Vec<_>>()
                    .join(", ");
                Err(PyValueError::new_err(format!(
                    "power table {name:?} has multiple sigma types ({types}); pass sigma_type="
                )))
            }
        }
    }

    /// The `when` condition as a parsed `BooleanExpression` (None if absent).
    fn when_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.when)
    }
}
#[pymethods]
impl Bus {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }

    fn pins(&self) -> Vec<String> {
        self.pins.iter().map(|pin| pin.name.clone()).collect()
    }

    /// Bit names resolved from this bus's `bus_type` (cell-local definition
    /// first, then library-level), formatted with the library's
    /// `bus_naming_style`. Empty when the bus has no `bus_type` or it is
    /// undefined.
    fn bit_names(&self) -> Vec<String> {
        self.data.resolved_bit_names.clone()
    }

    /// The bus's own `memory_read` port group, if any.
    fn memory_read(&self) -> Option<MemoryPort> {
        self.data.memory_read.clone().map(MemoryPort::from)
    }

    /// The bus's own `memory_write` port group, if any.
    fn memory_write(&self) -> Option<MemoryPort> {
        self.data.memory_write.clone().map(MemoryPort::from)
    }

    /// `electromigration` groups declared on this bus itself.
    fn electromigrations(&self) -> Vec<Electromigration> {
        self.data
            .children(|data| &data.electromigrations)
            .map(Electromigration::from)
            .collect()
    }

    fn pin(&self, name: &str) -> PyResult<Pin> {
        pin_index_for_name(&self.data.pins, name)
            .map(|index| self.data.child(|data| &data.pins, index))
            .map(|data| {
                let mut pin = Pin::from(data);
                pin.edits = self.edits.clone();
                pin.cell_name = self.cell_name.clone();
                pin.container = Some((ContainerKind::Bus, self.name.clone()));
                pin.apply_edits();
                pin
            })
            .ok_or_else(|| PyKeyError::new_err(format!("unknown bus pin {name:?}")))
    }

    #[pyo3(signature = (related_pin=None, timing_type=None, when=None))]
    fn timing_arcs(
        &self,
        related_pin: Option<&str>,
        timing_type: Option<&str>,
        when: Option<&str>,
    ) -> PyResult<Vec<TimingArc>> {
        filter_timing_arcs(
            &self.data,
            |data| &data.timing_arcs,
            related_pin,
            timing_type,
            when,
        )
    }

    /// The bus `function` as a parsed `BooleanExpression` (None if absent).
    fn function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.function)
    }

    /// The bus `three_state` condition as a parsed `BooleanExpression`.
    fn three_state_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.three_state)
    }

    /// The bus `power_down_function` as a parsed `BooleanExpression`.
    fn power_down_function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.power_down_function)
    }

    /// Ordered `(name, value)` simple/complex attributes of the bus group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of a bus attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// Set (or add) a bus attribute. The change is recorded on the owning
    /// document and applied by `Document.write` / `Document.to_string`,
    /// patched inside the `bus (...)` group itself.
    fn set_attribute(&mut self, key: &str, value: &Bound<'_, PyAny>) -> PyResult<()> {
        let text = attribute_value_text(value)?;
        self.set_attribute_text(key, &text)
    }

    #[pyo3(signature = (related_pin=None, related_pg_pin=None, when=None))]
    fn internal_power(
        &self,
        related_pin: Option<&str>,
        related_pg_pin: Option<&str>,
        when: Option<&str>,
    ) -> PyResult<Vec<InternalPower>> {
        let when_filter = WhenFilter::new(when).map_err(PyValueError::new_err)?;
        Ok(self
            .data
            .internal_powers
            .iter()
            .enumerate()
            .filter(|(_, group)| {
                matches_opt_opt(related_pin, group.related_pin.as_deref())
                    && matches_opt_opt(related_pg_pin, group.related_pg_pin.as_deref())
                    && when_filter.matches(group.when.as_deref())
            })
            .map(|(index, _)| self.data.child(|data| &data.internal_powers, index))
            .map(InternalPower::from)
            .collect())
    }

    /// `capacitance` in the library capacitive-load unit.
    #[getter]
    fn capacitance(&self) -> Option<f64> {
        self.get("capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `capacitance` in farads.
    #[getter]
    fn capacitance_farads(&self) -> Option<f64> {
        Some(self.capacitance()? * self.data.units.capacitance?)
    }

    /// `rise_capacitance` in the library capacitive-load unit.
    #[getter]
    fn rise_capacitance(&self) -> Option<f64> {
        self.get("rise_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `rise_capacitance` in farads.
    #[getter]
    fn rise_capacitance_farads(&self) -> Option<f64> {
        Some(self.rise_capacitance()? * self.data.units.capacitance?)
    }

    /// `fall_capacitance` in the library capacitive-load unit.
    #[getter]
    fn fall_capacitance(&self) -> Option<f64> {
        self.get("fall_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `fall_capacitance` in farads.
    #[getter]
    fn fall_capacitance_farads(&self) -> Option<f64> {
        Some(self.fall_capacitance()? * self.data.units.capacitance?)
    }

    /// `max_transition` in the library time unit.
    #[getter]
    fn max_transition(&self) -> Option<f64> {
        self.get("max_transition")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `max_transition` in seconds.
    #[getter]
    fn max_transition_seconds(&self) -> Option<f64> {
        Some(self.max_transition()? * self.data.units.time?)
    }

    /// `max_capacitance` in the library capacitive-load unit.
    #[getter]
    fn max_capacitance(&self) -> Option<f64> {
        self.get("max_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `max_capacitance` in farads.
    #[getter]
    fn max_capacitance_farads(&self) -> Option<f64> {
        Some(self.max_capacitance()? * self.data.units.capacitance?)
    }

    /// `min_capacitance` in the library capacitive-load unit.
    #[getter]
    fn min_capacitance(&self) -> Option<f64> {
        self.get("min_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `min_capacitance` in farads.
    #[getter]
    fn min_capacitance_farads(&self) -> Option<f64> {
        Some(self.min_capacitance()? * self.data.units.capacitance?)
    }
}
#[pymethods]
impl Bundle {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }

    fn pins(&self) -> Vec<String> {
        self.pins.iter().map(|pin| pin.name.clone()).collect()
    }

    fn pin(&self, name: &str) -> PyResult<Pin> {
        pin_index_for_name(&self.data.pins, name)
            .map(|index| self.data.child(|data| &data.pins, index))
            .map(|data| {
                let mut pin = Pin::from(data);
                pin.edits = self.edits.clone();
                pin.cell_name = self.cell_name.clone();
                pin.container = Some((ContainerKind::Bundle, self.name.clone()));
                pin.apply_edits();
                pin
            })
            .ok_or_else(|| PyKeyError::new_err(format!("unknown bundle pin {name:?}")))
    }

    #[pyo3(signature = (related_pin=None, timing_type=None, when=None))]
    fn timing_arcs(
        &self,
        related_pin: Option<&str>,
        timing_type: Option<&str>,
        when: Option<&str>,
    ) -> PyResult<Vec<TimingArc>> {
        filter_timing_arcs(
            &self.data,
            |data| &data.timing_arcs,
            related_pin,
            timing_type,
            when,
        )
    }

    /// The bundle `function` as a parsed `BooleanExpression` (None if absent).
    fn function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.function)
    }

    /// The bundle `three_state` condition as a parsed `BooleanExpression`.
    fn three_state_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.three_state)
    }

    /// The bundle's own `memory_read` port group, if any.
    fn memory_read(&self) -> Option<MemoryPort> {
        self.data.memory_read.clone().map(MemoryPort::from)
    }

    /// The bundle's own `memory_write` port group, if any.
    fn memory_write(&self) -> Option<MemoryPort> {
        self.data.memory_write.clone().map(MemoryPort::from)
    }

    /// `electromigration` groups declared on this bundle itself.
    fn electromigrations(&self) -> Vec<Electromigration> {
        self.data
            .children(|data| &data.electromigrations)
            .map(Electromigration::from)
            .collect()
    }

    /// The bundle `power_down_function` as a parsed `BooleanExpression`.
    fn power_down_function_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.power_down_function)
    }

    /// Ordered `(name, value)` simple/complex attributes of the bundle group.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of a bundle attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// Set (or add) a bundle attribute. The change is recorded on the owning
    /// document and applied by `Document.write` / `Document.to_string`,
    /// patched inside the `bundle (...)` group itself.
    fn set_attribute(&mut self, key: &str, value: &Bound<'_, PyAny>) -> PyResult<()> {
        let text = attribute_value_text(value)?;
        self.set_attribute_text(key, &text)
    }

    #[pyo3(signature = (related_pin=None, related_pg_pin=None, when=None))]
    fn internal_power(
        &self,
        related_pin: Option<&str>,
        related_pg_pin: Option<&str>,
        when: Option<&str>,
    ) -> PyResult<Vec<InternalPower>> {
        let when_filter = WhenFilter::new(when).map_err(PyValueError::new_err)?;
        Ok(self
            .data
            .internal_powers
            .iter()
            .enumerate()
            .filter(|(_, group)| {
                matches_opt_opt(related_pin, group.related_pin.as_deref())
                    && matches_opt_opt(related_pg_pin, group.related_pg_pin.as_deref())
                    && when_filter.matches(group.when.as_deref())
            })
            .map(|(index, _)| self.data.child(|data| &data.internal_powers, index))
            .map(InternalPower::from)
            .collect())
    }

    /// `capacitance` in the library capacitive-load unit.
    #[getter]
    fn capacitance(&self) -> Option<f64> {
        self.get("capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `capacitance` in farads.
    #[getter]
    fn capacitance_farads(&self) -> Option<f64> {
        Some(self.capacitance()? * self.data.units.capacitance?)
    }

    /// `rise_capacitance` in the library capacitive-load unit.
    #[getter]
    fn rise_capacitance(&self) -> Option<f64> {
        self.get("rise_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `rise_capacitance` in farads.
    #[getter]
    fn rise_capacitance_farads(&self) -> Option<f64> {
        Some(self.rise_capacitance()? * self.data.units.capacitance?)
    }

    /// `fall_capacitance` in the library capacitive-load unit.
    #[getter]
    fn fall_capacitance(&self) -> Option<f64> {
        self.get("fall_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `fall_capacitance` in farads.
    #[getter]
    fn fall_capacitance_farads(&self) -> Option<f64> {
        Some(self.fall_capacitance()? * self.data.units.capacitance?)
    }

    /// `max_transition` in the library time unit.
    #[getter]
    fn max_transition(&self) -> Option<f64> {
        self.get("max_transition")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `max_transition` in seconds.
    #[getter]
    fn max_transition_seconds(&self) -> Option<f64> {
        Some(self.max_transition()? * self.data.units.time?)
    }

    /// `max_capacitance` in the library capacitive-load unit.
    #[getter]
    fn max_capacitance(&self) -> Option<f64> {
        self.get("max_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `max_capacitance` in farads.
    #[getter]
    fn max_capacitance_farads(&self) -> Option<f64> {
        Some(self.max_capacitance()? * self.data.units.capacitance?)
    }

    /// `min_capacitance` in the library capacitive-load unit.
    #[getter]
    fn min_capacitance(&self) -> Option<f64> {
        self.get("min_capacitance")
            .as_deref()
            .and_then(parse_first_number)
    }

    /// `min_capacitance` in farads.
    #[getter]
    fn min_capacitance_farads(&self) -> Option<f64> {
        Some(self.min_capacitance()? * self.data.units.capacitance?)
    }
}
#[pymethods]
impl BusType {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }

    /// The `base_type` attribute (`array`, `group`, …), if declared.
    #[getter]
    fn base_type(&self) -> Option<String> {
        self.data.base_type().map(str::to_string)
    }

    /// The `data_type` attribute (`bit`, …), if declared.
    #[getter]
    fn data_type(&self) -> Option<String> {
        self.data.data_type().map(str::to_string)
    }

    /// The `bit_width` attribute, if declared.
    #[getter]
    fn bit_width(&self) -> Option<usize> {
        self.data.bit_width()
    }

    /// The `bit_from` attribute, if declared.
    #[getter]
    fn bit_from(&self) -> Option<i64> {
        self.data.bit_from()
    }

    /// The `bit_to` attribute, if declared.
    #[getter]
    fn bit_to(&self) -> Option<i64> {
        self.data.bit_to()
    }

    /// The `downto` attribute (`true`/`false`), if declared.
    #[getter]
    fn downto(&self) -> Option<bool> {
        self.data.downto()
    }

    /// This type's bit names for a bus called `bus_name`, each index
    /// formatted with `bus_naming_style` (`%s` = bus name, `%d` = index).
    #[pyo3(signature = (bus_name, bus_naming_style="%s[%d]"))]
    fn bit_names(&self, bus_name: &str, bus_naming_style: &str) -> Vec<String> {
        self.data.bit_names(bus_name, bus_naming_style)
    }

    fn attributes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let attrs = PyDict::new(py);
        for (key, value) in &self.data.attributes {
            attrs.set_item(key, value)?;
        }
        Ok(attrs)
    }

    fn get(&self, key: &str) -> Option<String> {
        self.data
            .attributes
            .iter()
            .find(|(name, _)| name == key)
            .map(|(_, value)| value.clone())
    }
}
#[pymethods]
impl TimingArc {
    #[getter]
    fn related_pin(&self) -> Option<String> {
        self.data.related_pin.clone()
    }

    #[getter]
    fn timing_type(&self) -> Option<String> {
        self.data.timing_type.clone()
    }

    #[getter]
    fn when(&self) -> Option<String> {
        self.data.when.clone()
    }

    #[getter]
    fn sdf_cond(&self) -> Option<String> {
        self.data.sdf_cond.clone()
    }

    #[getter]
    fn timing_sense(&self) -> Option<String> {
        self.data.timing_sense.clone()
    }

    fn tables(&self) -> Vec<String> {
        self.tables
            .iter()
            .map(|table| table.table_name().to_owned())
            .collect()
    }

    fn table(&self, name: &str) -> PyResult<TimingTable> {
        self.tables
            .iter()
            .position(|table| table.table_name() == name)
            .map(|index| self.data.child(|data| &data.tables, index))
            .map(TimingTable::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown timing table {name:?}")))
    }

    /// LVF `ocv_sigma_*` tables, in file order.
    fn sigma_tables(&self) -> Vec<TimingTable> {
        self.data
            .children(|data| &data.sigma_tables)
            .map(TimingTable::from)
            .collect()
    }

    /// One LVF sigma table by name, optionally narrowed by `sigma_type`.
    /// Multiple groups with the same name are normal (early and late), so an
    /// ambiguous lookup raises instead of returning an arbitrary one.
    #[pyo3(signature = (name, sigma_type=None))]
    fn sigma_table(&self, name: &str, sigma_type: Option<&str>) -> PyResult<TimingTable> {
        let indices: Vec<usize> = self
            .sigma_tables
            .iter()
            .enumerate()
            .filter(|(_, table)| {
                table.table_name() == name
                    && sigma_type.is_none_or(|wanted| {
                        table
                            .table_sigma_type()
                            .is_some_and(|actual| actual.eq_ignore_ascii_case(wanted))
                    })
            })
            .map(|(index, _)| index)
            .collect();
        match indices.as_slice() {
            [] => {
                let available = self
                    .sigma_tables
                    .iter()
                    .map(|table| {
                        format!(
                            "{}:{}",
                            table.table_name(),
                            table.table_sigma_type().unwrap_or("")
                        )
                    })
                    .collect::<Vec<_>>()
                    .join(", ");
                Err(PyKeyError::new_err(format!(
                    "unknown sigma table {name:?} (available: {available})"
                )))
            }
            [index] => Ok(TimingTable::from(
                self.data.child(|data| &data.sigma_tables, *index),
            )),
            _ => {
                let types = indices
                    .iter()
                    .filter_map(|&index| self.sigma_tables[index].table_sigma_type())
                    .collect::<Vec<_>>()
                    .join(", ");
                Err(PyValueError::new_err(format!(
                    "timing table {name:?} has multiple sigma types ({types}); pass sigma_type="
                )))
            }
        }
    }

    fn ccsn_stages(&self) -> Vec<CcsnStage> {
        self.data
            .children(|data| &data.ccsn_stages)
            .map(CcsnStage::from)
            .collect()
    }

    /// The `when` condition as a parsed `BooleanExpression` (None if absent).
    fn when_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.when)
    }

    /// Ordered `(name, value)` timing attributes.
    fn attributes(&self) -> Vec<(String, String)> {
        self.attributes.clone()
    }

    /// Value of a timing attribute, or None if absent.
    fn get(&self, key: &str) -> Option<String> {
        attribute_value(&self.attributes, key)
    }

    /// `related_bus_pins`, if declared on the timing group.
    #[getter]
    fn related_bus_pins(&self) -> Option<String> {
        self.get("related_bus_pins")
    }

    /// `mode`, if declared on the timing group.
    #[getter]
    fn mode(&self) -> Option<String> {
        self.get("mode")
    }

    /// `equal_or_opposite_output`, if declared on the timing group.
    #[getter]
    fn equal_or_opposite_output(&self) -> Option<String> {
        self.get("equal_or_opposite_output")
    }

    /// The `sdf_cond` condition as a parsed `BooleanExpression` (None if absent).
    fn sdf_cond_expr(&self) -> PyResult<Option<BooleanExpression>> {
        expr_of(&self.sdf_cond)
    }
}
#[pymethods]
impl CcsnStage {
    #[getter]
    fn name(&self) -> String {
        self.data.name.clone()
    }

    #[getter]
    fn is_inverting(&self) -> Option<String> {
        self.data.is_inverting.clone()
    }

    #[getter]
    fn is_needed(&self) -> Option<String> {
        self.data.is_needed.clone()
    }

    #[getter]
    fn is_pass_gate(&self) -> Option<String> {
        self.data.is_pass_gate.clone()
    }

    #[getter]
    fn stage_type(&self) -> Option<String> {
        self.data.stage_type.clone()
    }

    #[getter]
    fn miller_cap_rise(&self) -> Option<f64> {
        self.data.miller_cap_rise
    }

    #[getter]
    fn miller_cap_fall(&self) -> Option<f64> {
        self.data.miller_cap_fall
    }

    #[getter]
    fn when(&self) -> Option<String> {
        self.data.when.clone()
    }

    #[getter]
    fn mode(&self) -> Option<String> {
        self.data.mode.clone()
    }

    fn dc_current(&self) -> Option<TimingTable> {
        self.dc_current.as_ref()?;
        Some(TimingTable::from(
            self.data
                .project(|stage| stage.dc_current.as_ref().unwrap()),
        ))
    }

    fn output_voltage_rise(&self) -> Vec<TimingTable> {
        if !self.data.compact_output_voltage_rise.is_empty() {
            (0..self.data.compact_output_voltage_rise.len())
                .map(|i| {
                    TimingTable::from(Shared::new(
                        self.data.compact_output_voltage_rise.view_one(i),
                    ))
                })
                .collect()
        } else {
            self.data
                .children(|data| &data.output_voltage_rise)
                .map(TimingTable::from)
                .collect()
        }
    }

    fn output_voltage_fall(&self) -> Vec<TimingTable> {
        if !self.data.compact_output_voltage_fall.is_empty() {
            (0..self.data.compact_output_voltage_fall.len())
                .map(|i| {
                    TimingTable::from(Shared::new(
                        self.data.compact_output_voltage_fall.view_one(i),
                    ))
                })
                .collect()
        } else {
            self.data
                .children(|data| &data.output_voltage_fall)
                .map(TimingTable::from)
                .collect()
        }
    }
}
impl TimingTable {
    fn axes(&self) -> [&[f64]; 3] {
        self.data.table_axes()
    }

    fn resolve_coordinates(
        &self,
        mut coords: [Option<f64>; 3],
        roles: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<[Option<f64>; 3]> {
        if let Some(roles) = roles {
            for (key, value) in roles.iter() {
                let keyword: String = key.extract()?;
                let coordinate: f64 = value.extract()?;
                let axis = self.data.table_axis_vars()[..self.axis_count()]
                    .iter()
                    .position(|role| {
                        role.as_deref()
                            .map(|role| role_matches_role(role, &keyword))
                            .unwrap_or(false)
                    })
                    .ok_or_else(|| {
                        PyValueError::new_err(format!(
                            "table has no axis named {keyword:?}; its axes are {:?}",
                            self.axis_roles()
                        ))
                    })?;
                if coords[axis].is_some() {
                    return Err(PyValueError::new_err(format!(
                        "axis {} was given twice",
                        axis + 1
                    )));
                }
                coords[axis] = Some(coordinate);
            }
        }
        Ok(coords)
    }

    fn validate_coordinates(&self, coords: &[Option<f64>; 3], axes: usize) -> PyResult<()> {
        for axis in 0..axes {
            if coords[axis].is_none() {
                return Err(PyValueError::new_err(format!(
                    "axis {} ({}) needs a coordinate",
                    axis + 1,
                    self.data.table_axis_vars()[axis]
                        .clone()
                        .unwrap_or_else(|| "unnamed".to_string())
                )));
            }
        }
        for axis in axes..3 {
            if coords[axis].is_some() {
                return Err(PyValueError::new_err(format!(
                    "axis {} was given but the table only has {axes} axes",
                    axis + 1
                )));
            }
        }
        Ok(())
    }
}

#[pymethods]
impl TimingTable {
    #[getter]
    fn name(&self) -> String {
        self.data.table_name().to_owned()
    }

    /// LVF `sigma_type` for an `ocv_sigma_*` table; `None` for a nominal table.
    #[getter]
    fn sigma_type(&self) -> Option<String> {
        self.data.table_sigma_type().map(str::to_owned)
    }

    #[getter]
    fn index_1(&self) -> Vec<f64> {
        self.data.table_axis(0).to_vec()
    }

    #[getter]
    fn index_2(&self) -> Vec<f64> {
        self.data.table_axis(1).to_vec()
    }

    #[getter]
    fn index_3(&self) -> Vec<f64> {
        self.data.table_axis(2).to_vec()
    }

    #[getter]
    fn values(&self) -> Vec<f64> {
        self.data.table_values().to_vec()
    }

    #[getter]
    fn template(&self) -> Option<String> {
        self.data.table_template().map(str::to_owned)
    }

    #[getter]
    fn reference_time(&self) -> Option<f64> {
        self.data.reference_time
    }

    /// CCS `vector` sub-tables (current-vs-time waves). Empty for NLDM tables.
    fn vectors(&self) -> Vec<TimingTable> {
        if !self.data.compact_vectors.is_empty() {
            (0..self.data.compact_vectors.len())
                .map(|i| TimingTable::from(Shared::new(self.data.compact_vectors.view_one(i))))
                .collect()
        } else {
            self.data
                .children(|data| &data.vectors)
                .map(TimingTable::from)
                .collect()
        }
    }

    /// Number of axes the table has (1, 2 or 3).
    fn axis_count(&self) -> usize {
        self.data
            .table_axis_lengths()
            .into_iter()
            .take_while(|&len| len != 0)
            .count()
    }

    /// The physical variable of each axis, in index order
    /// (`[index_1 role, index_2 role, index_3 role]`), truncated to the axes
    /// the table actually has. Entries are None when the table has no
    /// template or the template does not name that axis.
    fn axis_roles(&self) -> Vec<Option<String>> {
        self.data.table_axis_vars()[..self.axis_count()].to_vec()
    }

    /// The variable of one axis: 1 = `index_1`, 2 = `index_2`, 3 = `index_3`.
    fn axis_role(&self, axis: usize) -> Option<String> {
        match axis {
            1 => self.data.table_axis_vars()[0].clone(),
            2 => self.data.table_axis_vars()[1].clone(),
            3 => self.data.table_axis_vars()[2].clone(),
            _ => None,
        }
    }

    /// The variable of the `index_1` axis (e.g. "input_net_transition").
    #[getter]
    fn index_1_variable(&self) -> Option<String> {
        self.data.table_axis_vars()[0].clone()
    }

    /// The variable of the `index_2` axis (e.g. "total_output_net_capacitance").
    #[getter]
    fn index_2_variable(&self) -> Option<String> {
        self.data.table_axis_vars()[1].clone()
    }

    /// The variable of the `index_3` axis.
    #[getter]
    fn index_3_variable(&self) -> Option<String> {
        self.data.table_axis_vars()[2].clone()
    }

    /// The value at a grid point.
    ///
    /// Give the position on each axis either by index (`index_1=`, `index_2=`,
    /// `index_3=`) or by the axis's physical variable (`load=`,
    /// `transition=`, or the template's variable name). Returns None when the
    /// point is not on the table's grid.
    #[pyo3(signature = (index_1=None, index_2=None, index_3=None, **roles))]
    fn lookup(
        &self,
        index_1: Option<f64>,
        index_2: Option<f64>,
        index_3: Option<f64>,
        roles: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<Option<f64>> {
        let coords = self.resolve_coordinates([index_1, index_2, index_3], roles)?;
        let axes = self.axis_count();
        if axes == 0 {
            return Ok(None);
        }
        self.validate_coordinates(&coords, axes)?;
        let [axis_1, axis_2, axis_3] = self.axes();
        let index_1 = match find_axis_position(axis_1, coords[0].unwrap()) {
            Some(position) => position,
            None => return Ok(None),
        };
        let index_2 = if axes >= 2 {
            match find_axis_position(axis_2, coords[1].unwrap()) {
                Some(position) => position,
                None => return Ok(None),
            }
        } else {
            0
        };
        let index_3 = if axes >= 3 {
            match find_axis_position(axis_3, coords[2].unwrap()) {
                Some(position) => position,
                None => return Ok(None),
            }
        } else {
            0
        };
        let flat = flat_index(index_1, index_2, index_3, axis_2.len(), axis_3.len());
        Ok(self.table_values().get(flat))
    }

    /// Interpolate or extrapolate at coordinates in the table's own units.
    #[pyo3(signature = (index_1=None, index_2=None, index_3=None, *, extrapolate="linear", **roles))]
    fn interpolate(
        &self,
        index_1: Option<f64>,
        index_2: Option<f64>,
        index_3: Option<f64>,
        extrapolate: &str,
        roles: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<f64> {
        self.interpolate_ex(index_1, index_2, index_3, extrapolate, roles)
            .map(|(value, _)| value)
    }

    /// Return the interpolated value and whether any coordinate was outside.
    #[pyo3(signature = (index_1=None, index_2=None, index_3=None, *, extrapolate="linear", **roles))]
    fn interpolate_ex(
        &self,
        index_1: Option<f64>,
        index_2: Option<f64>,
        index_3: Option<f64>,
        extrapolate: &str,
        roles: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<(f64, bool)> {
        let coords = self.resolve_coordinates([index_1, index_2, index_3], roles)?;
        let axes = self.axis_count();
        self.validate_coordinates(&coords, axes)?;
        let grid = InterpolationGrid::new(self.axes(), self.table_values(), extrapolate)
            .map_err(PyValueError::new_err)?;
        let point = coords.map(Option::unwrap_or_default);
        grid.interpolate(&point[..axes])
            .map_err(PyValueError::new_err)
    }

    /// Interpolate a batch of coordinate rows in index order.
    #[pyo3(signature = (points, *, extrapolate="linear"))]
    fn interpolate_many(
        &self,
        py: Python<'_>,
        points: Vec<Vec<f64>>,
        extrapolate: &str,
    ) -> PyResult<(Vec<f64>, Vec<bool>)> {
        py.detach(|| {
            let grid = InterpolationGrid::new(self.axes(), self.table_values(), extrapolate)?;
            points
                .iter()
                .enumerate()
                .map(|(index, point)| {
                    grid.interpolate(point)
                        .map_err(|error| format!("point {index}: {error}"))
                })
                .collect::<Result<_, _>>()
        })
        .map_err(PyValueError::new_err)
    }

    /// The value at a grid position: `row` indexes `index_1`, `col` indexes
    /// `index_2`, `depth` indexes `index_3`.
    #[pyo3(signature = (row, col, depth=None))]
    fn value_at(&self, row: i64, col: i64, depth: Option<i64>) -> PyResult<f64> {
        let [rows, columns, levels] = self.table_axis_lengths();
        // A negative position is out of range like any other one, so it is
        // reported as an IndexError and not as a conversion overflow.
        if row < 0 {
            return Err(PyIndexError::new_err(format!(
                "row {row} is out of range (the table has {} rows)",
                rows
            )));
        }
        if col < 0 {
            return Err(PyIndexError::new_err(format!(
                "col {col} is out of range (the table has {} columns)",
                columns
            )));
        }
        let depth = depth.unwrap_or(0);
        if depth < 0 {
            return Err(PyIndexError::new_err(format!(
                "depth {depth} is out of range (the table has {} levels)",
                levels
            )));
        }
        let (row, col, depth) = (row as usize, col as usize, depth as usize);
        if rows != 0 && row >= rows {
            return Err(PyIndexError::new_err(format!(
                "row {row} is out of range (the table has {} rows)",
                rows
            )));
        }
        if columns == 0 {
            if col != 0 {
                return Err(PyIndexError::new_err(
                    "the table has one axis; col must be 0",
                ));
            }
        } else if col >= columns {
            return Err(PyIndexError::new_err(format!(
                "col {col} is out of range (the table has {} columns)",
                columns
            )));
        }
        if levels == 0 {
            if depth != 0 {
                return Err(PyIndexError::new_err(
                    "the table has no third axis; depth must be 0",
                ));
            }
        } else if depth >= levels {
            return Err(PyIndexError::new_err(format!(
                "depth {depth} is out of range (the table has {} levels)",
                levels
            )));
        }
        let flat = flat_index(row, col, depth, columns, levels);
        self.table_values().get(flat).ok_or_else(|| {
            PyIndexError::new_err(format!(
                "position ({row}, {col}, {depth}) is outside the table's {} values",
                self.table_values().len()
            ))
        })
    }

    fn rows<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyList>> {
        let rows = PyList::empty(py);
        TableRows::standalone(&self.data).append_dicts(py, &rows, "timing_type")?;
        Ok(rows)
    }

    fn _rows_ipc<'py>(&self, py: Python<'py>) -> PyResult<Option<(Bound<'py, PyBytes>, u16)>> {
        table_ipc(py, "timing_type", |emit| {
            emit(TableRows::standalone(&self.data))
        })
    }
}
#[pyfunction]
#[pyo3(signature = (path, cells=None, skip_tables=false, *, cell_regex=None, skip_kinds=None, progress=None, max_memory_bytes=None, max_memory_growth_bytes=None, memory="fast", index_dir=None))]
#[allow(clippy::too_many_arguments)]
fn parse_file(
    py: Python<'_>,
    path: &str,
    cells: Option<Vec<String>>,
    skip_tables: bool,
    cell_regex: Option<&str>,
    skip_kinds: Option<Vec<String>>,
    progress: Option<Py<PyAny>>,
    max_memory_bytes: Option<i64>,
    max_memory_growth_bytes: Option<i64>,
    memory: &str,
    index_dir: Option<std::path::PathBuf>,
) -> PyResult<Document> {
    let memory = match memory {
        "fast" => liberty::MemoryMode::Fast,
        "low" => liberty::MemoryMode::Low,
        "auto" => liberty::MemoryMode::Auto,
        other => {
            return Err(PyValueError::new_err(format!(
                "memory must be \"fast\", \"low\" or \"auto\", got {other:?}"
            )));
        }
    };
    let positive = |name: &str, value: Option<i64>| -> PyResult<Option<usize>> {
        match value {
            Some(value) if value <= 0 => Err(PyValueError::new_err(format!(
                "{name} must be a positive integer"
            ))),
            Some(value) => Ok(Some(usize::try_from(value).map_err(|_| {
                PyValueError::new_err(format!("{name} is too large for this platform"))
            })?)),
            None => Ok(None),
        }
    };
    let max_memory_bytes = positive("max_memory_bytes", max_memory_bytes)?;
    // A growth limit is relative to the RSS now: what callers can compute
    // from MemAvailable or cgroup headroom, which leave this process out.
    let growth_ceiling = match positive("max_memory_growth_bytes", max_memory_growth_bytes)? {
        Some(growth) => Some(
            liberty::process_rss_bytes()
                .ok_or_else(|| {
                    PyValueError::new_err(
                        "max_memory_growth_bytes requires Linux /proc/self/status",
                    )
                })?
                .saturating_add(growth),
        ),
        None => None,
    };
    let max_memory_bytes = match (max_memory_bytes, growth_ceiling) {
        (Some(a), Some(b)) => Some(a.min(b)),
        (a, b) => a.or(b),
    };
    if cells.is_some() && cell_regex.is_some() {
        return Err(PyValueError::new_err(
            "cells and cell_regex are mutually exclusive",
        ));
    }
    let regex = cell_regex
        .map(|pattern| -> PyResult<CellFilter> {
            let filter = py.detach(|| CellFilter::regex(pattern)).map_err(|err| {
                PyValueError::new_err(format!("invalid cell_regex {pattern:?}: {err}"))
            })?;
            if let Some((original, widened)) = filter.widened_patterns() {
                py.import("warnings")?.call_method(
                    "warn",
                    (
                        format!(
                            "cell_regex {original:?} uses unsupported look-around; \
                             widened to {widened:?} (cell_regex is a prefilter and may \
                             select extra cells)"
                        ),
                        py.get_type::<PyUserWarning>(),
                        2,
                    ),
                    None,
                )?;
            }
            Ok(filter)
        })
        .transpose()?;
    let filter = match (cells, regex) {
        (Some(names), None) => Some(CellFilter::Names(names.into_iter().collect())),
        (None, regex) => regex,
        (Some(_), Some(_)) => unreachable!("mutual exclusion checked above"),
    };
    let path = path.to_string();
    let Some(callback) = progress else {
        return py
            .detach(move || {
                liberty::parse_file_document_for_binding_with_mode(
                    &path,
                    filter.as_ref(),
                    skip_tables,
                    skip_kinds,
                    None,
                    max_memory_bytes,
                    memory,
                    index_dir.as_deref(),
                )
                .map(Document::from)
            })
            .map_err(parse_load_error_to_py);
    };

    const INTERVAL: Duration = Duration::from_millis(50);
    const TOTAL: usize = ParseProgress::TOTAL;
    callback.call1(py, (0, TOTAL))?;
    let progress = ParseProgress::default();
    let doc = py.detach(|| {
        std::thread::scope(|scope| -> PyResult<liberty::Document> {
            let (finished, result) = mpsc::channel();
            let progress = &progress;
            scope.spawn(move || {
                let parsed = liberty::parse_file_document_for_binding_with_mode(
                    &path,
                    filter.as_ref(),
                    skip_tables,
                    skip_kinds,
                    Some(progress),
                    max_memory_bytes,
                    memory,
                    index_dir.as_deref(),
                );
                let _ = finished.send(parsed);
            });

            let mut last = 0;
            loop {
                match result.recv_timeout(INTERVAL) {
                    Ok(parsed) => return parsed.map_err(parse_load_error_to_py),
                    Err(RecvTimeoutError::Disconnected) => {
                        return Err(PyRuntimeError::new_err("Liberty parser thread exited"));
                    }
                    Err(RecvTimeoutError::Timeout) => {}
                }
                let done = progress.done();
                if done >= last + TOTAL / 100 {
                    if let Err(err) = Python::attach(|py| callback.call1(py, (done, TOTAL))) {
                        progress.cancel();
                        return Err(err);
                    }
                    last = done;
                }
            }
        })
    })?;
    callback.call1(py, (TOTAL, TOTAL))?;
    Ok(Document::from(doc))
}
#[pyfunction]
fn _sequential_flags(py: Python<'_>, path: &str) -> PyResult<Vec<(String, bool)>> {
    py.detach(|| liberty::sequential_flags(path))
        .map_err(parse_load_error_to_py)
}

#[pyfunction]
fn axis_role_matches(role: &str, keyword: &str) -> bool {
    role_matches_role(role, keyword)
}
#[pyfunction]
fn tokenize(path: &str) -> PyResult<Vec<String>> {
    let reader = open_input(path).map_err(|err| PyValueError::new_err(err.to_string()))?;
    lex_all(reader).map_err(parse_error_to_py)
}
#[pyfunction]
fn tokenize_str(text: &str) -> PyResult<Vec<String>> {
    lex_all(Box::new(text.as_bytes())).map_err(parse_error_to_py)
}

#[pyfunction]
fn _has_gzip_magic(prefix: &[u8]) -> bool {
    open_eda_file_tools_core::input::has_gzip_magic(prefix)
}

#[pyfunction]
fn _compare_token_strings(
    py: Python<'_>,
    before: &str,
    after: &str,
) -> PyResult<(bool, usize, usize)> {
    py.detach(|| compare_token_streams(Box::new(before.as_bytes()), Box::new(after.as_bytes())))
        .map_err(parse_error_to_py)
}
#[pyfunction]
fn _compare_token_files(
    py: Python<'_>,
    before: std::path::PathBuf,
    after: std::path::PathBuf,
) -> PyResult<(bool, usize, usize)> {
    py.detach(|| {
        let before = open_eda_file_tools_core::input::open(&before)?;
        let after = open_eda_file_tools_core::input::open(&after)?;
        compare_token_streams(before, after)
    })
    .map_err(parse_error_to_py)
}
#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Document>()?;
    m.add_class::<Cell>()?;
    m.add_class::<Pin>()?;
    m.add_class::<Bus>()?;
    m.add_class::<Bundle>()?;
    m.add_class::<BusType>()?;
    m.add_class::<TimingArc>()?;
    m.add_class::<CcsnStage>()?;
    m.add_class::<TimingTable>()?;
    m.add_class::<InternalPower>()?;
    m.add_class::<DynamicCurrent>()?;
    m.add_class::<SwitchingGroup>()?;
    m.add_class::<PgCurrent>()?;
    m.add_class::<LibraryIndex>()?;
    m.add_class::<BooleanExpression>()?;
    m.add_class::<Ff>()?;
    m.add_class::<Latch>()?;
    m.add_class::<Memory>()?;
    m.add_class::<MemoryPort>()?;
    m.add_class::<StateTable>()?;
    m.add_class::<ModeValue>()?;
    m.add_class::<ModeDefinition>()?;
    m.add_class::<TestCell>()?;
    m.add_class::<WireLoad>()?;
    m.add_class::<WireLoadSelection>()?;
    m.add_class::<WireLoadTable>()?;
    m.add_class::<VoltageGroup>()?;
    m.add_class::<PowerSupply>()?;
    m.add_class::<Electromigration>()?;
    m.add_class::<LeakagePower>()?;
    m.add_class::<PgPin>()?;
    m.add_function(wrap_pyfunction!(parse_file, m)?)?;
    m.add_function(wrap_pyfunction!(py_input_info, m)?)?;
    m.add_class::<PyInputInfo>()?;
    m.add_function(wrap_pyfunction!(_sequential_flags, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize, m)?)?;
    m.add_function(wrap_pyfunction!(tokenize_str, m)?)?;
    m.add_function(wrap_pyfunction!(_has_gzip_magic, m)?)?;
    m.add_function(wrap_pyfunction!(_compare_token_strings, m)?)?;
    m.add_function(wrap_pyfunction!(_compare_token_files, m)?)?;
    m.add_function(wrap_pyfunction!(axis_role_matches, m)?)?;
    lef::register(m)?;
    def::register(m)?;
    threads::register(m)?;
    pex::register(m)?;
    otd::register(m)?;
    sdc::register(m)?;
    spice::register(m)?;
    nutmeg::register(m)?;
    Ok(())
}
struct TableFilters<'a> {
    cell: Option<&'a str>,
    pin: Option<&'a str>,
    related_pin: Option<&'a str>,
    category: Option<&'a str>,
    when: Option<&'a str>,
    table: Option<&'a str>,
}

fn table_ipc<'py>(
    py: Python<'py>,
    category: &str,
    visit: impl FnOnce(&mut dyn FnMut(TableRows<'_>) -> PyResult<()>) -> PyResult<()> + Send,
) -> PyResult<Option<(Bound<'py, PyBytes>, u16)>> {
    let result = py.detach(|| {
        let arrow_error = |err: arrow::error::ArrowError| PyRuntimeError::new_err(err.to_string());
        let mut ipc = TableIpc::new(category).map_err(arrow_error)?;
        visit(&mut |rows| ipc.append(rows).map_err(arrow_error))?;
        ipc.finish().map_err(arrow_error)
    })?;
    Ok(result.map(|(data, seen)| (PyBytes::new(py, &data), seen)))
}

impl Document {
    fn visit_tables(
        &self,
        power: bool,
        filters: TableFilters<'_>,
        mut visit: impl FnMut(TableRows<'_>) -> PyResult<()>,
    ) -> PyResult<()> {
        let when_filter = WhenFilter::new(filters.when).map_err(PyValueError::new_err)?;
        for cell in &self.cells {
            if !matches_opt(filters.cell, &cell.name) {
                continue;
            }
            fn pin_groups(pin: &PinData) -> (&str, &[TimingArcData], &[InternalPowerData]) {
                (&pin.name, &pin.timing_arcs, &pin.internal_powers)
            }
            let owners = cell
                .pins
                .iter()
                .map(pin_groups)
                .chain(cell.buses.iter().flat_map(|bus| {
                    std::iter::once((
                        bus.name.as_str(),
                        bus.timing_arcs.as_slice(),
                        bus.internal_powers.as_slice(),
                    ))
                    .chain(bus.pins.iter().map(pin_groups))
                }))
                .chain(cell.bundles.iter().flat_map(|bundle| {
                    std::iter::once((
                        bundle.name.as_str(),
                        bundle.timing_arcs.as_slice(),
                        bundle.internal_powers.as_slice(),
                    ))
                    .chain(bundle.pins.iter().map(pin_groups))
                }));
            for (pin, arcs, powers) in owners {
                if !matches_opt(filters.pin, pin) {
                    continue;
                }
                let mut visit_group =
                    |related_pin: Option<&str>,
                     category: Option<&str>,
                     when: Option<&str>,
                     tables: &[TimingTableData]| {
                        if !matches_opt_opt(filters.related_pin, related_pin)
                            || !matches_opt_opt(filters.category, category)
                            || !when_filter.matches(when)
                        {
                            return Ok(());
                        }
                        for table in tables {
                            if matches_opt(filters.table, table.table_name()) {
                                visit(TableRows {
                                    cell: &cell.name,
                                    pin,
                                    related_pin,
                                    category,
                                    when,
                                    table,
                                })?;
                            }
                        }
                        Ok::<_, PyErr>(())
                    };
                if power {
                    for group in powers {
                        visit_group(
                            group.related_pin.as_deref(),
                            group.related_pg_pin.as_deref(),
                            group.when.as_deref(),
                            &group.tables,
                        )?;
                    }
                } else {
                    for arc in arcs {
                        visit_group(
                            arc.related_pin.as_deref(),
                            arc.timing_type.as_deref(),
                            arc.when.as_deref(),
                            &arc.tables,
                        )?;
                    }
                }
            }
        }
        Ok(())
    }
}

#[pyclass(from_py_object)]
#[derive(Clone)]
struct BooleanExpression {
    source: String,
    expr: BoolExpr,
    mentioned: Vec<String>,
    canonical: OnceLock<(Vec<String>, Vec<String>, String)>,
    minimized: OnceLock<String>,
}
impl BooleanExpression {
    /// Parse and validate the expression. Derive display and equality forms
    /// only when requested.
    fn build(source: &str) -> PyResult<Self> {
        let expr = parse_bool_expr(source).map_err(|e| {
            PyValueError::new_err(format!("invalid boolean expression {source:?}: {e}"))
        })?;
        let mut mentioned = Vec::new();
        expr.collect_vars(&mut mentioned);
        mentioned.sort();
        if mentioned.len() > BOOL_VAR_CAP {
            return Err(PyValueError::new_err(format!(
                "boolean expression mentions {} variables (cap {BOOL_VAR_CAP}); \
                 refusing to enumerate 2^{} rows",
                mentioned.len(),
                mentioned.len()
            )));
        }
        Ok(Self {
            source: source.to_string(),
            expr,
            mentioned,
            canonical: OnceLock::new(),
            minimized: OnceLock::new(),
        })
    }

    fn canonical_parts(&self) -> &(Vec<String>, Vec<String>, String) {
        self.canonical
            .get_or_init(|| canonical_minterm_parts(&self.expr, &self.mentioned))
    }
}
#[pymethods]
impl BooleanExpression {
    #[new]
    fn new(source: &str) -> PyResult<Self> {
        Self::build(source)
    }

    fn __str__(&self) -> String {
        self.minimized()
    }

    fn __repr__(&self) -> String {
        format!(
            "BooleanExpression('{}')",
            self.source.replace('\\', "\\\\").replace('\'', "\\'")
        )
    }

    fn __eq__(&self, other: &BooleanExpression) -> bool {
        self.canonical_parts().2 == other.canonical_parts().2
    }

    fn __hash__(&self) -> u64 {
        use std::collections::hash_map::DefaultHasher;
        use std::hash::{Hash, Hasher};
        let mut hasher = DefaultHasher::new();
        self.canonical_parts().2.hash(&mut hasher);
        hasher.finish()
    }

    /// The original (verbatim) expression text.
    #[getter]
    fn source(&self) -> String {
        self.source.clone()
    }

    /// Alias of `source`.
    #[getter]
    fn raw(&self) -> String {
        self.source.clone()
    }

    /// Support variables (those the function actually depends on), sorted.
    #[getter]
    fn variables(&self) -> Vec<String> {
        self.canonical_parts().0.clone()
    }

    /// Canonical product terms (sum-of-minterms over the support).
    fn minterms(&self) -> Vec<String> {
        self.canonical_parts().1.clone()
    }

    /// The canonical sum-of-minterms string that backs equality/hashing.
    fn canonical(&self) -> String {
        self.canonical_parts().2.clone()
    }

    /// The minimized sum-of-products string (same as `str(self)`).
    fn minimized(&self) -> String {
        self.minimized
            .get_or_init(|| minimized_sop(&self.expr, &self.mentioned, &self.canonical_parts().2))
            .clone()
    }

    /// Evaluate under a `{var: bool}` mapping and/or keyword args. Variables not
    /// given default to false; unknown variables are ignored.
    #[pyo3(signature = (mapping=None, **kwargs))]
    fn eval(
        &self,
        mapping: Option<&Bound<'_, PyDict>>,
        kwargs: Option<&Bound<'_, PyDict>>,
    ) -> PyResult<bool> {
        let mut true_vars = HashSet::new();
        for dict in [mapping, kwargs].into_iter().flatten() {
            for (key, value) in dict.iter() {
                if value.extract::<bool>()? {
                    true_vars.insert(key.extract::<String>()?);
                }
            }
        }
        Ok(self.expr.eval(&true_vars))
    }

    /// True if `self` logically implies `other` (every ON-set assignment of
    /// `self` is in the ON-set of `other`).
    fn implies(&self, other: &BooleanExpression) -> bool {
        bool_implies(&self.expr, &other.expr)
    }
}
#[pyclass]
struct LibraryIndex {
    inner: liberty::LibraryIndex,
}

#[pymethods]
impl LibraryIndex {
    #[staticmethod]
    fn open(py: Python<'_>, path: &str) -> PyResult<LibraryIndex> {
        let path = path.to_string();
        let inner = py
            .detach(move || liberty::open_library_index(&path))
            .map_err(parse_load_error_to_py)?;
        Ok(LibraryIndex { inner })
    }

    #[getter]
    fn library_name(&self) -> String {
        self.inner.library_name().to_string()
    }

    fn cell_names(&self) -> Vec<String> {
        self.inner.cell_names()
    }

    fn num_cells(&self) -> usize {
        self.inner.num_cells()
    }

    fn cell(&self, py: Python<'_>, name: &str) -> PyResult<Cell> {
        let name = name.to_string();
        py.detach(move || self.inner.cell_for_binding(&name))
            .map(Shared::new)
            .map(Cell::from)
            .map_err(cell_lookup_error_to_py)
    }

    /// Raw Liberty source text of one cell, sliced from the in-memory buffer.
    /// O(cell size) — independent of the total file size.
    fn cell_source(&self, py: Python<'_>, name: &str) -> PyResult<String> {
        let name = name.to_string();
        py.detach(move || self.inner.cell_source(&name))
            .map_err(cell_source_error_to_py)
    }

    // -- library header pass-throughs (parsed once at open) --
    #[getter]
    fn voltage_unit(&self) -> Option<String> {
        self.inner.voltage_unit()
    }
    #[getter]
    fn current_unit(&self) -> Option<String> {
        self.inner.current_unit()
    }
    #[getter]
    fn time_unit(&self) -> Option<String> {
        self.inner.time_unit()
    }
    #[getter]
    fn capacitive_load_unit(&self) -> Option<String> {
        self.inner.capacitive_load_unit()
    }
    fn energy_unit_joules(&self) -> Option<f64> {
        self.inner.energy_unit_joules()
    }
    fn templates<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let map = PyDict::new(py);
        for (name, vars) in self.inner.templates_in_order() {
            let list = PyList::empty(py);
            for v in vars {
                list.append(v.as_deref())?;
            }
            map.set_item(name, list)?;
        }
        Ok(map)
    }
    fn attributes(&self) -> Vec<(String, String)> {
        self.inner.attributes()
    }
    fn driver_waveforms(&self) -> Vec<TimingTable> {
        self.inner
            .driver_waveforms()
            .into_iter()
            .map(Shared::new)
            .map(TimingTable::from)
            .collect()
    }
    fn bus_types(&self) -> Vec<String> {
        self.inner.bus_types()
    }
    fn bus_type(&self, name: &str) -> PyResult<BusType> {
        self.inner
            .bus_type(name)
            .map(BusType::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown bus type {name:?}")))
    }
    #[getter]
    fn bus_naming_style(&self) -> String {
        self.inner.bus_naming_style()
    }
    fn voltage_maps(&self) -> Vec<(String, f64)> {
        self.inner.voltage_maps()
    }
    fn voltage_map(&self, name: &str) -> Option<f64> {
        self.inner.voltage_map(name)
    }
    fn wire_loads(&self) -> Vec<String> {
        self.inner.wire_loads()
    }
    fn wire_load(&self, name: &str) -> PyResult<WireLoad> {
        self.inner
            .wire_load(name)
            .map(WireLoad::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown wire load {name:?}")))
    }
    fn wire_load_selections(&self) -> Vec<String> {
        self.inner.wire_load_selections()
    }
    fn wire_load_selection(&self, name: &str) -> PyResult<WireLoadSelection> {
        self.inner
            .wire_load_selection(name)
            .map(WireLoadSelection::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown wire load selection {name:?}")))
    }
    fn wire_load_tables(&self) -> Vec<String> {
        self.inner.wire_load_tables()
    }
    fn wire_load_table(&self, name: &str) -> PyResult<WireLoadTable> {
        self.inner
            .wire_load_table(name)
            .map(WireLoadTable::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown wire load table {name:?}")))
    }
    fn input_voltages(&self) -> Vec<String> {
        self.inner.input_voltages()
    }
    fn input_voltage(&self, name: &str) -> PyResult<VoltageGroup> {
        self.inner
            .input_voltage(name)
            .map(VoltageGroup::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown input voltage {name:?}")))
    }
    fn output_voltages(&self) -> Vec<String> {
        self.inner.output_voltages()
    }
    fn output_voltage(&self, name: &str) -> PyResult<VoltageGroup> {
        self.inner
            .output_voltage(name)
            .map(VoltageGroup::from)
            .ok_or_else(|| PyKeyError::new_err(format!("unknown output voltage {name:?}")))
    }
    fn power_supply(&self) -> Option<PowerSupply> {
        self.inner.power_supply().map(PowerSupply::from)
    }
}

/// What a Liberty input is and what parsing it costs, known before parsing.
#[pyclass(name = "InputInfo", frozen)]
struct PyInputInfo {
    inner: liberty::InputInfo,
}

#[pymethods]
impl PyInputInfo {
    /// `plain`, `gzip`, `bgzf` or `custom`.
    #[getter]
    fn format(&self) -> &'static str {
        self.inner.format.as_str()
    }
    #[getter]
    fn file_bytes(&self) -> u64 {
        self.inner.file_bytes
    }
    #[getter]
    fn text_bytes(&self) -> Option<u64> {
        self.inner.text_bytes
    }
    #[getter]
    fn text_bytes_exact(&self) -> bool {
        self.inner.text_bytes_exact
    }
    #[getter]
    fn floor_bytes(&self) -> Option<u64> {
        self.inner.floor_bytes()
    }
    #[pyo3(signature = (skip_tables = false))]
    fn estimated_peak_bytes(&self, skip_tables: bool) -> Option<u64> {
        self.inner.estimated_peak_bytes(skip_tables)
    }
    fn __repr__(&self) -> String {
        format!(
            "InputInfo(format={:?}, file_bytes={}, text_bytes={}, text_bytes_exact={})",
            self.inner.format.as_str(),
            self.inner.file_bytes,
            self.inner
                .text_bytes
                .map_or_else(|| "None".to_string(), |n| n.to_string()),
            if self.inner.text_bytes_exact {
                "True"
            } else {
                "False"
            },
        )
    }
}

#[pyfunction]
#[pyo3(name = "input_info")]
fn py_input_info(py: Python<'_>, path: &str) -> PyResult<PyInputInfo> {
    let path = std::path::PathBuf::from(path);
    let inner = py.detach(move || liberty::input_info(&path))?;
    Ok(PyInputInfo { inner })
}

impl Drop for Document {
    /// Dropping the last view of a large document's cells frees most of the
    /// heap it grew: hand that to the OS (glibc keeps it resident otherwise).
    /// Clones and documents whose cells live on in handles skip the trim.
    fn drop(&mut self) {
        if (self.source_len as u64) < open_eda_file_tools_core::alloc::RELEASE_AFTER_INPUT_BYTES {
            return;
        }
        let frees = self.cells.iter().any(Shared::is_unique)
            || self.scaled_cells.iter().any(|(_, cell)| cell.is_unique());
        if !frees {
            return;
        }
        self.cells.clear();
        self.scaled_cells.clear();
        open_eda_file_tools_core::alloc::release_free_memory();
    }
}

impl From<liberty::Document> for Document {
    fn from(value: liberty::Document) -> Self {
        let mut first_cell = HashMap::with_capacity(value.cells.len());
        for (index, cell) in value.cells.iter().enumerate() {
            first_cell.entry(cell.name.clone()).or_insert(index);
        }
        Self {
            library_name: value.library_name,
            voltage_unit: value.voltage_unit,
            current_unit: value.current_unit,
            time_unit: value.time_unit,
            capacitive_load_unit: value.capacitive_load_unit,
            templates: value.templates,
            attributes: value.attributes,
            operating_conditions: value.operating_conditions,
            capacitive_load_multiplier: value.capacitive_load_multiplier,
            leakage_power_unit: value.leakage_power_unit,
            driver_waveforms: value.driver_waveforms,
            cells: value.cells.into_iter().map(Shared::new).collect(),
            scaled_cells: value
                .scaled_cells
                .into_iter()
                .map(|(condition, cell)| (condition, Shared::new(cell)))
                .collect(),
            first_cell,
            bus_types: value.bus_types,
            voltage_maps: value.voltage_maps,
            wire_loads: value.wire_loads,
            wire_load_selections: value.wire_load_selections,
            wire_load_tables: value.wire_load_tables,
            input_voltages: value.input_voltages,
            output_voltages: value.output_voltages,
            power_supply: value.power_supply,
            source_path: value.source_path,
            digest: value.digest.expect("file parser must return a digest"),
            source_len: value.source_len,
            source_hash: value.source_hash,
            cell_spans: value.cell_spans,
            edits: Arc::new(Mutex::new(PendingEdits::default())),
        }
    }
}

impl Document {
    /// The operating condition used for the `nom_*` accessors: the group named
    /// by the library attribute `default_operating_conditions`, else the group
    /// named "default", else the first group.
    fn default_operating_condition(&self) -> Option<&Vec<(String, String)>> {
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
    fn render_source_text(&self) -> Result<String, WriteError> {
        let source = read_source_text(
            self.source_path.as_deref(),
            self.source_len,
            self.source_hash,
            Some(&self.digest),
        )?;
        let edits = self.edits.lock().map_err(|_| WriteError::Poisoned)?;
        apply_edits_to_source(source, &self.cell_spans, &edits.ordered)
    }

    /// Write the rendered document to `path` (gzip-compressed when the path
    /// ends in `.gz`).
    ///
    /// Pure Rust — no Python token is involved — so the caller can run it
    /// with the GIL released.
    fn write_to_path(&self, path: &str) -> Result<(), WriteError> {
        write_source_text(path, &self.render_source_text()?)
    }
}

/// Read the original source text of a document, verifying that the file has
/// not changed since it was parsed.
///
/// Pure Rust: it takes no Python token, so the caller can run it with the GIL
/// released.
/// Apply the pending attribute edits to the source text of a document.
///
/// Only the cells that were edited are re-written; every other byte of the
/// source is kept as it is.
///
/// Pure Rust: it takes no Python token, so the caller can run it with the GIL
/// released.
impl Cell {
    /// Apply the edits already recorded for this cell to a fresh copy, so that
    /// `doc.cell(name)` sees the changes made through a previous handle.
    fn apply_edits(&mut self) {
        let Some(edits) = &self.edits else {
            return;
        };
        let Ok(edits) = edits.lock() else {
            return;
        };
        for edit in edits.for_target(&self.name, &EditTarget::Cell) {
            set_attribute_in(&mut self.attributes, &edit.key, &edit.value);
            if edit.key == "area" {
                self.area = parse_first_number(&edit.value);
            }
        }
    }

    /// Apply an attribute change to the in-memory model and record it on the
    /// owning document's edit log.
    fn set_attribute_text(&mut self, key: &str, text: &str) -> PyResult<()> {
        let Some(edits) = &self.edits else {
            // Without a document there is nowhere to record the change, so the
            // edit would be silently lost when the file is written. Refuse.
            return Err(PyRuntimeError::new_err(format!(
                "cell {:?} is not attached to a document; attribute edits cannot be \
                 written back",
                self.name
            )));
        };
        set_attribute_in(&mut self.attributes, key, text);
        if key == "area" {
            self.area = parse_first_number(text);
        }
        let mut edits = edits
            .lock()
            .map_err(|_| PyRuntimeError::new_err("document edit log is poisoned"))?;
        edits.push(AttrEdit {
            cell: self.name.clone(),
            pin: None,
            container: None,
            key: key.to_string(),
            value: text.to_string(),
        });
        Ok(())
    }
}
impl Pin {
    /// Mirror an attribute change into the typed field the getters read, so
    /// that `direction`, `function`, `three_state` and `power_down_function`
    /// (and the `*_expr` accessors built on them) see the edit right away —
    /// the way `Cell` mirrors `area`.
    fn mirror_typed_field(&mut self, key: &str, value: &str) {
        let value = Some(value.to_string());
        match key {
            "direction" => self.direction = value,
            "function" => self.function = value,
            "three_state" => self.three_state = value,
            "power_down_function" => self.power_down_function = value,
            _ => {}
        }
    }

    /// Apply the edits already recorded for this pin to a fresh copy.
    fn apply_edits(&mut self) {
        // The edit log is cloned (an `Arc` bump, not a copy) so that the lock
        // guard does not borrow the pin and the typed fields can be updated
        // below.
        let Some(edits) = self.edits.clone() else {
            return;
        };
        let Ok(edits) = edits.lock() else {
            return;
        };
        let Some(cell) = &self.cell_name else {
            return;
        };
        let target = EditTarget::Pin {
            pin: self.name.clone(),
            container: self.container.clone(),
        };
        for edit in edits.for_target(cell, &target) {
            set_attribute_in(&mut self.attributes, &edit.key, &edit.value);
            self.mirror_typed_field(&edit.key, &edit.value);
        }
    }

    /// Apply an attribute change to the in-memory model and record it on the
    /// owning document's edit log.
    fn set_attribute_text(&mut self, key: &str, text: &str) -> PyResult<()> {
        let Some(edits) = self.edits.clone() else {
            // Without a document there is nowhere to record the change, so the
            // edit would be silently lost when the file is written. Refuse.
            return Err(PyRuntimeError::new_err(format!(
                "pin {:?} is not attached to a document; attribute edits cannot be \
                 written back",
                self.name
            )));
        };
        let Some(cell) = self.cell_name.clone() else {
            return Err(PyRuntimeError::new_err(format!(
                "pin {:?} is not attached to a document; attribute edits cannot be \
                 written back",
                self.name
            )));
        };
        set_attribute_in(&mut self.attributes, key, text);
        self.mirror_typed_field(key, text);
        let mut edits = edits
            .lock()
            .map_err(|_| PyRuntimeError::new_err("document edit log is poisoned"))?;
        edits.push(AttrEdit {
            cell,
            pin: Some(self.name.clone()),
            container: self.container.clone(),
            key: key.to_string(),
            value: text.to_string(),
        });
        Ok(())
    }
}
impl Bus {
    /// Mirror an attribute change into the typed fields the getters read,
    /// so `direction`, `function`, `three_state`, `power_down_function`
    /// and `bus_type` (and their `*_expr` accessors) see the edit at once.
    fn mirror_typed_field(&mut self, key: &str, value: &str) {
        let value = Some(value.to_string());
        match key {
            "direction" => self.direction = value,
            "function" => self.function = value,
            "three_state" => self.three_state = value,
            "power_down_function" => self.power_down_function = value,
            "bus_type" => self.bus_type = value,
            _ => {}
        }
    }

    /// Apply the edits already recorded for this bus to a fresh copy.
    fn apply_edits(&mut self) {
        let Some(edits) = self.edits.clone() else {
            return;
        };
        let Ok(edits) = edits.lock() else {
            return;
        };
        let Some(cell) = &self.cell_name else {
            return;
        };
        let target = EditTarget::Container {
            kind: ContainerKind::Bus,
            name: self.data.name.clone(),
        };
        let bus_attributes: Vec<(String, String)> = edits
            .for_target(cell, &target)
            .map(|edit| (edit.key.clone(), edit.value.clone()))
            .collect();
        drop(edits);
        for (key, value) in &bus_attributes {
            set_attribute_in(&mut self.attributes, key, value);
            self.mirror_typed_field(key, value);
        }
    }

    /// Apply an attribute change to the in-memory model and record it on
    /// the owning document's edit log, addressed to the bus group itself.
    fn set_attribute_text(&mut self, key: &str, text: &str) -> PyResult<()> {
        let Some(edits) = self.edits.clone() else {
            return Err(PyRuntimeError::new_err(format!(
                "bus {:?} is not attached to a document; attribute edits cannot be \
                 written back",
                self.data.name
            )));
        };
        let Some(cell) = self.cell_name.clone() else {
            return Err(PyRuntimeError::new_err(format!(
                "bus {:?} is not attached to a document; attribute edits cannot be \
                 written back",
                self.data.name
            )));
        };
        set_attribute_in(&mut self.attributes, key, text);
        self.mirror_typed_field(key, text);
        let mut edits = edits
            .lock()
            .map_err(|_| PyRuntimeError::new_err("document edit log is poisoned"))?;
        edits.push(AttrEdit {
            cell,
            pin: None,
            container: Some((ContainerKind::Bus, self.data.name.clone())),
            key: key.to_string(),
            value: text.to_string(),
        });
        Ok(())
    }
}
impl Bundle {
    /// Mirror an attribute change into the typed fields the getters read.
    fn mirror_typed_field(&mut self, key: &str, value: &str) {
        match key {
            "direction" => self.direction = Some(value.to_string()),
            "function" => self.function = Some(value.to_string()),
            "three_state" => self.three_state = Some(value.to_string()),
            "power_down_function" => self.power_down_function = Some(value.to_string()),
            "members" => {
                self.members = value
                    .split(|ch: char| ch == ',' || ch.is_whitespace())
                    .map(str::trim)
                    .filter(|item| !item.is_empty())
                    .map(ToOwned::to_owned)
                    .collect();
            }
            _ => {}
        }
    }

    /// Apply the edits already recorded for this bundle to a fresh copy.
    fn apply_edits(&mut self) {
        let Some(edits) = self.edits.clone() else {
            return;
        };
        let Ok(edits) = edits.lock() else {
            return;
        };
        let Some(cell) = &self.cell_name else {
            return;
        };
        let target = EditTarget::Container {
            kind: ContainerKind::Bundle,
            name: self.data.name.clone(),
        };
        let bundle_attributes: Vec<(String, String)> = edits
            .for_target(cell, &target)
            .map(|edit| (edit.key.clone(), edit.value.clone()))
            .collect();
        drop(edits);
        for (key, value) in &bundle_attributes {
            set_attribute_in(&mut self.attributes, key, value);
            self.mirror_typed_field(key, value);
        }
    }

    /// Apply an attribute change to the in-memory model and record it on
    /// the owning document's edit log, addressed to the bundle group itself.
    fn set_attribute_text(&mut self, key: &str, text: &str) -> PyResult<()> {
        let Some(edits) = self.edits.clone() else {
            return Err(PyRuntimeError::new_err(format!(
                "bundle {:?} is not attached to a document; attribute edits cannot be \
                 written back",
                self.data.name
            )));
        };
        let Some(cell) = self.cell_name.clone() else {
            return Err(PyRuntimeError::new_err(format!(
                "bundle {:?} is not attached to a document; attribute edits cannot be \
                 written back",
                self.data.name
            )));
        };
        set_attribute_in(&mut self.attributes, key, text);
        self.mirror_typed_field(key, text);
        let mut edits = edits
            .lock()
            .map_err(|_| PyRuntimeError::new_err("document edit log is poisoned"))?;
        edits.push(AttrEdit {
            cell,
            pin: None,
            container: Some((ContainerKind::Bundle, self.data.name.clone())),
            key: key.to_string(),
            value: text.to_string(),
        });
        Ok(())
    }
}
fn attribute_value_text(value: &Bound<'_, PyAny>) -> PyResult<String> {
    if let Ok(text) = value.cast::<PyString>() {
        return Ok(text.to_str()?.to_string());
    }
    // Liberty spells booleans "true"/"false"; a Python bool would otherwise
    // come out as 1/0.
    if let Ok(flag) = value.extract::<bool>() {
        return Ok(if flag { "true" } else { "false" }.to_string());
    }
    if let Ok(number) = value.extract::<f64>() {
        if number.is_finite() && number.fract() == 0.0 && number.abs() < 1e15 {
            return Ok(format!("{}", number as i64));
        }
        return Ok(format!("{number}"));
    }
    Err(PyValueError::new_err(
        "attribute value must be a string, a bool or a number",
    ))
}

fn expr_of(field: &Option<String>) -> PyResult<Option<BooleanExpression>> {
    field.as_deref().map(BooleanExpression::build).transpose()
}

fn filter_timing_arcs<T: 'static>(
    owner: &Shared<T>,
    arcs: fn(&T) -> &Vec<TimingArcData>,
    related_pin: Option<&str>,
    timing_type: Option<&str>,
    when: Option<&str>,
) -> PyResult<Vec<TimingArc>> {
    let when_filter = WhenFilter::new(when).map_err(PyValueError::new_err)?;
    Ok(arcs(owner)
        .iter()
        .enumerate()
        .filter(|(_, arc)| {
            matches_opt_opt(related_pin, arc.related_pin.as_deref())
                && matches_opt_opt(timing_type, arc.timing_type.as_deref())
                && when_filter.matches(arc.when.as_deref())
        })
        .map(|(index, _)| owner.child(arcs, index))
        .map(TimingArc::from)
        .collect())
}

fn parse_error_to_py(err: ParseError) -> PyErr {
    PyValueError::new_err(err.to_string())
}

fn parse_load_error_to_py(err: ParseLoadError) -> PyErr {
    match err {
        ParseLoadError::Memory { .. } => PyMemoryError::new_err(err.to_string()),
        _ => PyValueError::new_err(err.to_string()),
    }
}

fn cell_lookup_error_to_py(err: CellLookupError) -> PyErr {
    match err {
        CellLookupError::Unknown(_) => PyKeyError::new_err(err.to_string()),
        _ => PyValueError::new_err(err.to_string()),
    }
}

fn cell_source_error_to_py(err: CellSourceError) -> PyErr {
    PyKeyError::new_err(err.to_string())
}

fn write_error_to_py(err: WriteError) -> PyErr {
    match err {
        WriteError::NoSource => PyValueError::new_err(
            "this document has no source file; only documents parsed from a \
             file can be written back",
        ),
        WriteError::Io(message) => PyValueError::new_err(message),
        WriteError::Changed(message) => PyValueError::new_err(message),
        WriteError::Poisoned => PyValueError::new_err("document edit log is poisoned"),
        WriteError::Invalid(message) => PyValueError::new_err(message),
        WriteError::Parse(err) => parse_error_to_py(err),
        other => PyValueError::new_err(other.to_string()),
    }
}
