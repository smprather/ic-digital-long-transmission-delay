//! A persistent cell-range index for selective Liberty parses (issue #57).
//!
//! A selective parse of a multi-GB `.lib.gz` inflates the whole file to find
//! a handful of cells. The first selective parse with `index_dir` streams the
//! file once (as `memory="low"` does) and records:
//!
//! - every library-level `cell` / `scaled_cell` group's source range and
//!   newline count, and the library-level text between them (header,
//!   templates, attributes), stored verbatim;
//! - for gzip, an inflate checkpoint at a deflate block boundary every
//!   [`CHECKPOINT_SPAN_BYTES`] of text: the compressed bit offset and the
//!   32 KiB window before it (zlib's `zran` technique);
//! - the file's digest, writer fingerprint and text length, so documents
//!   equal full parses.
//!
//! Later selective parses rebuild the compacted text from the index: stored
//! library-level text, newlines for unselected cells, and the selected cells
//! read by seeking (plain) or inflating from the nearest checkpoint (gzip).
//!
//! The index lives in `index_dir` (never beside the collateral), named by
//! the file's canonical path. It is valid while the file's (device, inode,
//! size, mtime) stamp matches; on a stamp change the file is hashed, and an
//! unchanged digest refreshes the stamp. BGZF, multi-member gzip and inputs
//! with a custom opener are not indexed.

use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

use zlib_rs::c_api::z_stream;
use zlib_rs::inflate::{self as zinflate, InflateConfig, InflateStream};
use zlib_rs::{InflateFlush, ReturnCode};

use super::streaming::{self, CellRecord, Compactor};
use super::{CellFilter, Document, InputFormat, ParseLoadError, ParseProgress, TableLoading};

/// Text between gzip inflate checkpoints: a selected cell inflates at most
/// this much text before its first byte.
pub const CHECKPOINT_SPAN_BYTES: u64 = 4 * 1024 * 1024;
const WINDOW_BYTES: usize = 32 * 1024;
const INPUT_CHUNK_BYTES: usize = 256 * 1024;
const MAGIC: &[u8; 8] = b"LTCRIDX1";

fn zlib_error(what: &str, code: ReturnCode) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, format!("{what}: zlib {code:?}"))
}

/// A raw-deflate inflater with zlib's block-level controls.
struct RawInflater {
    strm: Box<z_stream>,
}

// SAFETY: the stream owns its state, and no reference into it escapes.
unsafe impl Send for RawInflater {}

impl RawInflater {
    fn new() -> io::Result<Self> {
        let mut strm = Box::new(z_stream::default());
        match zinflate::init(&mut strm, InflateConfig { window_bits: -15 }) {
            ReturnCode::Ok => Ok(Self { strm }),
            code => Err(zlib_error("inflate init", code)),
        }
    }

    fn stream(&mut self) -> &mut InflateStream<'static> {
        // SAFETY: `strm` was initialized by `init` and ends only on drop.
        unsafe { InflateStream::from_stream_mut(&mut *self.strm) }.expect("initialized inflate")
    }

    /// Inflate `input` into `output`: (bytes consumed, bytes produced, code).
    fn inflate(
        &mut self,
        input: &[u8],
        output: &mut [u8],
        flush: InflateFlush,
    ) -> (usize, usize, ReturnCode) {
        let in_len = input.len().min(u32::MAX as usize);
        let out_len = output.len().min(u32::MAX as usize);
        self.strm.next_in = input.as_ptr();
        self.strm.avail_in = in_len as u32;
        self.strm.next_out = output.as_mut_ptr();
        self.strm.avail_out = out_len as u32;
        // SAFETY: `next_in` / `next_out` address live slices of the stated
        // lengths, and are cleared before those borrows end.
        let code = unsafe { zinflate::inflate(self.stream(), flush) };
        let consumed = in_len - self.strm.avail_in as usize;
        let produced = out_len - self.strm.avail_out as usize;
        self.strm.next_in = std::ptr::null();
        self.strm.avail_in = 0;
        self.strm.next_out = std::ptr::null_mut();
        self.strm.avail_out = 0;
        (consumed, produced, code)
    }

    /// zlib's `data_type`: unused bit count, 64 = last block, 128 = at a
    /// block boundary.
    fn data_type(&self) -> i32 {
        self.strm.data_type
    }

    fn prime(&mut self, bits: u8, value: u8) -> io::Result<()> {
        match zinflate::prime(self.stream(), i32::from(bits), i32::from(value)) {
            ReturnCode::Ok => Ok(()),
            code => Err(zlib_error("inflate prime", code)),
        }
    }

    fn set_dictionary(&mut self, dictionary: &[u8]) -> io::Result<()> {
        match zinflate::set_dictionary(self.stream(), dictionary) {
            ReturnCode::Ok => Ok(()),
            code => Err(zlib_error("inflate dictionary", code)),
        }
    }
}

impl Drop for RawInflater {
    fn drop(&mut self) {
        // SAFETY: as in `stream`; `end` frees the state exactly once.
        if let Some(stream) = unsafe { InflateStream::from_stream_mut(&mut *self.strm) } {
            zinflate::end(stream);
        }
    }
}

