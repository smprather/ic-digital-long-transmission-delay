//! Python classes over the core cell-LEF model.

use pyo3::exceptions::{PyKeyError, PyTypeError, PyValueError};
use pyo3::prelude::*;

use std::collections::{BTreeMap, HashSet};
use std::path::PathBuf;
use std::sync::Arc;

use open_eda_file_tools_core::lef::{
    CutClassData, LayerData, LayerDirection, LayerKind, LefError, LibraryData, MacroData,
    MinimumCutDirection, PinData, PolygonData, PortData, RectData, ViaDef, ViaGeometry,
    parse_library_with_technology,
};

fn lef_error_to_py(err: LefError) -> PyErr {
    match err {
        LefError::Io(err) => PyErr::from(err),
        LefError::Value(msg) => PyValueError::new_err(msg),
    }
}

/// Render an optional string the way Python's own `repr` would.
fn optional_repr(value: Option<&str>) -> String {
    match value {
        Some(text) => format!("{text:?}"),
        None => "None".to_string(),
    }
}

#[pyclass(frozen, name = "LefRect", module = "lef_tools")]
pub struct LefRect {
    inner: Arc<RectData>,
}

#[pymethods]
impl LefRect {
    #[getter]
    fn layer(&self) -> String {
        self.inner.layer.clone()
    }

    #[getter]
    fn x0_microns(&self) -> f64 {
        self.inner.x0
    }

    #[getter]
    fn y0_microns(&self) -> f64 {
        self.inner.y0
    }

    #[getter]
    fn x1_microns(&self) -> f64 {
        self.inner.x1
    }

    #[getter]
    fn y1_microns(&self) -> f64 {
        self.inner.y1
    }

    fn __repr__(&self) -> String {
        format!(
            "LefRect(layer={:?}, x0_microns={}, y0_microns={}, x1_microns={}, y1_microns={})",
            self.inner.layer, self.inner.x0, self.inner.y0, self.inner.x1, self.inner.y1
        )
    }
}

/// One pin-port polygon, in LEF microns.
#[pyclass(frozen, get_all, skip_from_py_object, module = "lef_tools")]
#[derive(Clone)]
pub struct LefPolygon {
    layer: String,
    mask: Option<u8>,
    bbox: (f64, f64, f64, f64),
    points: Vec<(f64, f64)>,
}

impl From<&PolygonData> for LefPolygon {
    fn from(polygon: &PolygonData) -> Self {
        let [x0, y0, x1, y1] = polygon.bbox;
        Self {
            layer: polygon.layer.clone(),
            mask: polygon.mask,
            bbox: (x0, y0, x1, y1),
            points: polygon.points.clone(),
        }
    }
}

#[pyclass(frozen, name = "LefPort", module = "lef_tools")]
pub struct LefPort {
    inner: Arc<PortData>,
}

#[pymethods]
impl LefPort {
    fn rects(&self) -> Vec<LefRect> {
        self.inner
            .rects
            .iter()
            .map(|rect| LefRect {
                inner: Arc::clone(rect),
            })
            .collect()
    }

    fn polygons(&self) -> Vec<LefPolygon> {
        self.inner.polygons.iter().map(LefPolygon::from).collect()
    }

    fn layers(&self) -> Vec<String> {
        let mut layers: Vec<String> = Vec::new();
        for layer in self
            .inner
            .rects
            .iter()
            .map(|rect| &rect.layer)
            .chain(self.inner.polygons.iter().map(|polygon| &polygon.layer))
        {
            if !layers.contains(layer) {
                layers.push(layer.clone());
            }
        }
        layers
    }

    #[getter]
    fn has_unsupported_geometry(&self) -> bool {
        self.inner.unsupported
    }

    fn __repr__(&self) -> String {
        format!(
            "LefPort(rects={}, polygons={}, has_unsupported_geometry={})",
            self.inner.rects.len(),
            self.inner.polygons.len(),
            if self.inner.unsupported {
                "True"
            } else {
                "False"
            }
        )
    }
}

