//! High-throughput gzip decompression and overlapped producer-consumer Liberty parsing.
//!
//! Large foundry Liberty libraries are almost always distributed as `.lib.gz`.
//! This module optimizes all three layers of `.lib.gz` ingestion:
//!
//! 1. **Direct in-memory `zlib-rs` inflation with ISIZE preallocation**: avoids
//!    `BufReader`/`Cursor`/`Chain` wrappers and repeated 64 MB -> 128 MB ->
//!    256 MB buffer reallocations by reading the RFC 1952 `ISIZE` trailer
//!    (clamped to a zip-bomb-safe ceiling).
//! 2. **Parallel BGZF decompression**: when a `.lib.gz` uses RFC 1952 BGZF
//!    framing (`FEXTRA` subfield `BC`), all 64 KiB blocks are verified and
//!    decompressed in parallel across the shared Rayon thread pool, reusing one
//!    `Decompress::new(false)` state per worker thread.
//! 3. **Overlapped producer-consumer single-buffer gunzip -> parallel parse**:
//!    for standard single-member `.lib.gz` files with `threads::budget() > 1`,
//!    the calling thread runs pure raw-DEFLATE `zlib-rs` inflation directly
//!    into one ISIZE-sized uninitialized buffer in 1 MiB strides (zero copies,
//!    zero scanning/hashing/CRC overhead on the inflate critical path),
//!    publishing progress via an `AtomicUsize` (`Release`/`Acquire`). Concurrently,
//!    Rayon workers scan completed `cell (...) { ... }` spans with AVX2 +
//!    PCLMULQDQ, parse cells in parallel, compute `fast_source_hash` chunks,
//!    and compute per-chunk CRC32 combined via GF(2) `crc32_combine` to verify
//!    the RFC 1952 trailer — achieving total parse time at the raw single-stream
//!    DEFLATE hardware speed limit.

use std::io;
use std::mem::MaybeUninit;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use flate2::{Crc, Decompress, FlushDecompress, Status};
use rayon::prelude::*;

use super::simd_scan::{
    HASH_CHUNK_BYTES, hash_chunk_4lane, is_fast_ident_byte, scan_simple_token_fast,
    skip_braces_fast, skip_braces_with_progress,
};
use super::{
    CellData, CellFilter, DeferredCell, Document, FNV_OFFSET, FNV_PRIME, ParseError,
    ParseLoadError, ParseProgress, Parser, ProgressCursor, TableLoading, TemplateIndex,
    UnitContext, apply_units, is_symbol, parse_deferred_cell, resolve_bus_types,
    resolve_bus_types_in, resolve_table_templates_indexed, skip_ws_and_comments_slice,
};

/// Minimum compressed `.lib.gz` size before engaging the overlapped pipeline.
const PIPELINE_MIN_COMPRESSED_BYTES: usize = 128 * 1024;
/// Stride at which the inflate producer publishes newly decompressed bytes.
const PRODUCER_STRIDE_BYTES: usize = 1024 * 1024;
/// Largest DEFLATE expansion ratio (RFC 1951 maximum is about 1032:1): an
/// `ISIZE` reading beyond it is corrupt, never trusted for preallocation.
const MAX_DEFLATE_RATIO: usize = 1032;
/// Liberty text compresses far below this ratio; within it, `ISIZE` (the
/// size mod 2^32) is unambiguous only while a second 2^32 wrap would exceed it.
const PLAUSIBLE_LIBERTY_RATIO: usize = 64;
/// Output inflated from the stream's start to estimate its compression ratio
/// when `ISIZE` is ambiguous (text of 4 GiB or more is possible).
const RATIO_SAMPLE_BYTES: usize = 8 * 1024 * 1024;

// ---------------------------------------------------------------------------
// 1. GF(2) CRC32 combine (RFC 1952 / IEEE 802.3 polynomial 0xedb8_8320)
// ---------------------------------------------------------------------------

fn gf2_matrix_times(mat: &[u32; 32], mut vec: u32) -> u32 {
    let mut sum = 0u32;
    let mut idx = 0usize;
    while vec != 0 {
        if (vec & 1) != 0 {
            sum ^= mat[idx];
        }
        vec >>= 1;
        idx += 1;
    }
    sum
}

fn gf2_matrix_square(square: &mut [u32; 32], mat: &[u32; 32]) {
    for n in 0..32 {
        square[n] = gf2_matrix_times(mat, mat[n]);
    }
}

/// Combine two IEEE CRC-32 checksums `crc1` and `crc2` where `crc2` was
/// computed over `len2` bytes immediately following the bytes of `crc1`.
fn crc32_combine(mut crc1: u32, crc2: u32, mut len2: usize) -> u32 {
    if len2 == 0 {
        return crc1;
    }
    let mut odd = [0u32; 32];
    let mut even = [0u32; 32];
    odd[0] = 0xedb8_8320;
    let mut row = 1u32;
    for item in &mut odd[1..] {
        *item = row;
        row <<= 1;
    }
    gf2_matrix_square(&mut even, &odd);
    gf2_matrix_square(&mut odd, &even);

    loop {
        gf2_matrix_square(&mut even, &odd);
        if (len2 & 1) != 0 {
            crc1 = gf2_matrix_times(&even, crc1);
        }
        len2 >>= 1;
        if len2 == 0 {
            break;
        }
        gf2_matrix_square(&mut odd, &even);
        if (len2 & 1) != 0 {
            crc1 = gf2_matrix_times(&odd, crc1);
        }
        len2 >>= 1;
        if len2 == 0 {
            break;
        }
    }
    crc1 ^ crc2
}

/// Parse an RFC 1952 gzip header and return the byte offset where raw DEFLATE
/// payload starts. Returns `None` if invalid, has `FEXTRA` (e.g. BGZF), or
/// uses `FHCRC`.
fn parse_simple_gzip_header(data: &[u8]) -> Option<usize> {
    if data.len() < 18 || data[0] != 0x1f || data[1] != 0x8b || data[2] != 0x08 {
        return None;
    }
    let flg = data[3];
    // Reject reserved flags, FEXTRA (let BGZF path handle it), or FHCRC.
    if (flg & 0xe6) != 0 {
        return None;
    }
    let mut pos = 10usize;
    if (flg & 0x08) != 0 {
        // FNAME (NUL-terminated)
        let nul = memchr::memchr(0, &data[pos..])?;
        pos += nul + 1;
    }
    if (flg & 0x10) != 0 {
        // FCOMMENT (NUL-terminated)
        let nul = memchr::memchr(0, &data[pos..])?;
        pos += nul + 1;
    }
    if pos + 8 > data.len() {
        return None;
    }
    Some(pos)
}

/// Decompressed size of a single-member gzip stream, from its trailer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct GzipTextSize {
    /// Decompressed bytes.
    pub bytes: usize,
    /// `false` when `ISIZE` (the size mod 2^32) admitted several sizes and
    /// the choice came from the compression ratio of the stream's start.
    pub exact: bool,
}

/// The decompressed size of a single-member `.gz` held in memory.
///
/// `ISIZE` is the size mod 2^32, so text of 4 GiB or more wraps. When only
/// one `ISIZE + k * 2^32` fits a plausible Liberty ratio the answer is exact;
/// otherwise the start of the stream is inflated (up to 8 MiB of output) and
/// the candidate nearest that ratio wins. `None` for BGZF / `FEXTRA` /
/// `FHCRC` headers and for an `ISIZE` no DEFLATE stream could produce. A
/// multi-member stream's trailer covers only its last member: callers
/// verify the inflated length and fall back when it differs.
pub(crate) fn single_member_text_size(compressed: &[u8]) -> Option<GzipTextSize> {
    let n = compressed.len();
    if n < 18 {
        return None;
    }
    let trailer: [u8; 8] = compressed[n - 8..].try_into().ok()?;
    text_size_from_parts(&compressed[..n - 8], &trailer, n)
}

