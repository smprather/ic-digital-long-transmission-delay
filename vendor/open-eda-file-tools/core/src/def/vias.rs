//! Via masters and lazy cut geometry in DEF database units.

use std::collections::HashMap;
use std::io::{self, Read};

use super::{PdnViaPlacement, expect_text};
use crate::lef::{LayerKind, Lexer, LibraryData, Token};

/// Index of a via master in a design's [ViaTable].
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
#[repr(transparent)]
pub struct ViaId(pub u32);

/// A rectangle or polygon in via-local database units.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DefViaGeometry {
    pub mask: Option<u8>,
    pub bbox: [i64; 4],
    /// Polygon vertices, in source order. Empty for a rectangle.
    pub points: Vec<(i64, i64)>,
}

/// The local shapes on one layer of a via master.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DefViaLayer {
    pub name: String,
    pub shapes: Vec<DefViaGeometry>,
}

/// The lattice of cuts in a generated via master, stored without expanding the cuts.
#[derive(Clone, Debug, PartialEq)]
pub struct DefViaCutArray {
    pub cut_layer: String,
    pub rows: u32,
    pub cols: u32,
    grid: CutGrid,
    pattern: Option<CutPattern>,
}

impl DefViaCutArray {
    fn cut_indices(&self) -> impl Iterator<Item = (u32, u32)> + '_ {
        let full = self
            .pattern
            .is_none()
            .then_some(())
            .into_iter()
            .flat_map(move |_| {
                (0..self.rows).flat_map(move |row| (0..self.cols).map(move |col| (row, col)))
            });
        full.chain(self.pattern.iter().flat_map(CutPattern::indices))
    }

    fn bbox(&self) -> io::Result<[i64; 4]> {
        let occupied = self
            .pattern
            .as_ref()
            .map_or([0, 0, self.cols - 1, self.rows - 1], |pattern| {
                pattern.bounds
            });
        self.grid.bbox(occupied)
    }
}

#[derive(Clone, Debug, PartialEq)]
enum CutGrid {
    // The edges of an odd-sized DEF rectangle can land halfway between DBUs.
    // Keep exact doubled coordinates through all lattice arithmetic.
    Def {
        first_lower: [i128; 2],
        size: [i128; 2],
        pitch: [i128; 2],
    },
    // LEF masters may have dimensions or pitch finer than the destination DBU.
    Lef {
        first_center: [f64; 2],
        size: [f64; 2],
        pitch: [f64; 2],
    },
}

impl CutGrid {
    fn bbox(&self, [first_col, first_row, last_col, last_row]: [u32; 4]) -> io::Result<[i64; 4]> {
        match *self {
            Self::Def {
                first_lower: first,
                size,
                pitch,
            } => half_dbu_bbox([
                first[0] + pitch[0] * i128::from(first_col),
                first[1] + pitch[1] * i128::from(first_row),
                first[0] + pitch[0] * i128::from(last_col) + size[0],
                first[1] + pitch[1] * i128::from(last_row) + size[1],
            ]),
            Self::Lef {
                first_center: first,
                size,
                pitch,
            } => float_bbox([
                pitch[0].mul_add(f64::from(first_col), first[0]) - size[0] / 2.0,
                pitch[1].mul_add(f64::from(first_row), first[1]) - size[1] / 2.0,
                pitch[0].mul_add(f64::from(last_col), first[0]) + size[0] / 2.0,
                pitch[1].mul_add(f64::from(last_row), first[1]) + size[1] / 2.0,
            ]),
        }
    }
}

