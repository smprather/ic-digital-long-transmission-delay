//! Python bindings for the nutmeg reader in
//! `open_eda_file_tools_core::nutmeg`. The pyo3 layer only converts
//! and exposes the core model; all parsing and measurement logic
//! lives in the core.

use open_eda_file_tools_core::nutmeg::{self, Direction, Sample, Values};
use pyo3::create_exception;
use pyo3::exceptions::{
    PyIndexError, PyKeyError, PyLookupError, PyOSError, PyTypeError, PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyComplex, PyList};
use std::io;
use std::path::PathBuf;
use std::sync::Arc;

create_exception!(
    _native,
    NoEventError,
    PyLookupError,
    "No threshold-crossing event exists in the measured window."
);

fn core_error_to_py(err: open_eda_file_tools_core::Error) -> PyErr {
    match err {
        open_eda_file_tools_core::Error::Io(io_err)
            if io_err.kind() == io::ErrorKind::InvalidData =>
        {
            PyValueError::new_err(io_err.to_string())
        }
        open_eda_file_tools_core::Error::Io(io_err) => PyOSError::new_err(io_err.to_string()),
        open_eda_file_tools_core::Error::Message(message) => PyValueError::new_err(message),
        other => PyValueError::new_err(other.to_string()),
    }
}

fn parse_direction(value: &str) -> PyResult<Direction> {
    Direction::parse(value).ok_or_else(|| {
        PyValueError::new_err(format!(
            "unknown direction {value:?}: expected \"rise\", \"fall\", or \"cross\""
        ))
    })
}