#[pyclass(frozen, name = "LefPin", module = "lef_tools")]
pub struct LefPin {
    inner: Arc<PinData>,
}

#[pymethods]
impl LefPin {
    #[getter]
    fn name(&self) -> String {
        self.inner.name.clone()
    }

    #[getter]
    fn direction(&self) -> Option<String> {
        self.inner.direction.clone()
    }

    #[getter]
    #[pyo3(name = "use")]
    fn use_kind(&self) -> Option<String> {
        self.inner.use_kind.clone()
    }

    fn ports(&self) -> Vec<LefPort> {
        self.inner
            .ports
            .iter()
            .map(|port| LefPort {
                inner: Arc::clone(port),
            })
            .collect()
    }

    fn __repr__(&self) -> String {
        format!(
            "LefPin(name={:?}, direction={}, use={}, ports={})",
            self.inner.name,
            optional_repr(self.inner.direction.as_deref()),
            optional_repr(self.inner.use_kind.as_deref()),
            self.inner.ports.len()
        )
    }
}

#[pyclass(frozen, name = "LefMacro", module = "lef_tools")]
pub struct LefMacro {
    inner: Arc<MacroData>,
}

#[pymethods]
impl LefMacro {
    #[getter]
    fn name(&self) -> String {
        self.inner.name.clone()
    }

    #[getter]
    fn width_microns(&self) -> f64 {
        self.inner.width
    }

    #[getter]
    fn height_microns(&self) -> f64 {
        self.inner.height
    }
    #[getter]
    fn has_size(&self) -> bool {
        self.inner.has_size
    }

    #[getter]
    fn origin_x_microns(&self) -> f64 {
        self.inner.origin_x
    }

    #[getter]
    fn origin_y_microns(&self) -> f64 {
        self.inner.origin_y
    }

    fn pin_names(&self) -> Vec<String> {
        self.inner
            .pins()
            .iter()
            .map(|pin| pin.name.clone())
            .collect()
    }

    fn pins(&self) -> Vec<LefPin> {
        self.inner
            .pins()
            .iter()
            .map(|pin| LefPin {
                inner: Arc::clone(pin),
            })
            .collect()
    }

    fn pin(&self, name: &str) -> PyResult<LefPin> {
        match self.inner.pin(name) {
            Some(pin) => Ok(LefPin {
                inner: Arc::clone(pin),
            }),
            None => Err(PyKeyError::new_err(name.to_string())),
        }
    }

    fn __repr__(&self) -> String {
        format!(
            "LefMacro(name={:?}, width_microns={}, height_microns={}, pins={})",
            self.inner.name,
            self.inner.width,
            self.inner.height,
            self.inner.pins().len()
        )
    }
}

/// One technology layer in LEF stack order.
#[pyclass(frozen, module = "lef_tools")]
pub struct LefLayer {
    inner: LayerData,
}

impl From<&LayerData> for LefLayer {
    fn from(layer: &LayerData) -> Self {
        Self {
            inner: layer.clone(),
        }
    }
}

#[pymethods]
impl LefLayer {
    #[getter]
    fn name(&self) -> &str {
        &self.inner.name
    }

    #[getter]
    fn kind(&self) -> &str {
        match &self.inner.kind {
            LayerKind::Routing => "ROUTING",
            LayerKind::Cut => "CUT",
            LayerKind::Masterslice => "MASTERSLICE",
            LayerKind::Overlap => "OVERLAP",
            LayerKind::Implant => "IMPLANT",
            LayerKind::Other(value) => value,
        }
    }

    #[getter]
    fn lef58_type(&self) -> Option<&str> {
        self.inner.lef58_type.as_deref()
    }

    #[getter]
    fn stack_index(&self) -> u16 {
        self.inner.stack_index
    }

    #[getter]
    fn routing_order(&self) -> Option<u16> {
        self.inner.routing_order
    }

    #[getter]
    fn cut_order(&self) -> Option<u16> {
        self.inner.cut_order
    }