/// A via master from a LEF library or a DEF `VIAS` section.
#[derive(Clone, Debug, PartialEq)]
pub struct DefVia {
    pub name: String,
    pub bot_routing_layer: Option<String>,
    pub cut_layer: Option<String>,
    pub top_routing_layer: Option<String>,
    /// Local geometry. A generated via has one bounding rectangle per layer.
    pub layers: Vec<DefViaLayer>,
    pub rule: Option<String>,
    pub cut_pattern: Option<String>,
    /// Via-level DEF `CUTMASK` hexadecimal text, preserving its width, case,
    /// and any `0x` prefix. [`ViaCut::mask`] carries shape and placement masks.
    pub cut_mask: Option<String>,
    pub cut_array: Option<DefViaCutArray>,
    bbox: Option<[i64; 4]>,
}

impl DefVia {
    /// Local bounds enclosing all routing and cut geometry.
    pub fn bbox(&self) -> Option<[i64; 4]> {
        self.bbox
    }

    fn update_bbox(&mut self) {
        self.bbox = self
            .layers
            .iter()
            .flat_map(|layer| layer.shapes.iter())
            .map(|shape| shape.bbox)
            .reduce(union);
    }

    fn cuts(&self) -> impl Iterator<Item = ViaCut<'_>> {
        let fixed = self
            .cut_layer
            .as_deref()
            .filter(|_| self.cut_array.is_none())
            .and_then(|cut| self.layers.iter().find(|layer| layer.name == cut))
            .into_iter()
            .flat_map(|layer| {
                layer.shapes.iter().map(|shape| ViaCut {
                    layer: &layer.name,
                    bbox: shape.bbox,
                    mask: shape.mask,
                })
            });
        let generated = self.cut_array.iter().flat_map(|array| {
            array.cut_indices().filter_map(|(row, col)| {
                Some(ViaCut {
                    layer: &array.cut_layer,
                    bbox: array.grid.bbox([col, row, col, row]).ok()?,
                    mask: None,
                })
            })
        });
        fixed.chain(generated)
    }
}

/// The unified LEF and DEF via masters, indexed by name and [ViaId].
#[derive(Clone, Debug, Default)]
pub struct ViaTable {
    vias: Vec<DefVia>,
    by_name: HashMap<String, ViaId>,
    layer_stack: HashMap<String, (u16, bool)>,
}

impl ViaTable {
    /// Seed the table with LEF masters converted into DEF database units.
    pub fn from_lef(library: Option<&LibraryData>, dbu_per_micron: i64) -> io::Result<Self> {
        if dbu_per_micron <= 0 {
            return Err(invalid("DEF units per micron must be positive"));
        }
        let mut table = Self::default();
        let Some(library) = library else {
            return Ok(table);
        };
        table.layer_stack = library
            .layers()
            .iter()
            .map(|layer| {
                (
                    layer.name.clone(),
                    (layer.stack_index, layer.kind == LayerKind::Cut),
                )
            })
            .collect();

        let scale = dbu_per_micron as f64;
        for source in library.vias() {
            let cut_pattern = source.pattern.clone();
            let cut_array = if let Some(array) = &source.cut_array {
                if array.rows == 0 || array.cols == 0 {
                    return Err(invalid("empty LEF via cut array"));
                }
                let pattern = cut_pattern
                    .as_deref()
                    .map(|text| CutPattern::parse(text, array.rows, array.cols))
                    .transpose()?;
                Some(DefViaCutArray {
                    cut_layer: array.cut_layer.clone(),
                    rows: array.rows,
                    cols: array.cols,
                    grid: CutGrid::Lef {
                        first_center: [array.first_center_x * scale, array.first_center_y * scale],
                        size: [array.cut_w * scale, array.cut_h * scale],
                        pitch: [array.pitch_x * scale, array.pitch_y * scale],
                    },
                    pattern,
                })
            } else {
                None
            };
            let mut layers = Vec::with_capacity(source.layers.len());
            for layer in &source.layers {
                if let Some(array) = cut_array
                    .as_ref()
                    .filter(|array| array.cut_layer == layer.name)
                {
                    layers.push(rect_layer(layer.name.clone(), array.bbox()?));
                    continue;
                }
                let mut shapes = Vec::with_capacity(layer.shapes.len());
                for shape in &layer.shapes {
                    let bbox = float_bbox(shape.bbox.map(|v| v * scale))?;
                    let points = shape
                        .points
                        .iter()
                        .map(|(x, y)| {
                            Ok((
                                float_coord((x * scale).round())?,
                                float_coord((y * scale).round())?,
                            ))
                        })
                        .collect::<io::Result<_>>()?;
                    shapes.push(DefViaGeometry {
                        mask: shape.mask,
                        bbox,
                        points,
                    });
                }
                layers.push(DefViaLayer {
                    name: layer.name.clone(),
                    shapes,
                });
            }
            table.insert(DefVia {
                name: source.name.clone(),
                bot_routing_layer: source.bot_routing_layer.clone(),
                cut_layer: source.cut_layer.clone(),
                top_routing_layer: source.top_routing_layer.clone(),
                layers,
                rule: source.rule.clone(),
                cut_pattern,
                cut_mask: None,
                cut_array,
                bbox: None,
            })?;
        }
        Ok(table)
    }