/// `single_member_text_size` from the stream's first bytes (`head`, at least
/// the header; more makes the ratio sample better), its 8-byte trailer and
/// its total length, so a file need not be read whole.
pub(crate) fn text_size_from_parts(
    head: &[u8],
    trailer: &[u8; 8],
    compressed_len: usize,
) -> Option<GzipTextSize> {
    if head.len() < 10 {
        return None;
    }
    // parse_simple_gzip_header wants 8 bytes past the header; when `head` is
    // little more than the header, a short copy with the trailer supplies them.
    let deflate_start = parse_simple_gzip_header(head).or_else(|| {
        (head.len() < 1 << 16).then(|| {
            let mut probe = head.to_vec();
            probe.extend_from_slice(trailer);
            parse_simple_gzip_header(&probe)
        })?
    })?;
    let deflate_len = compressed_len.checked_sub(8 + deflate_start)?;
    let isize = u32::from_le_bytes([trailer[4], trailer[5], trailer[6], trailer[7]]) as usize;
    let wrap = 1usize << 32;
    let hi = deflate_len.saturating_mul(MAX_DEFLATE_RATIO).max(64 * 1024);
    if isize > hi {
        return None;
    }
    let plausible = deflate_len
        .saturating_mul(PLAUSIBLE_LIBERTY_RATIO)
        .max(64 * 1024);
    if isize.saturating_add(wrap) > plausible {
        return Some(GzipTextSize {
            bytes: isize,
            exact: true,
        });
    }
    // Ambiguous: estimate the ratio from the stream's start.
    let payload = &head[deflate_start.min(head.len())..];
    let mut dec = Decompress::new(false);
    let mut scratch = vec![MaybeUninit::<u8>::uninit(); 1024 * 1024];
    while (dec.total_out() as usize) < RATIO_SAMPLE_BYTES {
        let consumed = dec.total_in() as usize;
        let before = dec.total_out();
        let status = dec
            .decompress_uninit(&payload[consumed..], &mut scratch, FlushDecompress::None)
            .ok()?;
        if status == Status::StreamEnd || dec.total_out() == before {
            break;
        }
    }
    let (inflated, consumed) = (dec.total_out() as usize, dec.total_in() as usize);
    if consumed == 0 || inflated == 0 {
        return None;
    }
    let ratio = inflated as f64 / consumed as f64;
    let bytes = nearest_wrapped_size(isize, deflate_len, ratio, wrap)?;
    (bytes <= hi).then_some(GzipTextSize {
        bytes,
        exact: false,
    })
}

/// The `isize + k * wrap` (k >= 0) nearest `deflate_len * ratio`.
fn nearest_wrapped_size(
    isize: usize,
    deflate_len: usize,
    ratio: f64,
    wrap: usize,
) -> Option<usize> {
    let estimate = deflate_len as f64 * ratio;
    let k = ((estimate - isize as f64) / wrap as f64).round().max(0.0) as usize;
    isize.checked_add(k.checked_mul(wrap)?)
}

/// Allocate `cap` bytes without aborting the process when the allocator
/// refuses (a multi-GB `ISIZE` on a small host): `None` lets callers fall back.
fn try_vec_with_capacity<T>(cap: usize) -> Option<Vec<T>> {
    let mut v = Vec::new();
    v.try_reserve_exact(cap).ok()?;
    Some(v)
}

// ---------------------------------------------------------------------------
// 2. Low-level `flate2::Decompress::new_gzip(15)` multi-member slice stream
// ---------------------------------------------------------------------------

struct GzSliceStream<'a> {
    data: &'a [u8],
    in_pos: usize,
    decompressor: Decompress,
    eof: bool,
}

impl<'a> GzSliceStream<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self {
            data,
            in_pos: 0,
            decompressor: Decompress::new_gzip(15),
            eof: data.is_empty(),
        }
    }

    #[inline]
    fn is_eof(&self) -> bool {
        self.eof
    }

    fn decompress_append(
        &mut self,
        out: &mut Vec<u8>,
        target_bytes: usize,
        progress: Option<&ParseProgress>,
    ) -> io::Result<usize> {
        if self.eof {
            return Ok(0);
        }
        let start_len = out.len();
        out.reserve(target_bytes);
        let goal_len = start_len + target_bytes;

        while out.len() < goal_len && !self.eof {
            ParseProgress::check_io(progress)?;
            if out.len() == out.capacity() {
                let extra = (goal_len - out.len()).max(64 * 1024);
                if let Some(p) = progress {
                    // Amortized growth may double the capacity.
                    p.check_memory_room(extra.max(out.capacity()))?;
                }
                out.reserve(extra);
            }
            let prev_in = self.decompressor.total_in();
            let prev_out = self.decompressor.total_out();
            let input = &self.data[self.in_pos..];
            let status = if progress.is_some() {
                let spare = out.spare_capacity_mut();
                let len = spare.len().min(PRODUCER_STRIDE_BYTES);
                self.decompressor
                    .decompress_uninit(input, &mut spare[..len], FlushDecompress::None)
            } else {
                self.decompressor
                    .decompress_vec(input, out, FlushDecompress::None)
            }
            .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
            let consumed = (self.decompressor.total_in() - prev_in) as usize;
            let produced = (self.decompressor.total_out() - prev_out) as usize;
            self.in_pos += consumed;
            if let Some(p) = progress {
                // SAFETY: decompress_uninit initialized exactly `produced` bytes.
                unsafe { out.set_len(out.len() + produced) };
                p.inflated.store(self.in_pos, Ordering::Relaxed);
            }

            match status {
                Status::Ok | Status::BufError => {
                    if consumed == 0 && produced == 0 {
                        if self.in_pos >= self.data.len() {
                            return Err(io::Error::new(
                                io::ErrorKind::UnexpectedEof,
                                "truncated gzip stream",
                            ));
                        }
                        out.reserve(64 * 1024);
                    }
                }
                Status::StreamEnd => {
                    if self.in_pos >= self.data.len() {
                        self.eof = true;
                    } else if self.data[self.in_pos..].starts_with(&[0x1f, 0x8b]) {
                        self.decompressor = Decompress::new_gzip(15);
                    } else {
                        self.eof = true;
                    }
                }
            }
        }
        Ok(out.len() - start_len)
    }
}

// ---------------------------------------------------------------------------
// 3. Parallel BGZF + fast ISIZE-preallocated whole-buffer gzip decompression
// ---------------------------------------------------------------------------

#[inline]
fn inflate_bgzf_block(
    dec: &mut Decompress,
    block: &[u8],
    xlen: usize,
    dst: &mut [u8],
) -> io::Result<()> {
    let payload_start = 12 + xlen;
    let trailer_start = block.len() - 8;
    if payload_start > trailer_start {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "corrupt BGZF block header",
        ));
    }
    let expected_crc = u32::from_le_bytes([
        block[trailer_start],
        block[trailer_start + 1],
        block[trailer_start + 2],
        block[trailer_start + 3],
    ]);
    dec.reset(false);
    let status = dec
        .decompress(
            &block[payload_start..trailer_start],
            dst,
            FlushDecompress::Finish,
        )
        .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
    if status != Status::StreamEnd || dec.total_out() as usize != dst.len() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "corrupt BGZF block",
        ));
    }
    let mut crc = Crc::new();
    crc.update(dst);
    if crc.sum() != expected_crc {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "BGZF CRC32 mismatch",
        ));
    }
    Ok(())
}

/// Attempt to parse RFC 1952 BGZF block framing (`FEXTRA` subfield `BC`) and
/// decompress all blocks (in parallel across Rayon workers when
/// `threads::budget() > 1`, or sequentially reusing one inflate state on 1T).
/// Returns `None` if `compressed` is not a multi-block BGZF stream.
fn try_decompress_bgzf(
    compressed: &[u8],
    progress: Option<&ParseProgress>,
) -> Option<io::Result<Vec<u8>>> {
    if compressed.len() < 28 {
        return None;
    }
    if compressed[0] != 0x1f
        || compressed[1] != 0x8b
        || compressed[2] != 0x08
        || (compressed[3] & 0x04) == 0
    {
        return None;
    }

    let mut blocks: Vec<(usize, usize, usize, usize)> = Vec::new();
    let mut pos = 0usize;
    let mut total_out = 0usize;

    while pos < compressed.len() {
        if let Err(err) = ParseProgress::check_io(progress) {
            return Some(Err(err));
        }
        if pos + 18 > compressed.len() {
            return None;
        }
        if compressed[pos] != 0x1f
            || compressed[1 + pos] != 0x8b
            || compressed[2 + pos] != 0x08
            || compressed[3 + pos] != 0x04
        {
            return None;
        }
        let xlen = u16::from_le_bytes([compressed[pos + 10], compressed[pos + 11]]) as usize;
        let extra_end = pos + 12 + xlen;
        if extra_end + 8 > compressed.len() {
            return None;
        }
        let mut sub = pos + 12;
        let mut bsize: Option<usize> = None;
        while sub + 4 <= extra_end {
            let si1 = compressed[sub];
            let si2 = compressed[sub + 1];
            let slen = u16::from_le_bytes([compressed[sub + 2], compressed[sub + 3]]) as usize;
            sub += 4;
            if sub + slen > extra_end {
                return None;
            }
            if si1 == b'B' && si2 == b'C' && slen == 2 {
                bsize = Some(u16::from_le_bytes([compressed[sub], compressed[sub + 1]]) as usize);
                break;
            }
            sub += slen;
        }
        let block_len = bsize?.checked_add(1)?;
        if block_len < 28 || pos + block_len > compressed.len() {
            return None;
        }
        let isize_off = pos + block_len - 4;
        let isize_val = u32::from_le_bytes([
            compressed[isize_off],
            compressed[isize_off + 1],
            compressed[isize_off + 2],
            compressed[isize_off + 3],
        ]) as usize;
        if isize_val > 65_536 {
            return None;
        }
        blocks.push((pos, block_len, xlen, isize_val));
        total_out = total_out.checked_add(isize_val)?;
        pos += block_len;
    }

    if blocks.len() < 2 {
        return None;
    }

    if let Some(p) = progress
        && let Err(err) = p.check_memory_room(total_out)
    {
        return Some(Err(err));
    }
    let mut out = vec![0u8; total_out];
    let mut tasks: Vec<(usize, usize, usize, &mut [u8])> = Vec::with_capacity(blocks.len());
    let mut rem = out.as_mut_slice();
    for &(in_start, in_len, xlen, out_len) in &blocks {
        let (head, tail) = rem.split_at_mut(out_len);
        tasks.push((in_start, in_len, xlen, head));
        rem = tail;
    }

    let inflate = |dec: &mut Decompress, (in_start, in_len, xlen, dst): (_, _, _, &mut [u8])| {
        ParseProgress::check_io(progress)?;
        inflate_bgzf_block(dec, &compressed[in_start..in_start + in_len], xlen, dst)?;
        if let Some(p) = progress {
            p.inflated.fetch_add(in_len, Ordering::Relaxed);
        }
        Ok(())
    };
    let res: io::Result<()> = if crate::threads::budget() > 1 {
        crate::threads::install(|| {
            tasks
                .into_par_iter()
                .try_for_each_init(|| Decompress::new(false), inflate)
        })
    } else {
        let mut dec = Decompress::new(false);
        tasks
            .into_iter()
            .try_for_each(|task| inflate(&mut dec, task))
    };

    Some(res.map(|()| out))
}

