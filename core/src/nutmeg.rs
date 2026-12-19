//! Nutmeg (ngspice raw output) reader and analog series measurements.
//!
//! Parses modern ngspice raw files: an ASCII header, then either ASCII
//! `Values:` or a `Binary:` section of little-endian doubles, in real
//! or complex plots, with every plot in the file kept in order. Values
//! stay exactly as written; nothing is resampled or evaluated.
//!
//! Measurements (`value_at`, `event`, extrema) never clamp,
//! extrapolate, or guess. A singular `event` that finds no event
//! returns `Ok(None)` here; the Python binding maps that to its typed
//! `NoEventError`. `Err` always means the measurement cannot be made.

use std::path::Path;

use crate::Error;

/// Direction of a threshold pass for [`Series::event`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Direction {
    /// The value increases as the axis increases.
    Rise,
    /// The value decreases as the axis increases.
    Fall,
    /// A pass in either direction.
    Cross,
}

impl Direction {
    /// Parse `"rise"`, `"fall"`, or `"cross"` (any case).
    #[must_use]
    pub fn parse(value: &str) -> Option<Self> {
        if value.eq_ignore_ascii_case("rise") {
            Some(Self::Rise)
        } else if value.eq_ignore_ascii_case("fall") {
            Some(Self::Fall)
        } else if value.eq_ignore_ascii_case("cross") {
            Some(Self::Cross)
        } else {
            None
        }
    }

    /// Stable lowercase name.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Rise => "rise",
            Self::Fall => "fall",
            Self::Cross => "cross",
        }
    }
}

/// One variable column of point values, exactly as written.
#[derive(Debug, Clone, PartialEq)]
pub enum Values {
    /// Real values, one per point.
    Real(Vec<f64>),
    /// Complex values as `(real, imag)` pairs, one per point.
    Complex(Vec<(f64, f64)>),
}

impl Values {
    /// Number of points in the column.
    #[must_use]
    pub fn len(&self) -> usize {
        match self {
            Self::Real(values) => values.len(),
            Self::Complex(values) => values.len(),
        }
    }

    /// Whether the column has no points.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Whether this column holds complex values.
    #[must_use]
    pub fn is_complex(&self) -> bool {
        matches!(self, Self::Complex(_))
    }

    fn sample_at(&self, index: usize) -> Sample {
        match self {
            Self::Real(values) => Sample::Real(values[index]),
            Self::Complex(values) => Sample::Complex(values[index].0, values[index].1),
        }
    }
}

/// One measured sample: a value, or a complex value for complex plots.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Sample {
    /// A real value.
    Real(f64),
    /// A complex value as `(real, imag)`.
    Complex(f64, f64),
}

/// One variable declared in a plot header. `kind` is the type word as
/// written (`voltage`, `current`, `time`, ...), never normalized.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Variable {
    /// Variable name as written.
    pub name: String,
    /// Type word as written.
    pub kind: String,
}

/// One plot section of a nutmeg file.
#[derive(Debug, Clone, PartialEq)]
pub struct Plot {
    /// The `Plotname:` value.
    pub name: String,
    /// Whether the plot flags mark the data complex.
    pub complex: bool,
    /// Declared variables, in header order, duplicates kept.
    pub variables: Vec<Variable>,
    /// Declared point count (verified against the data read).
    pub points: usize,
    columns: Vec<Values>,
}

impl Plot {
    /// Index of the last variable with this exact name, if any. Later
    /// definitions shadow earlier ones, as with `spice_tools` subckts.
    #[must_use]
    pub fn variable_index(&self, name: &str) -> Option<usize> {
        self.variables.iter().rposition(|var| var.name == name)
    }

    /// The first variable's values as the measurement axis. For a
    /// complex plot these are the real parts; whether any imaginary
    /// part is nonzero is checked at measurement time, not here.
    #[must_use]
    pub fn axis_values(&self) -> Vec<f64> {
        match self.columns.first() {
            Some(Values::Real(values)) => values.clone(),
            Some(Values::Complex(values)) => values.iter().map(|pair| pair.0).collect(),
            None => Vec::new(),
        }
    }

    /// The owned series for variable `index`, or `None` out of range.
    #[must_use]
    pub fn series(&self, index: usize) -> Option<Series> {
        let variable = self.variables.get(index)?;
        let axis_imag_nonzero = match self.columns.first() {
            Some(Values::Complex(values)) => values.iter().any(|pair| pair.1 != 0.0),
            _ => false,
        };
        Some(Series {
            name: variable.name.clone(),
            kind: variable.kind.clone(),
            axis_name: self
                .variables
                .first()
                .map_or_else(String::new, |first| first.name.clone()),
            axis: self.axis_values(),
            axis_imag_nonzero,
            values: self.columns[index].clone(),
        })
    }
}

/// One parsed nutmeg file: every plot, in file order.
#[derive(Debug, Clone, PartialEq)]
pub struct NutmegFile {
    /// First plot's `Title:` line, when present.
    pub title: Option<String>,
    /// First plot's `Date:` line, when present.
    pub date: Option<String>,
    /// Every plot section, in file order.
    pub plots: Vec<Plot>,
}

