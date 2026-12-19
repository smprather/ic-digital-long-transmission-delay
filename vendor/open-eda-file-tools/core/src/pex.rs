//! SPEF / DSPF parasitic-exchange parser.
//!
//! The parallel reader loads the file (via parallel `pread` for large local
//! uncompressed files, or `FastGzReader` / parallel `BgzfStreamReader` for
//! gzipped inputs), builds a zero-copy `*NAME_MAP` over the buffer, and splits
//! the net section directly at `*D_NET`/`*R_NET` boundaries for single-pass
//! parallel parsing with Rayon (Clinger fast `f64`, SIMD `memchr` line/`$`
//! scanning). Summary queries can also use [`SummaryMode::Stream`] to process
//! bounded 4 MiB net batches in low memory (overlapped & parallel when
//! `threads::budget() > 1`, strictly single-threaded when `budget() == 1`).
//!
//! DSPF shares the section layout and uses SPICE-style connection attributes
//! such as `*C x y` and `*D cell`. Inline `$` comments can carry layer or
//! coordinate metadata and are retained as extensions.

use memchr::memchr;
use rayon::prelude::*;
use std::io::{self, BufRead};
use std::path::Path;

use crate::Error;
use crate::liberty::simd_scan::parse_ascii_f64_trimmed;

/// SPEF or DSPF header metadata and resolved port names.
#[derive(Clone, Debug, PartialEq)]
pub struct PexHeader {
    pub standard: String,
    pub design: String,
    pub date: String,
    pub vendor: String,
    pub program: String,
    pub version: String,
    pub design_flow: String,
    pub divider: String,
    pub delimiter: String,
    pub bus_delimiter: String,
    pub t_unit: String,
    pub c_unit: String,
    pub r_unit: String,
    pub l_unit: String,
    pub ports: Vec<(String, String)>,
}

impl Default for PexHeader {
    fn default() -> Self {
        Self {
            standard: String::new(),
            design: String::new(),
            date: String::new(),
            vendor: String::new(),
            program: String::new(),
            version: String::new(),
            design_flow: String::new(),
            divider: "/".to_string(),
            delimiter: ":".to_string(),
            bus_delimiter: "[]".to_string(),
            t_unit: String::new(),
            c_unit: String::new(),
            r_unit: String::new(),
            l_unit: String::new(),
            ports: Vec::new(),
        }
    }
}

/// A net terminal and its connection attributes.
#[derive(Clone, Debug, PartialEq)]
pub struct PexConn {
    pub name: String,
    pub direction: String,
    pub attrs: Vec<String>,
    pub x: Option<f64>,
    pub y: Option<f64>,
}

/// A ground or coupling capacitor. Ground capacitors have no second node.
#[derive(Clone, Debug, PartialEq)]
pub struct PexCap {
    pub id: String,
    pub node1: String,
    pub node2: Option<String>,
    pub value: f64,
    pub ext: Option<String>,
}

/// A resistor between two nodes.
#[derive(Clone, Debug, PartialEq)]
pub struct PexRes {
    pub id: String,
    pub node1: String,
    pub node2: String,
    pub value: f64,
    pub ext: Option<String>,
}

/// An electrical net and its optional connection, capacitor, and resistor entries.
#[derive(Clone, Debug, PartialEq)]
pub struct PexNet {
    pub name: String,
    /// Total capacitance declared in the net header.
    pub total_cap: f64,
    pub ground_cap: f64,
    pub coupling_cap: f64,
    pub conns: Vec<PexConn>,
    pub caps: Vec<PexCap>,
    pub res: Vec<PexRes>,
    pub ext: Option<String>,
}

/// Per-net capacitance and resistance totals in the units from the file header.
#[derive(Clone, Debug, PartialEq)]
pub struct PexSummary {
    pub name: String,
    /// Total capacitance declared in the net header.
    pub total_cap: f64,
    pub ground_cap: f64,
    pub coupling_cap: f64,
    pub cap_count: usize,
    pub res_count: usize,
    /// Sum of the resistor values in this net.
    pub res_total: f64,
}

/// Header and electrical nets in file order.
#[derive(Clone, Debug, PartialEq)]
pub struct PexFile {
    /// BLAKE3 digest of the original file bytes, including any gzip framing.
    pub digest: String,
    pub header: PexHeader,
    pub nets: Vec<PexNet>,
}

/// Histogram of the total capacitance declared for each electrical net.
#[derive(Clone, Debug, PartialEq)]
pub struct PexHistogram {
    pub min: f64,
    pub max: f64,
    /// Bin edges, including the upper edge of the last bin.
    pub bounds: Vec<f64>,
    pub counts: Vec<u64>,
}

// ---------------------------------------------------------------------------
// Fast byte-slice helpers (SIMD memchr, zero-copy tokenization, Clinger f64)
// ---------------------------------------------------------------------------

struct Line<'a> {
    start: usize,
    bytes: &'a [u8],
}

struct Lines<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> Iterator for Lines<'a> {
    type Item = Line<'a>;

    #[inline]
    fn next(&mut self) -> Option<Line<'a>> {
        if self.pos >= self.data.len() {
            return None;
        }
        let start = self.pos;
        let end = match memchr(b'\n', &self.data[start..]) {
            Some(offset) => {
                self.pos = start + offset + 1;
                start + offset
            }
            None => {
                self.pos = self.data.len();
                self.data.len()
            }
        };
        let mut bytes = &self.data[start..end];
        if bytes.last() == Some(&b'\r') {
            bytes = &bytes[..bytes.len() - 1];
        }
        Some(Line { start, bytes })
    }
}