    /// Resolve a name to its table-local ID.
    pub fn id(&self, name: &str) -> Option<ViaId> {
        self.by_name.get(name).copied()
    }

    /// Look up a via master by ID.
    pub fn get(&self, id: ViaId) -> Option<&DefVia> {
        self.vias.get(id.0 as usize)
    }

    /// Masters in table order. A DEF override keeps the original LEF ID.
    pub fn vias(&self) -> &[DefVia] {
        &self.vias
    }

    fn insert(&mut self, mut via: DefVia) -> io::Result<()> {
        via.update_bbox();
        if let Some(id) = self.id(&via.name) {
            self.vias[id.0 as usize] = via;
        } else {
            let id =
                ViaId(u32::try_from(self.vias.len()).map_err(|_| invalid("too many via masters"))?);
            self.by_name.insert(via.name.clone(), id);
            self.vias.push(via);
        }
        Ok(())
    }

    pub(super) fn read_section<R: Read>(&mut self, lexer: &mut Lexer<R>) -> io::Result<()> {
        // The declared count is advisory in the reference parser, which
        // accepts stale counts and parses records until `END VIAS`.
        let _declared = number::<u32, _>(lexer)?;
        expect_text(lexer, ";")?;
        loop {
            let marker = required(lexer)?;
            if marker.is_keyword("END") {
                if !required(lexer)?.is_keyword("VIAS") {
                    return Err(invalid("expected END VIAS"));
                }
                return Ok(());
            }
            if !marker.is_keyword("-") {
                return Err(invalid(format!(
                    "unexpected token in VIAS at byte {}",
                    marker.offset
                )));
            }
            let via = self.read_via(lexer)?;
            self.insert(via)?;
        }
    }