/// Parse one nutmeg file at `path`. Unreadable files surface the
/// underlying `io::Error`; malformed input is a named message error.
pub fn parse_file(path: &Path) -> Result<NutmegFile, Error> {
    let bytes = std::fs::read(path)?;
    parse_bytes(&bytes)
}

/// Parse nutmeg bytes (the modern ngspice hybrid layout).
pub fn parse_bytes(bytes: &[u8]) -> Result<NutmegFile, Error> {
    let mut parser = Parser {
        data: bytes,
        pos: 0,
        line: 0,
    };
    let mut file = NutmegFile {
        title: None,
        date: None,
        plots: Vec::new(),
    };
    loop {
        parser.skip_blank_lines();
        if parser.pos >= parser.data.len() {
            break;
        }
        let parsed = parser.parse_plot(!file.plots.is_empty())?;
        if file.plots.is_empty() {
            file.title = parsed.title;
            file.date = parsed.date;
        }
        file.plots.push(parsed.plot);
    }
    if file.plots.is_empty() {
        return Err(message("empty nutmeg file: no plots"));
    }
    Ok(file)
}

fn message(text: impl Into<String>) -> Error {
    Error::Message(text.into())
}

/// One variable's values with the plot axis attached. Measurements
/// validate the axis and the values they touch; reading raw values
/// never fails.
#[derive(Debug, Clone, PartialEq)]
pub struct Series {
    /// Variable name.
    pub name: String,
    /// Variable type word as written.
    pub kind: String,
    /// Name of the axis (first) variable.
    pub axis_name: String,
    axis: Vec<f64>,
    axis_imag_nonzero: bool,
    values: Values,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AxisOrder {
    Increasing,
    Decreasing,
    Single,
}

impl Series {
    /// All values in point order, as written.
    #[must_use]
    pub fn values(&self) -> &Values {
        &self.values
    }

    /// Axis values in point order. For a complex plot these are the
    /// real parts of the axis variable.
    #[must_use]
    pub fn axis_values(&self) -> &[f64] {
        &self.axis
    }

    /// Number of points.
    #[must_use]
    pub fn len(&self) -> usize {
        self.values.len()
    }

    /// Whether the series has no points.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.values.is_empty()
    }

    fn check_axis(&self) -> Result<AxisOrder, Error> {
        if self.axis_imag_nonzero {
            return Err(message(format!(
                "axis variable {:?} of series {:?} has a nonzero imaginary part; \
                 measurements need a real axis",
                self.axis_name, self.name
            )));
        }
        for (index, value) in self.axis.iter().enumerate() {
            if !value.is_finite() {
                return Err(message(format!(
                    "non-finite axis value at point {index} for series {:?}",
                    self.name
                )));
            }
        }
        if self.axis.len() < 2 {
            return Ok(AxisOrder::Single);
        }
        let increasing = self.axis.windows(2).all(|pair| pair[1] > pair[0]);
        let decreasing = self.axis.windows(2).all(|pair| pair[1] < pair[0]);
        if increasing {
            Ok(AxisOrder::Increasing)
        } else if decreasing {
            Ok(AxisOrder::Decreasing)
        } else {
            Err(message(format!(
                "axis {:?} for series {:?} is not strictly monotonic",
                self.axis_name, self.name
            )))
        }
    }

    fn resolve_window(&self, start: Option<f64>, stop: Option<f64>) -> Result<(f64, f64), Error> {
        if let (Some(start), Some(stop)) = (start, stop) {
            if start > stop {
                return Err(message(format!(
                    "measurement window start {start} is after stop {stop} for series {:?}",
                    self.name
                )));
            }
        }
        for (label, bound) in [("start", start), ("stop", stop)] {
            if let Some(bound) = bound {
                if !bound.is_finite() {
                    return Err(message(format!(
                        "non-finite measurement window {label} {bound} for series {:?}",
                        self.name
                    )));
                }
            }
        }
        if self.axis.is_empty() {
            return Err(message(format!(
                "series {:?} has no points to measure",
                self.name
            )));
        }
        let first = self.axis[0];
        let last = self.axis[self.axis.len() - 1];
        let lo = start.unwrap_or_else(|| first.min(last));
        let hi = stop.unwrap_or_else(|| first.max(last));
        Ok((lo, hi))
    }

    fn real_values(&self, action: &str) -> Result<&[f64], Error> {
        match &self.values {
            Values::Real(values) => Ok(values),
            Values::Complex(_) => Err(message(format!(
                "{action} needs a real series; series {:?} is complex (use magnitude())",
                self.name
            ))),
        }
    }

    fn check_finite_at(&self, index: usize) -> Result<f64, Error> {
        match &self.values {
            Values::Real(values) => {
                let value = values[index];
                if value.is_finite() {
                    Ok(value)
                } else {
                    Err(message(format!(
                        "non-finite value at point {index} for series {:?}",
                        self.name
                    )))
                }
            }
            Values::Complex(_) => Err(message(format!("series {:?} is complex", self.name))),
        }
    }