#[inline]
fn trim(bytes: &[u8]) -> &[u8] {
    let mut start = 0usize;
    let mut end = bytes.len();
    while start < end && bytes[start].is_ascii_whitespace() {
        start += 1;
    }
    while end > start && bytes[end - 1].is_ascii_whitespace() {
        end -= 1;
    }
    &bytes[start..end]
}

#[inline]
fn trim_start(bytes: &[u8]) -> &[u8] {
    let mut start = 0usize;
    while start < bytes.len() && bytes[start].is_ascii_whitespace() {
        start += 1;
    }
    &bytes[start..]
}

/// Zero-allocation ASCII whitespace field splitter over `&[u8]`.
struct ByteFields<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> ByteFields<'a> {
    #[inline]
    fn new(bytes: &'a [u8]) -> Self {
        Self { bytes, pos: 0 }
    }

    #[inline]
    fn next_field(&mut self) -> Option<&'a [u8]> {
        let bytes = self.bytes;
        let len = bytes.len();
        let mut pos = self.pos;
        while pos < len && bytes[pos].is_ascii_whitespace() {
            pos += 1;
        }
        if pos >= len {
            self.pos = len;
            return None;
        }
        let start = pos;
        while pos < len && !bytes[pos].is_ascii_whitespace() {
            pos += 1;
        }
        self.pos = pos;
        Some(&bytes[start..pos])
    }
}

#[inline]
fn bytes_to_str(bytes: &[u8]) -> Option<&str> {
    if bytes.is_ascii() {
        // SAFETY: ASCII is valid UTF-8.
        Some(unsafe { std::str::from_utf8_unchecked(bytes) })
    } else {
        std::str::from_utf8(bytes).ok()
    }
}

#[inline]
fn bytes_to_string(bytes: &[u8]) -> String {
    if bytes.is_ascii() {
        // SAFETY: ASCII is valid UTF-8.
        unsafe { std::str::from_utf8_unchecked(bytes) }.to_owned()
    } else {
        String::from_utf8_lossy(bytes).into_owned()
    }
}

#[inline]
fn parse_usize_bytes(bytes: &[u8]) -> Option<usize> {
    if bytes.is_empty() || bytes.len() > 18 {
        return bytes_to_str(bytes)?.parse().ok();
    }
    let mut v = 0usize;
    for &b in bytes {
        let d = b.wrapping_sub(b'0');
        if d > 9 {
            return None;
        }
        v = v * 10 + d as usize;
    }
    Some(v)
}

fn unquote(value: &str) -> String {
    let value = value.trim();
    if value.len() >= 2 && value.starts_with('"') && value.ends_with('"') {
        value[1..value.len() - 1].to_string()
    } else {
        value.to_string()
    }
}

#[inline]
fn split_extension(line: &[u8]) -> (&[u8], Option<&[u8]>) {
    if let Some(index) = memchr(b'$', line) {
        let ext = trim(&line[index + 1..]);
        (trim(&line[..index]), (!ext.is_empty()).then_some(ext))
    } else {
        (trim(line), None)
    }
}

#[inline]
fn extension_text(ext: Option<&[u8]>) -> Option<String> {
    ext.map(bytes_to_string)
}

#[inline]
fn is_comment(line: &[u8]) -> bool {
    line.len() >= 2 && line[0] == b'/' && matches!(line[1], b'/' | b'*')
}

// ---------------------------------------------------------------------------
// Name map representations (zero-copy for parallel, flat arena for streaming)
// ---------------------------------------------------------------------------

trait NameLookup: Sync {
    fn get(&self, id: usize) -> Option<&str>;
}

/// Zero-copy `*NAME_MAP` borrowing slices directly from the loaded SPEF buffer.
struct BorrowedNameMap<'a> {
    names: Vec<Option<&'a str>>,
}

impl NameLookup for BorrowedNameMap<'_> {
    #[inline]
    fn get(&self, id: usize) -> Option<&str> {
        self.names.get(id).copied().flatten()
    }
}

/// Flat contiguous `*NAME_MAP` arena for streaming mode (one `String` instead
/// of one heap allocation per `*NAME_MAP` entry).
struct OwnedNameMap {
    text: String,
    spans: Vec<(u32, u32)>,
}

impl OwnedNameMap {
    fn from_entries(entries: Vec<(usize, String)>) -> Self {
        if entries.is_empty() {
            return Self {
                text: String::new(),
                spans: Vec::new(),
            };
        }
        let max_id = entries.iter().map(|(id, _)| *id).max().unwrap_or(0);
        let total_bytes: usize = entries.iter().map(|(_, name)| name.len()).sum();
        let mut text = String::with_capacity(total_bytes);
        let mut spans = vec![(u32::MAX, 0u32); max_id + 1];
        for (id, name) in entries {
            let start = text.len() as u32;
            text.push_str(&name);
            let end = text.len() as u32;
            spans[id] = (start, end);
        }
        Self { text, spans }
    }
}

impl NameLookup for OwnedNameMap {
    #[inline]
    fn get(&self, id: usize) -> Option<&str> {
        let &(start, end) = self.spans.get(id)?;
        if start == u32::MAX {
            return None;
        }
        Some(&self.text[start as usize..end as usize])
    }
}

