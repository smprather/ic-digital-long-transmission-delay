//! DEF floorplan metadata and unexpanded row and pin geometry.

use std::io::{self, Read};
use std::path::Path;

use super::{ByteTokens, Lexer, Token, open_input, parse_def_units, skip_unrequested_def_data};
use crate::{Error, Orient};

/// Floorplan context in the DEF's database units.
#[derive(Clone, Debug, PartialEq)]
pub struct Floorplan {
    pub design_name: Option<String>,
    pub dbu_per_micron: i64,
    pub die_area: Option<DieArea>,
    pub rows: Vec<DefRow>,
    pub pg_pins: Vec<DefPgPin>,
    pub blockages: Vec<DefBlockage>,
}

impl Default for Floorplan {
    fn default() -> Self {
        Self {
            design_name: None,
            dbu_per_micron: 1000,
            die_area: None,
            rows: Vec::new(),
            pg_pins: Vec::new(),
            blockages: Vec::new(),
        }
    }
}

/// A rectangular or polygonal DEF `DIEAREA`. A rectangle has two points.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DieArea {
    pub points: Vec<(i64, i64)>,
    pub bbox: [i64; 4],
}

/// One DEF `ROW` and its optional site repetitions.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DefRow {
    pub name: String,
    pub site: String,
    pub orig_x: i64,
    pub orig_y: i64,
    pub orient: Orient,
    pub num_x: u32,
    pub num_y: u32,
    /// Zero when omitted in the DEF. The LEF site determines the default pitch.
    pub step_x: i64,
    /// Zero when omitted in the DEF. The LEF site determines the default pitch.
    pub step_y: i64,
}

/// A top-level pin marked `SPECIAL` or declared for `POWER` or `GROUND`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DefPgPin {
    pub name: String,
    pub net: Option<String>,
    pub use_kind: Option<String>,
    pub special: bool,
    pub ports: Vec<DefPinPort>,
}

/// A physical pin port, including the implicit port for a pin without `PORT`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DefPinPort {
    pub placement: Option<DefPinPlacement>,
    /// Geometry in die coordinates when placed, or as written for an unplaced port.
    pub shapes: Vec<DefPinShape>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DefPinStatus {
    Placed,
    Fixed,
    Cover,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DefPinPlacement {
    pub status: DefPinStatus,
    pub x: i64,
    pub y: i64,
    pub orient: Orient,
}

/// A pin rectangle or polygon on one routing layer.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DefPinShape {
    pub layer: String,
    pub mask: Option<u8>,
    pub geometry: DefGeometry,
}

/// An axis-aligned rectangle or a polygon. Rectangles store only their
/// bounding box. Polygons also store their vertices in source order.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DefGeometry {
    pub bbox: [i64; 4],
    pub points: Vec<(i64, i64)>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum DefBlockageKind {
    Routing { layer: String },
    Placement,
}

/// One DEF `BLOCKAGES` record and its geometry in die coordinates.
#[derive(Clone, Debug, PartialEq)]
pub struct DefBlockage {
    pub kind: DefBlockageKind,
    pub slots: bool,
    pub fills: bool,
    pub pushdown: bool,
    pub soft: bool,
    pub partial_density: Option<f64>,
    pub geometries: Vec<DefGeometry>,
}

/// Read floorplan data up to the first `COMPONENTS` section, or through
/// `END DESIGN` when there are no components. Use the PDN reader for pins and
/// blockages that occur after `COMPONENTS`.
pub fn read_def_floorplan(path: &Path) -> Result<Floorplan, Error> {
    let mut lexer = Lexer::new(open_input(path)?);
    let mut floorplan = Floorplan::default();
    while let Some(token) = lexer.next_token()? {
        if token.is_keyword("COMPONENTS") {
            break;
        }
        if token.is_keyword("END") {
            if next(&mut lexer, "DEF section name")?.is_keyword("DESIGN") {
                break;
            }
        } else if !read_floorplan_item(&mut lexer, &token, &mut floorplan, true, true)? {
            skip_unrequested_def_data(&mut lexer, &token)?;
        }
    }
    Ok(floorplan)
}