    /// Linearly interpolated value at axis position `x`.
    ///
    /// An exact axis point returns its exact value. Outside the axis
    /// range is an error; nothing is clamped or extrapolated.
    pub fn value_at(&self, x: f64) -> Result<Sample, Error> {
        let order = self.check_axis()?;
        if self.axis.is_empty() {
            return Err(message(format!(
                "series {:?} has no points to measure",
                self.name
            )));
        }
        if !x.is_finite() {
            return Err(message(format!(
                "non-finite measurement position {x} for series {:?}",
                self.name
            )));
        }
        let first = self.axis[0];
        let last = self.axis[self.axis.len() - 1];
        let (lo, hi) = (first.min(last), first.max(last));
        if x < lo || x > hi {
            return Err(message(format!(
                "position {x} is outside the axis range [{lo}, {hi}] for series {:?}",
                self.name
            )));
        }
        if self.axis.len() == 1 {
            return self.interpolate(0, 0, 0.0).into_result();
        }
        let index = match order {
            AxisOrder::Increasing => self.axis.partition_point(|&value| value < x),
            AxisOrder::Decreasing => self.axis.partition_point(|&value| value > x),
            AxisOrder::Single => 0,
        };
        if index < self.axis.len() && self.axis[index] == x {
            return self.interpolate(index, index, 0.0).into_result();
        }
        if index > 0 && self.axis[index - 1] == x {
            return self.interpolate(index - 1, index - 1, 0.0).into_result();
        }
        if index == 0 || index >= self.axis.len() {
            return Err(message(format!(
                "position {x} is outside the axis range [{lo}, {hi}] for series {:?}",
                self.name
            )));
        }
        let x0 = self.axis[index - 1];
        let x1 = self.axis[index];
        let fraction = (x - x0) / (x1 - x0);
        self.interpolate(index - 1, index, fraction).into_result()
    }

    fn interpolate(&self, i0: usize, i1: usize, fraction: f64) -> Interp<'_> {
        match &self.values {
            Values::Real(_) => Interp::Check(self, i0, i1, fraction),
            Values::Complex(values) => Interp::Ready(Sample::Complex(
                values[i0].0 + fraction * (values[i1].0 - values[i0].0),
                values[i0].1 + fraction * (values[i1].1 - values[i0].1),
            )),
        }
    }

    /// First value as written.
    ///
    /// # Errors
    /// Returns an error when the series has no points.
    pub fn first(&self) -> Result<Sample, Error> {
        if self.values.is_empty() {
            return Err(message(format!(
                "series {:?} has no points to measure",
                self.name
            )));
        }
        Ok(self.values.sample_at(0))
    }

    /// Last value as written.
    ///
    /// # Errors
    /// Returns an error when the series has no points.
    pub fn last(&self) -> Result<Sample, Error> {
        if self.values.is_empty() {
            return Err(message(format!(
                "series {:?} has no points to measure",
                self.name
            )));
        }
        Ok(self.values.sample_at(self.values.len() - 1))
    }

    /// Smallest value. Real series only; every value must be finite.
    pub fn minimum(&self) -> Result<f64, Error> {
        self.extreme(true)
    }

    /// Largest value. Real series only; every value must be finite.
    pub fn maximum(&self) -> Result<f64, Error> {
        self.extreme(false)
    }

    fn extreme(&self, want_min: bool) -> Result<f64, Error> {
        let values = self.real_values(if want_min { "minimum" } else { "maximum" })?;
        self.check_axis()?;
        if values.is_empty() {
            return Err(message(format!(
                "series {:?} has no points to measure",
                self.name
            )));
        }
        let mut best = f64::INFINITY;
        if !want_min {
            best = f64::NEG_INFINITY;
        }
        for (index, &value) in values.iter().enumerate() {
            if !value.is_finite() {
                return Err(message(format!(
                    "non-finite value at point {index} for series {:?}",
                    self.name
                )));
            }
            if want_min {
                best = best.min(value);
            } else {
                best = best.max(value);
            }
        }
        Ok(best)
    }

    /// A real series of per-point magnitudes. Complex series only.
    pub fn magnitude(&self) -> Result<Series, Error> {
        match &self.values {
            Values::Complex(values) => Ok(Series {
                name: self.name.clone(),
                kind: self.kind.clone(),
                axis_name: self.axis_name.clone(),
                axis: self.axis.clone(),
                axis_imag_nonzero: self.axis_imag_nonzero,
                values: Values::Real(values.iter().map(|pair| pair.0.hypot(pair.1)).collect()),
            }),
            Values::Real(_) => Err(message(format!(
                "magnitude() needs a complex series; series {:?} is real",
                self.name
            ))),
        }
    }
}

enum Interp<'a> {
    Ready(Sample),
    Check(&'a Series, usize, usize, f64),
}