    fn read_via<R: Read>(&self, lexer: &mut Lexer<R>) -> io::Result<DefVia> {
        let name = required(lexer)?.text;
        let mut layers = Vec::new();
        let mut generated = GeneratedVia::default();
        let mut cut_mask = None;
        let mut marker = required(lexer)?;
        while marker.is_keyword("+") {
            let clause = required(lexer)?;
            if clause.is_keyword("RECT") || clause.is_keyword("POLYGON") {
                marker = read_fixed_shape(lexer, &mut layers, clause.is_keyword("POLYGON"))?;
            } else {
                match clause.text.to_ascii_uppercase().as_str() {
                    "VIARULE" => generated.rule = Some(required(lexer)?.text),
                    "CUTSIZE" => generated.size = Some(numbers(lexer)?),
                    "LAYERS" => {
                        generated.layers = Some([
                            required(lexer)?.text,
                            required(lexer)?.text,
                            required(lexer)?.text,
                        ]);
                    }
                    "CUTSPACING" => generated.spacing = Some(numbers(lexer)?),
                    "ENCLOSURE" => generated.enclosure = Some(numbers(lexer)?),
                    "ROWCOL" => generated.row_col = Some([number(lexer)?, number(lexer)?]),
                    "ORIGIN" => generated.origin = numbers(lexer)?,
                    "OFFSET" => generated.offset = numbers(lexer)?,
                    "PATTERN" => generated.pattern = Some(required(lexer)?.text),
                    "CUTMASK" => cut_mask = Some(read_cut_mask(lexer)?),
                    // Via-level extensions such as MASK, RESISTANCE, and
                    // PROPERTY do not define local shapes.
                    _ => {
                        marker = skip_via_clause(lexer)?;
                        continue;
                    }
                }
                marker = required(lexer)?;
            }
        }
        if !marker.is_keyword(";") {
            return Err(invalid(format!("expected ';' after via {name}")));
        }
        if layers.is_empty() {
            return generated.finish(name, cut_mask);
        }
        if generated.rule.is_some() {
            return Err(invalid(format!(
                "via {name} mixes fixed shapes and VIARULE"
            )));
        }
        let [bot_routing_layer, cut_layer, top_routing_layer] = self.fixed_layer_roles(&layers);
        Ok(DefVia {
            name,
            bot_routing_layer,
            cut_layer,
            top_routing_layer,
            layers,
            rule: None,
            cut_pattern: None,
            cut_mask,
            cut_array: None,
            bbox: None,
        })
    }

    fn fixed_layer_roles(&self, layers: &[DefViaLayer]) -> [Option<String>; 3] {
        if layers.len() != 3 {
            return [None, None, None];
        }
        let mut names = [&layers[0].name, &layers[1].name, &layers[2].name];
        if names
            .iter()
            .all(|&layer| self.layer_stack.contains_key(layer))
        {
            names.sort_by_key(|&layer| self.layer_stack[layer].0);
        } else {
            let cut_index = if self.layer_stack.is_empty() {
                // Preserve the positional fallback when the names are ambiguous.
                let mut candidates = (0..names.len()).filter(|&i| looks_like_cut_layer(names[i]));
                candidates.next().filter(|_| candidates.next().is_none())
            } else {
                names
                    .iter()
                    .position(|&layer| self.layer_stack.get(layer).is_some_and(|&(_, cut)| cut))
            };
            // Keep the source order of the two routing layers when the
            // technology stack cannot order them.
            if let Some(index) = cut_index {
                names.swap(index, 1);
            }
        }
        names.map(|name| Some(name.clone()))
    }
}

fn looks_like_cut_layer(name: &str) -> bool {
    matches!(name.as_bytes(), [b'V' | b'v', b'0'..=b'9', ..])
        || name.get(..3).is_some_and(|prefix| {
            prefix.eq_ignore_ascii_case("VIA") || prefix.eq_ignore_ascii_case("CUT")
        })
}

fn read_cut_mask<R: Read>(lexer: &mut Lexer<R>) -> io::Result<String> {
    let token = required(lexer)?;
    let digits = token
        .text
        .strip_prefix("0x")
        .or_else(|| token.text.strip_prefix("0X"))
        .unwrap_or(&token.text);
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err(invalid(format!(
            "invalid via CUTMASK '{}' at byte {}",
            token.text, token.offset,
        )));
    }
    Ok(token.text)
}

fn skip_via_clause<R: Read>(lexer: &mut Lexer<R>) -> io::Result<Token> {
    let mut depth = 0usize;
    loop {
        let token = required(lexer)?;
        if token.is_keyword(";") || (depth == 0 && token.is_keyword("+")) {
            return Ok(token);
        }
        if token.is_keyword("(") {
            depth += 1;
        } else if token.is_keyword(")") {
            depth = depth.saturating_sub(1);
        }
    }
}

