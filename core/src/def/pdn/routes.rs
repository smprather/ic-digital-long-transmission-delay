use rayon::prelude::*;

use super::{
    ByteTokens, LayerId, Lexer, NetUse, PdnDesign, PdnDiagonal, PdnParseOptions, PdnViaPlacement,
    PdnWireShape, PdnWireTable, RouteStatus, SkippedRoutes, SpecialNetId, SpecialNetInfo,
    SpecialShapeKind, ViaId, ViaTable, WidthRules, WireAttrs, WireDetail, invalid,
};
use crate::Orient;
use crate::def::{
    FastHashMap, FxBuildHasher, RoutePoint, SPLIT_BYTES, orthogonal_bend, parse_i64_bytes,
    read_rect_deltas, read_route_point, rect_bbox, wire_bbox,
};
use std::collections::VecDeque;
use std::io::{self, Read};

pub(super) fn read_section<R: Read>(
    lexer: &mut Lexer<R>,
    design: &mut PdnDesign,
    widths: &WidthRules,
    opts: &PdnParseOptions,
) -> io::Result<()> {
    let mut layer_ids: FastHashMap<String, LayerId> =
        FastHashMap::with_capacity_and_hasher(design.layers.len(), FxBuildHasher);
    for (index, name) in design.layers.iter().enumerate() {
        layer_ids.insert(name.clone(), LayerId(index as u16));
    }
    let mut names: FastHashMap<String, usize> = FastHashMap::default();
    let mut nets = Vec::<SpecialNetInfo>::new();
    let mut selected = Vec::<Option<SpecialNetId>>::new();
    let mut pending = VecDeque::<PendingRecord>::new();
    let mut next_id = 0;
    let mut record = Vec::new();
    while let Some(offset) = super::next_record(lexer, "SPECIALNETS")? {
        let name = lexer
            .next_token()?
            .filter(|token| !token.is_keyword(";"))
            .ok_or_else(|| at(offset, "missing special net name"))?
            .text;
        if opts
            .net_filter
            .as_ref()
            .is_some_and(|filter| !filter.contains(&name))
        {
            lexer.skip_until_semicolon()?;
            continue;
        }
        record.clear();
        // The connection list can dwarf the routes on a power net. Skip its
        // bytes in-place, including '+' tokens inside parenthesized entries.
        if lexer.skip_until_plus_or_semicolon()? {
            record.push(b'+');
            lexer.read_until_semicolon(&mut record)?;
        }
        let (info, chunks) = analyze(&record, name, offset)?;
        let index = if let Some(&index) = names.get(&info.name) {
            let net: &mut SpecialNetInfo = &mut nets[index];
            net.use_kind = net.use_kind.or(info.use_kind);
            net.voltage = net.voltage.or(info.voltage);
            if net.source.is_none() {
                net.source = info.source;
            }
            if net.original.is_none() {
                net.original = info.original;
            }
            index
        } else {
            let index = nets.len();
            names.insert(info.name.clone(), index);
            nets.push(info);
            selected.push(None);
            index
        };
        let retained = retains_net(opts, &nets[index]);
        if pending.is_empty() && retained == Some(true) {
            let id = net_id(&mut selected[index], &mut next_id, offset)?;
            emit_record(&record, &chunks, id, design, &mut layer_ids, widths, opts)?;
        } else {
            if retained != Some(false) {
                // A later record can supply the first USE for a rail. Defer
                // geometry only while it is needed to preserve source order.
                pending.push_back(PendingRecord {
                    index,
                    offset,
                    bytes: std::mem::take(&mut record),
                    chunks,
                });
            }
            while let Some(front) = pending.front() {
                let Some(retained) = retains_net(opts, &nets[front.index]) else {
                    break;
                };
                let front = pending.pop_front().expect("pending record");
                if retained {
                    let id = net_id(&mut selected[front.index], &mut next_id, front.offset)?;
                    emit_record(
                        &front.bytes,
                        &front.chunks,
                        id,
                        design,
                        &mut layer_ids,
                        widths,
                        opts,
                    )?;
                }
            }
        }
    }
    // With no remaining records, a missing USE cannot satisfy the filter.
    for front in pending {
        if retains_net(opts, &nets[front.index]) == Some(true) {
            let id = net_id(&mut selected[front.index], &mut next_id, front.offset)?;
            emit_record(
                &front.bytes,
                &front.chunks,
                id,
                design,
                &mut layer_ids,
                widths,
                opts,
            )?;
        }
    }
    design.nets = nets
        .into_iter()
        .zip(selected)
        .filter_map(|(mut info, id)| {
            info.id = id?;
            Some(info)
        })
        .collect();
    Ok(())
}

struct PendingRecord {
    index: usize,
    offset: u64,
    bytes: Vec<u8>,
    chunks: Vec<RouteChunk>,
}