/// The length of a gzip member header, when `head` holds all of it.
fn gzip_header_len(head: &[u8]) -> Option<usize> {
    if head.len() < 10 || head[..3] != [0x1f, 0x8b, 8] {
        return None;
    }
    let flags = head[3];
    let mut pos = 10;
    if flags & 4 != 0 {
        let len = u16::from_le_bytes([*head.get(pos)?, *head.get(pos + 1)?]) as usize;
        pos += 2 + len;
    }
    for flag in [8, 16] {
        if flags & flag != 0 {
            pos += memchr::memchr(0, head.get(pos..)?)? + 1;
        }
    }
    if flags & 2 != 0 {
        pos += 2;
    }
    (pos <= head.len()).then_some(pos)
}

/// Where inflation can restart: at a deflate block boundary.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Checkpoint {
    /// Text offset.
    out: u64,
    /// Offset of the first whole unread byte in the deflate stream.
    input: u64,
    /// Unread high bits of the byte before `input` (0-7).
    bits: u8,
    /// The text before `out`, at most 32 KiB.
    window: Vec<u8>,
}

/// The error marking a gzip file this reader cannot index.
#[derive(Debug)]
struct NotIndexable(&'static str);

impl std::fmt::Display for NotIndexable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}

impl std::error::Error for NotIndexable {}

fn not_indexable(why: &'static str) -> io::Error {
    io::Error::other(NotIndexable(why))
}

fn is_not_indexable(err: &io::Error) -> bool {
    err.get_ref()
        .is_some_and(|inner| inner.is::<NotIndexable>())
}

/// Inflates a single-member gzip file, recording checkpoints and hashing
/// the file bytes.
struct CheckpointReader {
    file: File,
    header_len: u64,
    inflater: RawInflater,
    input: Vec<u8>,
    in_pos: usize,
    in_len: usize,
    file_eof: bool,
    /// Deflate bytes consumed.
    consumed: u64,
    out: u64,
    history: Vec<u8>,
    span: u64,
    checkpoints: Vec<Checkpoint>,
    crc: u32,
    digest: blake3::Hasher,
    raw_read: Arc<AtomicUsize>,
    done: bool,
}

impl CheckpointReader {
    fn open(path: &Path, span: u64, raw_read: Arc<AtomicUsize>) -> io::Result<Self> {
        let mut reader = Self {
            file: File::open(path)?,
            header_len: 0,
            inflater: RawInflater::new()?,
            input: vec![0; INPUT_CHUNK_BYTES],
            in_pos: 0,
            in_len: 0,
            file_eof: false,
            consumed: 0,
            out: 0,
            history: Vec::with_capacity(2 * WINDOW_BYTES),
            span,
            checkpoints: Vec::new(),
            crc: 0,
            digest: blake3::Hasher::new(),
            raw_read,
            done: false,
        };
        while reader.in_len < reader.input.len() && !reader.file_eof {
            reader.fill()?;
        }
        let header =
            gzip_header_len(&reader.input[..reader.in_len]).ok_or(not_indexable("gzip header"))?;
        reader.header_len = header as u64;
        reader.in_pos = header;
        reader.checkpoints.push(Checkpoint {
            out: 0,
            input: 0,
            bits: 0,
            window: Vec::new(),
        });
        Ok(reader)
    }

    /// Append file bytes to the input buffer, compacting it first.
    fn fill(&mut self) -> io::Result<()> {
        if self.in_pos > 0 {
            self.input.copy_within(self.in_pos..self.in_len, 0);
            self.in_len -= self.in_pos;
            self.in_pos = 0;
        }
        let n = loop {
            match self.file.read(&mut self.input[self.in_len..]) {
                Ok(n) => break n,
                Err(err) if err.kind() == io::ErrorKind::Interrupted => {}
                Err(err) => return Err(err),
            }
        };
        self.digest
            .update(&self.input[self.in_len..self.in_len + n]);
        self.raw_read.fetch_add(n, Relaxed);
        self.in_len += n;
        self.file_eof = n == 0;
        Ok(())
    }

    fn remember(&mut self, text: &[u8]) {
        if text.len() >= WINDOW_BYTES {
            self.history.clear();
            self.history
                .extend_from_slice(&text[text.len() - WINDOW_BYTES..]);
        } else {
            self.history.extend_from_slice(text);
            let excess = self.history.len().saturating_sub(WINDOW_BYTES);
            self.history.drain(..excess);
        }
    }

    /// Check the trailer, and refuse a second member.
    fn finish_member(&mut self) -> io::Result<()> {
        while self.in_len - self.in_pos < 8 && !self.file_eof {
            self.fill()?;
        }
        let trailer = self
            .input
            .get(self.in_pos..self.in_pos + 8)
            .ok_or_else(|| io::Error::new(io::ErrorKind::UnexpectedEof, "gzip trailer"))?;
        let crc = u32::from_le_bytes(trailer[..4].try_into().unwrap());
        let size = u32::from_le_bytes(trailer[4..].try_into().unwrap());
        if crc != self.crc || size != self.out as u32 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "gzip trailer does not match the data",
            ));
        }
        self.in_pos += 8;
        let mut more = false;
        loop {
            more |= self.input[self.in_pos..self.in_len].iter().any(|&b| b != 0);
            self.in_pos = self.in_len;
            if self.file_eof {
                break;
            }
            self.fill()?;
        }
        if more {
            return Err(not_indexable("multi-member gzip"));
        }
        Ok(())
    }

    /// The file's digest, once the member is read.
    fn file_digest(&self) -> String {
        crate::input::format_digest(self.digest.finalize())
    }
}