#[inline]
fn resolve_name_bytes(token: &[u8], names: &impl NameLookup) -> String {
    if let Some(rest) = token.strip_prefix(b"*") {
        let mut digits = 0usize;
        while digits < rest.len() && rest[digits].is_ascii_digit() {
            digits += 1;
        }
        if digits > 0
            && let Some(id) = parse_usize_bytes(&rest[..digits])
            && let Some(mapped) = names.get(id)
        {
            let tail = &rest[digits..];
            if tail.is_empty() {
                return mapped.to_owned();
            }
            let mut out = String::with_capacity(mapped.len() + tail.len());
            out.push_str(mapped);
            if tail.is_ascii() {
                // SAFETY: ASCII is valid UTF-8.
                out.push_str(unsafe { std::str::from_utf8_unchecked(tail) });
            } else {
                out.push_str(&String::from_utf8_lossy(tail));
            }
            return out;
        }
    }
    bytes_to_string(token)
}

fn path_io_error(path: &Path, err: io::Error) -> io::Error {
    io::Error::new(err.kind(), format!("{}: {err}", path.display()))
}

#[inline]
fn net_start(line: &[u8]) -> bool {
    if line.len() < 6 || line[0] != b'*' {
        return false;
    }
    matches!(
        header_keyword_bytes(line),
        Some(b"D_NET" | b"R_NET" | b"D_PNET" | b"R_PNET")
    )
}

#[inline]
fn is_physical(line: &[u8]) -> bool {
    matches!(header_keyword_bytes(line), Some(b"D_PNET" | b"R_PNET"))
}

#[inline]
fn header_keyword_bytes(line: &[u8]) -> Option<&[u8]> {
    let rest = line.strip_prefix(b"*")?;
    let mut end = 0usize;
    while end < rest.len() {
        let b = rest[end];
        if b.is_ascii_whitespace() || b == b'$' {
            break;
        }
        end += 1;
    }
    Some(&rest[..end])
}

#[inline]
fn header_keyword(line: &[u8]) -> Option<&str> {
    bytes_to_str(header_keyword_bytes(line)?)
}

fn header_value(line: &[u8], keyword: &str) -> Option<String> {
    let text = bytes_to_str(line)?;
    let rest = text.strip_prefix('*')?.strip_prefix(keyword)?;
    if rest.is_empty() {
        return Some(String::new());
    }
    if !rest.chars().next().is_some_and(char::is_whitespace) {
        return None;
    }
    Some(unquote(rest.trim()))
}

#[inline]
fn name_map_entry_slice(content: &[u8]) -> Option<(usize, &str)> {
    let rest = content.strip_prefix(b"*")?;
    let mut digits = 0usize;
    while digits < rest.len() && rest[digits].is_ascii_digit() {
        digits += 1;
    }
    if digits == 0 {
        return None;
    }
    let id = parse_usize_bytes(&rest[..digits])?;
    let name = bytes_to_str(trim(&rest[digits..]))?;
    Some((id, name))
}

fn port_entry(content: &[u8]) -> Option<(String, String)> {
    let text = bytes_to_str(content)?;
    let mut fields = text.split_ascii_whitespace();
    let name = fields.next()?;
    let tagged = name == "*P";
    let name = if tagged {
        fields.next()?
    } else if name
        .strip_prefix('*')
        .is_some_and(|rest| !rest.as_bytes().first().is_some_and(u8::is_ascii_digit))
    {
        return None;
    } else {
        name
    };
    let direction = fields.next()?;
    (tagged || matches!(direction, "I" | "O" | "B"))
        .then(|| (name.to_owned(), direction.to_owned()))
}

// ---------------------------------------------------------------------------
// Header + *NAME_MAP parsing
// ---------------------------------------------------------------------------

fn apply_header_keyword(header: &mut PexHeader, keyword: &str, content: &[u8]) -> &'static str {
    match keyword {
        "SPEF" | "DSPF" => {
            header.standard = header_value(content, keyword).unwrap_or_default();
        }
        "DESIGN" => header.design = header_value(content, "DESIGN").unwrap_or_default(),
        "DATE" => header.date = header_value(content, "DATE").unwrap_or_default(),
        "VENDOR" => header.vendor = header_value(content, "VENDOR").unwrap_or_default(),
        "PROGRAM" => header.program = header_value(content, "PROGRAM").unwrap_or_default(),
        "VERSION" => header.version = header_value(content, "VERSION").unwrap_or_default(),
        "DESIGN_FLOW" => {
            header.design_flow = header_value(content, "DESIGN_FLOW").unwrap_or_default();
        }
        "DIVIDER" => header.divider = header_value(content, "DIVIDER").unwrap_or_default(),
        "DELIMITER" => {
            header.delimiter = header_value(content, "DELIMITER").unwrap_or_default();
        }
        "BUS_DELIMITER" => {
            header.bus_delimiter = header_value(content, "BUS_DELIMITER").unwrap_or_default();
        }
        "T_UNIT" => header.t_unit = header_value(content, "T_UNIT").unwrap_or_default(),
        "C_UNIT" => header.c_unit = header_value(content, "C_UNIT").unwrap_or_default(),
        "R_UNIT" => header.r_unit = header_value(content, "R_UNIT").unwrap_or_default(),
        "L_UNIT" => header.l_unit = header_value(content, "L_UNIT").unwrap_or_default(),
        "NAME_MAP" => return "name_map",
        "PORTS" => return "ports",
        _ => {}
    }
    ""
}