pub(super) fn read_floorplan_item<R: Read>(
    lexer: &mut Lexer<R>,
    token: &Token,
    floorplan: &mut Floorplan,
    include_pg_pins: bool,
    include_blockages: bool,
) -> io::Result<bool> {
    if token.is_keyword("DESIGN") {
        floorplan.design_name = Some(next(lexer, "DEF design name")?.text);
        expect(lexer, ";")?;
    } else if token.is_keyword("UNITS") {
        let mut dbu = None;
        parse_def_units(lexer, &mut dbu)?;
        if let Some(value) = dbu {
            if value <= 0 {
                return Err(invalid("DEF UNITS must be positive"));
            }
            floorplan.dbu_per_micron = value;
        }
    } else if token.is_keyword("DIEAREA") {
        floorplan.die_area = Some(read_die_area(lexer)?);
    } else if token.is_keyword("ROW") {
        floorplan.rows.push(read_row(lexer)?);
    } else if token.is_keyword("PINS") {
        let mut record = Vec::new();
        read_section(lexer, "PINS", |lexer, offset| {
            if !include_pg_pins {
                return lexer.skip_until_semicolon();
            }
            record.clear();
            lexer.read_until_semicolon(&mut record)?;
            if is_pg_pin(&record) {
                record.push(b';');
                let mut pin_lexer = Lexer::with_buffer_limit(record.as_slice(), record.len());
                let pin = read_pin(&mut pin_lexer).map_err(|err| {
                    io::Error::new(
                        err.kind(),
                        format!("DEF PINS record starting at byte {offset}: {err}"),
                    )
                })?;
                floorplan.pg_pins.push(pin);
            }
            Ok(())
        })?;
    } else if token.is_keyword("BLOCKAGES") {
        read_section(lexer, "BLOCKAGES", |lexer, _| {
            if include_blockages {
                floorplan.blockages.push(read_blockage(lexer)?);
                Ok(())
            } else {
                lexer.skip_until_semicolon()
            }
        })?;
    } else {
        return Ok(false);
    }
    Ok(true)
}

pub(super) fn read_die_area<R: Read>(lexer: &mut Lexer<R>) -> io::Result<DieArea> {
    let first = next(lexer, "DEF DIEAREA point")?;
    let (points, end) = points(lexer, first)?;
    if !end.is_keyword(";") || points.len() < 2 {
        return Err(invalid("invalid DEF DIEAREA"));
    }
    let bbox = bounds(&points);
    if bbox[0] >= bbox[2] || bbox[1] >= bbox[3] {
        return Err(invalid("invalid DEF DIEAREA bounds"));
    }
    Ok(DieArea { points, bbox })
}

fn read_row<R: Read>(lexer: &mut Lexer<R>) -> io::Result<DefRow> {
    let mut row = DefRow {
        name: next(lexer, "DEF ROW name")?.text,
        site: next(lexer, "DEF ROW site")?.text,
        orig_x: number(lexer, "DEF ROW origin x")?,
        orig_y: number(lexer, "DEF ROW origin y")?,
        orient: orientation(lexer)?,
        num_x: 1,
        num_y: 1,
        step_x: 0,
        step_y: 0,
    };
    let mut token = next(lexer, "DEF ROW suffix")?;
    if token.is_keyword("DO") {
        row.num_x = number(lexer, "DEF ROW x count")?;
        expect(lexer, "BY")?;
        row.num_y = number(lexer, "DEF ROW y count")?;
        token = next(lexer, "DEF ROW suffix")?;
        if token.is_keyword("STEP") {
            row.step_x = number(lexer, "DEF ROW x step")?;
            row.step_y = number(lexer, "DEF ROW y step")?;
            token = next(lexer, "DEF ROW suffix")?;
        }
    }
    if token.is_keyword("+") {
        lexer.skip_until_semicolon()?;
    } else if !token.is_keyword(";") {
        return Err(invalid(format!(
            "invalid DEF ROW suffix at byte {}",
            token.offset
        )));
    }
    Ok(row)
}