impl Interp<'_> {
    fn into_result(self) -> Result<Sample, Error> {
        match self {
            Self::Ready(sample) => Ok(sample),
            Self::Check(series, i0, i1, fraction) => {
                let y0 = series.check_finite_at(i0)?;
                let y1 = series.check_finite_at(i1)?;
                Ok(Sample::Real(y0 + fraction * (y1 - y0)))
            }
        }
    }
}

impl Series {
    /// First axis position where the series passes through
    /// `threshold` in `direction` inside `[start, stop]`.
    ///
    /// `Ok(None)` means no event exists in the window. That is a
    /// measured answer, distinct from `Err`, which means the search
    /// itself cannot be made. The Python binding maps `None` to its
    /// typed `NoEventError`.
    pub fn event(
        &self,
        threshold: f64,
        direction: Direction,
        start: Option<f64>,
        stop: Option<f64>,
    ) -> Result<Option<f64>, Error> {
        let mut found = self.all_events(threshold, direction, start, stop)?;
        if found.is_empty() {
            Ok(None)
        } else {
            Ok(Some(found.remove(0)))
        }
    }

    /// Every axis position where the series passes through
    /// `threshold` in `direction` inside `[start, stop]`, in file
    /// point order. Empty when there is no event.
    ///
    /// A crossing is a sign change of `y - threshold` along the axis.
    /// Point runs exactly on the threshold count once, at the first
    /// such point, only when the nearest nonzero points on both sides
    /// have opposite signs. Flat runs, tangent touches, and endpoint
    /// hits with no sign change are not crossings. Direction is the
    /// sign of the slope dy/dx.
    pub fn all_events(
        &self,
        threshold: f64,
        direction: Direction,
        start: Option<f64>,
        stop: Option<f64>,
    ) -> Result<Vec<f64>, Error> {
        if let (Some(start), Some(stop)) = (start, stop) {
            if start > stop {
                return Err(message(format!(
                    "measurement window start {start} is after stop {stop} for series {:?}",
                    self.name
                )));
            }
        }
        let values = self.real_values("event")?;
        self.check_axis()?;
        if !threshold.is_finite() {
            return Err(message(format!(
                "non-finite threshold {threshold} for series {:?}",
                self.name
            )));
        }
        if values.is_empty() {
            return Ok(Vec::new());
        }
        let (lo, hi) = self.resolve_window(start, stop)?;
        for index in 0..values.len().saturating_sub(1) {
            let x0 = self.axis[index];
            let x1 = self.axis[index + 1];
            let seg_lo = x0.min(x1);
            let seg_hi = x0.max(x1);
            if seg_hi >= lo && seg_lo <= hi {
                self.check_finite_at(index)?;
                self.check_finite_at(index + 1)?;
            }
        }
        let signs: Vec<i32> = values
            .iter()
            .map(|&value| {
                if value > threshold {
                    1
                } else if value < threshold {
                    -1
                } else {
                    0
                }
            })
            .collect();
        let slope_dir = |i: usize, j: usize| -> Direction {
            let dy = values[j] - values[i];
            let dx = self.axis[j] - self.axis[i];
            if dy * dx > 0.0 {
                Direction::Rise
            } else {
                Direction::Fall
            }
        };
        let accepted = |dir: Direction| direction == Direction::Cross || direction == dir;
        let mut events = Vec::new();
        let mut index = 0;
        while index < values.len() {
            if signs[index] == 0 {
                let run_start = index;
                while index + 1 < values.len() && signs[index + 1] == 0 {
                    index += 1;
                }
                let run_end = index;
                if run_start > 0 && run_end + 1 < values.len() {
                    let prev = run_start - 1;
                    let next = run_end + 1;
                    if signs[prev] != signs[next] {
                        let position = self.axis[run_start];
                        if position >= lo && position <= hi && accepted(slope_dir(prev, next)) {
                            events.push(position);
                        }
                    }
                }
                index += 1;
                continue;
            }
            if index + 1 < values.len() && signs[index + 1] != 0 && signs[index + 1] != signs[index]
            {
                let x0 = self.axis[index];
                let x1 = self.axis[index + 1];
                let y0 = values[index];
                let y1 = values[index + 1];
                let position = x0 + (threshold - y0) * (x1 - x0) / (y1 - y0);
                if position >= lo && position <= hi && accepted(slope_dir(index, index + 1)) {
                    events.push(position);
                }
            }
            index += 1;
        }
        Ok(events)
    }
}

struct ParsedPlot {
    plot: Plot,
    title: Option<String>,
    date: Option<String>,
}

struct Parser<'a> {
    data: &'a [u8],
    pos: usize,
    line: usize,
}

impl<'a> Parser<'a> {
    fn next_line(&mut self) -> Option<String> {
        if self.pos >= self.data.len() {
            return None;
        }
        self.line += 1;
        let start = self.pos;
        let end = match self.data[start..].iter().position(|&byte| byte == b'\n') {
            Some(offset) => start + offset,
            None => self.data.len(),
        };
        self.pos = if end < self.data.len() { end + 1 } else { end };
        Some(
            String::from_utf8_lossy(&self.data[start..end])
                .trim_end_matches('\r')
                .to_owned(),
        )
    }

