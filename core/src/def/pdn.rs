//! Compact, single-pass DEF power distribution network reader.

use std::collections::{HashMap, HashSet};
use std::io::{self, Read};
use std::path::Path;

use super::{
    BATCH_SIZE, ByteTokens, FlatRecordBatch, InstanceBBox, Lexer, SkippedRoutes, expect_semicolon,
    floorplan::{Floorplan, read_floorplan_item},
    macro_sizes_in_dbu, open_input, process_flat_record_batch, skip_unrequested_def_data,
    vias::{ViaId, ViaTable},
};
use crate::{Error, Orient, lef::LibraryData};

mod routes;

/// A layer index in a [`PdnDesign`].
#[repr(transparent)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct LayerId(pub u16);

/// A net index in a [`PdnDesign`].
#[repr(transparent)]
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct SpecialNetId(pub u16);

/// The DEF `USE` classification of a special net.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum NetUse {
    Power,
    Ground,
    Analog,
    Clock,
    Signal,
    Tieoff,
    Scan,
    Reset,
}

/// Metadata for one retained special net.
#[derive(Debug, PartialEq)]
pub struct SpecialNetInfo {
    pub id: SpecialNetId,
    pub name: String,
    pub use_kind: Option<NetUse>,
    /// DEF `VOLTAGE`, in millivolts.
    pub voltage: Option<f64>,
    pub source: Option<String>,
    pub original: Option<String>,
}

/// The physical purpose or patch type of a geometry.
#[repr(u8)]
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub enum SpecialShapeKind {
    #[default]
    Wire,
    Ring,
    PadRing,
    BlockRing,
    Stripe,
    FollowPin,
    IoWire,
    CoreWire,
    BlockWire,
    FillWire,
    DrcFill,
    RectPatch,
    PolygonPatch,
    BlockageWire,
    FillWireOpc,
}

/// Placement or routing status from the special wiring statement.
#[repr(u8)]
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub enum RouteStatus {
    #[default]
    Routed,
    Fixed,
    Cover,
    Shield,
    NoShield,
}

/// Centerline and terminal extensions of a diagonal wire, in DEF DBU.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PdnDiagonal {
    pub start: (i64, i64),
    pub end: (i64, i64),
    pub start_extension: i64,
    pub end_extension: i64,
}

/// A materialized row from a [`PdnWireTable`]. Coordinates are in DEF DBU.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PdnWireShape {
    pub llx: i64,
    pub lly: i64,
    pub urx: i64,
    pub ury: i64,
    pub width: i32,
    pub layer_id: LayerId,
    pub net_id: SpecialNetId,
    pub shape_kind: SpecialShapeKind,
    pub status: RouteStatus,
    /// Zero denotes an uncolored shape.
    pub mask: u8,
    /// Direction and geometry bits, using the associated constants.
    pub flags: u8,
    /// Index into [`PdnDesign::polygons`], when this is a polygon.
    pub polygon_index: Option<u32>,
    /// Exact centerline and extensions when this is a diagonal wire.
    pub diagonal: Option<PdnDiagonal>,
}

impl PdnWireShape {
    pub const HORIZONTAL: u8 = 1;
    pub const VERTICAL: u8 = 2;
    pub const DIAGONAL: u8 = 4;
    pub const POLYGON: u8 = 8;

    pub fn bbox(self) -> [i64; 4] {
        [self.llx, self.lly, self.urx, self.ury]
    }
}

#[repr(C)]
#[derive(Clone, Copy, Debug)]
struct WireAttrs {
    width: i32,
    layer_id: LayerId,
    net_id: SpecialNetId,
    shape_kind: SpecialShapeKind,
    status: RouteStatus,
    mask: u8,
    flags: u8,
}

#[derive(Clone, Copy, Debug)]
enum WireDetail {
    Polygon(u32),
    Diagonal(PdnDiagonal),
}

/// Wire and patch geometry in source order. Coordinates and compact
/// attributes occupy separate arrays. Polygon references and diagonal
/// centerlines are stored sparsely.
#[derive(Debug, Default)]
pub struct PdnWireTable {
    bounds: Vec<[i64; 4]>,
    attrs: Vec<WireAttrs>,
    details: Vec<(usize, WireDetail)>,
}

impl PdnWireTable {
    pub fn len(&self) -> usize {
        self.bounds.len()
    }

    pub fn is_empty(&self) -> bool {
        self.bounds.is_empty()
    }

    /// Borrow the contiguous bounding boxes for spatial indexing and rendering.
    pub fn bounds(&self) -> &[[i64; 4]] {
        &self.bounds
    }