fn is_pg_pin(record: &[u8]) -> bool {
    let mut tokens = ByteTokens::new(record);
    tokens.next(); // Pin name.
    let mut pg_use = false;
    let mut depth = 0usize;
    while let Some((_, token, quoted)) = tokens.next_with_start() {
        if quoted {
            continue;
        }
        if token == b"(" {
            depth += 1;
        } else if token == b")" {
            depth = depth.saturating_sub(1);
        }
        if depth != 0 || token != b"+" {
            continue;
        }
        let Some((_, keyword, false)) = tokens.next_with_start() else {
            continue;
        };
        if keyword.eq_ignore_ascii_case(b"SPECIAL") {
            return true;
        }
        if keyword.eq_ignore_ascii_case(b"USE") {
            pg_use = tokens.next_with_start().is_some_and(|(_, kind, quoted)| {
                !quoted
                    && (kind.eq_ignore_ascii_case(b"POWER") || kind.eq_ignore_ascii_case(b"GROUND"))
            });
        }
    }
    pg_use
}

fn read_pin<R: Read>(lexer: &mut Lexer<R>) -> io::Result<DefPgPin> {
    let mut pin = DefPgPin {
        name: next(lexer, "DEF pin name")?.text,
        net: None,
        use_kind: None,
        special: false,
        ports: Vec::new(),
    };
    let mut token = next(lexer, "DEF pin clause")?;
    while !token.is_keyword(";") {
        if token.is_keyword("+") {
            let keyword = next(lexer, "DEF pin clause name")?;
            if keyword.is_keyword("NET") {
                pin.net = Some(next(lexer, "DEF pin net name")?.text);
            } else if keyword.is_keyword("USE") {
                pin.use_kind = Some(next(lexer, "DEF pin use")?.text);
            } else if keyword.is_keyword("SPECIAL") {
                pin.special = true;
            } else if keyword.is_keyword("PORT") {
                pin.ports.push(DefPinPort::default());
            } else if keyword.is_keyword("LAYER") || keyword.is_keyword("POLYGON") {
                let (shape, end) = read_pin_shape(lexer, keyword.is_keyword("POLYGON"))?;
                last_port(&mut pin).shapes.push(shape);
                token = end;
                continue;
            } else if keyword.is_keyword("VIA") {
                skip_pin_via(lexer)?;
            } else if let Some(status) = pin_status(&keyword) {
                expect(lexer, "(")?;
                let (x, y) = read_point(lexer, None)?;
                let orient = orientation(lexer)?;
                last_port(&mut pin).placement = Some(DefPinPlacement {
                    status,
                    x,
                    y,
                    orient,
                });
            }
        }
        token = next(lexer, "end of DEF pin record")?;
    }
    for port in &mut pin.ports {
        if let Some(placement) = port.placement {
            place_port(port, placement)?;
        }
    }
    Ok(pin)
}

fn pin_status(token: &Token) -> Option<DefPinStatus> {
    if token.is_keyword("PLACED") {
        Some(DefPinStatus::Placed)
    } else if token.is_keyword("FIXED") {
        Some(DefPinStatus::Fixed)
    } else if token.is_keyword("COVER") {
        Some(DefPinStatus::Cover)
    } else {
        None
    }
}

fn last_port(pin: &mut DefPgPin) -> &mut DefPinPort {
    if pin.ports.is_empty() {
        pin.ports.push(DefPinPort::default());
    }
    pin.ports.last_mut().unwrap()
}

fn read_pin_shape<R: Read>(
    lexer: &mut Lexer<R>,
    polygon: bool,
) -> io::Result<(DefPinShape, Token)> {
    let layer = next(lexer, "DEF pin layer name")?.text;
    let mut mask = None;
    let mut first = next(lexer, "DEF pin shape")?;
    while !first.is_keyword("(") {
        if first.is_keyword("+") {
            first = next(lexer, "DEF pin shape modifier")?;
        }
        if first.is_keyword("MASK") {
            mask = Some(number(lexer, "DEF pin mask")?);
        } else if first.is_keyword("SPACING") || first.is_keyword("DESIGNRULEWIDTH") {
            let _: i64 = number(lexer, "DEF pin spacing or rule width")?;
        } else {
            return Err(invalid(format!(
                "invalid DEF pin shape before byte {}",
                first.offset
            )));
        }
        first = next(lexer, "DEF pin shape")?;
    }
    let (geometry, end) = geometry(lexer, first, polygon)?;
    Ok((
        DefPinShape {
            layer,
            mask,
            geometry,
        },
        end,
    ))
}