impl Read for CheckpointReader {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.done || buf.is_empty() {
            return Ok(0);
        }
        let mut stalls = 0;
        loop {
            if self.in_pos == self.in_len && !self.file_eof {
                self.fill()?;
            }
            let (consumed, produced, code) = self.inflater.inflate(
                &self.input[self.in_pos..self.in_len],
                buf,
                InflateFlush::Block,
            );
            self.in_pos += consumed;
            self.consumed += consumed as u64;
            let text = &buf[..produced];
            self.crc = zlib_rs::crc32::crc32(self.crc, text);
            self.out += produced as u64;
            let text = &buf[..produced];
            self.remember(text);
            match code {
                ReturnCode::StreamEnd => {
                    self.done = true;
                    self.finish_member()?;
                    return Ok(produced);
                }
                ReturnCode::Ok | ReturnCode::BufError => {}
                code => return Err(zlib_error("inflate", code)),
            }
            let data_type = self.inflater.data_type();
            let last = self.checkpoints.last().map_or(0, |c| c.out);
            if data_type & 128 != 0 && data_type & 64 == 0 && self.out >= last + self.span {
                let unread_bits = (data_type & 63) as u64;
                let position = self.consumed * 8 - unread_bits;
                let input = position.div_ceil(8);
                self.checkpoints.push(Checkpoint {
                    out: self.out,
                    input,
                    bits: (input * 8 - position) as u8,
                    window: self.history.clone(),
                });
            }
            if produced > 0 {
                return Ok(produced);
            }
            if consumed == 0 {
                if self.file_eof && self.in_pos == self.in_len {
                    return Err(io::Error::new(
                        io::ErrorKind::UnexpectedEof,
                        "gzip stream ends early",
                    ));
                }
                stalls += 1;
                if stalls > 2 {
                    return Err(zlib_error("inflate made no progress", code));
                }
            }
        }
    }
}

/// Reads text ranges of an indexed gzip file, restarting at checkpoints.
struct GzRanges<'i> {
    file: File,
    header_len: u64,
    checkpoints: &'i [Checkpoint],
    inflater: Option<RawInflater>,
    input: Vec<u8>,
    in_pos: usize,
    in_len: usize,
    /// Text offset of the next byte the inflater produces.
    out: u64,
    scratch: Vec<u8>,
}

impl<'i> GzRanges<'i> {
    fn new(path: &Path, header_len: u64, checkpoints: &'i [Checkpoint]) -> io::Result<Self> {
        Ok(Self {
            file: File::open(path)?,
            header_len,
            checkpoints,
            inflater: None,
            input: vec![0; INPUT_CHUNK_BYTES],
            in_pos: 0,
            in_len: 0,
            out: 0,
            scratch: vec![0; INPUT_CHUNK_BYTES],
        })
    }

    fn restart(&mut self, at: usize) -> io::Result<()> {
        let checkpoint = &self.checkpoints[at];
        let mut inflater = RawInflater::new()?;
        let position = self.header_len + checkpoint.input;
        if checkpoint.bits > 0 {
            self.file.seek(SeekFrom::Start(position - 1))?;
            let mut byte = [0u8; 1];
            self.file.read_exact(&mut byte)?;
            inflater.prime(checkpoint.bits, byte[0] >> (8 - checkpoint.bits))?;
        } else {
            self.file.seek(SeekFrom::Start(position))?;
        }
        if !checkpoint.window.is_empty() {
            inflater.set_dictionary(&checkpoint.window)?;
        }
        self.inflater = Some(inflater);
        self.in_pos = 0;
        self.in_len = 0;
        self.out = checkpoint.out;
        Ok(())
    }

    /// Fill `out` with the next text bytes.
    fn produce(inner: &mut Self, out: &mut [u8]) -> io::Result<()> {
        let mut filled = 0;
        while filled < out.len() {
            if inner.in_pos == inner.in_len {
                inner.in_pos = 0;
                inner.in_len = inner.file.read(&mut inner.input)?;
                if inner.in_len == 0 {
                    return Err(io::Error::new(
                        io::ErrorKind::UnexpectedEof,
                        "indexed gzip ends early",
                    ));
                }
            }
            let inflater = inner.inflater.as_mut().expect("restarted");
            let (consumed, produced, code) = inflater.inflate(
                &inner.input[inner.in_pos..inner.in_len],
                &mut out[filled..],
                InflateFlush::NoFlush,
            );
            inner.in_pos += consumed;
            filled += produced;
            inner.out += produced as u64;
            match code {
                ReturnCode::Ok | ReturnCode::BufError => {}
                ReturnCode::StreamEnd if filled == out.len() => {}
                code => return Err(zlib_error("indexed inflate", code)),
            }
        }
        Ok(())
    }