fn read_fixed_shape<R: Read>(
    lexer: &mut Lexer<R>,
    layers: &mut Vec<DefViaLayer>,
    polygon: bool,
) -> io::Result<Token> {
    let layer = required(lexer)?.text;
    let mut marker = required(lexer)?;
    let mask = if marker.is_keyword("+") {
        if !required(lexer)?.is_keyword("MASK") {
            return Err(invalid("expected MASK before via coordinates"));
        }
        marker = required(lexer)?;
        let mask = marker
            .text
            .parse()
            .map_err(|_| invalid("invalid via MASK"))?;
        marker = required(lexer)?;
        Some(mask)
    } else if marker.is_keyword("MASK") {
        let mask = number(lexer)?;
        marker = required(lexer)?;
        Some(mask)
    } else {
        None
    };

    let mut points = Vec::new();
    let mut bbox = None;
    let mut previous = None;
    let mut count = 0usize;
    while marker.is_keyword("(") && (polygon || count < 2) {
        let x = coordinate(lexer, previous.map(|p: (i64, i64)| p.0))?;
        let y = coordinate(lexer, previous.map(|p| p.1))?;
        expect_text(lexer, ")")?;
        let point_bbox = [x, y, x, y];
        bbox = Some(bbox.map_or(point_bbox, |current| union(current, point_bbox)));
        if polygon {
            points.push((x, y));
        }
        previous = Some((x, y));
        count += 1;
        marker = required(lexer)?;
    }
    let minimum = if polygon { 3 } else { 2 };
    let bbox = bbox
        .filter(|_| count >= minimum)
        .ok_or_else(|| invalid("too few coordinates in via geometry"))?;
    let shape = DefViaGeometry { mask, bbox, points };
    if let Some(existing) = layers.iter_mut().find(|entry| entry.name == layer) {
        existing.shapes.push(shape);
    } else {
        layers.push(DefViaLayer {
            name: layer,
            shapes: vec![shape],
        });
    }
    Ok(marker)
}

#[derive(Default)]
struct GeneratedVia {
    rule: Option<String>,
    size: Option<[i64; 2]>,
    layers: Option<[String; 3]>,
    spacing: Option<[i64; 2]>,
    enclosure: Option<[i64; 4]>,
    row_col: Option<[u32; 2]>,
    origin: [i64; 2],
    offset: [i64; 4],
    pattern: Option<String>,
}

impl GeneratedVia {
    fn finish(self, name: String, cut_mask: Option<String>) -> io::Result<DefVia> {
        let rule = self
            .rule
            .ok_or_else(|| invalid("generated via lacks VIARULE"))?;
        let [bot, cut, top] = self
            .layers
            .ok_or_else(|| invalid("generated via lacks LAYERS"))?;
        let size = self
            .size
            .ok_or_else(|| invalid("generated via lacks CUTSIZE"))?;
        let spacing = self
            .spacing
            .ok_or_else(|| invalid("generated via lacks CUTSPACING"))?;
        let enclosure = self
            .enclosure
            .ok_or_else(|| invalid("generated via lacks ENCLOSURE"))?;
        let [rows, cols] = self.row_col.unwrap_or([1, 1]);
        if rows == 0 || cols == 0 || size.iter().any(|&v| v <= 0) || spacing.iter().any(|&v| v < 0)
        {
            return Err(invalid(format!("invalid cut grid for via {name}")));
        }

        let size = size.map(doubled);
        let spacing = spacing.map(doubled);
        let pitch = [size[0] + spacing[0], size[1] + spacing[1]];
        let span = [
            pitch[0] * i128::from(cols - 1) + size[0],
            pitch[1] * i128::from(rows - 1) + size[1],
        ];
        let origin = self.origin.map(doubled);
        let first = [origin[0] - span[0] / 2, origin[1] - span[1] / 2];
        let pattern = self
            .pattern
            .as_deref()
            .map(|text| CutPattern::parse(text, rows, cols))
            .transpose()?;
        let array = DefViaCutArray {
            cut_layer: cut.clone(),
            rows,
            cols,
            grid: CutGrid::Def {
                first_lower: first,
                size,
                pitch,
            },
            pattern,
        };

        let cut_bbox = array.bbox()?;
        let full_grid = [first[0], first[1], first[0] + span[0], first[1] + span[1]];
        let enc = enclosure.map(doubled);
        let offset = self.offset.map(doubled);
        let layers = vec![
            rect_layer(
                bot.clone(),
                enclosure_bbox(full_grid, enc[0], enc[1], offset[0], offset[1])?,
            ),
            rect_layer(cut.clone(), cut_bbox),
            rect_layer(
                top.clone(),
                enclosure_bbox(full_grid, enc[2], enc[3], offset[2], offset[3])?,
            ),
        ];
        Ok(DefVia {
            name,
            bot_routing_layer: Some(bot),
            cut_layer: Some(cut),
            top_routing_layer: Some(top),
            layers,
            rule: Some(rule),
            cut_pattern: self.pattern,
            cut_mask,
            cut_array: Some(array),
            bbox: None,
        })
    }
}