fn retains_net(opts: &PdnParseOptions, info: &SpecialNetInfo) -> Option<bool> {
    match &opts.use_filter {
        None => Some(true),
        Some(filter) if filter.is_empty() => Some(false),
        Some(filter) => info.use_kind.map(|kind| filter.contains(&kind)),
    }
}

fn net_id(
    slot: &mut Option<SpecialNetId>,
    next: &mut usize,
    offset: u64,
) -> io::Result<SpecialNetId> {
    if let Some(id) = *slot {
        return Ok(id);
    }
    let id = SpecialNetId(u16::try_from(*next).map_err(|_| at(offset, "too many special nets"))?);
    *slot = Some(id);
    *next += 1;
    Ok(id)
}

fn emit_record(
    bytes: &[u8],
    chunks: &[RouteChunk],
    net_id: SpecialNetId,
    design: &mut PdnDesign,
    layer_ids: &mut FastHashMap<String, LayerId>,
    widths: &WidthRules,
    opts: &PdnParseOptions,
) -> io::Result<()> {
    let settings = ParseSettings {
        net_id,
        via_table: &design.via_table,
        widths,
        opts,
    };
    for batch in chunks.chunks(32) {
        let parse = |chunk: RouteChunk| {
            RouteParser::new(settings).parse(&bytes[chunk.start..chunk.end], chunk)
        };
        // Collect errors in source order, independently of scheduling.
        let parsed: Vec<_> = if batch.len() == 1 {
            vec![parse(batch[0])]
        } else {
            crate::threads::install(|| batch.par_iter().copied().map(parse).collect())
        };
        for result in parsed {
            let mut result = result?;
            let remap: Vec<_> = result
                .layers
                .iter()
                .map(|&name| {
                    if let Some(&id) = layer_ids.get(name) {
                        return Ok(id);
                    }
                    let id = LayerId(
                        u16::try_from(design.layers.len())
                            .map_err(|_| at(batch[0].offset, "too many PDN layers"))?,
                    );
                    design.layers.push(name.to_owned());
                    layer_ids.insert(name.to_owned(), id);
                    Ok::<_, io::Error>(id)
                })
                .collect::<io::Result<_>>()?;
            let polygon_base = u32::try_from(design.polygons.len())
                .map_err(|_| invalid("too many PDN polygons"))?;
            design.wires.extend(result.wires, &remap, polygon_base)?;
            design.polygons.append(&mut result.polygons);
            design.via_placements.append(&mut result.vias);
            design.skipped.add(result.skipped);
            design.unresolved_vias += result.unresolved_vias;
        }
    }
    Ok(())
}

#[derive(Clone, Copy)]
struct RouteChunk {
    start: usize,
    end: usize,
    offset: u64,
    continuing: Option<RouteStatus>,
}

struct ChunkBuilder {
    offset: u64,
    start: usize,
    continuing: Option<RouteStatus>,
    chunks: Vec<RouteChunk>,
}

impl ChunkBuilder {
    fn boundary(&mut self, next: usize, continuing: Option<RouteStatus>) {
        if next - self.start >= SPLIT_BYTES {
            self.push(next);
            self.continuing = continuing;
        }
    }

    fn push(&mut self, end: usize) {
        self.chunks.push(RouteChunk {
            start: self.start,
            end,
            offset: self.offset + self.start as u64,
            continuing: self.continuing,
        });
        self.start = end;
    }
}