    /// Append text `start..end` to `dst`.
    fn read_range(&mut self, start: u64, end: u64, dst: &mut Vec<u8>) -> io::Result<()> {
        let at = self.checkpoints.partition_point(|c| c.out <= start) - 1;
        let resume =
            self.inflater.is_some() && self.out <= start && self.out >= self.checkpoints[at].out;
        if !resume {
            self.restart(at)?;
        }
        let mut scratch = std::mem::take(&mut self.scratch);
        while self.out < start {
            let want = ((start - self.out) as usize).min(scratch.len());
            Self::produce(self, &mut scratch[..want])?;
        }
        self.scratch = scratch;
        let begin = dst.len();
        dst.resize(begin + (end - start) as usize, 0);
        Self::produce(self, &mut dst[begin..])
    }
}

/// A file's identity without reading it.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct Stamp {
    dev: u64,
    ino: u64,
    len: u64,
    mtime_ns: i128,
}

impl Stamp {
    fn of(meta: &std::fs::Metadata) -> Self {
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            Self {
                dev: meta.dev(),
                ino: meta.ino(),
                len: meta.len(),
                mtime_ns: i128::from(meta.mtime()) * 1_000_000_000 + i128::from(meta.mtime_nsec()),
            }
        }
        #[cfg(not(unix))]
        {
            let mtime_ns = meta
                .modified()
                .ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map_or(0, |d| d.as_nanos() as i128);
            Self {
                dev: 0,
                ino: 0,
                len: meta.len(),
                mtime_ns,
            }
        }
    }
}

/// A run of the source: library-level text kept verbatim, or one cell group.
#[derive(Clone, Debug, PartialEq, Eq)]
enum Segment {
    Text(Vec<u8>),
    Cell {
        name: String,
        start: u64,
        end: u64,
        newlines: u64,
    },
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct RangeIndex {
    stamp: Stamp,
    digest: String,
    /// The gzip header length, for gzip input.
    gzip_header: Option<u64>,
    text_len: u64,
    source_hash: u64,
    segments: Vec<Segment>,
    checkpoints: Vec<Checkpoint>,
}

struct Out(Vec<u8>);

impl Out {
    fn u64(&mut self, v: u64) {
        self.0.extend_from_slice(&v.to_le_bytes());
    }
    fn bytes(&mut self, v: &[u8]) {
        self.u64(v.len() as u64);
        self.0.extend_from_slice(v);
    }
}

struct In<'a>(&'a [u8]);

impl In<'_> {
    fn take(&mut self, n: usize) -> Option<&[u8]> {
        if n > self.0.len() {
            return None;
        }
        let (head, rest) = self.0.split_at(n);
        self.0 = rest;
        Some(head)
    }
    fn u64(&mut self) -> Option<u64> {
        Some(u64::from_le_bytes(self.take(8)?.try_into().ok()?))
    }
    fn bytes(&mut self) -> Option<Vec<u8>> {
        let n = usize::try_from(self.u64()?).ok()?;
        Some(self.take(n)?.to_vec())
    }
}

impl RangeIndex {
    fn encode(&self) -> io::Result<Vec<u8>> {
        let mut out = Out(Vec::new());
        out.u64(self.stamp.dev);
        out.u64(self.stamp.ino);
        out.u64(self.stamp.len);
        out.0.extend_from_slice(&self.stamp.mtime_ns.to_le_bytes());
        out.bytes(self.digest.as_bytes());
        out.u64(self.gzip_header.unwrap_or(u64::MAX));
        out.u64(self.text_len);
        out.u64(self.source_hash);
        out.u64(self.segments.len() as u64);
        for segment in &self.segments {
            match segment {
                Segment::Text(text) => {
                    out.0.push(0);
                    out.bytes(text);
                }
                Segment::Cell {
                    name,
                    start,
                    end,
                    newlines,
                } => {
                    out.0.push(1);
                    out.bytes(name.as_bytes());
                    out.u64(*start);
                    out.u64(*end);
                    out.u64(*newlines);
                }
            }
        }
        out.u64(self.checkpoints.len() as u64);
        for checkpoint in &self.checkpoints {
            out.u64(checkpoint.out);
            out.u64(checkpoint.input);
            out.0.push(checkpoint.bits);
            out.bytes(&checkpoint.window);
        }
        let mut file = MAGIC.to_vec();
        let mut encoder = flate2::write::ZlibEncoder::new(&mut file, flate2::Compression::fast());
        encoder.write_all(&out.0)?;
        encoder.finish()?;
        Ok(file)
    }

    fn decode(file: &[u8]) -> Option<Self> {
        let body = file.strip_prefix(MAGIC.as_slice())?;
        let mut raw = Vec::new();
        flate2::read::ZlibDecoder::new(body)
            .read_to_end(&mut raw)
            .ok()?;
        let mut r = In(&raw);
        let stamp = Stamp {
            dev: r.u64()?,
            ino: r.u64()?,
            len: r.u64()?,
            mtime_ns: i128::from_le_bytes(r.take(16)?.try_into().ok()?),
        };
        let digest = String::from_utf8(r.bytes()?).ok()?;
        let gzip_header = Some(r.u64()?).filter(|&h| h != u64::MAX);
        let text_len = r.u64()?;
        let source_hash = r.u64()?;
        let count = r.u64()?;
        let mut segments = Vec::new();
        for _ in 0..count {
            segments.push(match r.take(1)?[0] {
                0 => Segment::Text(r.bytes()?),
                1 => Segment::Cell {
                    name: String::from_utf8(r.bytes()?).ok()?,
                    start: r.u64()?,
                    end: r.u64()?,
                    newlines: r.u64()?,
                },
                _ => return None,
            });
        }
        let count = r.u64()?;
        let mut checkpoints = Vec::new();
        for _ in 0..count {
            checkpoints.push(Checkpoint {
                out: r.u64()?,
                input: r.u64()?,
                bits: r.take(1)?[0],
                window: r.bytes()?,
            });
        }
        let index = Self {
            stamp,
            digest,
            gzip_header,
            text_len,
            source_hash,
            segments,
            checkpoints,
        };
        (r.0.is_empty() && index.is_consistent()).then_some(index)
    }

