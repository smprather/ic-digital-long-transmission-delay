use std::path::Path;

use super::cell_lef::{
    LefLexer, LefResult, SliceToken, group_name, parse_number, parse_number_token, value_error,
};
use super::layer::LayerStack;

/// A fixed or generated LEF via, with geometry in microns.
#[derive(Clone, Debug, PartialEq)]
pub struct ViaDef {
    pub name: String,
    pub is_default: bool,
    pub rule: Option<String>,
    pub resistance: Option<f64>,
    /// Optional cut pattern from a generated via.
    pub pattern: Option<String>,
    /// Layer shapes in declaration order. Generated vias have one bounding
    /// rectangle on each of the bottom, cut and top layers.
    pub layers: Vec<ViaLayer>,
    pub cut_array: Option<ViaCutArray>,
    pub bot_routing_layer: Option<String>,
    pub cut_layer: Option<String>,
    pub top_routing_layer: Option<String>,
}

impl ViaDef {
    pub(super) fn resolve_fixed_layers(&mut self, stack: &LayerStack) {
        if self.rule.is_some() {
            return;
        }
        let [first, second, third] = self.layers.as_slice() else {
            return;
        };
        let Some((a, b, c)) = stack
            .get(&first.name)
            .zip(stack.get(&second.name))
            .zip(stack.get(&third.name))
            .map(|((a, b), c)| (a, b, c))
        else {
            return;
        };
        let mut ordered = [a, b, c];
        ordered.sort_by_key(|layer| layer.stack_index);
        self.bot_routing_layer = Some(ordered[0].name.clone());
        self.cut_layer = Some(ordered[1].name.clone());
        self.top_routing_layer = Some(ordered[2].name.clone());
    }
}

/// Shapes on a single layer of a LEF via.
#[derive(Clone, Debug, PartialEq)]
pub struct ViaLayer {
    pub name: String,
    pub shapes: Vec<ViaGeometry>,
}

/// A via rectangle or polygon, in microns.
#[derive(Clone, Debug, PartialEq)]
pub struct ViaGeometry {
    pub mask: Option<u8>,
    /// Lower x, lower y, upper x, upper y.
    pub bbox: [f64; 4],
    /// Polygon vertices in file order. Rectangles leave this empty.
    pub points: Vec<(f64, f64)>,
}

impl ViaGeometry {
    fn rect(bbox: [f64; 4]) -> Self {
        Self {
            mask: None,
            bbox,
            points: Vec::new(),
        }
    }
}

/// A generated array of cuts. The first center is the lower-left cut and
/// pitches are center-to-center distances in microns.
#[derive(Clone, Debug, PartialEq)]
pub struct ViaCutArray {
    pub cut_layer: String,
    pub rows: u32,
    pub cols: u32,
    pub cut_w: f64,
    pub cut_h: f64,
    pub pitch_x: f64,
    pub pitch_y: f64,
    pub first_center_x: f64,
    pub first_center_y: f64,
}

/// Technology metadata from a LEF `VIARULE GENERATE` declaration, in microns.
#[derive(Clone, Debug, PartialEq)]
pub struct ViaRule {
    pub name: String,
    pub is_default: bool,
    pub bot_layer: String,
    pub top_layer: String,
    /// Cut layer, absent on obsolete two-layer generated rules.
    pub cut_layer: Option<String>,
    pub cut_rect: Option<[f64; 4]>,
    /// Center-to-center spacing along x and y.
    pub cut_spacing: Option<[f64; 2]>,
    /// Bottom-layer overhangs followed by top-layer overhangs.
    pub enclosure: Option<[f64; 4]>,
}

impl ViaRule {
    pub(super) fn order_routing_layers(&mut self, stack: &LayerStack) {
        if let Some((bot, top)) = stack.get(&self.bot_layer).zip(stack.get(&self.top_layer))
            && top.stack_index < bot.stack_index
        {
            std::mem::swap(&mut self.bot_layer, &mut self.top_layer);
            if let Some([bx, by, tx, ty]) = self.enclosure {
                self.enclosure = Some([tx, ty, bx, by]);
            }
        }
    }
}