    fn skip_blank_lines(&mut self) {
        loop {
            let saved_pos = self.pos;
            let saved_line = self.line;
            match self.next_line() {
                Some(text) if text.trim().is_empty() => {}
                _ => {
                    self.pos = saved_pos;
                    self.line = saved_line;
                    break;
                }
            }
        }
    }

    fn next_token(&mut self) -> Option<String> {
        let is_space = |byte: u8| matches!(byte, b' ' | b'\t' | b'\r' | b'\n' | 0x0b | 0x0c);
        while self.pos < self.data.len() && is_space(self.data[self.pos]) {
            self.pos += 1;
        }
        if self.pos >= self.data.len() {
            return None;
        }
        let start = self.pos;
        while self.pos < self.data.len() && !is_space(self.data[self.pos]) {
            self.pos += 1;
        }
        Some(String::from_utf8_lossy(&self.data[start..self.pos]).into_owned())
    }

    fn parse_count(&self, rest: &str, field: &str, line: usize) -> Result<usize, Error> {
        let token = rest
            .split_whitespace()
            .next()
            .ok_or_else(|| message(format!("missing {field} value at line {line}")))?;
        token
            .parse::<usize>()
            .map_err(|_| message(format!("invalid {field} value {token:?} at line {line}")))
    }

    fn parse_plot(&mut self, require_start_keyword: bool) -> Result<ParsedPlot, Error> {
        let mut title: Option<String> = None;
        let mut date: Option<String> = None;
        let mut plotname: Option<String> = None;
        let mut complex: Option<bool> = None;
        let mut n_vars: Option<usize> = None;
        let mut n_points: Option<usize> = None;
        let mut variables: Vec<Variable> = Vec::new();
        let mut variables_done = false;
        let mut first_line = true;
        loop {
            let text = self.next_line().ok_or_else(|| {
                message(format!(
                    "truncated nutmeg header at line {}: expected a Values: or Binary: section",
                    self.line
                ))
            })?;
            let line_no = self.line;
            if text.trim().is_empty() {
                continue;
            }
            let Some((keyword, rest)) = text.split_once(':') else {
                if require_start_keyword && first_line {
                    return Err(message(format!(
                        "unexpected trailing data at line {line_no}: {text:?}"
                    )));
                }
                continue;
            };
            let keyword = keyword.trim().to_ascii_lowercase();
            let rest = rest.trim();
            if require_start_keyword
                && first_line
                && !matches!(keyword.as_str(), "title" | "date" | "plotname")
            {
                return Err(message(format!(
                    "unexpected trailing data at line {line_no}: {keyword:?} header"
                )));
            }
            first_line = false;
            match keyword.as_str() {
                "title" => {
                    if title.is_none() {
                        title = Some(rest.to_owned());
                    }
                }
                "date" => {
                    if date.is_none() {
                        date = Some(rest.to_owned());
                    }
                }
                "plotname" => plotname = Some(rest.to_owned()),
                "flags" => {
                    let value = rest
                        .split_whitespace()
                        .next()
                        .unwrap_or_default()
                        .to_ascii_lowercase();
                    complex = match value.as_str() {
                        "real" => Some(false),
                        "complex" => Some(true),
                        _ => {
                            return Err(message(format!(
                                "unknown Flags value {value:?} at line {line_no}"
                            )));
                        }
                    };
                }
                "no. variables" => {
                    n_vars = Some(self.parse_count(rest, "No. Variables", line_no)?);
                }
                "no. points" => {
                    n_points = Some(self.parse_count(rest, "No. Points", line_no)?);
                }
                "dimensions" | "command" => {}
                "variables" => {
                    if variables_done {
                        return Err(message(format!(
                            "duplicate Variables: section at line {line_no}"
                        )));
                    }
                    let expected = n_vars.ok_or_else(|| {
                        message(format!(
                            "Variables: section before No. Variables at line {line_no}"
                        ))
                    })?;
                    if expected == 0 {
                        return Err(message(format!(
                            "No. Variables must be at least 1 at line {line_no}"
                        )));
                    }
                    for want_index in 0..expected {
                        let var_line = loop {
                            let candidate = self.next_line().ok_or_else(|| {
                                message(format!(
                                    "truncated Variables: section at line {}",
                                    self.line
                                ))
                            })?;
                            if !candidate.trim().is_empty() {
                                break candidate;
                            }
                        };
                        let var_line_no = self.line;
                        let tokens: Vec<&str> = var_line.split_whitespace().collect();
                        if tokens.len() < 3 {
                            return Err(message(format!(
                                "malformed variable line at line {var_line_no}: {var_line:?}"
                            )));
                        }
                        let index: usize = tokens[0].parse().map_err(|_| {
                            message(format!(
                                "invalid variable index {:?} at line {var_line_no}",
                                tokens[0]
                            ))
                        })?;
                        if index != want_index {
                            return Err(message(format!(
                                "non-sequential variable index {index} at line {var_line_no}, expected {want_index}"
                            )));
                        }
                        variables.push(Variable {
                            name: tokens[1].to_owned(),
                            kind: tokens[2].to_owned(),
                        });
                    }
                    variables_done = true;
                }
                "values" | "binary" => {
                    let binary = keyword == "binary";
                    let name = plotname
                        .ok_or_else(|| message(format!("missing Plotname: at line {line_no}")))?;
                    let complex = complex.ok_or_else(|| {
                        message(format!("missing Flags: in plot {name:?} at line {line_no}"))
                    })?;
                    let n_points = n_points.ok_or_else(|| {
                        message(format!(
                            "missing No. Points: in plot {name:?} at line {line_no}"
                        ))
                    })?;
                    let n_vars = n_vars.ok_or_else(|| {
                        message(format!(
                            "missing No. Variables: in plot {name:?} at line {line_no}"
                        ))
                    })?;
                    if !variables_done {
                        return Err(message(format!(
                            "data section before Variables: in plot {name:?} at line {line_no}"
                        )));
                    }
                    let columns = if binary {
                        self.read_binary_values(&name, complex, n_vars, n_points)?
                    } else {
                        self.read_ascii_values(&name, complex, n_vars, n_points)?
                    };
                    return Ok(ParsedPlot {
                        plot: Plot {
                            name,
                            complex,
                            variables,
                            points: n_points,
                            columns,
                        },
                        title,
                        date,
                    });
                }
                _ => {}
            }
        }
    }