    /// Segments tile the text, and gzip checkpoints start at 0 in order.
    fn is_consistent(&self) -> bool {
        let mut src = 0u64;
        for segment in &self.segments {
            match segment {
                Segment::Text(text) => src += text.len() as u64,
                Segment::Cell { start, end, .. } => {
                    if *start != src || end < start {
                        return false;
                    }
                    src = *end;
                }
            }
        }
        let checkpoints_ok = self.gzip_header.is_none()
            || (self.checkpoints.first().is_some_and(|c| c.out == 0)
                && self.checkpoints.windows(2).all(|w| w[0].out < w[1].out)
                && self.checkpoints.iter().all(|c| c.bits < 8));
        src == self.text_len && checkpoints_ok
    }

    /// Library-level text and cell records -> segments, when they tile the
    /// source exactly.
    fn segments(kept: &[u8], cells: &[CellRecord], text_len: u64) -> Option<Vec<Segment>> {
        let mut segments = Vec::with_capacity(2 * cells.len() + 1);
        let (mut pos, mut src) = (0usize, 0u64);
        for cell in cells {
            let text = kept.get(pos..cell.kept_start)?;
            if !text.is_empty() {
                segments.push(Segment::Text(text.to_vec()));
                src += text.len() as u64;
            }
            if cell.src_start != src {
                return None;
            }
            segments.push(Segment::Cell {
                name: cell.name.clone(),
                start: cell.src_start,
                end: cell.src_end,
                newlines: cell.newlines,
            });
            src = cell.src_end;
            pos = cell.kept_end;
        }
        let tail = kept.get(pos..)?;
        if !tail.is_empty() {
            segments.push(Segment::Text(tail.to_vec()));
            src += tail.len() as u64;
        }
        (src == text_len).then_some(segments)
    }
}

/// The index file for `path` in `index_dir`.
fn index_path(index_dir: &Path, path: &Path) -> PathBuf {
    let canonical = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
    let key = blake3::hash(canonical.as_os_str().as_encoded_bytes());
    index_dir.join(format!("{}.ltidx", &key.to_hex()[..32]))
}

fn store(index_file: &Path, index: &RangeIndex) -> io::Result<()> {
    let dir = index_file.parent().unwrap_or(Path::new("."));
    std::fs::create_dir_all(dir)?;
    let tmp = index_file.with_extension(format!("ltidx.{}.tmp", std::process::id()));
    std::fs::write(&tmp, index.encode()?)?;
    std::fs::rename(&tmp, index_file).inspect_err(|_| {
        let _ = std::fs::remove_file(&tmp);
    })
}

fn file_digest(path: &Path) -> io::Result<String> {
    let mut hasher = blake3::Hasher::new();
    let mut file = File::open(path)?;
    let mut buf = vec![0u8; 4 * 1024 * 1024];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        if crate::threads::budget() > 1 {
            hasher.update_rayon(&buf[..n]);
        } else {
            hasher.update(&buf[..n]);
        }
    }
    Ok(crate::input::format_digest(hasher.finalize()))
}

/// The stored index for `path`, when it still describes the file.
fn load(index_file: &Path, path: &Path, stamp: Stamp) -> Option<RangeIndex> {
    let mut index = RangeIndex::decode(&std::fs::read(index_file).ok()?)?;
    if index.stamp == stamp {
        return Some(index);
    }
    if index.stamp.len != stamp.len || file_digest(path).ok()? != index.digest {
        return None;
    }
    index.stamp = stamp;
    let _ = store(index_file, &index);
    Some(index)
}

/// How an indexed parse ran.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum IndexUse {
    /// Read the selected cells through a stored index.
    Hit,
    /// Streamed the file and stored a new index.
    Built,
}

/// A compacted text and its `(kept, source)` run starts.
type Compacted = (Vec<u8>, Vec<(usize, u64)>);

/// The compacted text a stored index gives for `filter`.
fn compact_from_index(
    path: &Path,
    index: &RangeIndex,
    filter: &CellFilter,
    progress: Option<&ParseProgress>,
) -> io::Result<Compacted> {
    let mut gzip = match index.gzip_header {
        Some(header) => Some(GzRanges::new(path, header, &index.checkpoints)?),
        None => None,
    };
    let mut plain = match index.gzip_header {
        Some(_) => None,
        None => Some(File::open(path)?),
    };
    let mut kept = Vec::new();
    let mut segments = Vec::with_capacity(index.segments.len());
    let mut src = 0u64;
    for segment in &index.segments {
        segments.push((kept.len(), src));
        match segment {
            Segment::Text(text) => {
                kept.extend_from_slice(text);
                src += text.len() as u64;
            }
            Segment::Cell {
                name,
                start,
                end,
                newlines,
            } => {
                if filter.matches(name) {
                    ParseProgress::check_io(progress)?;
                    if let Some(gzip) = gzip.as_mut() {
                        gzip.read_range(*start, *end, &mut kept)?;
                    } else if let Some(file) = plain.as_mut() {
                        file.seek(SeekFrom::Start(*start))?;
                        let begin = kept.len();
                        kept.resize(begin + (end - start) as usize, 0);
                        file.read_exact(&mut kept[begin..])?;
                    }
                } else {
                    kept.resize(kept.len() + *newlines as usize, b'\n');
                }
                src = *end;
            }
        }
    }
    Ok((kept, segments))
}