/// Decompress an in-memory `.gz` slice (single-member, multi-member, or BGZF)
/// with exact `ISIZE` preallocation and zero intermediate `BufReader` copies.
pub(super) fn decompress_gzip_slice(
    compressed: &[u8],
    progress: Option<&ParseProgress>,
) -> io::Result<Vec<u8>> {
    if let Some(p) = progress {
        p.inflated.store(0, Ordering::Relaxed);
        p.inflate_len.store(compressed.len(), Ordering::Relaxed);
    }
    if let Some(res) = try_decompress_bgzf(compressed, progress) {
        return res;
    }

    // Preallocate the exact text size when the trailer gives it: growing by
    // doubling from a guess leaves capacity far past the text.
    let exact = single_member_text_size(compressed).map(|size| size.bytes.saturating_add(1));
    if let (Some(p), Some(cap)) = (progress, exact) {
        p.check_memory_room(cap)?;
    }
    let fallback_cap = compressed
        .len()
        .saturating_mul(6)
        .clamp(64 * 1024, 64 * 1024 * 1024);
    let mut out = exact
        .and_then(try_vec_with_capacity)
        .unwrap_or_else(|| Vec::with_capacity(fallback_cap));
    let mut stream = GzSliceStream::new(compressed);
    while !stream.is_eof() {
        // Fill the preallocated capacity first; grow only once it is full.
        let spare = out.capacity().saturating_sub(out.len());
        let step = if spare > 0 { spare } else { 2 * 1024 * 1024 };
        stream.decompress_append(&mut out, step, progress)?;
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// 4. Overlapped single-buffer producer-consumer gunzip -> parallel parse
// ---------------------------------------------------------------------------

/// Fixed-capacity append-only byte buffer shared between one inflate producer
/// (writing exclusively to `[written..cap]` as `&mut [MaybeUninit<u8>]`) and
/// concurrent reader workers (reading exclusively from `[0..ready]` as `&[u8]`
/// after observing `ready.load(Acquire)`).
///
/// The backing allocation never moves or reallocates while shared; readers
/// finish before the enclosing `rayon::scope` returns.
struct SharedAppendBuf {
    ptr: *mut MaybeUninit<u8>,
    cap: usize,
    _backing: Vec<MaybeUninit<u8>>,
}

// SAFETY: Accesses are strictly partitioned at `ready` (producer writes
// `[written..cap]`, publishes via `Release`; readers observe `Acquire` and
// only read immutable `[0..ready]`). Backing never reallocates while live.
unsafe impl Send for SharedAppendBuf {}
unsafe impl Sync for SharedAppendBuf {}

impl SharedAppendBuf {
    fn try_with_capacity(cap: usize) -> Option<Self> {
        let mut backing: Vec<MaybeUninit<u8>> = try_vec_with_capacity(cap)?;
        let ptr = backing.as_mut_ptr();
        Some(Self {
            ptr,
            cap,
            _backing: backing,
        })
    }

    /// SAFETY: Caller must be the sole producer and `start <= end <= self.cap`.
    #[inline]
    unsafe fn write_slice(&self, start: usize, end: usize) -> &mut [MaybeUninit<u8>] {
        unsafe { std::slice::from_raw_parts_mut(self.ptr.add(start), end - start) }
    }

    /// SAFETY: `len` must have been published by the producer via `Acquire`.
    #[inline]
    unsafe fn read_prefix(&self, len: usize) -> &[u8] {
        unsafe { std::slice::from_raw_parts(self.ptr as *const u8, len) }
    }
}

enum PrefixScan {
    FoundCell(usize),
    NeedMore,
    Fallback,
}

fn scan_library_prefix_for_first_cell(buf: &[u8]) -> PrefixScan {
    let limit = buf.len();
    let Ok(mut pos) = skip_ws_and_comments_slice(buf, 0, limit) else {
        return PrefixScan::NeedMore;
    };
    if pos + 7 > limit {
        return PrefixScan::NeedMore;
    }
    if &buf[pos..pos + 7] != b"library" || (pos + 7 < limit && is_fast_ident_byte(buf[pos + 7])) {
        return PrefixScan::Fallback;
    }
    pos += 7;
    let Ok(next) = skip_ws_and_comments_slice(buf, pos, limit) else {
        return PrefixScan::NeedMore;
    };
    pos = next;
    if pos >= limit {
        return PrefixScan::NeedMore;
    }
    if buf[pos] == b'(' {
        pos += 1;
        let Some(close) = find_paren_close_slice(buf, pos, limit) else {
            return PrefixScan::NeedMore;
        };
        pos = close;
        let Ok(next) = skip_ws_and_comments_slice(buf, pos, limit) else {
            return PrefixScan::NeedMore;
        };
        pos = next;
        if pos >= limit {
            return PrefixScan::NeedMore;
        }
    }
    if buf[pos] != b'{' {
        return PrefixScan::Fallback;
    }
    pos += 1;

    loop {
        let Ok(next) = skip_ws_and_comments_slice(buf, pos, limit) else {
            return PrefixScan::NeedMore;
        };
        pos = next;
        if pos >= limit {
            return PrefixScan::NeedMore;
        }
        if buf[pos] == b'}' {
            return PrefixScan::Fallback;
        }
        let item_start = pos;
        let Some((kw, after_kw)) = scan_simple_token_fast(buf, pos, limit) else {
            return if pos + 32 >= limit {
                PrefixScan::NeedMore
            } else {
                PrefixScan::Fallback
            };
        };
        if after_kw >= limit {
            return PrefixScan::NeedMore;
        }
        let Ok(after_ws) = skip_ws_and_comments_slice(buf, after_kw, limit) else {
            return PrefixScan::NeedMore;
        };
        if after_ws >= limit {
            return PrefixScan::NeedMore;
        }
        match buf[after_ws] {
            b'(' => {
                if kw == b"cell" {
                    return PrefixScan::FoundCell(item_start);
                }
                let Some(after_paren) = find_paren_close_slice(buf, after_ws + 1, limit) else {
                    return PrefixScan::NeedMore;
                };
                let Ok(after_pws) = skip_ws_and_comments_slice(buf, after_paren, limit) else {
                    return PrefixScan::NeedMore;
                };
                if after_pws >= limit {
                    return PrefixScan::NeedMore;
                }
                if buf[after_pws] == b'{' {
                    match skip_braces_fast(buf, after_pws + 1, limit, 1) {
                        Ok(body_end) => {
                            pos = body_end;
                            if let Ok(sw) = skip_ws_and_comments_slice(buf, pos, limit)
                                && sw < limit
                                && buf[sw] == b';'
                            {
                                pos = sw + 1;
                            }
                        }
                        Err(_) => return PrefixScan::NeedMore,
                    }
                } else if buf[after_pws] == b';' {
                    pos = after_pws + 1;
                } else {
                    pos = after_pws;
                }
            }
            b':' => {
                let Some(after_semi) = find_semicolon_slice(buf, after_ws + 1, limit) else {
                    return PrefixScan::NeedMore;
                };
                pos = after_semi;
            }
            _ => return PrefixScan::Fallback,
        }
    }
}

fn find_paren_close_slice(buf: &[u8], mut pos: usize, limit: usize) -> Option<usize> {
    let mut depth = 1usize;
    while pos < limit {
        pos = skip_ws_and_comments_slice(buf, pos, limit).ok()?;
        if pos >= limit {
            return None;
        }
        match buf[pos] {
            b'(' => {
                depth += 1;
                pos += 1;
            }
            b')' => {
                depth -= 1;
                pos += 1;
                if depth == 0 {
                    return Some(pos);
                }
            }
            b'"' | b'\'' => {
                let q = buf[pos];
                pos += 1;
                loop {
                    let off = memchr::memchr2(q, b'\\', &buf[pos..limit])?;
                    pos += off;
                    if buf[pos] == q {
                        pos += 1;
                        break;
                    }
                    pos += 2;
                    if pos > limit {
                        return None;
                    }
                }
            }
            _ => pos += 1,
        }
    }
    None
}

fn find_semicolon_slice(buf: &[u8], mut pos: usize, limit: usize) -> Option<usize> {
    while pos < limit {
        pos = skip_ws_and_comments_slice(buf, pos, limit).ok()?;
        if pos >= limit {
            return None;
        }
        match buf[pos] {
            b';' => return Some(pos + 1),
            b'"' | b'\'' => {
                let q = buf[pos];
                pos += 1;
                loop {
                    let off = memchr::memchr2(q, b'\\', &buf[pos..limit])?;
                    pos += off;
                    if buf[pos] == q {
                        pos += 1;
                        break;
                    }
                    pos += 2;
                    if pos > limit {
                        return None;
                    }
                }
            }
            other if is_symbol(other) => pos += 1,
            _ => {
                pos += 1;
                while pos < limit {
                    let next = buf[pos];
                    if next.is_ascii_whitespace()
                        || is_symbol(next)
                        || (next == b'/' && pos + 1 < limit && matches!(buf[pos + 1], b'/' | b'*'))
                    {
                        break;
                    }
                    pos += 1;
                    if next == b'\\' && pos < limit {
                        pos += 1;
                    }
                }
            }
        }
    }
    None
}

/// Attempt to parse a standard single-member `.lib.gz` file by overlapping raw
/// `zlib-rs` DEFLATE inflation on the calling thread with concurrent AVX2 cell
/// scanning, parallel cell parsing, parallel `fast_source_hash`, and parallel
/// CRC32 verification on Rayon workers.
///
/// Returns `Ok(None)` to fall back to `decompress_gzip_slice` +
/// `parse_slice_document` for small files, BGZF, multi-member gzip, >4 GiB
/// streams, or non-standard layouts.
pub(super) fn try_parse_gzip_pipelined(
    compressed: &[u8],
    filter: Option<&CellFilter>,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
) -> Result<Option<Document>, ParseLoadError> {
    let table_skip = tables.skip().clone();
    if compressed.len() < PIPELINE_MIN_COMPRESSED_BYTES || crate::threads::budget() <= 1 {
        return Ok(None);
    }
    let Some(deflate_start) = parse_simple_gzip_header(compressed) else {
        return Ok(None);
    };
    let n = compressed.len();
    let expected_crc = u32::from_le_bytes([
        compressed[n - 8],
        compressed[n - 7],
        compressed[n - 6],
        compressed[n - 5],
    ]);
    // The full decompressed size (ISIZE disambiguated past 4 GiB). A wrong
    // guess ends as a length mismatch below, and the caller falls back.
    let Some(text_size) = single_member_text_size(compressed) else {
        return Ok(None);
    };
    let expected_isize = text_size.bytes;
    if expected_isize == 0 {
        return Ok(None);
    }
    if let Some(p) = progress {
        p.inflate_len.store(expected_isize, Ordering::Relaxed);
        p.source_len.store(expected_isize, Ordering::Relaxed);
    }

    if let Some(p) = progress {
        p.check_memory_room(expected_isize)
            .map_err(ParseLoadError::Io)?;
    }
    let Some(shared) = SharedAppendBuf::try_with_capacity(expected_isize) else {
        return Ok(None);
    };
    let ready = AtomicUsize::new(0);
    let done = AtomicBool::new(false);
    let producer_fallback = AtomicBool::new(false);
    let consumer_aborted = AtomicBool::new(false);

    let producer_io_err: Mutex<Option<io::Error>> = Mutex::new(None);
    let header_doc_slot: Mutex<Option<Document>> = Mutex::new(None);
    let batches: Mutex<Vec<(usize, Vec<Result<CellData, ParseError>>)>> = Mutex::new(Vec::new());
    let cell_spans_slot: Mutex<Vec<(String, usize, usize)>> = Mutex::new(Vec::new());
    let late_tail_slot: Mutex<Vec<u8>> = Mutex::new(Vec::new());
    let chunk_hashes: Mutex<Vec<(usize, u64)>> = Mutex::new(Vec::new());
    let chunk_crcs: Mutex<Vec<(usize, u32, usize)>> = Mutex::new(Vec::new());

    crate::threads::install(|| {
        rayon::scope(|scope| {
            let shared_ref = &shared;
            let ready_ref = &ready;
            let done_ref = &done;
            let producer_fallback_ref = &producer_fallback;
            let consumer_aborted_ref = &consumer_aborted;
            let header_doc_ref = &header_doc_slot;
            let batches_ref = &batches;
            let cell_spans_ref = &cell_spans_slot;
            let late_tail_ref = &late_tail_slot;
            let chunk_hashes_ref = &chunk_hashes;
            let chunk_crcs_ref = &chunk_crcs;

            // Spawn the consumer coordinator onto the Rayon pool; the calling
            // thread stays 100% dedicated to pure raw-DEFLATE `zlib-rs` inflation!
            let consumer_tables = tables.clone();
            let consumer_skip = table_skip.clone();
            scope.spawn(move |inner_scope| {
                let tables = consumer_tables;
                let table_skip = consumer_skip;
                let wait_for_more = |prev_len: usize| -> (usize, bool) {
                    let mut spins = 0u32;
                    loop {
                        // Once done is observed, ready must include the final bytes.
                        let is_done = done_ref.load(Ordering::Acquire);
                        let cur = ready_ref.load(Ordering::Acquire);
                        if cur > prev_len || is_done {
                            return (cur, is_done);
                        }
                        if spins < 64 {
                            std::hint::spin_loop();
                            spins += 1;
                        } else {
                            std::thread::yield_now();
                        }
                    }
                };

                let mut hashed_end = 0usize;
                let mut hash_chunk_idx = 0usize;
                let mut crc_end = 0usize;
                let mut crc_chunk_idx = 0usize;

                let dispatch_hash_and_crc =
                    |cur_len: usize,
                     is_final: bool,
                     hashed_end: &mut usize,
                     hash_chunk_idx: &mut usize,
                     crc_end: &mut usize,
                     crc_chunk_idx: &mut usize| {
                        // Spawn 1 MiB CRC32 + 256 KiB source-hash work onto workers!
                        let hash_limit = if is_final {
                            cur_len
                        } else {
                            cur_len & !(HASH_CHUNK_BYTES - 1)
                        };
                        if hash_limit > *hashed_end {
                            let start = *hashed_end;
                            let first_idx = *hash_chunk_idx;
                            let count = (hash_limit - start).div_ceil(HASH_CHUNK_BYTES);
                            *hashed_end = hash_limit;
                            *hash_chunk_idx += count;
                            inner_scope.spawn(move |_| {
                                // SAFETY: `hash_limit <= cur_len` was published via `Acquire`.
                                let slice = unsafe { shared_ref.read_prefix(hash_limit) };
                                let mut local = Vec::with_capacity(count);
                                let mut off = start;
                                let mut idx = first_idx;
                                while off < hash_limit {
                                    let end = (off + HASH_CHUNK_BYTES).min(hash_limit);
                                    local.push((idx, hash_chunk_4lane(&slice[off..end])));
                                    off = end;
                                    idx += 1;
                                }
                                chunk_hashes_ref.lock().unwrap().extend(local);
                            });
                        }
                        if cur_len > *crc_end
                            && (is_final || cur_len - *crc_end >= PRODUCER_STRIDE_BYTES)
                        {
                            let start = *crc_end;
                            let end = cur_len;
                            let idx = *crc_chunk_idx;
                            *crc_end = end;
                            *crc_chunk_idx += 1;
                            inner_scope.spawn(move |_| {
                                // SAFETY: `end <= cur_len` was published via `Acquire`.
                                let slice = unsafe { shared_ref.read_prefix(end) };
                                let mut c = Crc::new();
                                c.update(&slice[start..end]);
                                chunk_crcs_ref
                                    .lock()
                                    .unwrap()
                                    .push((idx, c.sum(), end - start));
                            });
                        }
                    };

                // Phase 1: Wait until library header + first `cell` are available.
                let mut cur_len = 0usize;
                let mut is_done;
                let first_cell_pos = loop {
                    let (new_len, d) = wait_for_more(cur_len);
                    cur_len = new_len;
                    is_done = d;
                    if producer_fallback_ref.load(Ordering::Acquire) {
                        consumer_aborted_ref.store(true, Ordering::Release);
                        return;
                    }
                    dispatch_hash_and_crc(
                        cur_len,
                        false,
                        &mut hashed_end,
                        &mut hash_chunk_idx,
                        &mut crc_end,
                        &mut crc_chunk_idx,
                    );
                    // SAFETY: `cur_len` was published via `Acquire`.
                    let prefix = unsafe { shared_ref.read_prefix(cur_len) };
                    match scan_library_prefix_for_first_cell(prefix) {
                        PrefixScan::FoundCell(pos) => break pos,
                        PrefixScan::NeedMore if !is_done => continue,
                        PrefixScan::NeedMore | PrefixScan::Fallback => {
                            consumer_aborted_ref.store(true, Ordering::Release);
                            return;
                        }
                    }
                };

                let mut header_slice = Vec::with_capacity(first_cell_pos + 4);
                // SAFETY: `first_cell_pos <= cur_len` was published via `Acquire`.
                header_slice.extend_from_slice(unsafe { shared_ref.read_prefix(first_cell_pos) });
                header_slice.extend_from_slice(b"\n}\n");
                let document =
                    match Parser::from_slice_with_skip(&header_slice, None, table_skip.clone())
                        .and_then(|mut p| p.parse_document())
                    {
                        Ok(doc) => doc,
                        Err(_) => {
                            consumer_aborted_ref.store(true, Ordering::Release);
                            return;
                        }
                    };
                drop(header_slice);

                let units = document.units;
                let templates_owned = document.templates.clone();
                let template_axes_owned = document.template_axes.clone();
                *header_doc_ref.lock().unwrap() = Some(document);

                let templates_ref = &templates_owned;
                let template_axes_ref = &template_axes_owned;
                let template_index = TemplateIndex::new(templates_ref);
                let tmpl_idx_ref = &template_index;

                // Phase 2: Stream-scan cells as the producer advances `ready`,
                // dispatching completed batches straight to Rayon workers!
                let mut pos = first_cell_pos;
                let mut scan_progress = progress.map(|p| ProgressCursor::new(p, &p.scanned, 0));
                let mut next_batch_id = 0usize;
                let mut library_closed = false;
                let mut local_spans: Vec<(String, usize, usize)> = Vec::new();
                let mut local_late: Vec<u8> = Vec::new();

                // Nested scope so worker closures can borrow `templates_ref` & `tmpl_idx_ref`.
                rayon::scope(|parse_scope| {
                    while !library_closed {
                        if producer_fallback_ref.load(Ordering::Acquire) {
                            consumer_aborted_ref.store(true, Ordering::Release);
                            return;
                        }
                        // SAFETY: `cur_len` was published via `Acquire`.
                        let buf = unsafe { shared_ref.read_prefix(cur_len) };
                        let mut batch_cells: Vec<DeferredCell> = Vec::new();

                        loop {
                            if ParseProgress::is_cancelled(progress) {
                                return;
                            }
                            let next_pos = match skip_ws_and_comments_slice(buf, pos, cur_len) {
                                Ok(p) => p,
                                Err(_) => {
                                    if is_done {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                    break;
                                }
                            };
                            pos = next_pos;
                            if let Some(cursor) = scan_progress.as_mut()
                                && cursor.checkpoint(pos).is_err()
                            {
                                return;
                            }
                            if pos >= cur_len {
                                break;
                            }
                            if buf[pos] == b'}' {
                                pos += 1;
                                library_closed = true;
                                break;
                            }

                            let item_start = pos;
                            if pos + 4 <= cur_len
                                && &buf[pos..pos + 4] == b"cell"
                                && (pos + 4 == cur_len || !is_fast_ident_byte(buf[pos + 4]))
                            {
                                let after_kw =
                                    match skip_ws_and_comments_slice(buf, pos + 4, cur_len) {
                                        Ok(p) => p,
                                        Err(_) => {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        }
                                    };
                                if after_kw >= cur_len {
                                    if is_done {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                    break;
                                }
                                if buf[after_kw] != b'(' {
                                    consumer_aborted_ref.store(true, Ordering::Release);
                                    return;
                                }
                                let arg_start =
                                    match skip_ws_and_comments_slice(buf, after_kw + 1, cur_len) {
                                        Ok(p) => p,
                                        Err(_) => {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        }
                                    };
                                let Some((tok, after_tok)) =
                                    scan_simple_token_fast(buf, arg_start, cur_len)
                                else {
                                    if is_done {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                    break;
                                };
                                let Ok(cell_name) = std::str::from_utf8(tok) else {
                                    consumer_aborted_ref.store(true, Ordering::Release);
                                    return;
                                };
                                let after_arg =
                                    match skip_ws_and_comments_slice(buf, after_tok, cur_len) {
                                        Ok(p) => p,
                                        Err(_) => {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        }
                                    };
                                if after_arg >= cur_len {
                                    if is_done {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                    break;
                                }
                                if buf[after_arg] != b')' {
                                    consumer_aborted_ref.store(true, Ordering::Release);
                                    return;
                                }
                                let before_brace =
                                    match skip_ws_and_comments_slice(buf, after_arg + 1, cur_len) {
                                        Ok(p) => p,
                                        Err(_) => {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        }
                                    };
                                if before_brace >= cur_len {
                                    if is_done {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                    break;
                                }
                                if buf[before_brace] != b'{' {
                                    consumer_aborted_ref.store(true, Ordering::Release);
                                    return;
                                }
                                let body_start = before_brace + 1;
                                let body_end = match skip_braces_with_progress(
                                    buf,
                                    body_start,
                                    cur_len,
                                    1,
                                    scan_progress.as_mut(),
                                ) {
                                    Ok(end) => end,
                                    Err(_) => {
                                        if is_done {
                                            consumer_aborted_ref.store(true, Ordering::Release);
                                            return;
                                        }
                                        break;
                                    }
                                };
                                if filter.is_none_or(|f| f.matches(cell_name)) {
                                    let name_owned = cell_name.to_owned();
                                    local_spans.push((name_owned.clone(), item_start, body_end));
                                    batch_cells.push(DeferredCell {
                                        name: name_owned,
                                        item_start,
                                        body_start,
                                        body_end,
                                    });
                                }
                                pos = body_end;
                                if let Ok(after_ws) = skip_ws_and_comments_slice(buf, pos, cur_len)
                                    && after_ws < cur_len
                                    && buf[after_ws] == b';'
                                {
                                    pos = after_ws + 1;
                                }
                            } else {
                                // Non-cell top-level item (late template, scaled_cell, attr)
                                let Some((_, after_kw)) = scan_simple_token_fast(buf, pos, cur_len)
                                else {
                                    if is_done {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                    break;
                                };
                                let after_ws =
                                    match skip_ws_and_comments_slice(buf, after_kw, cur_len) {
                                        Ok(p) => p,
                                        Err(_) => {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        }
                                    };
                                if after_ws >= cur_len {
                                    if is_done {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                    break;
                                }
                                let item_end = match buf[after_ws] {
                                    b'(' => {
                                        let Some(after_paren) =
                                            find_paren_close_slice(buf, after_ws + 1, cur_len)
                                        else {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        };
                                        let after_pws = match skip_ws_and_comments_slice(
                                            buf,
                                            after_paren,
                                            cur_len,
                                        ) {
                                            Ok(p) => p,
                                            Err(_) => {
                                                if is_done {
                                                    consumer_aborted_ref
                                                        .store(true, Ordering::Release);
                                                    return;
                                                }
                                                break;
                                            }
                                        };
                                        if after_pws >= cur_len {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        }
                                        if buf[after_pws] == b'{' {
                                            match skip_braces_with_progress(
                                                buf,
                                                after_pws + 1,
                                                cur_len,
                                                1,
                                                scan_progress.as_mut(),
                                            ) {
                                                Ok(mut end) => {
                                                    if let Ok(sw) = skip_ws_and_comments_slice(
                                                        buf, end, cur_len,
                                                    ) && sw < cur_len
                                                        && buf[sw] == b';'
                                                    {
                                                        end = sw + 1;
                                                    }
                                                    end
                                                }
                                                Err(_) => {
                                                    if is_done {
                                                        consumer_aborted_ref
                                                            .store(true, Ordering::Release);
                                                        return;
                                                    }
                                                    break;
                                                }
                                            }
                                        } else if buf[after_pws] == b';' {
                                            after_pws + 1
                                        } else {
                                            after_pws
                                        }
                                    }
                                    b':' => {
                                        let Some(end) =
                                            find_semicolon_slice(buf, after_ws + 1, cur_len)
                                        else {
                                            if is_done {
                                                consumer_aborted_ref.store(true, Ordering::Release);
                                                return;
                                            }
                                            break;
                                        };
                                        end
                                    }
                                    _ => {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                };
                                local_late.extend_from_slice(&buf[item_start..item_end]);
                                local_late.push(b'\n');
                                pos = item_end;
                            }
                        }

                        if !batch_cells.is_empty() {
                            // Split each batch into flat worker tasks (~12 cells each) to
                            // avoid nested `into_par_iter()` barrier wakeups across 24 threads.
                            const CELLS_PER_TASK: usize = 12;
                            let safe_len = cur_len;
                            let mut iter = batch_cells.into_iter();
                            loop {
                                let sub: Vec<DeferredCell> =
                                    iter.by_ref().take(CELLS_PER_TASK).collect();
                                if sub.is_empty() {
                                    break;
                                }
                                let batch_id = next_batch_id;
                                next_batch_id += 1;
                                let batch_tables = tables.clone();
                                parse_scope.spawn(move |_| {
                                    if ParseProgress::is_cancelled(progress) {
                                        return;
                                    }
                                    // SAFETY: `safe_len` was published via `Acquire`.
                                    let data = unsafe { shared_ref.read_prefix(safe_len) };
                                    let parsed: Vec<Result<CellData, ParseError>> = sub
                                        .into_iter()
                                        .map(|cell| {
                                            parse_deferred_cell(
                                                data,
                                                cell,
                                                batch_tables.clone(),
                                                units,
                                                templates_ref,
                                                template_axes_ref,
                                                tmpl_idx_ref,
                                                progress,
                                            )
                                        })
                                        .collect();
                                    batches_ref.lock().unwrap().push((batch_id, parsed));
                                });
                            }
                        }

                        if library_closed {
                            break;
                        }
                        if is_done {
                            consumer_aborted_ref.store(true, Ordering::Release);
                            return;
                        }
                        let (new_len, d) = wait_for_more(cur_len);
                        cur_len = new_len;
                        is_done = d;
                        dispatch_hash_and_crc(
                            cur_len,
                            false,
                            &mut hashed_end,
                            &mut hash_chunk_idx,
                            &mut crc_end,
                            &mut crc_chunk_idx,
                        );
                    }
                });

                // Wait until producer finishes inflating any trailing whitespace
                // after `}` so hash and CRC32 cover the complete file.
                while !is_done {
                    let (new_len, d) = wait_for_more(cur_len);
                    cur_len = new_len;
                    is_done = d;
                }
                if producer_fallback_ref.load(Ordering::Acquire) {
                    consumer_aborted_ref.store(true, Ordering::Release);
                    return;
                }
                if let Some(cursor) = scan_progress.as_mut()
                    && cursor.publish(cur_len).is_err()
                {
                    return;
                }
                dispatch_hash_and_crc(
                    cur_len,
                    true,
                    &mut hashed_end,
                    &mut hash_chunk_idx,
                    &mut crc_end,
                    &mut crc_chunk_idx,
                );

                // Verify only whitespace/comments (and optional `;`) follow `}`.
                // SAFETY: `cur_len` was published via `Acquire`.
                let full_buf = unsafe { shared_ref.read_prefix(cur_len) };
                match skip_ws_and_comments_slice(full_buf, pos, cur_len) {
                    Ok(mut tail_pos) => {
                        if tail_pos < cur_len && full_buf[tail_pos] == b';' {
                            tail_pos =
                                match skip_ws_and_comments_slice(full_buf, tail_pos + 1, cur_len) {
                                    Ok(p) => p,
                                    Err(_) => {
                                        consumer_aborted_ref.store(true, Ordering::Release);
                                        return;
                                    }
                                };
                        }
                        if tail_pos < cur_len {
                            consumer_aborted_ref.store(true, Ordering::Release);
                            return;
                        }
                    }
                    Err(_) => {
                        consumer_aborted_ref.store(true, Ordering::Release);
                        return;
                    }
                }

                *cell_spans_ref.lock().unwrap() = local_spans;
                *late_tail_ref.lock().unwrap() = local_late;
            });

            // Calling thread: pure raw-DEFLATE `zlib-rs` inflation with zero
            // extra work on the critical path!
            let deflate_payload = &compressed[deflate_start..n - 8];
            let mut dec = Decompress::new(false);
            let mut in_pos = 0usize;
            let mut written = 0usize;

            loop {
                if consumer_aborted.load(Ordering::Relaxed) || ParseProgress::is_cancelled(progress)
                {
                    break;
                }
                if written == shared.cap {
                    // Output exceeded ISIZE (e.g. > 4 GiB or multi-member): fall back cleanly.
                    producer_fallback.store(true, Ordering::Release);
                    break;
                }
                let end = (written + PRODUCER_STRIDE_BYTES).min(shared.cap);
                // SAFETY: Calling thread is the sole producer; `[written..end]` is disjoint
                // from `[0..written]` read by consumers.
                let dst = unsafe { shared.write_slice(written, end) };
                let prev_in = dec.total_in();
                let prev_out = dec.total_out();
                match dec.decompress_uninit(&deflate_payload[in_pos..], dst, FlushDecompress::None)
                {
                    Ok(status) => {
                        let consumed = (dec.total_in() - prev_in) as usize;
                        let produced = (dec.total_out() - prev_out) as usize;
                        in_pos += consumed;
                        written += produced;
                        if produced > 0 {
                            ready.store(written, Ordering::Release);
                            if let Some(p) = progress {
                                p.inflated.store(written, Ordering::Relaxed);
                            }
                        }
                        match status {
                            Status::StreamEnd => {
                                // Check whether this is truly a single-member gzip file:
                                // if trailing bytes remain before the final 8-byte trailer,
                                // it's multi-member gzip -> fall back cleanly.
                                if in_pos != deflate_payload.len() || written != expected_isize {
                                    producer_fallback.store(true, Ordering::Release);
                                }
                                break;
                            }
                            Status::Ok | Status::BufError => {
                                if consumed == 0 && produced == 0 {
                                    if in_pos >= deflate_payload.len() {
                                        *producer_io_err.lock().unwrap() = Some(io::Error::new(
                                            io::ErrorKind::UnexpectedEof,
                                            "truncated gzip stream",
                                        ));
                                    } else {
                                        producer_fallback.store(true, Ordering::Release);
                                    }
                                    break;
                                }
                            }
                        }
                    }
                    Err(err) => {
                        *producer_io_err.lock().unwrap() =
                            Some(io::Error::new(io::ErrorKind::InvalidData, err));
                        producer_fallback.store(true, Ordering::Release);
                        break;
                    }
                }
            }
            done.store(true, Ordering::Release);
        });
    });

    ParseProgress::check_io(progress).map_err(ParseLoadError::Io)?;

    if let Some(err) = producer_io_err.into_inner().unwrap() {
        return Err(ParseLoadError::Io(err));
    }
    if producer_fallback.load(Ordering::Acquire) || consumer_aborted.load(Ordering::Acquire) {
        return Ok(None);
    }

    // Verify combined RFC 1952 CRC32 across all chunks.
    let mut crc_parts = chunk_crcs.into_inner().unwrap();
    crc_parts.sort_by_key(|(idx, _, _)| *idx);
    let mut total_crc = 0u32;
    let mut crc_bytes = 0usize;
    for (_, part_crc, part_len) in crc_parts {
        total_crc = if crc_bytes == 0 {
            part_crc
        } else {
            crc32_combine(total_crc, part_crc, part_len)
        };
        crc_bytes += part_len;
    }
    if crc_bytes != expected_isize || total_crc != expected_crc {
        return Err(ParseLoadError::Io(io::Error::new(
            io::ErrorKind::InvalidData,
            "corrupt gzip stream: CRC32 mismatch",
        )));
    }

    // Fold 256 KiB chunk hashes identically to `simd_scan::fast_source_hash`.
    let mut hash_parts = chunk_hashes.into_inner().unwrap();
    hash_parts.sort_by_key(|(idx, _)| *idx);
    let mut acc = FNV_OFFSET ^ (expected_isize as u64);
    for (_, h) in hash_parts {
        acc = (acc ^ h).wrapping_mul(FNV_PRIME);
    }
    let source_hash = acc ^ (acc >> 33);

    let Some(mut document) = header_doc_slot.into_inner().unwrap() else {
        return Ok(None);
    };
    let mut finished_batches = batches.into_inner().unwrap();
    finished_batches.sort_by_key(|(id, _)| *id);

    let total_cells: usize = finished_batches.iter().map(|(_, v)| v.len()).sum();
    let mut cells = Vec::with_capacity(total_cells);
    for (_, batch) in finished_batches {
        for cell_res in batch {
            match cell_res {
                Ok(cell) => cells.push(cell),
                Err(err) => return Err(ParseLoadError::Parse(err)),
            }
        }
    }

    document.cells = cells;
    document.cell_spans = cell_spans_slot.into_inner().unwrap();
    document.source_len = expected_isize;
    document.source_hash = Some(source_hash);

    let late_tail = late_tail_slot.into_inner().unwrap();
    if !late_tail.is_empty() {
        let mut late_slice = Vec::with_capacity(document.library_name.len() + late_tail.len() + 32);
        late_slice.extend_from_slice(b"library (\"");
        for &b in document.library_name.as_bytes() {
            if b == b'"' || b == b'\\' {
                late_slice.push(b'\\');
            }
            late_slice.push(b);
        }
        late_slice.extend_from_slice(b"\") {\n");
        late_slice.extend_from_slice(&late_tail);
        late_slice.extend_from_slice(b"\n}\n");

        let late_doc = match Parser::from_slice_with_skip(&late_slice, filter, table_skip.clone())
            .and_then(|mut p| p.parse_document())
        {
            Ok(doc) => doc,
            Err(_) => return Ok(None),
        };

        let units_changed = late_doc.voltage_unit.is_some()
            || late_doc.current_unit.is_some()
            || late_doc.time_unit.is_some()
            || late_doc.capacitive_load_unit.is_some()
            || late_doc.capacitive_load_multiplier.is_some()
            || late_doc.leakage_power_unit.is_some();
        let templates_added = !late_doc.templates.is_empty();

        if late_doc.voltage_unit.is_some() {
            document.voltage_unit = late_doc.voltage_unit;
        }
        if late_doc.current_unit.is_some() {
            document.current_unit = late_doc.current_unit;
        }
        if late_doc.time_unit.is_some() {
            document.time_unit = late_doc.time_unit;
        }
        if late_doc.capacitive_load_unit.is_some() {
            document.capacitive_load_unit = late_doc.capacitive_load_unit;
        }
        if late_doc.capacitive_load_multiplier.is_some() {
            document.capacitive_load_multiplier = late_doc.capacitive_load_multiplier;
        }
        if late_doc.leakage_power_unit.is_some() {
            document.leakage_power_unit = late_doc.leakage_power_unit;
        }
        document.templates.extend(late_doc.templates);
        document.template_axes.extend(late_doc.template_axes);
        document.attributes.extend(late_doc.attributes);
        document
            .operating_conditions
            .extend(late_doc.operating_conditions);
        document.driver_waveforms.extend(late_doc.driver_waveforms);
        document.scaled_cells.extend(late_doc.scaled_cells);
        document.voltage_maps.extend(late_doc.voltage_maps);
        document.wire_loads.extend(late_doc.wire_loads);
        document
            .wire_load_selections
            .extend(late_doc.wire_load_selections);
        document.wire_load_tables.extend(late_doc.wire_load_tables);
        document.input_voltages.extend(late_doc.input_voltages);
        document.output_voltages.extend(late_doc.output_voltages);
        if late_doc.power_supply.is_some() {
            document.power_supply = late_doc.power_supply;
        }
        document.bus_types.extend(late_doc.bus_types);

        if units_changed {
            document.units = UnitContext::from_library(
                document.voltage_unit.as_deref(),
                document.current_unit.as_deref(),
                document.time_unit.as_deref(),
                document.capacitive_load_multiplier,
                document.capacitive_load_unit.as_deref(),
                document.leakage_power_unit.as_deref(),
            );
        }
        if units_changed || templates_added || !document.scaled_cells.is_empty() {
            let new_units = document.units;
            let all_templates = &document.templates;
            let all_axes = &document.template_axes;
            let new_index = TemplateIndex::new(all_templates);
            crate::threads::install(|| -> Result<(), ParseError> {
                document.cells.par_iter_mut().try_for_each(|cell| {
                    ParseProgress::check_parse(progress)?;
                    if units_changed {
                        apply_units(std::slice::from_mut(cell), new_units);
                    }
                    if templates_added {
                        resolve_table_templates_indexed(
                            std::slice::from_mut(cell),
                            all_templates,
                            all_axes,
                            &new_index,
                        );
                    }
                    Ok::<(), ParseError>(())
                })?;
                document
                    .scaled_cells
                    .par_iter_mut()
                    .try_for_each(|(_, cell)| {
                        ParseProgress::check_parse(progress)?;
                        apply_units(std::slice::from_mut(cell), new_units);
                        resolve_table_templates_indexed(
                            std::slice::from_mut(cell),
                            all_templates,
                            all_axes,
                            &new_index,
                        );
                        Ok(())
                    })
            })
            .map_err(ParseLoadError::Parse)?;
        }
    }

    let style = document.bus_naming_style();
    let library_bus_types = document.bus_types.clone();
    resolve_bus_types(&mut document.cells, &library_bus_types, &style);
    resolve_bus_types_in(
        document.scaled_cells.iter_mut().map(|(_, cell)| cell),
        &library_bus_types,
        &style,
    );

    if tables.compact() {
        for (_, cell) in &mut document.scaled_cells {
            super::table_storage::pack_cell(cell, progress).map_err(ParseLoadError::Parse)?;
        }
    }
    Ok(Some(document))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fmt::Write as _;
    use std::io::Write as _;

    fn build_bgzf(raw: &[u8], block_size: usize) -> Vec<u8> {
        let mut out = Vec::new();
        for chunk in raw.chunks(block_size) {
            let mut enc =
                flate2::write::DeflateEncoder::new(Vec::new(), flate2::Compression::default());
            enc.write_all(chunk).unwrap();
            let cdata = enc.finish().unwrap();
            let bsize = (cdata.len() + 26 - 1) as u16;
            // RFC 1952 BGZF 18-byte header with FEXTRA `BC` subfield
            out.extend_from_slice(&[0x1f, 0x8b, 0x08, 0x04, 0, 0, 0, 0, 0, 255]);
            out.extend_from_slice(&6u16.to_le_bytes()); // XLEN = 6
            out.extend_from_slice(b"BC");
            out.extend_from_slice(&2u16.to_le_bytes()); // SLEN = 2
            out.extend_from_slice(&bsize.to_le_bytes());
            out.extend_from_slice(&cdata);
            let mut crc = Crc::new();
            crc.update(chunk);
            out.extend_from_slice(&crc.sum().to_le_bytes());
            out.extend_from_slice(&(chunk.len() as u32).to_le_bytes());
        }
        out
    }

    fn build_realistic_test_lib(num_cells: usize) -> String {
        let mut raw = String::with_capacity(num_cells * 2048);
        raw.push_str(
            "library (gz_test) {\n  time_unit : \"1ns\";\n  voltage_unit : \"1V\";\n  current_unit : \"1mA\";\n  capacitive_load_unit (1, pf);\n",
        );
        let mut rng: u64 = 0xfeed_face_cafe_beef;
        let mut next_u32 = || {
            rng = rng
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            (rng >> 32) as u32
        };
        for i in 0..num_cells {
            if i == num_cells / 2 {
                raw.push_str("  scaled_cell (SCALED_X, fast) { area : 3.25; }\n");
            }
            let _ = write!(
                raw,
                "  cell (C{i:04}) {{\n    area : {i}.25;\n    pin (Y) {{\n      direction : output;\n      timing () {{\n        related_pin : \"A\";\n        output_current_rise () {{\n"
            );
            for _ in 0..8 {
                let _ = write!(
                    raw,
                    "          vector (late_t) {{ reference_time : 0.{:06}; index_1 (\"0.005\"); index_2 (\"0.0005\"); index_3 (\"0.{:06}, 0.{:06}, 0.{:06}, 0.{:06}\"); values (\"-0.{:06}, -0.{:06}, -0.{:06}, -0.{:06}\"); }}\n",
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                    next_u32() % 999_999,
                );
            }
            raw.push_str("        }\n      }\n    }\n  }\n");
        }
        // Late template declared after all cells!
        raw.push_str(
            "  output_current_template (late_t) {\n    variable_1 : input_net_transition;\n    variable_2 : total_output_net_capacitance;\n    variable_3 : time;\n  }\n}\n",
        );
        raw
    }

    #[test]
    fn crc32_combine_matches_full_crc_across_splits() {
        let data: Vec<u8> = (0usize..131_077)
            .map(|i| (i.wrapping_mul(73) ^ (i >> 5)) as u8)
            .collect();
        let mut full = Crc::new();
        full.update(&data);
        let expected = full.sum();

        for split in [0, 1, 7, 63, 1024, 65_535, 65_536, 131_076, data.len()] {
            let mut c1 = Crc::new();
            c1.update(&data[..split]);
            let mut c2 = Crc::new();
            c2.update(&data[split..]);
            let combined = crc32_combine(c1.sum(), c2.sum(), data.len() - split);
            assert_eq!(combined, expected, "mismatch at split={split}");
        }
    }

    #[test]
    fn bgzf_decompress_and_parse_match_plain_on_1t_and_mt() {
        let raw = build_realistic_test_lib(120);
        let bgzf = build_bgzf(raw.as_bytes(), 32_768);

        let _serial = crate::threads::TEST_LIMIT_LOCK
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        for t in [1usize, 4usize] {
            crate::threads::set_threads(Some(t)).unwrap();
            let decompressed = decompress_gzip_slice(&bgzf, None).unwrap();
            assert_eq!(decompressed, raw.as_bytes());
        }

        // Corrupted CRC32 in a BGZF block must fail with InvalidData.
        let mut bad = bgzf.clone();
        let n = bad.len();
        bad[n - 6] ^= 0xff;
        let err = decompress_gzip_slice(&bad, None).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::InvalidData);

        crate::threads::set_threads(None).unwrap();
    }

    #[test]
    fn pipelined_gzip_matches_plain_on_late_templates_filter_errors_and_surgical_write() {
        // Enough cells with high-entropy floats to exceed PIPELINE_MIN_COMPRESSED_BYTES (128 KiB).
        let raw = build_realistic_test_lib(420);
        let mut enc = flate2::GzBuilder::new()
            .filename("foundry.lib")
            .write(Vec::new(), flate2::Compression::default());
        enc.write_all(raw.as_bytes()).unwrap();
        let compressed = enc.finish().unwrap();
        assert!(
            compressed.len() >= PIPELINE_MIN_COMPRESSED_BYTES,
            "test fixture compressed len {} too small",
            compressed.len()
        );

        let _serial = crate::threads::TEST_LIMIT_LOCK
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        crate::threads::set_threads(Some(4)).unwrap();

        let tmp = std::env::temp_dir().join(format!("gzip_pipe_test_{}", std::process::id()));
        let _ = std::fs::create_dir_all(&tmp);
        let plain_path = tmp.join("test.lib");
        let gz_path = tmp.join("test.lib.gz");
        std::fs::write(&plain_path, raw.as_bytes()).unwrap();
        std::fs::write(&gz_path, &compressed).unwrap();

        let plain_doc =
            super::super::parse_file_document(plain_path.to_str().unwrap(), None, false).unwrap();
        let gz_doc =
            super::super::parse_file_document(gz_path.to_str().unwrap(), None, false).unwrap();

        assert_eq!(gz_doc.cells.len(), plain_doc.cells.len());
        assert_eq!(gz_doc.scaled_cells.len(), 1);
        assert_eq!(gz_doc.source_len, plain_doc.source_len);
        assert_eq!(plain_doc.render_source_text().unwrap(), raw);
        assert_eq!(gz_doc.render_source_text().unwrap(), raw);
        assert_eq!(gz_doc.cell_spans, plain_doc.cell_spans);
        for (g, p) in gz_doc.cells.iter().zip(plain_doc.cells.iter()) {
            assert_eq!(g.name, p.name);
            assert_eq!(g.area, p.area);
            let gv = g.pins[0].timing_arcs[0].tables[0]
                .compact_vectors
                .materialize_one(0);
            let pv = p.pins[0].timing_arcs[0].tables[0]
                .compact_vectors
                .materialize_one(0);
            assert_eq!(gv.axis_vars, pv.axis_vars);
            assert_eq!(gv.values, pv.values);
        }

        // Verify surgical edit + render succeeds on the pipelined `.lib.gz` document
        // (validates source_hash & cell_spans against re-read `.lib.gz`!).
        gz_doc.edits.lock().unwrap().push(super::super::AttrEdit {
            cell: "C0100".to_string(),
            pin: None,
            container: None,
            key: "area".to_string(),
            value: "77.5".to_string(),
        });
        let rendered = gz_doc.render_source_text().unwrap();
        assert!(rendered.contains("area : 77.5;"));

        // Cell filter & skip_tables parity
        let filter = ["C0010".to_string(), "C0250".to_string()]
            .into_iter()
            .collect();
        let gz_filt =
            super::super::parse_file_document(gz_path.to_str().unwrap(), Some(filter), true)
                .unwrap();
        assert_eq!(gz_filt.cells.len(), 2);
        assert_eq!(gz_filt.cells[0].name, "C0010");
        assert_eq!(gz_filt.cells[1].name, "C0250");
        assert!(gz_filt.cells[0].pins[0].timing_arcs[0].tables.is_empty());

        let regex = CellFilter::regex(r"^(C0010|C0250|SCALED_X)$").unwrap();
        let regex_doc =
            try_parse_gzip_pipelined(&compressed, Some(&regex), TableLoading::skip_all(), None)
                .unwrap()
                .expect("regex selection should use the gzip pipeline");
        assert_eq!(regex_doc.cell_spans, gz_filt.cell_spans);
        assert_eq!(regex_doc.cells.len(), 2);
        assert!(regex_doc.cells[0].pins[0].timing_arcs[0].tables.is_empty());
        assert_eq!(regex_doc.scaled_cells.len(), 1);
        assert_eq!(regex_doc.scaled_cells[0].1.name, "SCALED_X");

        // Corrupted CRC32 trailer must fail with Io(InvalidData).
        let mut bad_crc = compressed.clone();
        let clen = bad_crc.len();
        bad_crc[clen - 7] ^= 0x55;
        let err = try_parse_gzip_pipelined(&bad_crc, None, TableLoading::raw(), None).unwrap_err();
        assert!(matches!(err, ParseLoadError::Io(e) if e.kind() == io::ErrorKind::InvalidData));

        // Truncated streams must fail with an I/O error end-to-end.
        let trunc_path = tmp.join("trunc.lib.gz");
        std::fs::write(&trunc_path, &compressed[..compressed.len() - 16]).unwrap();
        let err = super::super::parse_file_document(trunc_path.to_str().unwrap(), None, false)
            .unwrap_err();
        assert!(matches!(err, ParseLoadError::Io(_)));
        assert!(decompress_gzip_slice(&compressed[..compressed.len() / 2], None).is_err());

        // Mid-file syntax error must match uncompressed error line & column exactly.
        let mut broken = raw.clone();
        let idx = broken.find("cell (C0180) {").unwrap();
        broken.replace_range(
            idx..idx + "cell (C0180) {".len(),
            "cell (C0180) { bad_tok ;",
        );
        let broken_plain = tmp.join("broken.lib");
        let broken_gz = tmp.join("broken.lib.gz");
        std::fs::write(&broken_plain, broken.as_bytes()).unwrap();
        let mut benc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        benc.write_all(broken.as_bytes()).unwrap();
        std::fs::write(&broken_gz, benc.finish().unwrap()).unwrap();
        let plain_err =
            super::super::parse_file_document(broken_plain.to_str().unwrap(), None, false)
                .unwrap_err();
        let gz_err = super::super::parse_file_document(broken_gz.to_str().unwrap(), None, false)
            .unwrap_err();
        assert_eq!(gz_err.to_string(), plain_err.to_string());

        // Multi-member concatenated gzip falls back cleanly and parses identically.
        let mid = raw.len() / 2;
        let mut multi = Vec::new();
        for part in [&raw.as_bytes()[..mid], &raw.as_bytes()[mid..]] {
            let mut e = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
            e.write_all(part).unwrap();
            multi.extend_from_slice(&e.finish().unwrap());
        }
        let multi_path = tmp.join("multi.lib.gz");
        std::fs::write(&multi_path, &multi).unwrap();
        let multi_doc =
            super::super::parse_file_document(multi_path.to_str().unwrap(), None, false).unwrap();
        assert_eq!(multi_doc.cells.len(), plain_doc.cells.len());
        assert_eq!(multi_doc.source_hash, gz_doc.source_hash);

        let _ = std::fs::remove_dir_all(&tmp);
        crate::threads::set_threads(None).unwrap();
    }

    #[test]
    fn text_size_reads_the_trailer_and_rejects_impossible_isize() {
        let text = build_realistic_test_lib(40);
        let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        std::io::Write::write_all(&mut enc, text.as_bytes()).unwrap();
        let mut gz = enc.finish().unwrap();
        let size = single_member_text_size(&gz).unwrap();
        assert_eq!(
            size,
            GzipTextSize {
                bytes: text.len(),
                exact: true
            }
        );
        // An ISIZE beyond the DEFLATE maximum ratio is corrupt.
        let n = gz.len();
        gz[n - 4..].copy_from_slice(&u32::MAX.to_le_bytes());
        assert_eq!(single_member_text_size(&gz), None);
    }

    #[test]
    fn wrapped_isize_picks_the_multiple_nearest_the_sampled_ratio() {
        let wrap = 1usize << 32;
        // 700 MB of DEFLATE at a 6.5x ratio: 4.55 GB of text, ISIZE wrapped once.
        let deflate_len = 700_000_000;
        let text = 4_550_000_000usize;
        let isize = text % wrap;
        assert_eq!(
            nearest_wrapped_size(isize, deflate_len, 6.5, wrap),
            Some(text)
        );
        // A sampled ratio a little off still lands on the same multiple.
        assert_eq!(
            nearest_wrapped_size(isize, deflate_len, 5.2, wrap),
            Some(text)
        );
        // Below one wrap the trailer is the size.
        assert_eq!(
            nearest_wrapped_size(1_000, deflate_len, 0.0, wrap),
            Some(1_000)
        );
    }

    #[test]
    fn exact_preallocation_leaves_no_spare_capacity_past_the_text() {
        let text = build_realistic_test_lib(40);
        let mut enc = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
        std::io::Write::write_all(&mut enc, text.as_bytes()).unwrap();
        let gz = enc.finish().unwrap();
        let out = decompress_gzip_slice(&gz, None).unwrap();
        assert_eq!(out, text.as_bytes());
        assert!(
            out.capacity() <= text.len() + 1,
            "capacity {}",
            out.capacity()
        );
    }
}