#[derive(Default)]
struct GeneratedVia {
    layers: Option<[String; 3]>,
    size: Option<[f64; 2]>,
    spacing: Option<[f64; 2]>,
    enclosure: Option<[f64; 4]>,
    row_col: Option<[u32; 2]>,
    origin: [f64; 2],
    offset: [f64; 4],
}

impl GeneratedVia {
    fn apply(self, via: &mut ViaDef, ctx: &impl Fn() -> String) -> LefResult<()> {
        let missing = |what| super::cell_lef::LefError::Value(format!("{}missing {what}", ctx()));
        let [bot_layer, cut_layer, top_layer] = self.layers.ok_or_else(|| missing("LAYERS"))?;
        let [cut_w, cut_h] = self.size.ok_or_else(|| missing("CUTSIZE"))?;
        let [sx, sy] = self.spacing.ok_or_else(|| missing("CUTSPACING"))?;
        let [bx, by, tx, ty] = self.enclosure.ok_or_else(|| missing("ENCLOSURE"))?;
        let [rows, cols] = self.row_col.unwrap_or([1, 1]);
        let [x, y] = self.origin;
        let [xb, yb, xt, yt] = self.offset;
        let pitch_x = cut_w + sx;
        let pitch_y = cut_h + sy;
        if cut_w <= 0.0 || cut_h <= 0.0 || pitch_x <= 0.0 || pitch_y <= 0.0 {
            return value_error(format!(
                "{}cut dimensions and pitches must be positive",
                ctx()
            ));
        }
        let dx = f64::from(cols - 1) * pitch_x / 2.0;
        let dy = f64::from(rows - 1) * pitch_y / 2.0;
        let half_w = cut_w / 2.0 + dx;
        let half_h = cut_h / 2.0 + dy;
        let bounds = |cx: f64, cy: f64, rx: f64, ry: f64| [cx - rx, cy - ry, cx + rx, cy + ry];
        for (name, bbox) in [
            (&bot_layer, bounds(x + xb, y + yb, half_w + bx, half_h + by)),
            (&cut_layer, bounds(x, y, half_w, half_h)),
            (&top_layer, bounds(x + xt, y + yt, half_w + tx, half_h + ty)),
        ] {
            if !bbox.iter().all(|v| v.is_finite()) || bbox[0] > bbox[2] || bbox[1] > bbox[3] {
                return value_error(format!("{}invalid generated geometry on {name}", ctx()));
            }
            via.layers.push(ViaLayer {
                name: name.clone(),
                shapes: vec![ViaGeometry::rect(bbox)],
            });
        }
        via.cut_array = Some(ViaCutArray {
            cut_layer: cut_layer.clone(),
            rows,
            cols,
            cut_w,
            cut_h,
            pitch_x,
            pitch_y,
            first_center_x: x - dx,
            first_center_y: y - dy,
        });
        via.bot_routing_layer = Some(bot_layer);
        via.cut_layer = Some(cut_layer);
        via.top_routing_layer = Some(top_layer);
        Ok(())
    }
}