#[derive(Default)]
struct StreamHeaderBuilder {
    header: PexHeader,
    section: &'static str,
    name_map_entries: Vec<(usize, String)>,
    ports: Vec<(String, String)>,
}

impl StreamHeaderBuilder {
    fn push(&mut self, content: &[u8]) {
        if content.is_empty() || is_comment(content) {
            return;
        }
        if self.section == "name_map"
            && let Some((id, name)) = name_map_entry_slice(content)
        {
            self.name_map_entries.push((id, name.to_owned()));
            return;
        }
        if self.section == "ports"
            && let Some(entry) = port_entry(content)
        {
            self.ports.push(entry);
            return;
        }
        if let Some(keyword) = header_keyword(content) {
            self.section = apply_header_keyword(&mut self.header, keyword, content);
        }
    }

    fn finish(self) -> (PexHeader, OwnedNameMap) {
        let Self {
            mut header,
            name_map_entries,
            ports,
            ..
        } = self;
        let names = OwnedNameMap::from_entries(name_map_entries);
        header.ports = ports
            .into_iter()
            .map(|(name, direction)| (resolve_name_bytes(name.as_bytes(), &names), direction))
            .collect();
        (header, names)
    }
}

/// Parse the header and `*NAME_MAP` from an in-memory buffer with zero `String`
/// allocations for `*NAME_MAP` entries.
fn parse_header_borrowed(data: &[u8]) -> (PexHeader, BorrowedNameMap<'_>, usize) {
    let mut header = PexHeader::default();
    let mut section = "";
    let mut entries: Vec<(usize, &str)> = Vec::new();
    let mut ports: Vec<(String, String)> = Vec::new();
    let mut first_net = data.len();

    for line in (Lines { data, pos: 0 }) {
        let (content, _) = split_extension(line.bytes);
        if content.is_empty() || is_comment(content) {
            continue;
        }
        if net_start(content) {
            first_net = line.start;
            break;
        }
        if section == "name_map"
            && let Some(entry) = name_map_entry_slice(content)
        {
            entries.push(entry);
            continue;
        }
        if section == "ports"
            && let Some(entry) = port_entry(content)
        {
            ports.push(entry);
            continue;
        }
        if let Some(keyword) = header_keyword(content) {
            section = apply_header_keyword(&mut header, keyword, content);
        }
    }

    let max_id = entries.iter().map(|(id, _)| *id).max().unwrap_or(0);
    let mut names = vec![None; max_id + 1];
    for (id, name) in entries {
        names[id] = Some(name);
    }
    let map = BorrowedNameMap { names };
    header.ports = ports
        .into_iter()
        .map(|(name, direction)| (resolve_name_bytes(name.as_bytes(), &map), direction))
        .collect();
    (header, map, first_net)
}

// ---------------------------------------------------------------------------
// Net block parsing (single-pass byte slices + Clinger f64)
// ---------------------------------------------------------------------------

const UNTERMINATED_NET: &str = "unterminated net block (missing *END)";

#[inline]
fn parse_finite_f64_bytes(bytes: &[u8]) -> Option<f64> {
    parse_ascii_f64_trimmed(bytes).filter(|v| v.is_finite())
}