    #[getter]
    fn direction(&self) -> Option<&'static str> {
        self.inner.direction.map(|direction| match direction {
            LayerDirection::Horizontal => "HORIZONTAL",
            LayerDirection::Vertical => "VERTICAL",
            LayerDirection::Diag45 => "DIAG45",
            LayerDirection::Diag135 => "DIAG135",
        })
    }

    #[getter]
    fn width_um(&self) -> Option<f64> {
        self.inner.width_um
    }

    #[getter]
    fn min_width_um(&self) -> Option<f64> {
        self.inner.min_width_um
    }

    #[getter]
    fn pitch_x_um(&self) -> Option<f64> {
        self.inner.pitch_x_um
    }

    #[getter]
    fn pitch_y_um(&self) -> Option<f64> {
        self.inner.pitch_y_um
    }

    #[getter]
    fn offset_x_um(&self) -> Option<f64> {
        self.inner.offset_x_um
    }

    #[getter]
    fn offset_y_um(&self) -> Option<f64> {
        self.inner.offset_y_um
    }

    /// The first unqualified SPACING in microns, or None for table-only spacing.
    #[getter]
    fn spacing_um(&self) -> Option<f64> {
        self.inner.spacing_um
    }

    /// The PARALLELRUNLENGTH table, if the layer defines one.
    #[getter]
    fn spacing_table(&self) -> Option<LefSpacingTable> {
        self.inner
            .spacing_table
            .as_ref()
            .map(|table| LefSpacingTable {
                widths_um: table.widths_um().to_vec(),
                parallel_run_lengths_um: table.parallel_run_lengths_um().to_vec(),
                spacings_um: table.spacings_um().to_vec(),
            })
    }

    /// SPACINGTABLE kinds whose rules are unavailable to the lookup.
    #[getter]
    fn unsupported_spacing_tables(&self) -> Vec<String> {
        self.inner.unsupported_spacing_tables.clone()
    }

    /// Minimum-cut rules in declaration order, including their qualifiers.
    #[getter]
    fn minimum_cut_rules(&self) -> Vec<LefMinimumCutRule> {
        self.inner
            .minimum_cut_rules
            .iter()
            .map(|rule| LefMinimumCutRule {
                num_cuts: rule.num_cuts,
                width_um: rule.width_um,
                within_um: rule.within_um,
                direction: rule.direction.map(|direction| match direction {
                    MinimumCutDirection::Above => "FROMABOVE",
                    MinimumCutDirection::Below => "FROMBELOW",
                }),
                length_um: rule.length_um,
                length_within_um: rule.length_within_um,
            })
            .collect()
    }

    /// `LEF58_CUTCLASS` cut sizes in declaration order.
    #[getter]
    fn cut_classes(&self) -> Vec<LefCutClass> {
        self.inner
            .cut_classes
            .iter()
            .map(LefCutClass::from)
            .collect()
    }

    /// Look up parallel spacing in microns, using scalar SPACING as a fallback.
    fn min_spacing(&self, width_um: f64, parallel_run_um: f64) -> Option<f64> {
        self.inner.min_spacing(width_um, parallel_run_um)
    }

    /// Maximum applicable cut count for a via directly on a wire, or one.
    fn min_cuts(&self, width_um: f64) -> u32 {
        self.inner.min_cuts(width_um)
    }

    #[getter]
    fn sheet_resistance(&self) -> Option<f64> {
        self.inner.sheet_resistance
    }

    #[getter]
    fn cut_resistance(&self) -> Option<f64> {
        self.inner.cut_resistance
    }

    #[getter]
    fn thickness_um(&self) -> Option<f64> {
        self.inner.thickness_um
    }
}

/// One PARALLELRUNLENGTH spacing grid, with dimensions in microns.
#[pyclass(frozen, get_all, module = "lef_tools")]
pub struct LefSpacingTable {
    widths_um: Vec<f64>,
    parallel_run_lengths_um: Vec<f64>,
    spacings_um: Vec<Vec<f64>>,
}