fn sample_to_py<'py>(py: Python<'py>, sample: &Sample) -> Bound<'py, PyAny> {
    match sample {
        Sample::Real(value) => value
            .into_pyobject(py)
            .expect("float conversion cannot fail")
            .to_owned()
            .into_any(),
        Sample::Complex(real, imag) => PyComplex::from_doubles(py, *real, *imag).into_any(),
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct NutmegVariable(nutmeg::Variable);

#[pymethods]
impl NutmegVariable {
    #[getter]
    fn name(&self) -> &str {
        &self.0.name
    }

    #[getter]
    fn kind(&self) -> &str {
        &self.0.kind
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct NutmegSeries(nutmeg::Series);

#[pymethods]
impl NutmegSeries {
    #[getter]
    fn name(&self) -> &str {
        &self.0.name
    }

    #[getter]
    fn kind(&self) -> &str {
        &self.0.kind
    }

    #[getter]
    fn axis_name(&self) -> &str {
        &self.0.axis_name
    }

    fn values<'py>(&self, py: Python<'py>) -> Bound<'py, PyList> {
        let items: Vec<Bound<'_, PyAny>> = (0..self.0.len())
            .map(|index| match self.0.values() {
                Values::Real(values) => sample_to_py(py, &Sample::Real(values[index])),
                Values::Complex(values) => {
                    sample_to_py(py, &Sample::Complex(values[index].0, values[index].1))
                }
            })
            .collect();
        PyList::new(py, items).expect("list creation cannot fail")
    }

    fn axis_values(&self) -> Vec<f64> {
        self.0.axis_values().to_vec()
    }

    fn value_at<'py>(&self, py: Python<'py>, x: f64) -> PyResult<Bound<'py, PyAny>> {
        let sample = self.0.value_at(x).map_err(core_error_to_py)?;
        Ok(sample_to_py(py, &sample))
    }

    #[pyo3(signature = (threshold, direction = "cross", start = None, stop = None))]
    fn event(
        &self,
        threshold: f64,
        direction: &str,
        start: Option<f64>,
        stop: Option<f64>,
    ) -> PyResult<f64> {
        let direction = parse_direction(direction)?;
        let found = self
            .0
            .event(threshold, direction, start, stop)
            .map_err(core_error_to_py)?;
        match found {
            Some(position) => Ok(position),
            None => Err(NoEventError::new_err(format!(
                "no {} crossing of {threshold} for series {:?} in window [{}, {}]",
                direction.as_str(),
                self.0.name,
                start.map_or("axis start".to_owned(), |value| value.to_string()),
                stop.map_or("axis end".to_owned(), |value| value.to_string()),
            ))),
        }
    }

    #[pyo3(signature = (threshold, direction = "cross", start = None, stop = None))]
    fn all_events(
        &self,
        threshold: f64,
        direction: &str,
        start: Option<f64>,
        stop: Option<f64>,
    ) -> PyResult<Vec<f64>> {
        let direction = parse_direction(direction)?;
        self.0
            .all_events(threshold, direction, start, stop)
            .map_err(core_error_to_py)
    }

    fn minimum(&self) -> PyResult<f64> {
        self.0.minimum().map_err(core_error_to_py)
    }

    fn maximum(&self) -> PyResult<f64> {
        self.0.maximum().map_err(core_error_to_py)
    }

    fn first<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let sample = self.0.first().map_err(core_error_to_py)?;
        Ok(sample_to_py(py, &sample))
    }

    fn last<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let sample = self.0.last().map_err(core_error_to_py)?;
        Ok(sample_to_py(py, &sample))
    }

    fn magnitude(&self) -> PyResult<NutmegSeries> {
        self.0
            .magnitude()
            .map(NutmegSeries)
            .map_err(core_error_to_py)
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct NutmegPlot(Arc<nutmeg::Plot>);

#[pymethods]
impl NutmegPlot {
    #[getter]
    fn name(&self) -> &str {
        &self.0.name
    }

    #[getter]
    fn complex(&self) -> bool {
        self.0.complex
    }

    #[getter]
    fn points(&self) -> usize {
        self.0.points
    }

    fn variables(&self) -> Vec<NutmegVariable> {
        self.0
            .variables
            .iter()
            .cloned()
            .map(NutmegVariable)
            .collect()
    }

    fn variable(&self, name: &str) -> PyResult<NutmegSeries> {
        let index = self
            .0
            .variable_index(name)
            .ok_or_else(|| PyKeyError::new_err(name.to_owned()))?;
        Ok(NutmegSeries(
            self.0.series(index).expect("variable_index is in range"),
        ))
    }

    fn series(&self, index: usize) -> PyResult<NutmegSeries> {
        self.0.series(index).map(NutmegSeries).ok_or_else(|| {
            PyIndexError::new_err(format!(
                "variable index {index} out of range for {} variables",
                self.0.variables.len()
            ))
        })
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct NutmegFile {
    title: Option<String>,
    date: Option<String>,
    plots: Vec<Arc<nutmeg::Plot>>,
}

impl NutmegFile {
    fn from_core(file: nutmeg::NutmegFile) -> Self {
        Self {
            title: file.title,
            date: file.date,
            plots: file.plots.into_iter().map(Arc::new).collect(),
        }
    }
}

#[pymethods]
impl NutmegFile {
    #[getter]
    fn title(&self) -> Option<&str> {
        self.title.as_deref()
    }

    #[getter]
    fn date(&self) -> Option<&str> {
        self.date.as_deref()
    }

    fn plots(&self) -> Vec<NutmegPlot> {
        self.plots.iter().cloned().map(NutmegPlot).collect()
    }

    fn plot(&self, selector: Bound<'_, PyAny>) -> PyResult<NutmegPlot> {
        if selector.is_instance_of::<PyBool>() {
            return Err(PyTypeError::new_err(
                "plot selector must be an int index or a str name, not bool",
            ));
        }
        if let Ok(index) = selector.extract::<i64>() {
            if index < 0 || index as usize >= self.plots.len() {
                return Err(PyIndexError::new_err(format!(
                    "plot index {index} out of range for {} plots",
                    self.plots.len()
                )));
            }
            return Ok(NutmegPlot(self.plots[index as usize].clone()));
        }
        if let Ok(name) = selector.extract::<String>() {
            let found = self
                .plots
                .iter()
                .rposition(|plot| plot.name == name)
                .ok_or_else(|| PyKeyError::new_err(name.clone()))?;
            return Ok(NutmegPlot(self.plots[found].clone()));
        }
        Err(PyTypeError::new_err(
            "plot selector must be an int index or a str name",
        ))
    }
}

#[pyfunction]
fn parse_nutmeg(py: Python<'_>, path: PathBuf) -> PyResult<NutmegFile> {
    py.detach(|| nutmeg::parse_file(&path))
        .map(NutmegFile::from_core)
        .map_err(core_error_to_py)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<NutmegVariable>()?;
    m.add_class::<NutmegSeries>()?;
    m.add_class::<NutmegPlot>()?;
    m.add_class::<NutmegFile>()?;
    m.add("NoEventError", m.py().get_type::<NoEventError>())?;
    m.add_function(wrap_pyfunction!(parse_nutmeg, m)?)?;
    Ok(())
}