fn skip_pin_via<R: Read>(lexer: &mut Lexer<R>) -> io::Result<()> {
    next(lexer, "DEF pin via name")?;
    let mut point = next(lexer, "DEF pin via mask or point")?;
    if point.is_keyword("+") {
        point = next(lexer, "DEF pin via mask")?;
    }
    if point.is_keyword("MASK") {
        next(lexer, "DEF pin via mask value")?;
        point = next(lexer, "DEF pin via point")?;
    }
    if !point.is_keyword("(") {
        return Err(invalid(format!(
            "expected DEF pin via point at byte {}",
            point.offset
        )));
    }
    read_point(lexer, None)?;
    Ok(())
}

fn place_port(port: &mut DefPinPort, placement: DefPinPlacement) -> io::Result<()> {
    let offset = (placement.x, placement.y);
    let zero = (0, 0);
    let overflow = || invalid("DEF pin geometry coordinate out of range");
    for shape in &mut port.shapes {
        let geometry = &mut shape.geometry;
        if geometry.points.is_empty() {
            geometry.bbox = placement
                .orient
                .transform_rect(geometry.bbox, offset, zero, zero)
                .ok_or_else(overflow)?;
        } else {
            geometry.points = placement
                .orient
                .transform_polygon(&geometry.points, offset, zero, zero)
                .ok_or_else(overflow)?;
            geometry.bbox = bounds(&geometry.points);
        }
    }
    Ok(())
}

fn read_blockage<R: Read>(lexer: &mut Lexer<R>) -> io::Result<DefBlockage> {
    let keyword = next(lexer, "DEF blockage kind")?;
    let kind = if keyword.is_keyword("LAYER") {
        DefBlockageKind::Routing {
            layer: next(lexer, "DEF blockage layer name")?.text,
        }
    } else if keyword.is_keyword("PLACEMENT") {
        DefBlockageKind::Placement
    } else {
        return Err(invalid(format!(
            "invalid DEF blockage kind at byte {}",
            keyword.offset
        )));
    };
    let mut blockage = DefBlockage {
        kind,
        slots: false,
        fills: false,
        pushdown: false,
        soft: false,
        partial_density: None,
        geometries: Vec::new(),
    };
    let mut token = next(lexer, "DEF blockage clause")?;
    while !token.is_keyword(";") {
        if token.is_keyword("+") {
            token = next(lexer, "DEF blockage clause name")?;
        }
        if token.is_keyword("RECT") || token.is_keyword("POLYGON") {
            let first = next(lexer, "DEF blockage point")?;
            let (geometry, end) = geometry(lexer, first, token.is_keyword("POLYGON"))?;
            blockage.geometries.push(geometry);
            token = end;
            continue;
        }
        if token.is_keyword("SLOTS") {
            blockage.slots = true;
        } else if token.is_keyword("FILLS") {
            blockage.fills = true;
        } else if token.is_keyword("PUSHDOWN") {
            blockage.pushdown = true;
        } else if token.is_keyword("SOFT") {
            blockage.soft = true;
        } else if token.is_keyword("PARTIAL") {
            blockage.partial_density = Some(number(lexer, "DEF blockage density")?);
        } else if ["COMPONENT", "SPACING", "DESIGNRULEWIDTH", "MASK"]
            .iter()
            .any(|keyword| token.is_keyword(keyword))
        {
            let _ = next(lexer, "DEF blockage modifier value")?;
        }
        token = next(lexer, "end of DEF blockage record")?;
    }
    Ok(blockage)
}