fn rect_layer(name: String, bbox: [i64; 4]) -> DefViaLayer {
    DefViaLayer {
        name,
        shapes: vec![DefViaGeometry {
            mask: None,
            bbox,
            points: Vec::new(),
        }],
    }
}

fn enclosure_bbox(
    [x0, y0, x1, y1]: [i128; 4],
    enc_x: i128,
    enc_y: i128,
    offset_x: i128,
    offset_y: i128,
) -> io::Result<[i64; 4]> {
    let x0 = x0 + offset_x - enc_x;
    let x1 = x1 + offset_x + enc_x;
    let y0 = y0 + offset_y - enc_y;
    let y1 = y1 + offset_y + enc_y;
    if x0 > x1 || y0 > y1 {
        return Err(invalid("via enclosure inverts the routing rectangle"));
    }
    half_dbu_bbox([x0, y0, x1, y1])
}

fn doubled(value: i64) -> i128 {
    2 * i128::from(value)
}

fn half_dbu_bbox([x0, y0, x1, y1]: [i128; 4]) -> io::Result<[i64; 4]> {
    Ok([
        dbu_coord(x0.div_euclid(2))?,
        dbu_coord(y0.div_euclid(2))?,
        dbu_coord((x1 + 1).div_euclid(2))?,
        dbu_coord((y1 + 1).div_euclid(2))?,
    ])
}

fn float_bbox(bbox: [f64; 4]) -> io::Result<[i64; 4]> {
    let [x0, y0, x1, y1] = bbox.map(|value| {
        let nearest = value.round();
        // Remove floating-point noise from unit conversion at integral edges.
        if (value - nearest).abs() <= value.abs().max(1.0) * f64::EPSILON * 8.0 {
            nearest
        } else {
            value
        }
    });
    Ok([
        float_coord(x0.floor())?,
        float_coord(y0.floor())?,
        float_coord(x1.ceil())?,
        float_coord(y1.ceil())?,
    ])
}

fn float_coord(value: f64) -> io::Result<i64> {
    if !value.is_finite() {
        return Err(invalid("non-finite via coordinate"));
    }
    dbu_coord(value as i128)
}

fn dbu_coord(value: i128) -> io::Result<i64> {
    i64::try_from(value).map_err(|_| invalid("via coordinate exceeds the i64 DBU range"))
}

fn union(a: [i64; 4], b: [i64; 4]) -> [i64; 4] {
    [
        a[0].min(b[0]),
        a[1].min(b[1]),
        a[2].max(b[2]),
        a[3].max(b[3]),
    ]
}

fn required<R: Read>(lexer: &mut Lexer<R>) -> io::Result<Token> {
    lexer
        .next_token()?
        .ok_or_else(|| io::Error::new(io::ErrorKind::UnexpectedEof, "unterminated DEF VIAS"))
}