/// Discover independent routes and net attributes in one byte pass. At a
/// split, a new path starts either with its own status or with NEW and the
/// previous path's status. Never split in a path, point, or quoted property.
fn analyze(
    bytes: &[u8],
    name: String,
    offset: u64,
) -> io::Result<(SpecialNetInfo, Vec<RouteChunk>)> {
    let mut info = SpecialNetInfo {
        id: SpecialNetId(0),
        name,
        use_kind: None,
        voltage: None,
        source: None,
        original: None,
    };
    let mut builder = ChunkBuilder {
        offset,
        start: 0,
        continuing: None,
        chunks: Vec::new(),
    };
    let mut tokens = ByteTokens::new(bytes);
    let mut depth = 0usize;
    let mut active = None;
    let mut subnet = false;
    let mut property = false;
    while let Some((position, token, quoted)) = tokens.next_with_start() {
        if quoted {
            continue;
        }
        match token {
            b"(" => {
                // Fast-skip simple parenthesized coordinate tuples `( x y )`
                // inside routing paths in one SIMD memchr3 instead of lexing
                // 4 separate tokens per point.
                let rest = &bytes[tokens.pos..];
                if let Some(idx) = memchr::memchr3(b')', b'(', b'"', rest)
                    && rest[idx] == b')'
                    && memchr::memchr(b'\\', &rest[..idx]).is_none()
                {
                    tokens.pos += idx + 1;
                } else {
                    depth += 1;
                }
            }
            b")" => depth = depth.saturating_sub(1),
            b"+" if depth == 0 => {
                let key = need(&mut tokens, offset, "special-net clause")?;
                property = key.eq_ignore_ascii_case(b"PROPERTY");
                if let Some(status) = route_status(key) {
                    builder.boundary(position, None);
                    if status == RouteStatus::Shield {
                        need(&mut tokens, offset, "shield net name")?;
                    }
                    active = tokens.peek().filter(|&t| t != b"+").map(|_| status);
                } else if key.eq_ignore_ascii_case(b"SUBNET") {
                    need(&mut tokens, offset, "subnet name")?;
                    subnet = true;
                    active = None;
                } else if key.eq_ignore_ascii_case(b"USE") {
                    info.use_kind = net_use(need(&mut tokens, offset, "net use")?);
                    active = None;
                    subnet = false;
                } else if key.eq_ignore_ascii_case(b"VOLTAGE") {
                    let value = word(&mut tokens, offset, "net voltage")?;
                    info.voltage = value.parse::<f64>().ok().filter(|value| value.is_finite());
                    if info.voltage.is_none() {
                        return Err(at(offset, "invalid special-net voltage"));
                    }
                    active = None;
                    subnet = false;
                } else if key.eq_ignore_ascii_case(b"SOURCE") {
                    info.source = Some(word(&mut tokens, offset, "net source")?.to_owned());
                    active = None;
                    subnet = false;
                } else if key.eq_ignore_ascii_case(b"ORIGINAL") {
                    info.original = Some(word(&mut tokens, offset, "original net")?.to_owned());
                    active = None;
                    subnet = false;
                } else if active.is_some() && is_inline_patch(key, &mut tokens) {
                    // Parenthesized deltas belong to the current path.
                } else if is_path_modifier(key) {
                    if !key.eq_ignore_ascii_case(b"TAPER") {
                        need(&mut tokens, offset, "route modifier value")?;
                    }
                } else {
                    active = None;
                    subnet = false;
                }
            }
            _ if depth == 0 && !property => {
                if token.eq_ignore_ascii_case(b"NEW") {
                    if active.is_some() {
                        builder.boundary(position, active);
                    }
                } else if active.is_some()
                    && is_path_modifier(token)
                    && !token.eq_ignore_ascii_case(b"TAPER")
                {
                    need(&mut tokens, offset, "route modifier value")?;
                } else if subnet && active.is_none() {
                    active = route_status(token);
                    if active == Some(RouteStatus::Shield) {
                        need(&mut tokens, offset, "shield net name")?;
                    }
                }
            }
            _ => {}
        }
    }
    builder.push(bytes.len());
    Ok((info, builder.chunks))
}

fn is_path_modifier(word: &[u8]) -> bool {
    [
        b"SHAPE".as_slice(),
        b"STYLE",
        b"MASK",
        b"TAPER",
        b"TAPERRULE",
    ]
    .iter()
    .any(|key| word.eq_ignore_ascii_case(key))
}

fn is_inline_patch(word: &[u8], tokens: &mut ByteTokens<'_>) -> bool {
    word.eq_ignore_ascii_case(b"RECT") && tokens.peek() == Some(b"(")
}

fn route_status(word: &[u8]) -> Option<RouteStatus> {
    [
        (b"ROUTED".as_slice(), RouteStatus::Routed),
        (b"FIXED", RouteStatus::Fixed),
        (b"COVER", RouteStatus::Cover),
        (b"SHIELD", RouteStatus::Shield),
        (b"NOSHIELD", RouteStatus::NoShield),
    ]
    .into_iter()
    .find_map(|(key, value)| word.eq_ignore_ascii_case(key).then_some(value))
}

fn net_use(word: &[u8]) -> Option<NetUse> {
    [
        (b"POWER".as_slice(), NetUse::Power),
        (b"GROUND", NetUse::Ground),
        (b"ANALOG", NetUse::Analog),
        (b"CLOCK", NetUse::Clock),
        (b"SIGNAL", NetUse::Signal),
        (b"TIEOFF", NetUse::Tieoff),
        (b"SCAN", NetUse::Scan),
        (b"RESET", NetUse::Reset),
    ]
    .into_iter()
    .find_map(|(key, value)| word.eq_ignore_ascii_case(key).then_some(value))
}

fn shape_kind(word: &[u8]) -> SpecialShapeKind {
    [
        (b"RING".as_slice(), SpecialShapeKind::Ring),
        (b"PADRING", SpecialShapeKind::PadRing),
        (b"BLOCKRING", SpecialShapeKind::BlockRing),
        (b"STRIPE", SpecialShapeKind::Stripe),
        (b"FOLLOWPIN", SpecialShapeKind::FollowPin),
        (b"IOWIRE", SpecialShapeKind::IoWire),
        (b"COREWIRE", SpecialShapeKind::CoreWire),
        (b"BLOCKWIRE", SpecialShapeKind::BlockWire),
        (b"BLOCKAGEWIRE", SpecialShapeKind::BlockageWire),
        (b"FILLWIRE", SpecialShapeKind::FillWire),
        (b"FILLWIREOPC", SpecialShapeKind::FillWireOpc),
        (b"DRCFILL", SpecialShapeKind::DrcFill),
    ]
    .into_iter()
    .find_map(|(key, value)| word.eq_ignore_ascii_case(key).then_some(value))
    .unwrap_or_default()
}