    pub fn get(&self, index: usize) -> Option<PdnWireShape> {
        let &[llx, lly, urx, ury] = self.bounds.get(index)?;
        let attrs = self.attrs[index];
        let (polygon_index, diagonal) =
            if attrs.flags & (PdnWireShape::POLYGON | PdnWireShape::DIAGONAL) != 0 {
                let slot = self
                    .details
                    .binary_search_by_key(&index, |&(row, _)| row)
                    .ok()?;
                match self.details[slot].1 {
                    WireDetail::Polygon(index) => (Some(index), None),
                    WireDetail::Diagonal(wire) => (None, Some(wire)),
                }
            } else {
                (None, None)
            };
        Some(PdnWireShape {
            llx,
            lly,
            urx,
            ury,
            width: attrs.width,
            layer_id: attrs.layer_id,
            net_id: attrs.net_id,
            shape_kind: attrs.shape_kind,
            status: attrs.status,
            mask: attrs.mask,
            flags: attrs.flags,
            polygon_index,
            diagonal,
        })
    }

    pub fn iter(&self) -> impl ExactSizeIterator<Item = PdnWireShape> + '_ {
        (0..self.len()).map(|index| self.get(index).expect("valid wire table row"))
    }

    fn push(&mut self, bbox: [i64; 4], attrs: WireAttrs, detail: Option<WireDetail>) {
        if let Some(detail) = detail {
            self.details.push((self.bounds.len(), detail));
        }
        self.bounds.push(bbox);
        self.attrs.push(attrs);
    }

    fn extend(
        &mut self,
        mut chunk: Self,
        layer_ids: &[LayerId],
        polygon_base: u32,
    ) -> io::Result<()> {
        for attrs in &mut chunk.attrs {
            attrs.layer_id = layer_ids[usize::from(attrs.layer_id.0)];
        }
        for (row, detail) in &mut chunk.details {
            *row += self.bounds.len();
            if let WireDetail::Polygon(polygon) = detail {
                *polygon = polygon
                    .checked_add(polygon_base)
                    .ok_or_else(|| invalid("too many PDN polygons"))?;
            }
        }
        if self.is_empty() {
            *self = chunk;
        } else {
            self.bounds.append(&mut chunk.bounds);
            self.attrs.append(&mut chunk.attrs);
            self.details.append(&mut chunk.details);
        }
        Ok(())
    }
}

/// A via placement or rectangular array, with its array steps in DEF axes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PdnViaPlacement {
    pub via_id: ViaId,
    pub net_id: SpecialNetId,
    pub x: i64,
    pub y: i64,
    pub num_x: u32,
    pub num_y: u32,
    pub step_x: i64,
    pub step_y: i64,
    pub orient: Orient,
    pub shape_kind: SpecialShapeKind,
    pub status: RouteStatus,
    /// Zero denotes an uncolored cut.
    pub cut_mask: u8,
}

/// Limits for a DEF PDN scan. Layer-less context and rows are included
/// by default. PG pin and blockage geometry are opt-in.
#[derive(Clone, Debug)]
pub struct PdnParseOptions {
    /// Exact DEF net names, including any escapes, to retain.
    pub net_filter: Option<HashSet<String>>,
    pub use_filter: Option<Vec<NetUse>>,
    pub include_followpins: bool,
    pub include_rows: bool,
    pub include_pg_pins: bool,
    pub include_blockages: bool,
}

impl Default for PdnParseOptions {
    fn default() -> Self {
        Self {
            net_filter: None,
            use_filter: None,
            include_followpins: true,
            include_rows: true,
            include_pg_pins: false,
            include_blockages: false,
        }
    }
}

/// One DEF's special-net geometry, floorplan context and indexed via masters.
#[derive(Debug)]
pub struct PdnDesign {
    pub floorplan: Floorplan,
    pub nets: Vec<SpecialNetInfo>,
    pub wires: PdnWireTable,
    pub polygons: Vec<Vec<(i64, i64)>>,
    pub via_table: ViaTable,
    pub via_placements: Vec<PdnViaPlacement>,
    pub skipped: SkippedRoutes,
    /// Via locations omitted because their master is unavailable.
    pub unresolved_vias: u64,
    layers: Vec<String>,
}

impl PdnDesign {
    /// The LEF stack in order, followed by layers discovered in via
    /// definitions and emitted geometry.
    pub fn layer_names(&self) -> &[String] {
        &self.layers
    }

    pub fn layer_name(&self, id: LayerId) -> Option<&str> {
        self.layers.get(usize::from(id.0)).map(String::as_str)
    }

    pub fn net(&self, id: SpecialNetId) -> Option<&SpecialNetInfo> {
        self.nets.get(usize::from(id.0))
    }
}