    fn read_ascii_values(
        &mut self,
        plot_name: &str,
        complex: bool,
        n_vars: usize,
        n_points: usize,
    ) -> Result<Vec<Values>, Error> {
        let mut columns: Vec<Values> = (0..n_vars)
            .map(|_| {
                if complex {
                    Values::Complex(Vec::new())
                } else {
                    Values::Real(Vec::new())
                }
            })
            .collect();
        for point in 0..n_points {
            let index_token = self.next_token().ok_or_else(|| {
                message(format!(
                    "truncated Values: in plot {plot_name:?}: expected point {point} of {n_points}"
                ))
            })?;
            let index: usize = index_token.parse().map_err(|_| {
                message(format!(
                    "invalid point index {index_token:?} in plot {plot_name:?} at point {point}"
                ))
            })?;
            if index != point {
                return Err(message(format!(
                    "non-sequential point index {index} in plot {plot_name:?}, expected {point}"
                )));
            }
            for var in 0..n_vars {
                let token = self.next_token().ok_or_else(|| {
                    message(format!(
                        "truncated Values: in plot {plot_name:?} at point {point}, variable {var}"
                    ))
                })?;
                if complex {
                    let (real, imag) = parse_complex_token(&token).ok_or_else(|| {
                        message(format!(
                            "invalid complex value {token:?} in plot {plot_name:?} at point {point}, variable {var}"
                        ))
                    })?;
                    if let Values::Complex(column) = &mut columns[var] {
                        column.push((real, imag));
                    }
                } else {
                    let value: f64 = token.parse().map_err(|_| {
                        message(format!(
                            "invalid value {token:?} in plot {plot_name:?} at point {point}, variable {var}"
                        ))
                    })?;
                    if let Values::Real(column) = &mut columns[var] {
                        column.push(value);
                    }
                }
            }
        }
        Ok(columns)
    }

    fn read_binary_values(
        &mut self,
        plot_name: &str,
        complex: bool,
        n_vars: usize,
        n_points: usize,
    ) -> Result<Vec<Values>, Error> {
        let per_value: usize = if complex { 16 } else { 8 };
        let total = n_points.checked_mul(n_vars).ok_or_else(|| {
            message(format!(
                "point/variable counts overflow in plot {plot_name:?}"
            ))
        })?;
        let expected = total.checked_mul(per_value).ok_or_else(|| {
            message(format!(
                "point/variable counts overflow in plot {plot_name:?}"
            ))
        })?;
        let remaining = self.data.len() - self.pos;
        if remaining < expected {
            return Err(message(format!(
                "truncated Binary: in plot {plot_name:?}: expected {expected} bytes, found {remaining}"
            )));
        }
        let mut columns: Vec<Values> = (0..n_vars)
            .map(|_| {
                if complex {
                    Values::Complex(Vec::with_capacity(n_points))
                } else {
                    Values::Real(Vec::with_capacity(n_points))
                }
            })
            .collect();
        let mut offset = self.pos;
        let read_f64 = |data: &[u8], offset: &mut usize| -> f64 {
            let bytes: [u8; 8] = data[*offset..*offset + 8].try_into().unwrap();
            *offset += 8;
            f64::from_le_bytes(bytes)
        };
        for _point in 0..n_points {
            for var in 0..n_vars {
                if complex {
                    let real = read_f64(self.data, &mut offset);
                    let imag = read_f64(self.data, &mut offset);
                    if let Values::Complex(column) = &mut columns[var] {
                        column.push((real, imag));
                    }
                } else {
                    let value = read_f64(self.data, &mut offset);
                    if let Values::Real(column) = &mut columns[var] {
                        column.push(value);
                    }
                }
            }
        }
        self.pos += expected;
        Ok(columns)
    }
}

