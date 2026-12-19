use open_eda_file_tools_core::liberty::flat_index;
use open_eda_file_tools_core::liberty::number_storage::FloatValues;

#[derive(Clone, Copy)]
enum Extrapolation {
    Linear,
    Clamp,
    Error,
}

impl Extrapolation {
    fn parse(mode: &str) -> Result<Self, String> {
        match mode {
            "linear" => Ok(Self::Linear),
            "clamp" => Ok(Self::Clamp),
            "error" => Ok(Self::Error),
            _ => Err(format!(
                "extrapolate must be 'linear', 'clamp', or 'error', got {mode:?}"
            )),
        }
    }
}

#[derive(Clone, Copy)]
enum Bracket {
    Exact(usize),
    Segment {
        anchor: usize,
        neighbor: usize,
        distance: f64,
        span: f64,
    },
}

impl Bracket {
    fn find(axis: &[f64], coordinate: f64, mode: Extrapolation) -> (Self, bool) {
        let after = axis.partition_point(|&index| index < coordinate);
        if axis.get(after) == Some(&coordinate) {
            return (Self::Exact(after), false);
        }
        let outside = after == 0 || after == axis.len();
        if axis.len() == 1 || (outside && matches!(mode, Extrapolation::Clamp)) {
            return (Self::Exact(after.min(axis.len() - 1)), outside);
        }
        let upper = after.clamp(1, axis.len() - 1);
        let lower = upper - 1;
        let (left, right) = (axis[lower], axis[upper]);
        // Measure from the nearer endpoint so a small distance from the
        // upper edge survives even if the full interval is much larger.
        let from_left = coordinate - left;
        let from_right = right - coordinate;
        let anchor_left = from_left <= from_right;
        let (anchor, neighbor, mut distance) = if anchor_left {
            (lower, upper, from_left)
        } else {
            (upper, lower, from_right)
        };
        let mut span = right - left;
        if !distance.is_finite() || !span.is_finite() {
            span = right * 0.5 - left * 0.5;
            distance = if anchor_left {
                coordinate * 0.5 - left * 0.5
            } else {
                right * 0.5 - coordinate * 0.5
            };
        }
        (
            Self::Segment {
                anchor,
                neighbor,
                distance,
                span,
            },
            outside,
        )
    }
}

/// Validated row-major table view. A batch shares the axis and shape checks.
pub(super) struct InterpolationGrid<'a> {
    axes: [&'a [f64]; 3],
    rank: usize,
    values: FloatValues<'a>,
    mode: Extrapolation,
}

impl<'a> InterpolationGrid<'a> {
    pub(super) fn new(
        axes: [&'a [f64]; 3],
        values: FloatValues<'a>,
        mode: &str,
    ) -> Result<Self, String> {
        let mode = Extrapolation::parse(mode)?;
        let rank = axes.iter().take_while(|axis| !axis.is_empty()).count();
        if axes[rank..].iter().any(|axis| !axis.is_empty()) {
            return Err(format!("table is missing index_{}", rank + 1));
        }
        let mut expected = 1usize;
        for (index, axis) in axes[..rank].iter().enumerate() {
            if axis.iter().any(|value| !value.is_finite()) {
                return Err(format!(
                    "axis {} must contain only finite values",
                    index + 1
                ));
            }
            if axis.windows(2).any(|pair| pair[0] >= pair[1]) {
                return Err(format!("axis {} must be strictly increasing", index + 1));
            }
            expected = expected
                .checked_mul(axis.len())
                .ok_or_else(|| "table dimensions are too large".to_string())?;
        }
        if values.len() != expected {
            return Err(format!(
                "table grid expected {expected} values, got {}",
                values.len()
            ));
        }
        Ok(Self {
            axes,
            rank,
            values,
            mode,
        })
    }

    pub(super) fn interpolate(&self, point: &[f64]) -> Result<(f64, bool), String> {
        if point.len() != self.rank {
            return Err(format!(
                "expected {} coordinates, got {}",
                self.rank,
                point.len()
            ));
        }
        let mut brackets = [Bracket::Exact(0); 3];
        let mut outside = false;
        for (index, &coordinate) in point.iter().enumerate() {
            if !coordinate.is_finite() {
                return Err(format!("axis {} coordinate must be finite", index + 1));
            }
            let axis = self.axes[index];
            let (bracket, beyond_axis) = Bracket::find(axis, coordinate, self.mode);
            if beyond_axis && matches!(self.mode, Extrapolation::Error) {
                return Err(format!(
                    "axis {} coordinate {coordinate} is outside [{}, {}]",
                    index + 1,
                    axis[0],
                    axis[axis.len() - 1]
                ));
            }
            brackets[index] = bracket;
            outside |= beyond_axis;
        }
        Ok((self.blend_at(&brackets, 0, [0; 3]), outside))
    }

    fn blend_at(&self, brackets: &[Bracket; 3], axis: usize, mut indices: [usize; 3]) -> f64 {
        if axis == self.rank {
            let [i, j, k] = indices;
            return self
                .values
                .get(flat_index(i, j, k, self.axes[1].len(), self.axes[2].len()))
                .unwrap();
        }
        match brackets[axis] {
            Bracket::Exact(position) => {
                indices[axis] = position;
                self.blend_at(brackets, axis + 1, indices)
            }
            Bracket::Segment {
                anchor,
                neighbor,
                distance,
                span,
            } => {
                indices[axis] = anchor;
                let base = self.blend_at(brackets, axis + 1, indices);
                indices[axis] = neighbor;
                let other = self.blend_at(brackets, axis + 1, indices);
                blend(base, other, distance, span)
            }
        }
    }
}

fn blend(base: f64, other: f64, distance: f64, span: f64) -> f64 {
    if base == other {
        return base;
    }

    let fraction = distance / span;
    if !base.is_finite() || !other.is_finite() {
        return (1.0 - fraction) * base + fraction * other;
    }
    let difference = other - base;
    let (delta, scale) = if difference.is_finite() {
        (difference, 1.0)
    } else {
        (other * 0.5 - base * 0.5, 2.0)
    };

    // If the ratio cannot keep full precision, try dividing the value
    // difference first. This also allows a finite result for an infinite
    // intermediate ratio when the slope is small.
    let ratio = fraction * scale;
    if !ratio.is_normal() {
        let slope = (delta / span) * scale;
        if slope.is_finite() && slope != 0.0 {
            return slope.mul_add(distance, base);
        }
    }
    delta.mul_add(ratio, base)
}