/// Read DEF floorplan context and special wiring in a single stream.
/// Skips any earlier regular `NETS` records and stops immediately after
/// `END SPECIALNETS`. A DEF without that section yields an empty PDN.
pub fn read_special_nets_pdn(
    path: &Path,
    lef: Option<&LibraryData>,
    opts: &PdnParseOptions,
) -> Result<PdnDesign, Error> {
    Ok(scan(path, lef, opts, false)?.1)
}

/// Read placed instance bounding boxes and the special-net PDN together.
/// A single DEF stream is opened, including for compressed input. Geometry
/// and instances are returned in source order.
pub fn read_def_instances_and_pdn(
    path: &Path,
    lef: &LibraryData,
    opts: &PdnParseOptions,
) -> Result<(Vec<InstanceBBox>, PdnDesign), Error> {
    scan(path, Some(lef), opts, true)
}

pub(super) type WidthRules = HashMap<String, HashMap<String, i64>>;

fn scan(
    path: &Path,
    lef: Option<&LibraryData>,
    opts: &PdnParseOptions,
    instances_requested: bool,
) -> Result<(Vec<InstanceBBox>, PdnDesign), Error> {
    let mut lexer = Lexer::new(open_input(path)?);
    let mut floorplan = Floorplan::default();
    let mut vias = None;
    let mut component_scale = None;
    let mut instances = Vec::new();
    let mut width_rules = WidthRules::new();
    let mut has_special_nets = false;
    while let Some(token) = lexer.next_token()? {
        if token.is_keyword("SPECIALNETS") {
            // The declared count is advisory; records run until END.
            let _declared = section_count(&mut lexer, "SPECIALNETS")?;
            has_special_nets = true;
            break;
        }
        if token.is_keyword("NETS") {
            skip_regular_nets(&mut lexer)?;
            continue;
        }
        if token.is_keyword("END") {
            let end = lexer
                .next_token()?
                .ok_or_else(|| invalid("missing DEF END name"))?;
            if end.is_keyword("DESIGN") {
                break;
            }
            continue;
        }
        if token.is_keyword("COMPONENTS") {
            let declared = section_count(&mut lexer, "COMPONENTS")?;
            if instances_requested {
                if component_scale.replace(floorplan.dbu_per_micron).is_some() {
                    return Err(invalid("multiple DEF COMPONENTS sections").into());
                }
                // The combined API always supplies a LEF library.
                let macros = macro_sizes_in_dbu(
                    lef.expect("combined reader requires LEF"),
                    floorplan.dbu_per_micron,
                )?;
                instances.reserve(declared.min(4_000_000));
                let mut batch = FlatRecordBatch::with_capacity(BATCH_SIZE);
                loop {
                    batch.clear();
                    let closed = lexer.read_records_into_flat_batch(
                        BATCH_SIZE,
                        "COMPONENTS",
                        true,
                        &mut batch.data,
                        &mut batch.spans,
                    );
                    // If framing failed, parse the records that preceded it
                    // before reporting the scanner error.
                    instances.extend(process_flat_record_batch(&batch, &macros)?);
                    if closed? {
                        break;
                    }
                }
            } else {
                lexer.skip_section_fast("COMPONENTS")?;
            }
        } else if token.is_keyword("VIAS") {
            if vias.is_some() {
                return Err(invalid("multiple DEF VIAS sections").into());
            }
            let mut table = ViaTable::from_lef(lef, floorplan.dbu_per_micron)?;
            table.read_section(&mut lexer)?;
            vias = Some((floorplan.dbu_per_micron, table));
        } else if token.is_keyword("NONDEFAULTRULES") {
            read_width_rules(&mut lexer, &mut width_rules)?;
        } else if token.is_keyword("ROW") && !opts.include_rows {
            lexer.skip_until_semicolon()?;
        } else if !read_floorplan_item(
            &mut lexer,
            &token,
            &mut floorplan,
            opts.include_pg_pins,
            opts.include_blockages,
        )? {
            skip_unrequested_def_data(&mut lexer, &token)?;
        }
    }

    if component_scale.is_some_and(|dbu| dbu != floorplan.dbu_per_micron)
        || vias
            .as_ref()
            .is_some_and(|(dbu, _)| *dbu != floorplan.dbu_per_micron)
    {
        return Err(invalid("DEF UNITS changed after COMPONENTS or VIAS").into());
    }
    let via_table = match vias {
        Some((_, table)) => table,
        None => ViaTable::from_lef(lef, floorplan.dbu_per_micron)?,
    };
    let mut seen_layers = HashSet::new();
    let layers: Vec<_> = lef
        .into_iter()
        .flat_map(LibraryData::layers)
        .map(|layer| layer.name.as_str())
        .chain(
            via_table
                .vias()
                .iter()
                .flat_map(|via| &via.layers)
                .map(|layer| layer.name.as_str()),
        )
        .filter(|&name| seen_layers.insert(name))
        .map(str::to_owned)
        .collect();
    if layers.len() > usize::from(u16::MAX) + 1 {
        return Err(invalid("too many PDN layers").into());
    }
    let mut design = PdnDesign {
        floorplan,
        nets: Vec::new(),
        wires: PdnWireTable::default(),
        polygons: Vec::new(),
        via_table,
        via_placements: Vec::new(),
        skipped: SkippedRoutes::default(),
        unresolved_vias: 0,
        layers,
    };
    if has_special_nets {
        routes::read_section(&mut lexer, &mut design, &width_rules, opts)?;
    }
    Ok((instances, design))
}