fn parse_complex_token(token: &str) -> Option<(f64, f64)> {
    let (real, imag) = token.split_once(',')?;
    if imag.contains(',') {
        return None;
    }
    Some((real.parse().ok()?, imag.parse().ok()?))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn make_series(axis: Vec<f64>, values: Vec<f64>) -> Series {
        Series {
            name: "v(out)".to_owned(),
            kind: "voltage".to_owned(),
            axis_name: "time".to_owned(),
            axis,
            axis_imag_nonzero: false,
            values: Values::Real(values),
        }
    }

    const ASCII_REAL: &str = "\
Title: demo
Date: today
Plotname: Transient Analysis
Flags: real
No. Variables: 2
No. Points: 3
Command: echo ignored
Variables:
\t0 time time
\t1 v(out) voltage
Values:
0 0.0 0.0
1 1.0e-6 1.0
2 2.0e-6 0.5
";

    #[test]
    fn parses_ascii_real_and_measures() {
        let file = parse_bytes(ASCII_REAL.as_bytes()).unwrap();
        assert_eq!(file.title.as_deref(), Some("demo"));
        assert_eq!(file.plots.len(), 1);
        let plot = &file.plots[0];
        assert_eq!(plot.name, "Transient Analysis");
        assert!(!plot.complex);
        assert_eq!(plot.points, 3);
        let series = plot.series(1).unwrap();
        assert_eq!(series.name, "v(out)");
        assert_eq!(series.value_at(0.5e-6).unwrap(), Sample::Real(0.5));
        assert_eq!(series.value_at(1.0e-6).unwrap(), Sample::Real(1.0));
        assert!(series.value_at(3.0e-6).is_err());
        assert_eq!(series.minimum().unwrap(), 0.0);
        assert_eq!(series.maximum().unwrap(), 1.0);
        assert_eq!(series.first().unwrap(), Sample::Real(0.0));
        assert_eq!(series.last().unwrap(), Sample::Real(0.5));
    }

    fn binary_file() -> Vec<u8> {
        let mut bytes = b"\
Title: bin
Plotname: Transient Analysis
Flags: real
No. Variables: 2
No. Points: 2
Variables:
\t0 time time
\t1 v(out) voltage
Binary:
"
        .to_vec();
        for value in [0.0f64, 2.0, 1.0e-6, 4.0] {
            bytes.extend_from_slice(&value.to_le_bytes());
        }
        bytes
    }

    #[test]
    fn parses_binary_real() {
        let file = parse_bytes(&binary_file()).unwrap();
        let series = file.plots[0].series(1).unwrap();
        assert_eq!(series.axis_values(), &[0.0, 1.0e-6]);
        assert_eq!(series.value_at(0.5e-6).unwrap(), Sample::Real(3.0));
        assert_eq!(
            series.event(3.0, Direction::Rise, None, None).unwrap(),
            Some(0.5e-6)
        );
    }

    #[test]
    fn parses_complex_and_magnitude() {
        let text = "\
Title: ac
Plotname: AC Analysis
Flags: complex
No. Variables: 2
No. Points: 2
Variables:
\t0 frequency frequency
\t1 v(out) voltage
Values:
0 1.0,0.0 3.0,4.0
1 2.0,0.0 0.0,0.0
";
        let file = parse_bytes(text.as_bytes()).unwrap();
        let plot = &file.plots[0];
        assert!(plot.complex);
        let series = plot.series(1).unwrap();
        assert_eq!(series.value_at(1.5).unwrap(), Sample::Complex(1.5, 2.0));
        assert!(series.minimum().is_err());
        let mag = series.magnitude().unwrap();
        assert_eq!(mag.minimum().unwrap(), 0.0);
        assert_eq!(mag.maximum().unwrap(), 5.0);
        assert_eq!(
            mag.event(2.5, Direction::Fall, None, None).unwrap(),
            Some(1.5)
        );
    }

    #[test]
    fn complex_axis_with_nonzero_imag_fails_measurements() {
        let text = "\
Title: ac
Plotname: AC Analysis
Flags: complex
No. Variables: 2
No. Points: 2
Variables:
\t0 frequency frequency
\t1 v(out) voltage
Values:
0 1.0,9.0 1.0,0.0
1 2.0,0.0 1.0,0.0
";
        let file = parse_bytes(text.as_bytes()).unwrap();
        let series = file.plots[0].series(1).unwrap();
        assert!(series.value_at(1.5).is_err());
        assert_eq!(
            series.values(),
            &Values::Complex(vec![(1.0, 0.0), (1.0, 0.0)])
        );
    }

    #[test]
    fn keeps_multiple_plots_after_binary() {
        let mut bytes = binary_file();
        bytes.extend_from_slice(
            b"\
Title: second
Plotname: AC Analysis
Flags: real
No. Variables: 1
No. Points: 1
Variables:
\t0 frequency frequency
Values:
0 100.0
",
        );
        let file = parse_bytes(&bytes).unwrap();
        assert_eq!(file.title.as_deref(), Some("bin"));
        assert_eq!(file.plots.len(), 2);
        assert_eq!(file.plots[1].name, "AC Analysis");
        assert_eq!(file.plots[1].variable_index("frequency"), Some(0));
    }

    #[test]
    fn event_cross_rise_fall_and_window() {
        let series = make_series(vec![0.0, 1.0, 2.0, 3.0], vec![0.0, 1.0, 0.0, 1.0]);
        assert_eq!(
            series
                .all_events(0.5, Direction::Cross, None, None)
                .unwrap(),
            vec![0.5, 1.5, 2.5]
        );
        assert_eq!(
            series.event(0.5, Direction::Rise, None, None).unwrap(),
            Some(0.5)
        );
        assert_eq!(
            series.event(0.5, Direction::Fall, Some(1.0), None).unwrap(),
            Some(1.5)
        );
        assert_eq!(
            series
                .event(0.5, Direction::Rise, Some(1.0), Some(2.0))
                .unwrap(),
            None
        );
        assert!(
            series
                .event(0.5, Direction::Cross, Some(2.0), Some(1.0))
                .is_err()
        );
    }

    #[test]
    fn crossing_endpoint_rules() {
        let exact = make_series(vec![0.0, 1.0, 2.0], vec![-1.0, 0.0, 1.0]);
        assert_eq!(
            exact.all_events(0.0, Direction::Rise, None, None).unwrap(),
            vec![1.0]
        );
        let flat = make_series(vec![0.0, 1.0, 2.0, 3.0], vec![-1.0, 0.0, 0.0, 1.0]);
        assert_eq!(
            flat.all_events(0.0, Direction::Cross, None, None).unwrap(),
            vec![1.0]
        );
        let tangent = make_series(vec![0.0, 1.0, 2.0], vec![-1.0, 0.0, -1.0]);
        assert_eq!(
            tangent
                .all_events(0.0, Direction::Cross, None, None)
                .unwrap(),
            Vec::<f64>::new()
        );
        let first_point = make_series(vec![0.0, 1.0, 2.0], vec![0.0, 1.0, 2.0]);
        assert_eq!(
            first_point
                .all_events(0.0, Direction::Cross, None, None)
                .unwrap(),
            Vec::<f64>::new()
        );
    }

    #[test]
    fn decreasing_axis_uses_slope_direction() {
        let series = make_series(vec![3.0, 2.0, 1.0, 0.0], vec![0.0, 1.0, 2.0, 3.0]);
        assert_eq!(series.value_at(1.5).unwrap(), Sample::Real(1.5));
        assert_eq!(
            series.event(1.5, Direction::Fall, None, None).unwrap(),
            Some(1.5)
        );
        assert_eq!(
            series.event(1.5, Direction::Rise, None, None).unwrap(),
            None
        );
    }

    #[test]
    fn measurement_failures_are_errors() {
        let crooked = make_series(vec![0.0, 2.0, 1.0], vec![0.0, 1.0, 2.0]);
        assert!(crooked.value_at(0.5).is_err());
        assert!(crooked.event(0.5, Direction::Cross, None, None).is_err());
        let empty = make_series(Vec::new(), Vec::new());
        assert_eq!(
            empty.all_events(0.5, Direction::Cross, None, None).unwrap(),
            Vec::<f64>::new()
        );
        assert_eq!(
            empty.event(0.5, Direction::Cross, None, None).unwrap(),
            None
        );
        assert!(empty.value_at(0.0).is_err());
        assert!(empty.minimum().is_err());
        assert!(empty.first().is_err());
    }

    #[test]
    fn malformed_inputs_are_named_errors() {
        let truncated = "\
Title: t
Plotname: p
Flags: real
No. Variables: 2
No. Points: 3
Variables:
\t0 time time
\t1 v(out) voltage
Values:
0 0.0 0.0
";
        let err = parse_bytes(truncated.as_bytes()).unwrap_err();
        assert!(err.to_string().contains("truncated"), "{err}");

        let mut short_binary = binary_file();
        short_binary.truncate(short_binary.len() - 4);
        let err = parse_bytes(&short_binary).unwrap_err();
        assert!(err.to_string().contains("truncated Binary"), "{err}");

        let huge = "\
Title: t
Plotname: p
Flags: real
No. Variables: 2
No. Points: 999999999
Variables:
\t0 time time
\t1 v(out) voltage
Binary:
";
        let err = parse_bytes(huge.as_bytes()).unwrap_err();
        assert!(err.to_string().contains("truncated Binary"), "{err}");

        let bad_index = ASCII_REAL.replace("1 1.0e-6", "7 1.0e-6");
        let err = parse_bytes(bad_index.as_bytes()).unwrap_err();
        assert!(
            err.to_string().contains("non-sequential point index"),
            "{err}"
        );
    }
}