pub(super) fn parse_via(lexer: &mut LefLexer<'_>, path: &Path, name: String) -> LefResult<ViaDef> {
    let ctx = || format!("{}: VIA {name} ", path.display());
    let mut via = ViaDef {
        name: name.clone(),
        is_default: false,
        rule: None,
        resistance: None,
        pattern: None,
        layers: Vec::new(),
        cut_array: None,
        bot_routing_layer: None,
        cut_layer: None,
        top_routing_layer: None,
    };
    let mut generated = GeneratedVia::default();
    let mut layer_index = None;
    loop {
        let token = lexer.required(|| format!("{}missing END", ctx()))?;
        let key = token.as_str().to_ascii_uppercase();
        match key.as_str() {
            "END" => {
                end_named(lexer, &name, &ctx)?;
                if via.rule.is_some() {
                    if !via.layers.is_empty() {
                        return value_error(format!(
                            "{}contains both generated and fixed geometry",
                            ctx()
                        ));
                    }
                    generated.apply(&mut via, &ctx)?;
                }
                return Ok(via);
            }
            "DEFAULT" => via.is_default = true,
            "GENERATED" | ";" => (),
            "LAYER" => {
                let name = group_name(lexer, path, "LAYER")?;
                layer_index = Some(
                    via.layers
                        .iter()
                        .position(|l| l.name == name)
                        .unwrap_or_else(|| {
                            via.layers.push(ViaLayer {
                                name,
                                shapes: Vec::new(),
                            });
                            via.layers.len() - 1
                        }),
                );
                statement_end(lexer, &ctx, &key)?;
            }
            "RECT" | "POLYGON" => {
                let Some(layer_index) = layer_index else {
                    return value_error(format!("{}{key} appears before LAYER", ctx()));
                };
                let Some(geometry) = parse_geometry(lexer, &ctx, &key)? else {
                    return value_error(format!("{}ITERATE is unsupported in VIA {key}", ctx()));
                };
                via.layers[layer_index].shapes.push(geometry);
            }
            "VIARULE" | "PATTERN" => {
                let value = group_name(lexer, path, &key)?;
                if key == "VIARULE" {
                    via.rule = Some(value);
                } else {
                    via.pattern = Some(value);
                }
                statement_end(lexer, &ctx, &key)?;
            }
            "LAYERS" => {
                generated.layers = Some([
                    group_name(lexer, path, "LAYERS")?,
                    group_name(lexer, path, "LAYERS")?,
                    group_name(lexer, path, "LAYERS")?,
                ]);
                statement_end(lexer, &ctx, &key)?;
            }
            "CUTSIZE" => generated.size = Some(numbers(lexer, &ctx, &key)?),
            "CUTSPACING" => generated.spacing = Some(numbers(lexer, &ctx, &key)?),
            "ENCLOSURE" => generated.enclosure = Some(numbers(lexer, &ctx, &key)?),
            "ORIGIN" => generated.origin = numbers(lexer, &ctx, &key)?,
            "OFFSET" => generated.offset = numbers(lexer, &ctx, &key)?,
            "RESISTANCE" => {
                let [value] = numbers(lexer, &ctx, &key)?;
                via.resistance = Some(value);
            }
            "ROWCOL" => {
                let count = |lexer: &mut LefLexer<'_>| {
                    let word = lexer.required(|| format!("{}expected ROWCOL count", ctx()))?;
                    word.as_str()
                        .parse::<u32>()
                        .ok()
                        .filter(|&n| n > 0)
                        .ok_or_else(|| {
                            super::cell_lef::LefError::Value(format!(
                                "{}invalid ROWCOL count '{}'",
                                ctx(),
                                word.as_str()
                            ))
                        })
                };
                generated.row_col = Some([count(lexer)?, count(lexer)?]);
                statement_end(lexer, &ctx, &key)?;
            }
            "BEGINEXT" => lexer.skip_extension(|| format!("{}unterminated BEGINEXT", ctx()))?,
            _ => lexer.skip_statement(|| format!("{}unterminated {key} statement", ctx()))?,
        }
    }
}

#[derive(Default)]
struct RuleLayer {
    name: String,
    enclosure: Option<[f64; 2]>,
    rect: Option<[f64; 4]>,
    spacing: Option<[f64; 2]>,
}