/// One MINIMUMCUT rule, with dimensions in microns.
#[pyclass(frozen, get_all, module = "lef_tools")]
pub struct LefMinimumCutRule {
    num_cuts: u32,
    width_um: f64,
    within_um: Option<f64>,
    direction: Option<&'static str>,
    length_um: Option<f64>,
    length_within_um: Option<f64>,
}

/// One `LEF58_CUTCLASS` cut size, with dimensions in microns.
#[pyclass(frozen, get_all, skip_from_py_object, module = "lef_tools")]
#[derive(Clone)]
pub struct LefCutClass {
    name: String,
    width_um: f64,
    length_um: Option<f64>,
}

impl From<&CutClassData> for LefCutClass {
    fn from(cut_class: &CutClassData) -> Self {
        Self {
            name: cut_class.name.clone(),
            width_um: cut_class.width_um,
            length_um: cut_class.length_um,
        }
    }
}

/// A via rectangle or polygon, in LEF microns.
#[pyclass(frozen, get_all, skip_from_py_object, module = "lef_tools")]
#[derive(Clone)]
pub struct LefViaGeometry {
    mask: Option<u8>,
    bbox: (f64, f64, f64, f64),
    points: Vec<(f64, f64)>,
}

impl From<&ViaGeometry> for LefViaGeometry {
    fn from(shape: &ViaGeometry) -> Self {
        let [x0, y0, x1, y1] = shape.bbox;
        Self {
            mask: shape.mask,
            bbox: (x0, y0, x1, y1),
            points: shape.points.clone(),
        }
    }
}

/// Shapes declared on one layer of a via.
#[pyclass(frozen, get_all, module = "lef_tools")]
pub struct LefViaLayer {
    name: String,
    shapes: Vec<LefViaGeometry>,
}

/// Compact representation of a generated array of cuts, in LEF microns.
#[pyclass(frozen, get_all, module = "lef_tools")]
pub struct LefViaCutArray {
    cut_layer: String,
    rows: u32,
    cols: u32,
    cut_w: f64,
    cut_h: f64,
    pitch_x: f64,
    pitch_y: f64,
    first_center_x: f64,
    first_center_y: f64,
}

/// One fixed or generated technology via.
#[pyclass(frozen, module = "lef_tools")]
pub struct LefVia {
    library: Arc<LibraryData>,
    index: usize,
}

impl LefVia {
    fn data(&self) -> &ViaDef {
        &self.library.vias()[self.index]
    }
}

#[pymethods]
impl LefVia {
    #[getter]
    fn name(&self) -> &str {
        &self.data().name
    }

    #[getter]
    fn is_default(&self) -> bool {
        self.data().is_default
    }

    #[getter]
    fn rule(&self) -> Option<&str> {
        self.data().rule.as_deref()
    }

    #[getter]
    fn resistance(&self) -> Option<f64> {
        self.data().resistance
    }

    #[getter]
    fn pattern(&self) -> Option<&str> {
        self.data().pattern.as_deref()
    }

    #[getter]
    fn layers(&self) -> Vec<LefViaLayer> {
        self.data()
            .layers
            .iter()
            .map(|layer| LefViaLayer {
                name: layer.name.clone(),
                shapes: layer.shapes.iter().map(LefViaGeometry::from).collect(),
            })
            .collect()
    }

    #[getter]
    fn cut_array(&self) -> Option<LefViaCutArray> {
        self.data().cut_array.as_ref().map(|array| LefViaCutArray {
            cut_layer: array.cut_layer.clone(),
            rows: array.rows,
            cols: array.cols,
            cut_w: array.cut_w,
            cut_h: array.cut_h,
            pitch_x: array.pitch_x,
            pitch_y: array.pitch_y,
            first_center_x: array.first_center_x,
            first_center_y: array.first_center_y,
        })
    }

    #[getter]
    fn bot_routing_layer(&self) -> Option<&str> {
        self.data().bot_routing_layer.as_deref()
    }

    #[getter]
    fn cut_layer(&self) -> Option<&str> {
        self.data().cut_layer.as_deref()
    }