#[inline]
fn rc_value_bytes(
    net: &str,
    section: &str,
    id: Option<&[u8]>,
    token: Option<&[u8]>,
) -> Result<f64, String> {
    let value = token.and_then(|tok| {
        if let Some(c1) = memchr(b':', tok) {
            let min = &tok[..c1];
            let rest = &tok[c1 + 1..];
            let c2 = memchr(b':', rest)?;
            let typ = &rest[..c2];
            let max = &rest[c2 + 1..];
            parse_finite_f64_bytes(min)?;
            parse_finite_f64_bytes(max)?;
            parse_finite_f64_bytes(typ)
        } else {
            parse_finite_f64_bytes(tok)
        }
    });
    match value {
        Some(v) => Ok(v),
        None => {
            let record = id.map_or_else(
                || section.to_owned(),
                |id| format!("{section} record {:?}", bytes_to_string(id)),
            );
            match token {
                Some(tok) => Err(format!(
                    "net {net:?}, {record}: invalid RC value {:?}",
                    bytes_to_string(tok)
                )),
                None => Err(format!("net {net:?}, {record}: missing RC value")),
            }
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
enum NetSection {
    Header = 0,
    Conn = 1,
    Cap = 2,
    Res = 3,
    Induc = 4,
}

struct ParsedNet {
    summary: PexSummary,
    conns: Vec<PexConn>,
    caps: Vec<PexCap>,
    res: Vec<PexRes>,
    ext: Option<String>,
}

impl ParsedNet {
    fn into_net(self) -> PexNet {
        PexNet {
            name: self.summary.name,
            total_cap: self.summary.total_cap,
            ground_cap: self.summary.ground_cap,
            coupling_cap: self.summary.coupling_cap,
            conns: self.conns,
            caps: self.caps,
            res: self.res,
            ext: self.ext,
        }
    }
}

/// Parse all electrical net blocks inside `chunk` in a single pass, verifying
/// block framing (`*D_NET`/`*R_NET`/`*D_PNET`/`*R_PNET` .. `*END`) and
/// skipping physical nets.
fn parse_chunk_blocks<T>(
    chunk: &[u8],
    names: &impl NameLookup,
    keep_entries: bool,
    convert: &impl Fn(ParsedNet) -> T,
) -> Result<Vec<T>, String> {
    let mut out = Vec::with_capacity(chunk.len() / 1024 + 4);
    let mut lines = Lines {
        data: chunk,
        pos: 0,
    };

    while let Some(line) = lines.next() {
        let trimmed = trim_start(line.bytes);
        if trimmed.is_empty() || is_comment(trimmed) {
            continue;
        }
        if !net_start(trimmed) {
            continue;
        }
        if is_physical(trimmed) {
            // Skip physical net until *END, rejecting nested net starts or EOF.
            let mut closed = false;
            for inner in lines.by_ref() {
                let inner_trimmed = trim_start(inner.bytes);
                if inner_trimmed.is_empty() || is_comment(inner_trimmed) {
                    continue;
                }
                if inner_trimmed[0] == b'*' {
                    if net_start(inner_trimmed) {
                        return Err(UNTERMINATED_NET.to_owned());
                    }
                    if header_keyword_bytes(inner_trimmed) == Some(b"END") {
                        closed = true;
                        break;
                    }
                }
            }
            if !closed {
                return Err(UNTERMINATED_NET.to_owned());
            }
            continue;
        }

        // Electrical net header line (`*D_NET` or `*R_NET`)
        let (first_content, first_ext) = split_extension(trimmed);
        let mut fields = ByteFields::new(first_content);
        let kind_bytes = fields.next_field().unwrap_or(b"");
        let kind = bytes_to_str(kind_bytes).unwrap_or("");
        if kind != "*D_NET" && kind != "*R_NET" {
            return Err(format!("unsupported net header {kind}"));
        }
        let raw_name = fields.next_field().unwrap_or(b"");
        let name = resolve_name_bytes(raw_name, names);
        let total_cap = rc_value_bytes(&name, kind, None, fields.next_field())?;

        let mut mode = NetSection::Header;
        let mut conns = Vec::new();
        let mut caps = Vec::new();
        let mut res = Vec::new();
        let mut ground_cap = 0.0;
        let mut coupling_cap = 0.0;
        let mut cap_count = 0usize;
        let mut res_count = 0usize;
        let mut res_total = 0.0;
        let mut closed = false;

        for inner in lines.by_ref() {
            let line_bytes = trim_start(inner.bytes);
            if line_bytes.is_empty() || is_comment(line_bytes) {
                continue;
            }
            if line_bytes[0] == b'*' {
                if net_start(line_bytes) {
                    return Err(UNTERMINATED_NET.to_owned());
                }
                match header_keyword_bytes(line_bytes) {
                    Some(b"CONN") => {
                        mode = NetSection::Conn;
                        continue;
                    }
                    Some(b"CAP") => {
                        mode = NetSection::Cap;
                        continue;
                    }
                    Some(b"RES") => {
                        mode = NetSection::Res;
                        continue;
                    }
                    Some(b"INDUC") => {
                        mode = NetSection::Induc;
                        continue;
                    }
                    Some(b"END") => {
                        closed = true;
                        break;
                    }
                    _ => {}
                }
            }

            match mode {
                NetSection::Conn => {
                    if !keep_entries {
                        continue;
                    }
                    let (content, _) = split_extension(line_bytes);
                    let mut fields = ByteFields::new(content);
                    let tag = fields.next_field().unwrap_or(b"");
                    if tag != b"*P" && tag != b"*I" {
                        continue;
                    }
                    let raw = fields.next_field().unwrap_or(b"");
                    let direction = bytes_to_string(fields.next_field().unwrap_or(b""));
                    let mut attrs = Vec::new();
                    while let Some(f) = fields.next_field() {
                        attrs.push(bytes_to_string(f));
                    }
                    let mut x = None;
                    let mut y = None;
                    let mut index = 0;
                    while index < attrs.len() {
                        if attrs[index] == "*C" && index + 2 < attrs.len() {
                            x = parse_ascii_f64_trimmed(attrs[index + 1].as_bytes());
                            y = parse_ascii_f64_trimmed(attrs[index + 2].as_bytes());
                            index += 3;
                        } else {
                            index += 1;
                        }
                    }
                    conns.push(PexConn {
                        name: resolve_name_bytes(raw, names),
                        direction,
                        attrs,
                        x,
                        y,
                    });
                }
                NetSection::Cap => {
                    let (content, ext) = split_extension(line_bytes);
                    if content.is_empty() {
                        continue;
                    }
                    let mut fields = ByteFields::new(content);
                    let id = fields.next_field();
                    let node1 = fields.next_field();
                    let third = fields.next_field();
                    let (node2, value_tok) = match fields.next_field() {
                        Some(fourth) => (third, Some(fourth)),
                        None => (None, third),
                    };
                    let value = rc_value_bytes(&name, "*CAP", id, value_tok)?;
                    if let Some(extra) = fields.next_field() {
                        return Err(format!(
                            "net {name:?}, *CAP record {:?}: unexpected token {:?}",
                            bytes_to_string(id.unwrap_or_default()),
                            bytes_to_string(extra),
                        ));
                    }
                    if node2.is_some() {
                        coupling_cap += value;
                    } else {
                        ground_cap += value;
                    }
                    cap_count += 1;
                    if keep_entries {
                        caps.push(PexCap {
                            id: bytes_to_string(id.unwrap_or_default()),
                            node1: resolve_name_bytes(node1.unwrap_or_default(), names),
                            node2: node2.map(|node| resolve_name_bytes(node, names)),
                            value,
                            ext: extension_text(ext),
                        });
                    }
                }
                NetSection::Res => {
                    let (content, ext) = split_extension(line_bytes);
                    if content.is_empty() {
                        continue;
                    }
                    let mut fields = ByteFields::new(content);
                    let id = fields.next_field();
                    let node1 = fields.next_field();
                    let node2 = fields.next_field();
                    let value = rc_value_bytes(&name, "*RES", id, fields.next_field())?;
                    res_total += value;
                    res_count += 1;
                    if keep_entries {
                        res.push(PexRes {
                            id: bytes_to_string(id.unwrap_or_default()),
                            node1: resolve_name_bytes(node1.unwrap_or_default(), names),
                            node2: resolve_name_bytes(node2.unwrap_or_default(), names),
                            value,
                            ext: extension_text(ext),
                        });
                    }
                }
                NetSection::Header | NetSection::Induc => {}
            }
        }

        if !closed {
            return Err(UNTERMINATED_NET.to_owned());
        }

        let summary = PexSummary {
            name,
            total_cap,
            ground_cap,
            coupling_cap,
            cap_count,
            res_count,
            res_total,
        };
        out.push(convert(ParsedNet {
            summary,
            conns,
            caps,
            res,
            ext: extension_text(first_ext),
        }));
    }

    Ok(out)
}

/// Find net-block boundary offsets in `data[first_net..]` to partition work
/// cleanly across worker threads without a full-file `index_blocks` pass.
fn find_net_start_splits(data: &[u8], first_net: usize, target_chunks: usize) -> Vec<usize> {
    let n = target_chunks.clamp(1, 128);
    let span = data.len().saturating_sub(first_net);
    let mut splits = Vec::with_capacity(n + 1);
    splits.push(first_net);
    if n <= 1 || span < 64 * 1024 {
        splits.push(data.len());
        return splits;
    }
    for k in 1..n {
        let approx = first_net + (k * span) / n;
        let last = *splits.last().unwrap();
        if approx <= last {
            continue;
        }
        // Align to the start of the next line at or after `approx`.
        let mut pos = match memchr(b'\n', &data[approx..]) {
            Some(off) => approx + off + 1,
            None => break,
        };
        while pos < data.len() {
            let line_start = pos;
            let line_end = match memchr(b'\n', &data[pos..]) {
                Some(off) => {
                    pos = line_start + off + 1;
                    line_start + off
                }
                None => {
                    pos = data.len();
                    data.len()
                }
            };
            let trimmed = trim_start(&data[line_start..line_end]);
            if !trimmed.is_empty() && trimmed[0] == b'*' && net_start(trimmed) {
                if line_start > last {
                    splits.push(line_start);
                }
                break;
            }
        }
    }
    if *splits.last().unwrap() < data.len() {
        splits.push(data.len());
    }
    splits
}

fn parse_slice_parallel<T: Send>(
    data: &[u8],
    first_net: usize,
    names: &impl NameLookup,
    keep_entries: bool,
    overlapped: bool,
    convert: &(impl Fn(ParsedNet) -> T + Sync),
) -> Result<Vec<T>, String> {
    if first_net >= data.len() {
        return Ok(Vec::new());
    }
    let budget = crate::threads::budget();
    if budget <= 1 || data.len() - first_net < 64 * 1024 {
        return parse_chunk_blocks(&data[first_net..], names, keep_entries, convert);
    }
    let target_chunks = (budget * 4).clamp(2, 128);
    let splits = find_net_start_splits(data, first_net, target_chunks);
    if splits.len() <= 2 {
        return parse_chunk_blocks(&data[first_net..], names, keep_entries, convert);
    }
    let chunks: Vec<Result<Vec<T>, String>> = crate::threads::install_for(overlapped, || {
        splits
            .par_windows(2)
            .map(|w| parse_chunk_blocks(&data[w[0]..w[1]], names, keep_entries, convert))
            .collect()
    });
    let mut total = 0usize;
    let mut ok_chunks = Vec::with_capacity(chunks.len());
    for chunk in chunks {
        let c = chunk?;
        total += c.len();
        ok_chunks.push(c);
    }
    let mut out = Vec::with_capacity(total);
    for c in ok_chunks {
        out.extend(c);
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// Bounded-memory streaming reader (4 MiB batches, overlapped + parallel)
// ---------------------------------------------------------------------------

const STREAM_BATCH_BYTES: usize = 4 * 1024 * 1024;

struct NetStream<'a> {
    path: &'a Path,
    reader: Box<dyn BufRead + Send>,
    line: Vec<u8>,
    carry: Vec<u8>,
    eof: bool,
}

impl NetStream<'_> {
    fn read_line(&mut self) -> io::Result<bool> {
        self.line.clear();
        let count = self
            .reader
            .read_until(b'\n', &mut self.line)
            .map_err(|err| path_io_error(self.path, err))?;
        if count == 0 {
            self.eof = true;
            Ok(false)
        } else {
            Ok(true)
        }
    }

    /// Fill `batch` with complete net blocks up to ~`STREAM_BATCH_BYTES` via
    /// bulk `fill_buf()` copies, cutting cleanly right before the last
    /// `net_start` line in the batch (saving the trailing partial block in
    /// `self.carry` for the next batch). If a single net block exceeds
    /// `STREAM_BATCH_BYTES`, reads through its `*END` line intact.
    fn fill_net_batch(&mut self, batch: &mut Vec<u8>) -> io::Result<bool> {
        batch.clear();
        if !self.line.is_empty() {
            batch.extend_from_slice(&self.line);
            self.line.clear();
        }
        if !self.carry.is_empty() {
            batch.extend_from_slice(&self.carry);
            self.carry.clear();
        }
        if batch.is_empty() && self.eof {
            return Ok(false);
        }

        // Bulk-copy chunks straight from BufRead until we hit STREAM_BATCH_BYTES or EOF.
        while batch.len() < STREAM_BATCH_BYTES && !self.eof {
            let avail = self
                .reader
                .fill_buf()
                .map_err(|err| path_io_error(self.path, err))?;
            if avail.is_empty() {
                self.eof = true;
                break;
            }
            let want = (STREAM_BATCH_BYTES - batch.len()).min(avail.len());
            batch.extend_from_slice(&avail[..want]);
            self.reader.consume(want);
        }

        if self.eof {
            return Ok(!batch.is_empty());
        }

        // Ensure `batch` ends on a full line so backward line scanning is exact.
        if batch.last() != Some(&b'\n') {
            if self.read_line()? {
                batch.extend_from_slice(&self.line);
                self.line.clear();
            }
        }

        // Scan backwards from the end of `batch` for a clean block boundary
        // (right before a `net_start` line strictly after byte 0).
        if let Some(cut) = find_last_net_start_after_zero(batch) {
            self.carry.extend_from_slice(&batch[cut..]);
            batch.truncate(cut);
            return Ok(!batch.is_empty());
        }

        // Single huge net > STREAM_BATCH_BYTES: keep reading lines until `*END`
        // (or a nested `net_start`, which the parser will flag as unterminated).
        loop {
            if !self.read_line()? {
                break;
            }
            let trimmed = trim_start(&self.line);
            let is_end = !trimmed.is_empty()
                && trimmed[0] == b'*'
                && header_keyword_bytes(trimmed) == Some(b"END");
            let is_next_start = !trimmed.is_empty() && trimmed[0] == b'*' && net_start(trimmed);
            if is_next_start {
                batch.extend_from_slice(&self.line);
                self.line.clear();
                break;
            }
            batch.extend_from_slice(&self.line);
            self.line.clear();
            if is_end {
                break;
            }
        }
        Ok(!batch.is_empty())
    }

    fn read_nets<T: Send>(
        mut self,
        names: &OwnedNameMap,
        keep_entries: bool,
        convert: &(impl Fn(ParsedNet) -> T + Sync),
    ) -> Result<Vec<T>, Error> {
        let mut results = Vec::new();
        if !crate::threads::may_overlap() {
            let mut batch = Vec::with_capacity(STREAM_BATCH_BYTES + 64 * 1024);
            while self.fill_net_batch(&mut batch)? {
                let parsed = parse_slice_parallel(&batch, 0, names, keep_entries, false, convert)
                    .map_err(|msg| {
                    if msg == UNTERMINATED_NET {
                        format!("{}: {msg}", self.path.display())
                    } else {
                        msg
                    }
                })?;
                results.extend(parsed);
            }
            return Ok(results);
        }

        let path_display = self.path.display().to_string();
        std::thread::scope(|scope| {
            let (full_tx, full_rx) = std::sync::mpsc::sync_channel::<io::Result<Vec<u8>>>(1);
            let (free_tx, free_rx) = std::sync::mpsc::sync_channel::<Vec<u8>>(2);
            let _ = free_tx.send(Vec::with_capacity(STREAM_BATCH_BYTES + 64 * 1024));
            let _ = free_tx.send(Vec::with_capacity(STREAM_BATCH_BYTES + 64 * 1024));

            scope.spawn(move || {
                while let Ok(mut buf) = free_rx.recv() {
                    match self.fill_net_batch(&mut buf) {
                        Ok(true) => {
                            if full_tx.send(Ok(buf)).is_err() {
                                break;
                            }
                        }
                        Ok(false) => break,
                        Err(err) => {
                            let _ = full_tx.send(Err(err));
                            break;
                        }
                    }
                }
            });

            for item in full_rx {
                let batch = item?;
                let parsed = parse_slice_parallel(&batch, 0, names, keep_entries, true, convert)
                    .map_err(|msg| {
                        if msg == UNTERMINATED_NET {
                            format!("{path_display}: {msg}")
                        } else {
                            msg
                        }
                    })?;
                results.extend(parsed);
                let _ = free_tx.send(batch);
            }
            Ok(results)
        })
    }
}

fn find_last_net_start_after_zero(buf: &[u8]) -> Option<usize> {
    let mut end = buf.len();
    if end > 0 && buf[end - 1] == b'\n' {
        end -= 1;
    }
    while end > 0 {
        let line_start = match memchr::memrchr(b'\n', &buf[..end]) {
            Some(pos) => pos + 1,
            None => 0,
        };
        if line_start == 0 {
            return None;
        }
        let trimmed = trim_start(&buf[line_start..end]);
        if !trimmed.is_empty() && trimmed[0] == b'*' && net_start(trimmed) {
            return Some(line_start);
        }
        end = line_start - 1;
    }
    None
}

fn open_stream(path: &Path) -> Result<(PexHeader, OwnedNameMap, NetStream<'_>), Error> {
    let reader = crate::input::open(path).map_err(|err| path_io_error(path, err))?;
    read_stream_header(path, reader)
}

fn read_stream_header(
    path: &Path,
    reader: Box<dyn BufRead + Send>,
) -> Result<(PexHeader, OwnedNameMap, NetStream<'_>), Error> {
    let mut stream = NetStream {
        path,
        reader,
        line: Vec::with_capacity(256),
        carry: Vec::new(),
        eof: false,
    };
    let mut builder = StreamHeaderBuilder::default();
    while stream.read_line()? {
        let (content, _) = split_extension(&stream.line);
        if net_start(content) {
            break;
        }
        builder.push(content);
    }
    let (header, names) = builder.finish();
    Ok((header, names, stream))
}

fn parse_buffer<T: Send>(
    data: &[u8],
    keep_entries: bool,
    convert: impl Fn(ParsedNet) -> T + Sync,
) -> Result<(PexHeader, Vec<T>), Error> {
    let (header, names, first_net) = parse_header_borrowed(data);
    let results = parse_slice_parallel(data, first_net, &names, keep_entries, false, &convert)?;
    Ok((header, results))
}

/// Select how per-net summaries are read.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum SummaryMode {
    /// Read the whole file and parse net blocks in parallel.
    #[default]
    Parallel,
    /// Buffer bounded net batches to limit memory use.
    Stream,
}

/// Read the header and resolve port names, stopping at the first net header.
///
/// Detects plain or gzip-compressed input by its contents.
pub fn header(path: &Path) -> Result<PexHeader, Error> {
    let (header, _, _) = open_stream(path)?;
    Ok(header)
}

/// Read the header and electrical nets from a plain or gzip-compressed file.
///
/// Set `keep_entries` to `false` to leave the connection, capacitor, and
/// resistor lists empty while retaining each net's capacitance totals.
/// Use [`summaries`] to include per-net resistor counts and totals.
pub fn parse(path: &Path, keep_entries: bool) -> Result<PexFile, Error> {
    let (data, stored_digest) =
        crate::input::read_bytes(path, true).map_err(|err| path_io_error(path, err))?;
    let parse = || parse_buffer(&data, keep_entries, ParsedNet::into_net);
    let ((header, nets), digest) = match stored_digest {
        Some(digest) => (parse()?, digest),
        None => crate::input::with_digest(&data, parse, || Ok(()))?,
    };
    Ok(PexFile {
        header,
        nets,
        digest,
    })
}

/// Read a file with entries omitted, buffering bounded net batches at a time.
pub fn parse_streaming(path: &Path) -> Result<PexFile, Error> {
    let (reader, input) =
        crate::input::open_with_digest(path).map_err(|err| path_io_error(path, err))?;
    let (header, names, stream) = read_stream_header(path, reader)?;
    let nets = stream.read_nets(&names, false, &ParsedNet::into_net)?;
    let digest = input.finish().map_err(|err| path_io_error(path, err))?;
    Ok(PexFile {
        header,
        nets,
        digest,
    })
}

/// Read per-net electrical RC totals in file order without retaining entries.
///
/// Detects plain or gzip-compressed input by its contents.
pub fn summaries(path: &Path, mode: SummaryMode) -> Result<Vec<PexSummary>, Error> {
    summaries_with_header(path, mode).map(|(_, summaries)| summaries)
}

/// Read the header and per-net electrical RC totals from a single open.
pub fn summaries_with_header(
    path: &Path,
    mode: SummaryMode,
) -> Result<(PexHeader, Vec<PexSummary>), Error> {
    match mode {
        SummaryMode::Parallel => {
            let (data, _) =
                crate::input::read_bytes(path, false).map_err(|err| path_io_error(path, err))?;
            parse_buffer(&data, false, |net| net.summary)
        }
        SummaryMode::Stream => {
            let (header, names, stream) = open_stream(path)?;
            let results = stream.read_nets(&names, false, &|net| net.summary)?;
            Ok((header, results))
        }
    }
}

/// Bin each electrical net by its declared total capacitance.
///
/// Returns empty bounds and counts if there are no electrical nets or if
/// `bins` is zero.
pub fn histogram(path: &Path, bins: usize, mode: SummaryMode) -> Result<PexHistogram, Error> {
    let summaries = summaries(path, mode)?;
    if summaries.is_empty() || bins == 0 {
        return Ok(PexHistogram {
            min: 0.0,
            max: 0.0,
            bounds: Vec::new(),
            counts: Vec::new(),
        });
    }
    let mut min = f64::INFINITY;
    let mut max = f64::NEG_INFINITY;
    for summary in &summaries {
        min = min.min(summary.total_cap);
        max = max.max(summary.total_cap);
    }
    if !(max > min) {
        max = min + 1.0;
    }
    let width = (max - min) / bins as f64;
    let mut counts = vec![0u64; bins];
    let mut bounds = Vec::with_capacity(bins + 1);
    for index in 0..=bins {
        bounds.push(min + width * index as f64);
    }
    for summary in &summaries {
        let mut index = ((summary.total_cap - min) / width) as isize;
        if index < 0 {
            index = 0;
        }
        if index as usize >= bins {
            index = bins as isize - 1;
        }
        counts[index as usize] += 1;
    }
    Ok(PexHistogram {
        min,
        max,
        bounds,
        counts,
    })
}