pub(super) fn parse_generated_rule(
    lexer: &mut LefLexer<'_>,
    path: &Path,
    name: String,
) -> LefResult<ViaRule> {
    let ctx = || format!("{}: VIARULE {name} ", path.display());
    let mut is_default = false;
    let mut layers = Vec::<RuleLayer>::new();
    loop {
        let token = lexer.required(|| format!("{}missing END", ctx()))?;
        let key = token.as_str().to_ascii_uppercase();
        match key.as_str() {
            "END" => {
                end_named(lexer, &name, &ctx)?;
                break;
            }
            "DEFAULT" => is_default = true,
            "LAYER" => {
                layers.push(RuleLayer {
                    name: group_name(lexer, path, &key)?,
                    ..RuleLayer::default()
                });
                statement_end(lexer, &ctx, &key)?;
            }
            "ENCLOSURE" | "RECT" | "SPACING" => {
                let Some(layer) = layers.last_mut() else {
                    return value_error(format!("{}{key} appears before LAYER", ctx()));
                };
                match key.as_str() {
                    "ENCLOSURE" => {
                        let first = parse_number(lexer, &ctx, &key)?;
                        let second = parse_number(lexer, &ctx, &key)?;
                        rule_qualifiers(lexer, &ctx, &key)?;
                        layer.enclosure = Some([first, second]);
                    }
                    "RECT" => {
                        let first = lexer.required(|| format!("{}expected RECT point", ctx()))?;
                        let (x0, y0) = parse_point(lexer, first, &ctx, &key)?;
                        let second = lexer.required(|| format!("{}expected RECT point", ctx()))?;
                        let (x1, y1) = parse_point(lexer, second, &ctx, &key)?;
                        statement_end(lexer, &ctx, &key)?;
                        layer.rect = Some(rect_bounds([x0, y0, x1, y1]));
                    }
                    _ => {
                        let x = parse_number(lexer, &ctx, &key)?;
                        let by = lexer.required(|| format!("{}expected BY in SPACING", ctx()))?;
                        if !by.is_keyword("BY") {
                            return value_error(format!("{}expected BY in SPACING", ctx()));
                        }
                        let y = parse_number(lexer, &ctx, &key)?;
                        rule_qualifiers(lexer, &ctx, &key)?;
                        layer.spacing = Some([x, y]);
                    }
                }
            }
            "BEGINEXT" => lexer.skip_extension(|| format!("{}unterminated BEGINEXT", ctx()))?,
            ";" => (),
            _ => lexer.skip_statement(|| format!("{}unterminated {key} statement", ctx()))?,
        }
    }
    if !(2..=3).contains(&layers.len()) {
        return value_error(format!("{}expected two or three LAYER statements", ctx()));
    }
    let cut_index = layers
        .iter()
        .position(|layer| layer.rect.is_some() || layer.spacing.is_some());
    let cut = if layers.len() == 2 {
        // LEF 5.5 and earlier generated rules listed only the two routing
        // layers; the reference parser still accepts them in later files.
        if cut_index.is_some() {
            return value_error(format!("{}two-layer rule defines cut geometry", ctx()));
        }
        None
    } else {
        Some(layers.remove(cut_index.unwrap_or(2)))
    };
    let top = layers.pop().unwrap();
    let bot = layers.pop().unwrap();
    let enclosure = bot
        .enclosure
        .zip(top.enclosure)
        .map(|([bx, by], [tx, ty])| [bx, by, tx, ty]);
    Ok(ViaRule {
        name,
        is_default,
        bot_layer: bot.name,
        top_layer: top.name,
        cut_layer: cut.as_ref().map(|cut| cut.name.clone()),
        cut_rect: cut.as_ref().and_then(|cut| cut.rect),
        cut_spacing: cut.as_ref().and_then(|cut| cut.spacing),
        enclosure,
    })
}

/// Read one LEF point, written either `x y` or `( x y )`.
fn parse_point<'a>(
    lexer: &mut LefLexer<'a>,
    first: SliceToken<'a>,
    ctx: &impl Fn() -> String,
    statement: &str,
) -> LefResult<(f64, f64)> {
    let missing = || format!("{}unterminated {statement}", ctx());
    if first.is_keyword("(") {
        let x = parse_number(lexer, ctx, statement)?;
        let y = parse_number(lexer, ctx, statement)?;
        let close = lexer.required(missing)?;
        if !close.is_keyword(")") {
            return value_error(format!("{}expected ')' in {statement}", ctx()));
        }
        Ok((x, y))
    } else if first.is_keyword(")") {
        value_error(format!("{}unexpected ')' in {statement}", ctx()))
    } else {
        Ok((
            parse_number_token(lexer, first, ctx, statement)?,
            parse_number(lexer, ctx, statement)?,
        ))
    }
}