/// The document, compacted from a stored index.
fn parse_from_index(
    path: &Path,
    index: &RangeIndex,
    filter: &CellFilter,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
) -> Result<Document, ParseLoadError> {
    let (kept, segments) =
        compact_from_index(path, index, filter, progress).map_err(ParseLoadError::Io)?;
    streaming::finish(
        &kept,
        &segments,
        Some(filter),
        tables,
        progress,
        index.text_len as usize,
        index.source_hash,
        digest.then(|| index.digest.clone()),
    )
}

/// Stream `path` once, returning the selected document and a new index;
/// `Ok(None)` when the file cannot be indexed.
#[allow(clippy::too_many_arguments)]
fn build(
    path: &Path,
    gzip: bool,
    stamp: Stamp,
    text_bytes: Option<u64>,
    filter: &CellFilter,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
    span: u64,
) -> Result<Option<(Document, Option<RangeIndex>)>, ParseLoadError> {
    let raw_read = Arc::new(AtomicUsize::new(0));
    let window = streaming::window_len(text_bytes);
    let compactor = Compactor::recording(Some(filter));
    let streamed = if gzip {
        let mut reader = match CheckpointReader::open(path, span, Arc::clone(&raw_read)) {
            Ok(reader) => reader,
            Err(err) if is_not_indexable(&err) => return Ok(None),
            Err(err) => return Err(ParseLoadError::Io(err)),
        };
        let streamed =
            match streaming::stream(&mut reader, compactor, window, false, progress, &raw_read) {
                Err(ParseLoadError::Io(err)) if is_not_indexable(&err) => return Ok(None),
                other => other?,
            };
        (streamed, Some(reader))
    } else {
        let mut file = File::open(path).map_err(ParseLoadError::Io)?;
        let streamed = streaming::stream(&mut file, compactor, window, true, progress, &raw_read)?;
        (streamed, None)
    };
    let (streamed, reader) = streamed;
    let (file_digest, header, checkpoints) = match reader {
        Some(reader) => (
            reader.file_digest(),
            Some(reader.header_len),
            reader.checkpoints,
        ),
        None => (
            streamed.text_digest.clone().unwrap_or_default(),
            None,
            Vec::new(),
        ),
    };
    let (source_len, source_hash) = (streamed.source_len, streamed.source_hash);
    let (kept, map, cells) = streamed.compactor.into_parts();
    let index = RangeIndex::segments(&kept, &cells, source_len as u64).map(|segments| RangeIndex {
        stamp,
        digest: file_digest.clone(),
        gzip_header: header,
        text_len: source_len as u64,
        source_hash,
        segments,
        checkpoints,
    });
    drop(cells);
    let document = streaming::finish(
        &kept,
        &map,
        Some(filter),
        tables,
        progress,
        source_len,
        source_hash,
        digest.then_some(file_digest),
    )?;
    Ok(Some((document, index)))
}

/// Parse the cells `filter` selects through the index for `path` in
/// `index_dir`, building it on a miss. `Ok(None)` when `path` cannot be
/// indexed (BGZF, multi-member gzip, a custom opener); the caller parses it
/// another way.
pub(super) fn parse_indexed(
    path: &Path,
    filter: &CellFilter,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
    index_dir: &Path,
) -> Result<Option<(Document, IndexUse)>, ParseLoadError> {
    parse_indexed_with_span(
        path,
        filter,
        tables,
        progress,
        digest,
        index_dir,
        CHECKPOINT_SPAN_BYTES,
    )
}