fn invalid(message: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message.into())
}

fn section_count<R: Read>(lexer: &mut Lexer<R>, section: &str) -> io::Result<usize> {
    let count = lexer
        .next_token()?
        .and_then(|token| token.text.parse().ok())
        .ok_or_else(|| invalid(format!("invalid DEF {section} count")))?;
    expect_semicolon(lexer)?;
    Ok(count)
}

/// Read the next record marker, consuming `END <section>` and returning
/// `None` at the section end. Declared record counts are advisory, so
/// sections run to their `END` marker like the reference parser.
pub(super) fn next_record<R: Read>(lexer: &mut Lexer<R>, section: &str) -> io::Result<Option<u64>> {
    lexer.next_record_start(section, true)
}

fn skip_regular_nets<R: Read>(lexer: &mut Lexer<R>) -> io::Result<()> {
    section_count(lexer, "NETS")?;
    lexer
        .skip_section_fast("NETS")
        .map_err(|_| invalid("expected DEF NETS record or END NETS"))
}

pub(super) fn read_width_rules<R: Read>(
    lexer: &mut Lexer<R>,
    rules: &mut WidthRules,
) -> io::Result<()> {
    // The declared count is advisory in the reference parser, which
    // accepts stale counts and parses records until `END NONDEFAULTRULES`.
    let _declared = section_count(lexer, "NONDEFAULTRULES")?;
    let mut record = Vec::new();
    while next_record(lexer, "NONDEFAULTRULES")?.is_some() {
        let name = lexer
            .next_token()?
            .ok_or_else(|| invalid("missing DEF rule name"))?;
        record.clear();
        lexer.read_until_semicolon(&mut record)?;
        let mut tokens = ByteTokens::new(&record);
        let mut widths = HashMap::new();
        while let Some((_, token, quoted)) = tokens.next_with_start() {
            if !quoted
                && token == b"+"
                && tokens
                    .next_with_start()
                    .is_some_and(|(_, key, quoted)| !quoted && key.eq_ignore_ascii_case(b"LAYER"))
            {
                let layer = tokens
                    .next()
                    .ok_or_else(|| invalid("missing DEF rule layer"))?;
                let width = read_layer_width(&mut tokens)?;
                let layer = std::str::from_utf8(layer)
                    .map_err(|_| invalid("invalid DEF rule layer name"))?;
                widths.insert(layer.to_owned(), width);
            }
        }
        rules.insert(name.text, widths);
    }
    Ok(())
}

fn read_layer_width(tokens: &mut ByteTokens<'_>) -> io::Result<i64> {
    let first = tokens.pos;
    while let Some((_, token, quoted)) = tokens.next_with_start() {
        if quoted {
            continue;
        }
        if token.eq_ignore_ascii_case(b"WIDTH") {
            return tokens
                .next_with_start()
                .filter(|&(_, _, quoted)| !quoted)
                .and_then(|(_, value, _)| parse_width(value))
                .ok_or_else(|| invalid("invalid WIDTH in DEF layer rule"));
        }
        if token == b"+" {
            // Also accept the existing `+ LAYER name + WIDTH value` form.
            if tokens.bytes[first..tokens.pos - 1]
                .iter()
                .all(u8::is_ascii_whitespace)
                && tokens
                    .peek()
                    .is_some_and(|key| key.eq_ignore_ascii_case(b"WIDTH"))
            {
                continue;
            }
            break;
        }
    }
    Err(invalid("missing WIDTH in DEF layer rule"))
}

pub(super) fn parse_width(token: &[u8]) -> Option<i64> {
    if let Some(width) = super::parse_i64_bytes(token) {
        return (width >= 0).then_some(width);
    }
    // The reference reader rounds decimal widths to the nearest DBU.
    let width = std::str::from_utf8(token).ok()?.parse::<f64>().ok()?;
    let rounded = width.round();
    (width >= 0.0 && rounded < i64::MAX as f64).then_some(rounded as i64)
}