fn read_section<R: Read>(
    lexer: &mut Lexer<R>,
    section: &str,
    mut visit: impl FnMut(&mut Lexer<R>, u64) -> io::Result<()>,
) -> io::Result<()> {
    // The declared count is advisory in the reference parser, which
    // accepts stale counts and parses records until the section's END.
    let _count: usize = number(lexer, "DEF section count")?;
    expect(lexer, ";")?;
    loop {
        let token = next(lexer, section)?;
        if token.is_keyword("END") {
            expect(lexer, section)?;
            return Ok(());
        }
        if !token.is_keyword("-") {
            return Err(invalid(format!(
                "expected {section} record at byte {}",
                token.offset
            )));
        }
        visit(lexer, token.offset)?;
    }
}

fn geometry<R: Read>(
    lexer: &mut Lexer<R>,
    first: Token,
    polygon: bool,
) -> io::Result<(DefGeometry, Token)> {
    let (mut points, end) = points(lexer, first)?;
    if (polygon && points.len() < 3) || (!polygon && points.len() != 2) {
        return Err(invalid(format!(
            "invalid DEF shape before byte {}",
            end.offset
        )));
    }
    let bbox = bounds(&points);
    if !polygon {
        points = Vec::new();
    }
    Ok((DefGeometry { bbox, points }, end))
}

fn points<R: Read>(lexer: &mut Lexer<R>, mut token: Token) -> io::Result<(Vec<(i64, i64)>, Token)> {
    let mut points = Vec::new();
    while token.is_keyword("(") {
        points.push(read_point(lexer, points.last().copied())?);
        token = next(lexer, "DEF point or end of geometry")?;
    }
    Ok((points, token))
}

fn read_point<R: Read>(
    lexer: &mut Lexer<R>,
    previous: Option<(i64, i64)>,
) -> io::Result<(i64, i64)> {
    let coordinate = |token: Token, previous: Option<i64>| {
        if token.is_keyword("*") {
            previous.ok_or_else(|| invalid("DEF '*' requires a preceding point"))
        } else {
            token
                .text
                .parse::<i64>()
                .map_err(|_| invalid(format!("invalid DEF coordinate at byte {}", token.offset)))
        }
    };
    let x = coordinate(next(lexer, "DEF x coordinate")?, previous.map(|(x, _)| x))?;
    let y = coordinate(next(lexer, "DEF y coordinate")?, previous.map(|(_, y)| y))?;
    expect(lexer, ")")?;
    Ok((x, y))
}

fn bounds(points: &[(i64, i64)]) -> [i64; 4] {
    let (x, y) = points[0];
    points[1..]
        .iter()
        .fold([x, y, x, y], |[llx, lly, urx, ury], &(x, y)| {
            [llx.min(x), lly.min(y), urx.max(x), ury.max(y)]
        })
}

fn orientation<R: Read>(lexer: &mut Lexer<R>) -> io::Result<Orient> {
    let token = next(lexer, "DEF orientation")?;
    Orient::from_name(&token.text).ok_or_else(|| {
        invalid(format!(
            "invalid DEF orientation '{}' at byte {}",
            token.text, token.offset
        ))
    })
}

fn number<N: std::str::FromStr, R: Read>(lexer: &mut Lexer<R>, context: &str) -> io::Result<N> {
    let token = next(lexer, context)?;
    token
        .text
        .parse()
        .map_err(|_| invalid(format!("invalid {context} at byte {}", token.offset)))
}

fn next<R: Read>(lexer: &mut Lexer<R>, context: &str) -> io::Result<Token> {
    lexer
        .next_token()?
        .ok_or_else(|| io::Error::new(io::ErrorKind::UnexpectedEof, format!("expected {context}")))
}

fn expect<R: Read>(lexer: &mut Lexer<R>, expected: &str) -> io::Result<()> {
    let token = next(lexer, expected)?;
    if token.is_keyword(expected) {
        Ok(())
    } else {
        Err(invalid(format!(
            "expected '{expected}', got '{}' at byte {}",
            token.text, token.offset
        )))
    }
}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}