fn at(offset: u64, message: impl std::fmt::Display) -> io::Error {
    invalid(format!("{message} near DEF byte {offset}"))
}

fn need<'a>(tokens: &mut ByteTokens<'a>, offset: u64, what: &str) -> io::Result<&'a [u8]> {
    tokens
        .next()
        .filter(|&word| word != b"+" && word != b";")
        .ok_or_else(|| at(offset, format!("expected {what}")))
}

fn word<'a>(tokens: &mut ByteTokens<'a>, offset: u64, what: &str) -> io::Result<&'a str> {
    std::str::from_utf8(need(tokens, offset, what)?)
        .map_err(|_| at(offset, format!("invalid {what}")))
}

fn integer(tokens: &mut ByteTokens<'_>, offset: u64, what: &str) -> io::Result<i64> {
    parse_i64_bytes(need(tokens, offset, what)?)
        .ok_or_else(|| at(offset, format!("invalid {what}")))
}

#[derive(Default, Clone, Copy)]
struct RouteMask {
    wire: u8,
    cut: u8,
}

fn read_mask(tokens: &mut ByteTokens<'_>, offset: u64) -> io::Result<RouteMask> {
    let token = word(tokens, offset, "route mask")?;
    // A via mask packs top/cut/bottom colors in three hex digits. Leading
    // zeroes are optional, and a wire mask is a separate decimal value.
    let via = u16::from_str_radix(token, 16)
        .ok()
        .filter(|&value| value <= 0xfff)
        .ok_or_else(|| at(offset, "invalid route mask"))?;
    Ok(RouteMask {
        wire: token.parse().unwrap_or(0),
        cut: ((via >> 4) & 15) as u8,
    })
}

#[derive(Clone, Copy)]
struct Repeat {
    num_x: u32,
    num_y: u32,
    step_x: i64,
    step_y: i64,
}

impl Default for Repeat {
    fn default() -> Self {
        Self {
            num_x: 1,
            num_y: 1,
            step_x: 0,
            step_y: 0,
        }
    }
}

fn read_repeat(tokens: &mut ByteTokens<'_>, offset: u64) -> io::Result<Repeat> {
    if !tokens
        .peek()
        .is_some_and(|token| token.eq_ignore_ascii_case(b"DO"))
    {
        return Ok(Repeat::default());
    }
    tokens.next();
    let positive = |value| {
        u32::try_from(value)
            .ok()
            .filter(|&value| value != 0)
            .ok_or_else(|| at(offset, "invalid via array count"))
    };
    let num_x = positive(integer(tokens, offset, "via array x count")?)?;
    if !need(tokens, offset, "BY")?.eq_ignore_ascii_case(b"BY") {
        return Err(at(offset, "expected BY in via array"));
    }
    let num_y = positive(integer(tokens, offset, "via array y count")?)?;
    if !need(tokens, offset, "STEP")?.eq_ignore_ascii_case(b"STEP") {
        return Err(at(offset, "expected STEP in via array"));
    }
    let step_x = integer(tokens, offset, "via array x step")?;
    let step_y = integer(tokens, offset, "via array y step")?;
    Ok(Repeat {
        num_x,
        num_y,
        step_x,
        step_y,
    })
}

fn read_orientation(tokens: &mut ByteTokens<'_>) -> Option<Orient> {
    let orient = Orient::from_name(std::str::from_utf8(tokens.peek()?).ok()?)?;
    tokens.next();
    Some(orient)
}

#[derive(Clone, Copy)]
struct ParseSettings<'a> {
    net_id: SpecialNetId,
    via_table: &'a ViaTable,
    widths: &'a WidthRules,
    opts: &'a PdnParseOptions,
}

#[derive(Default)]
struct Parsed<'a> {
    layers: Vec<&'a str>,
    wires: PdnWireTable,
    polygons: Vec<Vec<(i64, i64)>>,
    vias: Vec<PdnViaPlacement>,
    skipped: SkippedRoutes,
    unresolved_vias: u64,
}

#[derive(Clone, Copy, Default)]
struct Style {
    status: RouteStatus,
    shape: SpecialShapeKind,
    mask: RouteMask,
}

#[derive(Default)]
struct RoutePath<'a> {
    style: Style,
    layer: Option<&'a str>,
    layer_id: Option<LayerId>,
    width: i32,
    previous: Option<RoutePoint>,
    pending: Option<Segment>,
    after_via: bool,
}

