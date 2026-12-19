use super::cell_lef::{
    LefError, LefLexer, LefResult, parse_number, parse_number_token, value_error,
};
use super::layer::LayerData;

/// A routing-layer spacing grid indexed by wire width and parallel run length.
#[derive(Clone, Debug, PartialEq)]
pub struct ParallelRunLengthSpacingTable {
    widths_um: Vec<f64>,
    parallel_run_lengths_um: Vec<f64>,
    spacings_um: Vec<Vec<f64>>,
}

impl ParallelRunLengthSpacingTable {
    pub fn widths_um(&self) -> &[f64] {
        &self.widths_um
    }

    pub fn parallel_run_lengths_um(&self) -> &[f64] {
        &self.parallel_run_lengths_um
    }

    /// In width-row order, with one spacing per parallel run length.
    pub fn spacings_um(&self) -> &[Vec<f64>] {
        &self.spacings_um
    }

    /// Use the last threshold at or below each input, defaulting to the first.
    pub fn min_spacing(&self, width_um: f64, parallel_run_um: f64) -> f64 {
        let row = self
            .widths_um
            .partition_point(|&width| width <= width_um)
            .saturating_sub(1);
        let col = self
            .parallel_run_lengths_um
            .partition_point(|&length| length <= parallel_run_um)
            .saturating_sub(1);
        self.spacings_um[row][col]
    }
}

/// Which side of the routing layer a MINIMUMCUT rule applies to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MinimumCutDirection {
    Above,
    Below,
}

/// One MINIMUMCUT rule, with dimensions in microns.
#[derive(Clone, Debug, PartialEq)]
pub struct MinimumCutRule {
    pub num_cuts: u32,
    pub width_um: f64,
    /// Maximum distance between cuts counted together.
    pub within_um: Option<f64>,
    /// Absent if the rule applies to connections from both sides.
    pub direction: Option<MinimumCutDirection>,
    /// Threshold length of a wide wire connected to the thin wire with the via.
    pub length_um: Option<f64>,
    /// Maximum distance from that wide wire to the via.
    pub length_within_um: Option<f64>,
}

pub(super) fn parse_spacing_table(
    lexer: &mut LefLexer<'_>,
    layer: &mut LayerData,
    ctx: &impl Fn() -> String,
) -> LefResult<()> {
    let kind = lexer.required(|| format!("{}expected SPACINGTABLE kind", ctx()))?;
    if kind.is_keyword("PARALLELRUNLENGTH") {
        if layer.spacing_table.is_some() {
            return value_error(format!("{}duplicate SPACINGTABLE PARALLELRUNLENGTH", ctx()));
        }
        layer.spacing_table = Some(parse_parallel_spacing(lexer, ctx)?);
    } else {
        if kind.is_keyword(";") {
            return value_error(format!("{}expected SPACINGTABLE kind", ctx()));
        }
        let kind_str = kind.as_str();
        lexer.skip_statement(|| format!("{}unterminated SPACINGTABLE {}", ctx(), kind_str))?;
        layer
            .unsupported_spacing_tables
            .push(kind_str.to_ascii_uppercase());
    }
    Ok(())
}