/// Read the geometry body after RECT or POLYGON. Returns None for ITERATE.
pub(super) fn parse_geometry(
    lexer: &mut LefLexer<'_>,
    ctx: &impl Fn() -> String,
    kind: &str,
) -> LefResult<Option<ViaGeometry>> {
    let missing = || format!("{}unterminated {kind}", ctx());
    let mut first = lexer.required(missing)?;
    let mask = if first.is_keyword("MASK") {
        let token = lexer.required(|| format!("{}expected {kind} MASK number", ctx()))?;
        let mask = token.as_str().parse::<u8>().ok().filter(|&mask| mask > 0);
        let Some(mask) = mask else {
            return value_error(format!("{}invalid {kind} MASK '{}'", ctx(), token.as_str()));
        };
        first = lexer.required(missing)?;
        Some(mask)
    } else {
        None
    };
    if first.is_keyword("ITERATE") {
        lexer.skip_statement(missing)?;
        return Ok(None);
    }
    if kind == "RECT" {
        let (x0, y0) = parse_point(lexer, first, ctx, kind)?;
        let second = lexer.required(missing)?;
        let (x1, y1) = parse_point(lexer, second, ctx, kind)?;
        statement_end(lexer, ctx, kind)?;
        return Ok(Some(ViaGeometry {
            mask,
            bbox: rect_bounds([x0, y0, x1, y1]),
            points: Vec::new(),
        }));
    }
    let (mut x, mut y) = parse_point(lexer, first, ctx, kind)?;
    let mut bbox = [x, y, x, y];
    let mut points = vec![(x, y)];
    loop {
        let token = lexer.required(missing)?;
        if token.is_keyword(";") {
            break;
        }
        (x, y) = parse_point(lexer, token, ctx, kind)?;
        bbox = [
            bbox[0].min(x),
            bbox[1].min(y),
            bbox[2].max(x),
            bbox[3].max(y),
        ];
        points.push((x, y));
    }
    if points.len() < 3 {
        return value_error(format!("{}POLYGON needs at least three points", ctx()));
    }
    Ok(Some(ViaGeometry { mask, bbox, points }))
}

fn rect_bounds([x0, y0, x1, y1]: [f64; 4]) -> [f64; 4] {
    [x0.min(x1), y0.min(y1), x0.max(x1), y0.max(y1)]
}

fn numbers<const N: usize>(
    lexer: &mut LefLexer<'_>,
    ctx: &impl Fn() -> String,
    statement: &str,
) -> LefResult<[f64; N]> {
    let mut result = [0.0; N];
    for item in &mut result {
        *item = parse_number(lexer, ctx, statement)?;
    }
    statement_end(lexer, ctx, statement)?;
    Ok(result)
}

fn rule_qualifiers(
    lexer: &mut LefLexer<'_>,
    ctx: &impl Fn() -> String,
    statement: &str,
) -> LefResult<()> {
    let missing = || format!("{}expected ';' after {statement}", ctx());
    loop {
        let token = lexer.required(missing)?;
        if token.is_keyword(";") {
            return Ok(());
        }
        // A new rule statement before the semicolon indicates a missing terminator.
        if [
            "LAYER",
            "ENCLOSURE",
            "RECT",
            "SPACING",
            "RESISTANCE",
            "PROPERTY",
            "DIRECTION",
            "OVERHANG",
            "METALOVERHANG",
            "BEGINEXT",
            "END",
        ]
        .iter()
        .any(|keyword| token.is_keyword(keyword))
        {
            return value_error(missing());
        }
    }
}

fn statement_end(
    lexer: &mut LefLexer<'_>,
    ctx: &impl Fn() -> String,
    statement: &str,
) -> LefResult<()> {
    let missing = || format!("{}expected ';' after {statement}", ctx());
    if lexer.required(missing)?.is_keyword(";") {
        Ok(())
    } else {
        value_error(missing())
    }
}

fn end_named(lexer: &mut LefLexer<'_>, name: &str, ctx: &impl Fn() -> String) -> LefResult<()> {
    let end = lexer.required(|| format!("{}expected END {name}", ctx()))?;
    if end.bytes == name.as_bytes() {
        Ok(())
    } else {
        value_error(format!(
            "{}expected END {name}, got END {}",
            ctx(),
            end.as_str()
        ))
    }
}
