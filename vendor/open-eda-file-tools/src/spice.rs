//! Python bindings for the structural SPICE reader in
//! `open_eda_file_tools_core::spice`. The pyo3 layer only converts and
//! exposes the core model; all parsing lives in the shared
//! `spice-netlist-syntax` crate behind the core.

use open_eda_file_tools_core::spice::{self, Dialect};
use pyo3::exceptions::{PyOSError, PyValueError};
use pyo3::prelude::*;
use std::io;
use std::path::PathBuf;

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct SpiceParam(spice::ParamData);

#[pymethods]
impl SpiceParam {
    #[getter]
    fn name(&self) -> &str {
        &self.0.name
    }

    #[getter]
    fn value(&self) -> &str {
        &self.0.value
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct SpiceInstance(spice::InstanceData);

#[pymethods]
impl SpiceInstance {
    #[getter]
    fn name(&self) -> &str {
        &self.0.name
    }

    #[getter]
    fn kind(&self) -> String {
        self.0.kind.to_string()
    }

    #[getter]
    fn positional(&self) -> &[String] {
        &self.0.positional
    }

    #[getter]
    fn nodes(&self) -> &[String] {
        &self.0.nodes
    }

    #[getter]
    fn model_or_value(&self) -> Option<&str> {
        self.0.model_or_value.as_deref()
    }

    fn params(&self) -> Vec<SpiceParam> {
        self.0.params.iter().cloned().map(SpiceParam).collect()
    }

    #[getter]
    fn line(&self) -> usize {
        self.0.line
    }

    #[getter]
    fn end_line(&self) -> usize {
        self.0.end_line
    }

    #[getter]
    fn source(&self) -> &str {
        self.0.source()
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct SpiceDirective(spice::DirectiveData);

#[pymethods]
impl SpiceDirective {
    #[getter]
    fn name(&self) -> &str {
        &self.0.name
    }

    #[getter]
    fn args(&self) -> &[String] {
        &self.0.args
    }

    fn params(&self) -> Vec<SpiceParam> {
        self.0.params.iter().cloned().map(SpiceParam).collect()
    }

    #[getter]
    fn line(&self) -> usize {
        self.0.line
    }

    #[getter]
    fn end_line(&self) -> usize {
        self.0.end_line
    }

    #[getter]
    fn source(&self) -> &str {
        self.0.source()
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct SpiceSubckt(spice::SubcktData);

#[pymethods]
impl SpiceSubckt {
    #[getter]
    fn name(&self) -> &str {
        &self.0.name
    }

    #[getter]
    fn ports(&self) -> &[String] {
        &self.0.ports
    }

    fn params(&self) -> Vec<SpiceParam> {
        self.0.params.iter().cloned().map(SpiceParam).collect()
    }

    fn instances(&self) -> Vec<SpiceInstance> {
        self.0
            .instances
            .iter()
            .cloned()
            .map(SpiceInstance)
            .collect()
    }

    fn directives(&self) -> Vec<SpiceDirective> {
        self.0
            .directives
            .iter()
            .cloned()
            .map(SpiceDirective)
            .collect()
    }

    #[getter]
    fn ends_name(&self) -> Option<&str> {
        self.0.ends_name.as_deref()
    }

    #[getter]
    fn ends_line(&self) -> Option<usize> {
        self.0.ends_line
    }

    #[getter]
    fn line(&self) -> usize {
        self.0.line
    }

    #[getter]
    fn end_line(&self) -> usize {
        self.0.end_line
    }

    #[getter]
    fn source(&self) -> &str {
        self.0.source()
    }
}

#[pyclass(skip_from_py_object)]
#[derive(Clone)]
pub struct SpiceFile(spice::SpiceFile);

#[pymethods]
impl SpiceFile {
    #[getter]
    fn source(&self) -> &str {
        self.0.source()
    }

    #[getter]
    fn digest(&self) -> &str {
        self.0
            .digest
            .as_deref()
            .expect("file parser must return a digest")
    }

    #[getter]
    fn title(&self) -> Option<&str> {
        self.0.title.as_deref()
    }

    #[getter]
    fn dialect(&self) -> &'static str {
        self.0.dialect.as_str()
    }

    fn subckts(&self) -> Vec<SpiceSubckt> {
        self.0.subckts.iter().cloned().map(SpiceSubckt).collect()
    }

    fn instances(&self) -> Vec<SpiceInstance> {
        self.0
            .instances
            .iter()
            .cloned()
            .map(SpiceInstance)
            .collect()
    }

    fn directives(&self) -> Vec<SpiceDirective> {
        self.0
            .directives
            .iter()
            .cloned()
            .map(SpiceDirective)
            .collect()
    }
}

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

#[pyfunction]
#[pyo3(signature = (path, dialect=None))]
fn parse_spice(py: Python<'_>, path: PathBuf, dialect: Option<&str>) -> PyResult<SpiceFile> {
    let dialect = match dialect {
        None => None,
        Some(value) if value.eq_ignore_ascii_case("auto") => None,
        Some(value) => Some(
            Dialect::parse(value)
                .ok_or_else(|| PyValueError::new_err(format!("unknown SPICE dialect {value:?}")))?,
        ),
    };
    py.detach(|| spice::parse(&path, dialect))
        .map(SpiceFile)
        .map_err(core_error_to_py)
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<SpiceParam>()?;
    m.add_class::<SpiceDirective>()?;
    m.add_class::<SpiceInstance>()?;
    m.add_class::<SpiceSubckt>()?;
    m.add_class::<SpiceFile>()?;
    m.add_function(wrap_pyfunction!(parse_spice, m)?)?;
    Ok(())
}