    #[getter]
    fn top_routing_layer(&self) -> Option<&str> {
        self.data().top_routing_layer.as_deref()
    }
}

#[pyclass(frozen, name = "LefLibrary", module = "lef_tools")]
pub struct LefLibrary {
    inner: Arc<LibraryData>,
}

#[pymethods]
impl LefLibrary {
    #[getter]
    fn digests(&self) -> &BTreeMap<PathBuf, String> {
        self.inner.digests()
    }

    fn macro_names(&self) -> Vec<String> {
        self.inner
            .macros()
            .iter()
            .map(|item| item.name.clone())
            .collect()
    }

    fn macros(&self) -> Vec<LefMacro> {
        self.inner
            .macros()
            .iter()
            .map(|item| LefMacro {
                inner: Arc::clone(item),
            })
            .collect()
    }

    #[pyo3(name = "macro")]
    fn get_macro(&self, name: &str) -> PyResult<LefMacro> {
        match self.inner.macro_by_name(name) {
            Some(cell) => Ok(LefMacro {
                inner: Arc::clone(cell),
            }),
            None => Err(PyKeyError::new_err(name.to_string())),
        }
    }

    fn duplicate_macro_names(&self) -> Vec<String> {
        self.inner.duplicate_macro_names().to_vec()
    }

    /// Technology layers in first-declaration stack order.
    fn layers(&self) -> Vec<LefLayer> {
        self.inner.layers().iter().map(LefLayer::from).collect()
    }

    /// Look up a technology layer by its case-sensitive name.
    fn layer(&self, name: &str) -> PyResult<LefLayer> {
        self.inner
            .layer(name)
            .map(LefLayer::from)
            .ok_or_else(|| PyKeyError::new_err(name.to_owned()))
    }

    /// Technology vias in first-seen order.
    fn vias(&self) -> Vec<LefVia> {
        (0..self.inner.vias().len())
            .map(|index| LefVia {
                library: Arc::clone(&self.inner),
                index,
            })
            .collect()
    }

    fn __repr__(&self) -> String {
        format!("LefLibrary(macros={})", self.inner.macros().len())
    }
}

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

fn extract_paths(paths: &Bound<'_, PyAny>) -> PyResult<Vec<PathBuf>> {
    if let Ok(single) = paths.extract::<PathBuf>() {
        return Ok(vec![single]);
    }
    paths.extract::<Vec<PathBuf>>().map_err(|_| {
        PyTypeError::new_err("paths must be a path or a sequence of paths".to_string())
    })
}

#[pyfunction]
#[pyo3(signature = (paths, *, macros = None))]
pub fn parse_lef(
    py: Python<'_>,
    paths: &Bound<'_, PyAny>,
    macros: Option<Vec<String>>,
) -> PyResult<LefLibrary> {
    let paths = extract_paths(paths)?;
    if paths.is_empty() {
        return Err(PyValueError::new_err("no LEF paths given"));
    }
    let selection: Option<HashSet<String>> = macros.map(|names| names.into_iter().collect());
    let data = py
        .detach(|| parse_library_with_technology(&paths, selection.as_ref()))
        .map_err(lef_error_to_py)?;
    Ok(LefLibrary {
        inner: Arc::new(data),
    })
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<LefLibrary>()?;
    m.add_class::<LefLayer>()?;
    m.add_class::<LefSpacingTable>()?;
    m.add_class::<LefMinimumCutRule>()?;
    m.add_class::<LefVia>()?;
    m.add_class::<LefViaLayer>()?;
    m.add_class::<LefViaGeometry>()?;
    m.add_class::<LefViaCutArray>()?;
    m.add_class::<LefMacro>()?;
    m.add_class::<LefPin>()?;
    m.add_class::<LefPort>()?;
    m.add_class::<LefPolygon>()?;
    m.add_class::<LefCutClass>()?;
    m.add_class::<LefRect>()?;
    m.add_function(wrap_pyfunction!(parse_lef, m)?)?;
    Ok(())
}