fn number<T: std::str::FromStr, R: Read>(lexer: &mut Lexer<R>) -> io::Result<T> {
    let token = required(lexer)?;
    token.text.parse().map_err(|_| {
        invalid(format!(
            "invalid via number '{}' at byte {}",
            token.text, token.offset,
        ))
    })
}

fn numbers<const N: usize, R: Read>(lexer: &mut Lexer<R>) -> io::Result<[i64; N]> {
    let mut values = [0; N];
    for value in &mut values {
        *value = number(lexer)?;
    }
    Ok(values)
}

fn coordinate<R: Read>(lexer: &mut Lexer<R>, previous: Option<i64>) -> io::Result<i64> {
    let token = required(lexer)?;
    if token.is_keyword("*") {
        previous.ok_or_else(|| invalid("via coordinate '*' lacks a previous value"))
    } else {
        token.text.parse().map_err(|_| {
            invalid(format!(
                "invalid via coordinate '{}' at byte {}",
                token.text, token.offset,
            ))
        })
    }
}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct CutPattern {
    rows: Vec<PatternRows>,
    bounds: [u32; 4],
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct PatternRows {
    range: std::ops::Range<u32>,
    columns: Vec<PatternColumns>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct PatternColumns {
    range: std::ops::Range<u32>,
    bits: u8,
}

impl CutPattern {
    fn parse(text: &str, rows: u32, cols: u32) -> io::Result<Self> {
        let body = match text.rsplit_once('_') {
            Some((body, suffix))
                if suffix.eq_ignore_ascii_case("MR") || suffix.eq_ignore_ascii_case("MC") =>
            {
                body
            }
            _ => text,
        };
        let mut fields = body.split('_');
        let mut row_start = 0u32;
        let mut row_runs = Vec::new();
        let mut bounds = [u32::MAX, u32::MAX, 0, 0];
        while let Some(count) = fields.next() {
            let count = u32::from_str_radix(count, 16)
                .ok()
                .filter(|&value| value > 0)
                .ok_or_else(|| invalid("invalid via PATTERN row count"))?;
            let end = row_start
                .checked_add(count)
                .filter(|&end| end <= rows)
                .ok_or_else(|| invalid("too many rows in via PATTERN"))?;
            let word = fields
                .next()
                .ok_or_else(|| invalid("missing via PATTERN row"))?;
            let mut digits = word.bytes();
            let mut columns = Vec::new();
            let mut col_start = 0u32;
            while let Some(mut digit) = digits.next() {
                let mut repeat = 1;
                if digit.eq_ignore_ascii_case(&b'R') {
                    repeat = pattern_digit(digits.next())?;
                    digit = digits
                        .next()
                        .ok_or_else(|| invalid("missing via PATTERN digit"))?;
                }
                let bits = pattern_digit(Some(digit))?;
                let col_end = col_start.saturating_add(4 * u32::from(repeat)).min(cols);
                if col_end > col_start && bits != 0 {
                    let run = PatternColumns {
                        range: col_start..col_end,
                        bits,
                    };
                    let mut occupied = run.indices();
                    if let Some(first) = occupied.next() {
                        let last = occupied.last().unwrap_or(first);
                        bounds[0] = bounds[0].min(first);
                        bounds[1] = bounds[1].min(row_start);
                        bounds[2] = bounds[2].max(last);
                        bounds[3] = bounds[3].max(end - 1);
                        columns.push(run);
                    }
                }
                col_start = col_end;
            }
            if !columns.is_empty() {
                row_runs.push(PatternRows {
                    range: row_start..end,
                    columns,
                });
            }
            row_start = end;
        }
        if row_start != rows || bounds[0] == u32::MAX {
            return Err(invalid(
                "via PATTERN must cover ROWCOL rows and contain a cut",
            ));
        }
        Ok(Self {
            rows: row_runs,
            bounds,
        })
    }

    fn indices(&self) -> impl Iterator<Item = (u32, u32)> + '_ {
        self.rows.iter().flat_map(|run| {
            run.range.clone().flat_map(|row| {
                run.columns
                    .iter()
                    .flat_map(move |columns| columns.indices().map(move |col| (row, col)))
            })
        })
    }
}

impl PatternColumns {
    fn indices(&self) -> impl Iterator<Item = u32> + '_ {
        self.range
            .clone()
            .filter(|&col| self.bits & (8 >> ((col - self.range.start) % 4)) != 0)
    }
}