#[derive(Clone, Copy)]
struct Segment {
    start: RoutePoint,
    end: RoutePoint,
    start_bend: bool,
    mask: u8,
}

struct RouteParser<'a> {
    settings: ParseSettings<'a>,
    parsed: Parsed<'a>,
    layer_ids: FastHashMap<&'a str, LayerId>,
    status: Option<RouteStatus>,
    path: RoutePath<'a>,
    patch: Style,
    subnet: bool,
    offset: u64,
}

impl<'a> RouteParser<'a> {
    fn new(settings: ParseSettings<'a>) -> Self {
        Self {
            settings,
            parsed: Parsed::default(),
            layer_ids: FastHashMap::default(),
            status: None,
            path: RoutePath::default(),
            patch: Style::default(),
            subnet: false,
            offset: 0,
        }
    }

    fn parse(mut self, bytes: &'a [u8], chunk: RouteChunk) -> io::Result<Parsed<'a>> {
        let mut tokens = ByteTokens::new(bytes);
        self.offset = chunk.offset;
        self.status = chunk.continuing;
        while let Some(token) = tokens.next() {
            if token == b"+" {
                self.clause(&mut tokens)?;
            } else if let Some(status) = self.status {
                if token.eq_ignore_ascii_case(b"NEW") {
                    self.start_path(&mut tokens, status)?;
                } else {
                    self.path_token(&mut tokens, token)?;
                }
            } else if self.subnet
                && let Some(status) = route_status(token)
            {
                self.start_routing(&mut tokens, status)?;
            }
        }
        self.flush(false)?;
        Ok(self.parsed)
    }

    fn clause(&mut self, tokens: &mut ByteTokens<'a>) -> io::Result<()> {
        let key = need(tokens, self.offset, "special-net clause")?;
        if let Some(status) = route_status(key) {
            self.start_routing(tokens, status)?;
        } else if key.eq_ignore_ascii_case(b"SHAPE") {
            self.modifier_style().shape = shape_kind(need(tokens, self.offset, "shape type")?);
        } else if key.eq_ignore_ascii_case(b"MASK") {
            self.modifier_style().mask = read_mask(tokens, self.offset)?;
        } else if key.eq_ignore_ascii_case(b"STYLE") {
            need(tokens, self.offset, "route style number")?;
        } else if self.status.is_some()
            && (key.eq_ignore_ascii_case(b"TAPER")
                || key.eq_ignore_ascii_case(b"TAPERRULE")
                || is_inline_patch(key, tokens))
        {
            self.path_token(tokens, key)?;
        } else if key.eq_ignore_ascii_case(b"RECT") || key.eq_ignore_ascii_case(b"POLYGON") {
            self.end_path()?;
            let layer = word(tokens, self.offset, "patch layer")?;
            let mut style = std::mem::take(&mut self.patch);
            if tokens
                .peek()
                .is_some_and(|token| token.eq_ignore_ascii_case(b"MASK"))
            {
                tokens.next();
                style.mask = read_mask(tokens, self.offset)?;
            }
            self.patch_geometry(tokens, layer, style, key.eq_ignore_ascii_case(b"POLYGON"))?;
        } else if key.eq_ignore_ascii_case(b"VIA") {
            self.end_path()?;
            let style = std::mem::take(&mut self.patch);
            self.standalone_via(tokens, style)?;
        } else if key.eq_ignore_ascii_case(b"SUBNET") {
            self.end_path()?;
            self.patch = Style::default();
            need(tokens, self.offset, "subnet name")?;
            while tokens.peek() == Some(b"(") {
                tokens.next();
                tokens.skip_until_close();
            }
            self.subnet = true;
        } else {
            self.end_path()?;
            self.patch = Style::default();
            self.subnet = false;
            skip_clause(tokens);
        }
        Ok(())
    }

    fn modifier_style(&mut self) -> &mut Style {
        if self.status.is_some() && self.path.previous.is_none() {
            &mut self.path.style
        } else {
            &mut self.patch
        }
    }

    fn start_routing(
        &mut self,
        tokens: &mut ByteTokens<'a>,
        status: RouteStatus,
    ) -> io::Result<()> {
        self.end_path()?;
        if status == RouteStatus::Shield {
            need(tokens, self.offset, "shield net name")?;
        }
        if tokens.peek().is_none_or(|token| token == b"+") {
            self.patch = Style {
                status,
                ..Style::default()
            };
            return Ok(());
        }
        self.start_path(tokens, status)
    }

    fn start_path(&mut self, tokens: &mut ByteTokens<'a>, status: RouteStatus) -> io::Result<()> {
        self.flush(false)?;
        let layer = word(tokens, self.offset, "route layer")?;
        let width = tokens
            .next_route_width(self.offset)
            .map_err(invalid)?
            .unwrap_or(0);
        let width = i32::try_from(width)
            .ok()
            .filter(|&width| width >= 0)
            .ok_or_else(|| at(self.offset, "invalid PDN wire width"))?;
        self.status = Some(status);
        self.path = RoutePath {
            style: Style {
                status,
                ..Style::default()
            },
            layer: Some(layer),
            width,
            ..RoutePath::default()
        };
        self.patch = Style::default();
        Ok(())
    }

    fn end_path(&mut self) -> io::Result<()> {
        self.flush(false)?;
        self.status = None;
        self.path = RoutePath::default();
        Ok(())
    }

    fn path_token(&mut self, tokens: &mut ByteTokens<'a>, token: &'a [u8]) -> io::Result<()> {
        if token == b"(" {
            let point =
                read_route_point(tokens, self.path.previous, self.offset).map_err(invalid)?;
            let bend = self
                .path
                .pending
                .is_some_and(|segment| orthogonal_bend(segment.start, segment.end, point));
            self.flush(bend)?;
            let after_via = std::mem::take(&mut self.path.after_via);
            if let Some(start) = self.path.previous {
                // DEF permits a repeated point after a via to set the
                // extension of the next wire at that same location.
                if !after_via || (start.x, start.y) != (point.x, point.y) {
                    if self.path.layer.is_none() {
                        self.parsed.skipped.after_via += 1;
                    } else if self.keeps(self.path.style.shape) {
                        self.path.pending = Some(Segment {
                            start,
                            end: point,
                            start_bend: bend,
                            mask: self.path.style.mask.wire,
                        });
                    }
                }
                self.path.style.mask = RouteMask::default();
            }
            self.path.previous = Some(point);
        } else if token.eq_ignore_ascii_case(b"MASK") {
            self.path.style.mask = read_mask(tokens, self.offset)?;
        } else if token.eq_ignore_ascii_case(b"SHAPE") {
            self.flush(false)?;
            self.path.style.shape = shape_kind(need(tokens, self.offset, "shape type")?);
        } else if token.eq_ignore_ascii_case(b"STYLE") {
            need(tokens, self.offset, "route style number")?;
        } else if token.eq_ignore_ascii_case(b"TAPERRULE") {
            self.flush(false)?;
            let name = word(tokens, self.offset, "taper rule name")?;
            if let Some(width) = self
                .path
                .layer
                .and_then(|layer| self.settings.widths.get(name)?.get(layer))
            {
                self.path.width = i32::try_from(*width)
                    .map_err(|_| at(self.offset, "invalid PDN taper width"))?;
            }
        } else if token.eq_ignore_ascii_case(b"TAPER") {
            // The current width stays valid when no taper rule supplies a replacement.
        } else if token.eq_ignore_ascii_case(b"VIRTUAL") {
            self.flush(false)?;
            self.path.after_via = false;
            tokens
                .expect(b"(", self.offset, "virtual point")
                .map_err(invalid)?;
            self.path.previous =
                Some(read_route_point(tokens, self.path.previous, self.offset).map_err(invalid)?);
            self.path.style.mask = RouteMask::default();
        } else if token.eq_ignore_ascii_case(b"RECT") {
            self.flush(false)?;
            let delta = read_rect_deltas(tokens, self.offset).map_err(invalid)?;
            self.delta_rect(delta)?;
        } else if token.eq_ignore_ascii_case(b"POLYGON") {
            self.flush(false)?;
            let layer = if tokens.peek() == Some(b"(") {
                self.path.layer
            } else {
                Some(word(tokens, self.offset, "polygon layer")?)
            };
            if let Some(layer) = layer {
                self.patch_geometry(tokens, layer, self.path.style, true)?;
            } else {
                read_polygon(tokens, self.offset, false)?;
                self.parsed.skipped.after_via += 1;
            }
            self.path.style.mask = RouteMask::default();
        } else if let Some(point) = self.path.previous {
            let name = std::str::from_utf8(token)
                .map_err(|_| at(self.offset, "invalid inline via name"))?;
            self.inline_via(tokens, name, point)?;
        } else {
            return Err(at(
                self.offset,
                format!("unexpected route token {}", String::from_utf8_lossy(token)),
            ));
        }
        Ok(())
    }

    fn keeps(&self, kind: SpecialShapeKind) -> bool {
        self.settings.opts.include_followpins || kind != SpecialShapeKind::FollowPin
    }

    fn layer_id(&mut self, name: &'a str) -> io::Result<LayerId> {
        if let Some(&id) = self.layer_ids.get(name) {
            return Ok(id);
        }
        let id = LayerId(
            u16::try_from(self.parsed.layers.len())
                .map_err(|_| at(self.offset, "too many PDN layers"))?,
        );
        self.parsed.layers.push(name);
        self.layer_ids.insert(name, id);
        Ok(id)
    }

    fn flush(&mut self, end_bend: bool) -> io::Result<()> {
        let Some(segment) = self.path.pending.take() else {
            return Ok(());
        };
        let width = i64::from(self.path.width);
        let cap = |bend| if bend { width / 2 } else { 0 };
        let bbox = wire_bbox(
            width,
            segment.start,
            segment.end,
            cap(segment.start_bend),
            cap(end_bend),
        )
        .ok_or_else(|| at(self.offset, "PDN wire coordinate out of range"))?;
        let layer_id = if let Some(id) = self.path.layer_id {
            id
        } else {
            let id = self.layer_id(self.path.layer.expect("pending wire has a layer"))?;
            self.path.layer_id = Some(id);
            id
        };
        let flags = direction(segment.start, segment.end);
        let detail = (flags == PdnWireShape::DIAGONAL).then(|| {
            WireDetail::Diagonal(PdnDiagonal {
                start: (segment.start.x, segment.start.y),
                end: (segment.end.x, segment.end.y),
                start_extension: segment.start.ext.unwrap_or(0),
                end_extension: segment.end.ext.unwrap_or(0),
            })
        });
        self.parsed.wires.push(
            bbox,
            WireAttrs {
                width: self.path.width,
                layer_id,
                net_id: self.settings.net_id,
                shape_kind: self.path.style.shape,
                status: self.path.style.status,
                mask: segment.mask,
                flags,
            },
            detail,
        );
        Ok(())
    }

    fn delta_rect(&mut self, delta: [i64; 4]) -> io::Result<()> {
        let point = self
            .path
            .previous
            .ok_or_else(|| at(self.offset, "RECT with no previous point"))?;
        let mut style = self.path.style;
        self.path.style.mask = RouteMask::default();
        let Some(layer) = self.path.layer else {
            self.parsed.skipped.after_via += 1;
            return Ok(());
        };
        if !self.keeps(style.shape) {
            return Ok(());
        }
        let corner = |x, y| {
            point
                .x
                .checked_add(x)
                .zip(point.y.checked_add(y))
                .ok_or_else(|| at(self.offset, "PDN rectangle coordinate out of range"))
        };
        let bbox = rect_bbox(corner(delta[0], delta[1])?, corner(delta[2], delta[3])?);
        if style.shape == SpecialShapeKind::Wire {
            style.shape = SpecialShapeKind::RectPatch;
        }
        self.push_patch(layer, bbox, style, None)
    }

    fn patch_geometry(
        &mut self,
        tokens: &mut ByteTokens<'a>,
        layer: &'a str,
        mut style: Style,
        polygon: bool,
    ) -> io::Result<()> {
        let keep = self.keeps(style.shape);
        if polygon {
            let (bbox, points) = read_polygon(tokens, self.offset, keep)?;
            if keep {
                let index = u32::try_from(self.parsed.polygons.len())
                    .map_err(|_| at(self.offset, "too many PDN polygons"))?;
                self.parsed.polygons.push(points);
                if style.shape == SpecialShapeKind::Wire {
                    style.shape = SpecialShapeKind::PolygonPatch;
                }
                self.push_patch(layer, bbox, style, Some(index))?;
            }
        } else {
            let first = required_point(tokens, self.offset, None)?;
            let last = required_point(tokens, self.offset, Some(first))?;
            if keep {
                if style.shape == SpecialShapeKind::Wire {
                    style.shape = SpecialShapeKind::RectPatch;
                }
                self.push_patch(
                    layer,
                    rect_bbox((first.x, first.y), (last.x, last.y)),
                    style,
                    None,
                )?;
            }
        }
        Ok(())
    }

    fn push_patch(
        &mut self,
        layer: &'a str,
        bbox: [i64; 4],
        style: Style,
        polygon: Option<u32>,
    ) -> io::Result<()> {
        let layer_id = self.layer_id(layer)?;
        self.parsed.wires.push(
            bbox,
            WireAttrs {
                width: 0,
                layer_id,
                net_id: self.settings.net_id,
                shape_kind: style.shape,
                status: style.status,
                mask: style.mask.wire,
                flags: if polygon.is_some() {
                    PdnWireShape::POLYGON
                } else {
                    0
                },
            },
            polygon.map(WireDetail::Polygon),
        );
        Ok(())
    }

    fn inline_via(
        &mut self,
        tokens: &mut ByteTokens<'a>,
        name: &str,
        point: RoutePoint,
    ) -> io::Result<()> {
        self.flush(false)?;
        let orient = read_orientation(tokens).unwrap_or(Orient::N);
        let repeat = read_repeat(tokens, self.offset)?;
        let id = self.settings.via_table.id(name);
        let style = self.path.style;
        self.push_via(id, point, orient, repeat, style);
        let next_layer = id.and_then(|id| {
            let via = self.settings.via_table.get(id)?;
            let from = self.path.layer?;
            if let [layer] = via.layers.as_slice() {
                return (layer.name == from).then_some(from);
            }
            let bottom = via.bot_routing_layer.as_deref()?;
            let top = via.top_routing_layer.as_deref()?;
            if from == bottom {
                Some(top)
            } else if from == top {
                Some(bottom)
            } else {
                None
            }
        });
        self.path.layer = next_layer;
        self.path.layer_id = None;
        self.path.after_via = true;
        self.path.style.mask = RouteMask::default();
        Ok(())
    }

    fn standalone_via(&mut self, tokens: &mut ByteTokens<'a>, mut style: Style) -> io::Result<()> {
        let name = word(tokens, self.offset, "via name")?;
        let id = self.settings.via_table.id(name);
        let mut orient = read_orientation(tokens);
        if tokens
            .peek()
            .is_some_and(|token| token.eq_ignore_ascii_case(b"MASK"))
        {
            tokens.next();
            style.mask = read_mask(tokens, self.offset)?;
            if orient.is_none() {
                orient = read_orientation(tokens);
            }
        }
        let orient = orient.unwrap_or(Orient::N);
        let default_repeat = read_repeat(tokens, self.offset)?;
        let mut point = required_point(tokens, self.offset, None)?;
        loop {
            let repeat = if tokens
                .peek()
                .is_some_and(|token| token.eq_ignore_ascii_case(b"DO"))
            {
                read_repeat(tokens, self.offset)?
            } else {
                default_repeat
            };
            self.push_via(id, point, orient, repeat, style);
            if tokens.peek() != Some(b"(") {
                break;
            }
            point = required_point(tokens, self.offset, Some(point))?;
        }
        Ok(())
    }

    fn push_via(
        &mut self,
        id: Option<ViaId>,
        point: RoutePoint,
        orient: Orient,
        repeat: Repeat,
        style: Style,
    ) {
        if !self.keeps(style.shape) {
            return;
        }
        let Some(via_id) = id else {
            self.parsed.unresolved_vias += 1;
            return;
        };
        self.parsed.vias.push(PdnViaPlacement {
            via_id,
            net_id: self.settings.net_id,
            x: point.x,
            y: point.y,
            num_x: repeat.num_x,
            num_y: repeat.num_y,
            step_x: repeat.step_x,
            step_y: repeat.step_y,
            orient,
            shape_kind: style.shape,
            status: style.status,
            cut_mask: style.mask.cut,
        });
    }
}

fn skip_clause(tokens: &mut ByteTokens<'_>) {
    tokens.skip_clause_body();
}

fn required_point(
    tokens: &mut ByteTokens<'_>,
    offset: u64,
    previous: Option<RoutePoint>,
) -> io::Result<RoutePoint> {
    tokens
        .expect(b"(", offset, "geometry point")
        .map_err(invalid)?;
    read_route_point(tokens, previous, offset).map_err(invalid)
}

type Polygon = ([i64; 4], Vec<(i64, i64)>);

fn read_polygon(tokens: &mut ByteTokens<'_>, offset: u64, keep: bool) -> io::Result<Polygon> {
    let first = required_point(tokens, offset, None)?;
    let mut previous = first;
    let mut bounds = [first.x, first.y, first.x, first.y];
    let mut points = Vec::new();
    let mut count = 1;
    if keep {
        points.push((first.x, first.y));
    }
    while tokens.peek() == Some(b"(") {
        let point = required_point(tokens, offset, Some(previous))?;
        bounds = [
            bounds[0].min(point.x),
            bounds[1].min(point.y),
            bounds[2].max(point.x),
            bounds[3].max(point.y),
        ];
        if keep {
            points.push((point.x, point.y));
        }
        previous = point;
        count += 1;
    }
    if count < 3 {
        return Err(at(offset, "POLYGON needs at least three points"));
    }
    Ok((bounds, points))
}

fn direction(a: RoutePoint, b: RoutePoint) -> u8 {
    match (a.x == b.x, a.y == b.y) {
        (true, true) => PdnWireShape::HORIZONTAL | PdnWireShape::VERTICAL,
        (true, false) => PdnWireShape::VERTICAL,
        (false, true) => PdnWireShape::HORIZONTAL,
        (false, false) => PdnWireShape::DIAGONAL,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn splits_long_routes_at_new_and_never_at_quoted_keywords() {
        let mut text = b"+ PROPERTY name \"+ FIXED NEW ( )\" + ROUTED M1 10 ".to_vec();
        while text.len() <= SPLIT_BYTES {
            text.extend_from_slice(b"( 0 0 ) ");
        }
        text.extend_from_slice(
            b" + TAPERRULE NEW + RECT ( 0 0 1 1 ) + TAPER NEW M2 10 ( 0 0 ) ( 1 0 ) + USE POWER",
        );
        let (info, chunks) = analyze(&text, "x".to_owned(), 0).unwrap();
        assert_eq!(info.use_kind, Some(NetUse::Power));
        assert_eq!(chunks.len(), 2);
        assert!(text[chunks[1].start..chunks[1].end].starts_with(b"NEW M2"));
        assert_eq!(chunks[1].continuing, Some(RouteStatus::Routed));
    }
}