#[allow(clippy::too_many_arguments)]
fn parse_indexed_with_span(
    path: &Path,
    filter: &CellFilter,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
    index_dir: &Path,
    span: u64,
) -> Result<Option<(Document, IndexUse)>, ParseLoadError> {
    let Ok(info) = super::input_info(path) else {
        return Ok(None);
    };
    let gzip = match info.format {
        InputFormat::Plain => false,
        InputFormat::Gzip => true,
        InputFormat::Bgzf | InputFormat::Custom => return Ok(None),
    };
    let stamp = Stamp::of(&std::fs::metadata(path).map_err(ParseLoadError::Io)?);
    let index_file = index_path(index_dir, path);
    if let Some(p) = progress {
        p.read_len.store(1, Relaxed);
        p.read.store(1, Relaxed);
        p.inflate_len.store((stamp.len as usize).max(1), Relaxed);
    }
    if let Some(index) = load(&index_file, path, stamp) {
        if let Some(p) = progress {
            p.inflated.store((stamp.len as usize).max(1), Relaxed);
        }
        let document = parse_from_index(path, &index, filter, tables, progress, digest)?;
        return Ok(Some((document, IndexUse::Hit)));
    }
    let Some((document, index)) = build(
        path,
        gzip,
        stamp,
        info.text_bytes,
        filter,
        tables,
        progress,
        digest,
        span,
    )?
    else {
        return Ok(None);
    };
    if let Some(index) = index {
        // An index that cannot be written only costs the next parse time.
        let _ = store(&index_file, &index);
    }
    Ok(Some((document, IndexUse::Built)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;
    use std::sync::atomic::AtomicU64;

    /// A fresh directory under the system temp dir, removed on drop.
    struct TempDir(PathBuf);

    impl TempDir {
        fn path(&self) -> &Path {
            &self.0
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn tempdir() -> TempDir {
        static COUNTER: AtomicU64 = AtomicU64::new(0);
        let dir = std::env::temp_dir().join(format!(
            "range_index_test_{}_{}",
            std::process::id(),
            COUNTER.fetch_add(1, Relaxed)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        TempDir(dir)
    }

    fn text(len: usize) -> Vec<u8> {
        // Compressible but not trivially: words from a small LCG.
        let mut state = 0x2545_f491_u64;
        let mut out = Vec::with_capacity(len + 16);
        while out.len() < len {
            state = state
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(1);
            out.extend_from_slice(format!("w{} ", (state >> 33) % 5000).as_bytes());
        }
        out.truncate(len);
        out
    }

    fn gzip(data: &[u8], level: u32) -> Vec<u8> {
        let mut encoder =
            flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::new(level));
        encoder.write_all(data).unwrap();
        encoder.finish().unwrap()
    }

    #[test]
    fn checkpoints_restart_inflation_anywhere() {
        let dir = tempdir();
        let data = text(3_000_000);
        for level in [1, 6, 9] {
            let path = dir.path().join(format!("t{level}.gz"));
            std::fs::write(&path, gzip(&data, level)).unwrap();
            let mut reader =
                CheckpointReader::open(&path, 64 * 1024, Arc::new(AtomicUsize::new(0))).unwrap();
            let mut inflated = Vec::new();
            reader.read_to_end(&mut inflated).unwrap();
            assert_eq!(inflated, data);
            // zlib-rs level 1 (deflate_quick) writes one block: checkpoints
            // can only be as fine as the encoder's blocks.
            if level > 1 {
                assert!(reader.checkpoints.len() > 10, "level {level}");
                assert!(reader.checkpoints.iter().any(|c| c.bits > 0));
            }
            let checkpoints = reader.checkpoints.clone();
            let mut ranges = GzRanges::new(&path, reader.header_len, &checkpoints).unwrap();
            let picks = [
                (0, 10),
                (5, 70_000),
                (1_000_000, 1_000_001),
                (999_000, 1_200_000),
                (2_999_990, 3_000_000),
                (100, 200),
                (2_000_000, 2_500_000),
            ];
            for (start, end) in picks {
                let mut out = Vec::new();
                ranges.read_range(start, end, &mut out).unwrap();
                assert_eq!(
                    out,
                    data[start as usize..end as usize],
                    "level {level} {start}..{end}"
                );
            }
            assert_eq!(
                reader.file_digest(),
                crate::input::format_digest(blake3::hash(&std::fs::read(&path).unwrap()))
            );
        }
    }

    #[test]
    fn a_second_gzip_member_is_not_indexable() {
        let dir = tempdir();
        let path = dir.path().join("two.gz");
        let mut bytes = gzip(b"library (a) {\n", 6);
        bytes.extend(gzip(b"}\n", 6));
        std::fs::write(&path, bytes).unwrap();
        let mut reader =
            CheckpointReader::open(&path, CHECKPOINT_SPAN_BYTES, Arc::new(AtomicUsize::new(0)))
                .unwrap();
        let err = reader.read_to_end(&mut Vec::new()).unwrap_err();
        assert!(is_not_indexable(&err), "{err}");
    }

    #[test]
    fn gzip_headers_with_optional_fields_are_measured() {
        let mut head = vec![0x1f, 0x8b, 8, 4 | 8 | 16 | 2, 0, 0, 0, 0, 0, 3];
        head.extend([3, 0, b'a', b'b', b'c']);
        head.extend(b"name\0comment\0");
        head.extend([0, 0]);
        assert_eq!(gzip_header_len(&head), Some(head.len()));
        assert_eq!(gzip_header_len(&head[..head.len() - 1]), None);
        assert_eq!(gzip_header_len(b"plain text here"), None);
    }

    const LIB: &str = "library (l) {\n  time_unit : \"1ns\";\n  cell (A) {\n    area : 1;\n  }\n  cell (B) { area : 2; }\n  lu_table_template (t) { variable_1 : x; }\n  cell (C) {\n area : 3;\n }\n}\n";

    fn names(names: &[&str]) -> CellFilter {
        CellFilter::Names(names.iter().map(|n| n.to_string()).collect::<HashSet<_>>())
    }

    fn big_library(cells: usize) -> String {
        let mut text = String::from("library (big) {\n  time_unit : \"1ns\";\n");
        for i in 0..cells {
            text.push_str(&format!(
                "  cell (C{i:05}) {{\n    area : {i};\n    pin (Z) {{ function : \"A{i}\"; }}\n  }}\n"
            ));
            if i == cells / 2 {
                text.push_str("  lu_table_template (late) { variable_1 : x; }\n");
            }
        }
        text.push_str("}\n");
        text
    }

    fn parse_whole(path: &Path, filter: &CellFilter) -> Document {
        super::super::parse_file_document_for_binding(
            path.to_str().unwrap(),
            Some(filter),
            false,
            None,
        )
        .unwrap()
    }

    fn same(a: &Document, b: &Document) {
        let (mut a, mut b) = (a.clone(), b.clone());
        a.source_path = None;
        b.source_path = None;
        // Whole-buffer parses of small files fill the writer fingerprint lazily.
        if b.source_hash.is_none() {
            a.source_hash = None;
        }
        assert!(a.digest.is_some());
        assert_eq!(format!("{a:?}"), format!("{b:?}"));
    }

    #[test]
    fn index_misses_build_then_hit_with_identical_documents() {
        let dir = tempdir();
        let index_dir = dir.path().join("idx");
        let big = big_library(20_000);
        for (name, bytes) in [
            ("small.lib", LIB.as_bytes().to_vec()),
            ("small.lib.gz", gzip(LIB.as_bytes(), 6)),
            ("big.lib", big.as_bytes().to_vec()),
            ("big.lib.gz", gzip(big.as_bytes(), 6)),
        ] {
            let path = dir.path().join(name);
            std::fs::write(&path, bytes).unwrap();
            let selections = [
                names(&["B"]),
                names(&["A", "C"]),
                names(&["C00001", "C10000", "C19999"]),
                names(&["C12345"]),
                names(&[]),
            ];
            for (i, filter) in selections.iter().enumerate() {
                let (document, used) = parse_indexed_with_span(
                    &path,
                    filter,
                    TableLoading::raw(),
                    None,
                    true,
                    &index_dir,
                    64 * 1024,
                )
                .unwrap()
                .unwrap();
                let want = if i == 0 {
                    IndexUse::Built
                } else {
                    IndexUse::Hit
                };
                assert_eq!(used, want, "{name} selection {i}");
                same(&document, &parse_whole(&path, filter));
            }
        }
    }

    #[test]
    fn a_changed_file_rebuilds_and_a_touched_one_keeps_its_index() {
        let dir = tempdir();
        let index_dir = dir.path().join("idx");
        let path = dir.path().join("lib.lib.gz");
        std::fs::write(&path, gzip(LIB.as_bytes(), 6)).unwrap();
        let run = |filter: &CellFilter| {
            parse_indexed(&path, filter, TableLoading::raw(), None, true, &index_dir)
                .unwrap()
                .unwrap()
        };
        assert_eq!(run(&names(&["A"])).1, IndexUse::Built);
        // Same bytes, new inode and mtime: the digest keeps the index.
        let bytes = std::fs::read(&path).unwrap();
        std::fs::remove_file(&path).unwrap();
        std::fs::write(&path, &bytes).unwrap();
        assert_eq!(run(&names(&["A"])).1, IndexUse::Hit);
        // Different content of the same length or not: rebuilt.
        let changed = LIB.replace("area : 2;", "area : 7;");
        std::fs::write(&path, gzip(changed.as_bytes(), 6)).unwrap();
        let (document, used) = run(&names(&["B"]));
        assert_eq!(used, IndexUse::Built);
        same(&document, &parse_whole(&path, &names(&["B"])));
        assert_eq!(run(&names(&["B"])).1, IndexUse::Hit);
    }

    #[test]
    fn corrupt_index_files_are_rebuilt() {
        let dir = tempdir();
        let index_dir = dir.path().join("idx");
        let path = dir.path().join("lib.lib");
        std::fs::write(&path, LIB).unwrap();
        let filter = names(&["C"]);
        parse_indexed(&path, &filter, TableLoading::raw(), None, true, &index_dir).unwrap();
        let index_file = index_path(&index_dir, &path);
        let mut bytes = std::fs::read(&index_file).unwrap();
        let last = bytes.len() - 1;
        bytes[last] ^= 0xff;
        std::fs::write(&index_file, bytes).unwrap();
        let (document, used) =
            parse_indexed(&path, &filter, TableLoading::raw(), None, true, &index_dir)
                .unwrap()
                .unwrap();
        assert_eq!(used, IndexUse::Built);
        same(&document, &parse_whole(&path, &filter));
    }

    #[test]
    fn index_round_trips() {
        let index = RangeIndex {
            stamp: Stamp {
                dev: 1,
                ino: 2,
                len: 30,
                mtime_ns: -5,
            },
            digest: "blake3:00".into(),
            gzip_header: Some(10),
            text_len: 30,
            source_hash: 99,
            segments: vec![
                Segment::Text(b"library (x) {\n".to_vec()),
                Segment::Cell {
                    name: "A".into(),
                    start: 14,
                    end: 28,
                    newlines: 1,
                },
                Segment::Text(b"}\n".to_vec()),
            ],
            checkpoints: vec![Checkpoint {
                out: 0,
                input: 0,
                bits: 0,
                window: vec![],
            }],
        };
        assert_eq!(RangeIndex::decode(&index.encode().unwrap()), Some(index));
    }
}