fn parse_parallel_spacing(
    lexer: &mut LefLexer<'_>,
    layer_ctx: &impl Fn() -> String,
) -> LefResult<ParallelRunLengthSpacingTable> {
    let ctx = || format!("{}SPACINGTABLE PARALLELRUNLENGTH ", layer_ctx());
    let (parallel_run_lengths_um, has_width) = spacing_values(lexer, &ctx, "run length")?;
    if parallel_run_lengths_um.is_empty() {
        return value_error(format!("{}expected at least one run length", ctx()));
    }
    if parallel_run_lengths_um
        .windows(2)
        .any(|pair| pair[0] > pair[1])
    {
        return value_error(format!("{}run lengths must be in ascending order", ctx()));
    }
    if !has_width {
        return value_error(format!("{}expected a WIDTH row", ctx()));
    }

    let columns = parallel_run_lengths_um.len();
    let mut widths_um = Vec::new();
    let mut spacings_um = Vec::new();
    loop {
        let width = parse_number(lexer, &ctx, "width threshold")?;
        if widths_um.last().is_some_and(|&previous| previous > width) {
            return value_error(format!("{}widths must be in ascending order", ctx()));
        }
        let (spacings, more_rows) = spacing_values(lexer, &ctx, "spacing")?;
        if spacings.len() != columns {
            return value_error(format!(
                "{}WIDTH {width} expected {columns} spacings, got {}",
                ctx(),
                spacings.len(),
            ));
        }
        widths_um.push(width);
        spacings_um.push(spacings);
        if !more_rows {
            break;
        }
    }
    Ok(ParallelRunLengthSpacingTable {
        widths_um,
        parallel_run_lengths_um,
        spacings_um,
    })
}

/// Read numeric values until the next WIDTH row or the end of the table.
fn spacing_values(
    lexer: &mut LefLexer<'_>,
    ctx: &impl Fn() -> String,
    field: &str,
) -> LefResult<(Vec<f64>, bool)> {
    let mut values = Vec::new();
    loop {
        let token = lexer.required(|| format!("{}expected {field}, WIDTH or ';'", ctx()))?;
        if token.is_keyword("WIDTH") {
            return Ok((values, true));
        }
        if token.is_keyword(";") {
            return Ok((values, false));
        }
        values.push(parse_number_token(lexer, token, ctx, field)?);
    }
}

pub(super) fn parse_minimum_cut(
    lexer: &mut LefLexer<'_>,
    layer_ctx: &impl Fn() -> String,
) -> LefResult<MinimumCutRule> {
    let ctx = || format!("{}MINIMUMCUT ", layer_ctx());
    let count = lexer.required(|| format!("{}expected cut count", ctx()))?;
    let num_cuts = count
        .as_str()
        .parse::<u32>()
        .ok()
        .filter(|&n| n > 0)
        .ok_or_else(|| {
            LefError::Value(format!("{}invalid cut count '{}'", ctx(), count.as_str()))
        })?;
    if !lexer
        .required(|| format!("{}expected WIDTH", ctx()))?
        .is_keyword("WIDTH")
    {
        return value_error(format!("{}expected WIDTH after cut count", ctx()));
    }

    let width_um = parse_number(lexer, &ctx, "width")?;
    let next = || format!("{}expected a qualifier or ';'", ctx());
    let mut token = lexer.required(next)?;
    let within_um = if token.is_keyword("WITHIN") {
        let distance = parse_number(lexer, &ctx, "cut distance")?;
        token = lexer.required(next)?;
        Some(distance)
    } else {
        None
    };
    let direction = if token.is_keyword("FROMABOVE") {
        Some(MinimumCutDirection::Above)
    } else if token.is_keyword("FROMBELOW") {
        Some(MinimumCutDirection::Below)
    } else {
        None
    };
    if direction.is_some() {
        token = lexer.required(next)?;
    }

    let (length_um, length_within_um) = if token.is_keyword("LENGTH") {
        let length = parse_number(lexer, &ctx, "length")?;
        if !lexer
            .required(|| format!("{}expected WITHIN after length", ctx()))?
            .is_keyword("WITHIN")
        {
            return value_error(format!("{}expected WITHIN after length", ctx()));
        }
        let distance = parse_number(lexer, &ctx, "distance from the wide wire")?;
        token = lexer.required(next)?;
        (Some(length), Some(distance))
    } else {
        (None, None)
    };
    if !token.is_keyword(";") {
        return value_error(format!("{}expected ';', got '{}'", ctx(), token.as_str()));
    }

    Ok(MinimumCutRule {
        num_cuts,
        width_um,
        within_um,
        direction,
        length_um,
        length_within_um,
    })
}