fn pattern_digit(digit: Option<u8>) -> io::Result<u8> {
    digit
        .and_then(|digit| char::from(digit).to_digit(16))
        .map(|digit| digit as u8)
        .ok_or_else(|| invalid("invalid hexadecimal digit in via PATTERN"))
}

/// The die-coordinate bounds of one cut in a placed via.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ViaCut<'a> {
    pub layer: &'a str,
    pub bbox: [i64; 4],
    /// The explicit instance cut mask, or the cut shape's master mask.
    pub mask: Option<u8>,
}

impl PdnViaPlacement {
    /// Bounds of the oriented via and all repetitions in die DBU.
    ///
    /// Bounds outside the DBU range saturate to the corresponding i64 endpoint.
    /// An unavailable or empty master returns the placement origin as a point.
    pub fn overall_bbox(&self, table: &ViaTable) -> [i64; 4] {
        self.wide_bbox(table)
            .map(|bbox| {
                bbox.map(|value| value.clamp(i128::from(i64::MIN), i128::from(i64::MAX)) as i64)
            })
            .unwrap_or([self.x, self.y, self.x, self.y])
    }

    /// Checked bounds for callers that need to detect missing or out-of-range geometry.
    pub fn try_overall_bbox(&self, table: &ViaTable) -> Option<[i64; 4]> {
        checked_bbox(self.wide_bbox(table)?)
    }

    fn wide_bbox(&self, table: &ViaTable) -> Option<[i128; 4]> {
        let local = table.get(self.via_id)?.bbox()?;
        let dx = i128::from(self.step_x) * i128::from(self.num_x.checked_sub(1)?);
        let dy = i128::from(self.step_y) * i128::from(self.num_y.checked_sub(1)?);
        let [x0, y0, x1, y1] = self.oriented_bbox(local, i128::from(self.x), i128::from(self.y));
        Some([
            x0 + dx.min(0),
            y0 + dy.min(0),
            x1 + dx.max(0),
            y1 + dy.max(0),
        ])
    }

    /// Visit cuts in row-major order of placement repetitions, then in master
    /// order. Cuts whose bounds exceed the DBU range are omitted.
    pub fn cuts<'a>(&'a self, table: &'a ViaTable) -> impl Iterator<Item = ViaCut<'a>> + 'a {
        table.get(self.via_id).into_iter().flat_map(move |via| {
            (0..self.num_y).flat_map(move |row| {
                let y = i128::from(self.y) + i128::from(row) * i128::from(self.step_y);
                (0..self.num_x).flat_map(move |col| {
                    let x = i128::from(self.x) + i128::from(col) * i128::from(self.step_x);
                    via.cuts().filter_map(move |cut| {
                        Some(ViaCut {
                            bbox: checked_bbox(self.oriented_bbox(cut.bbox, x, y))?,
                            mask: (self.cut_mask != 0).then_some(self.cut_mask).or(cut.mask),
                            ..cut
                        })
                    })
                })
            })
        })
    }

    fn oriented_bbox(&self, bbox: [i64; 4], x: i128, y: i128) -> [i128; 4] {
        let [x0, y0, x1, y1] = self.orient.transform_bounds(bbox);
        [x + x0, y + y0, x + x1, y + y1]
    }
}

fn checked_bbox([x0, y0, x1, y1]: [i128; 4]) -> Option<[i64; 4]> {
    Some([
        x0.try_into().ok()?,
        y0.try_into().ok()?,
        x1.try_into().ok()?,
        y1.try_into().ok()?,
    ])
}
