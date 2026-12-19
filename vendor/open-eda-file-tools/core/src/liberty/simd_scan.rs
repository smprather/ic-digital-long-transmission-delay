//! High-throughput SIMD structural scanning, fast parallel source hashing, and
//! direct ASCII floating-point parsing for Liberty files.
//!
//! Liberty files are pure ASCII (with rare comments/escapes) dominated by
//! quoted floating-point tables (NLDM, LVF, CCST vectors, CCSN DC/voltage
//! curves). Techniques here take direct inspiration from `simdjson`:
//!
//! - **64-byte AVX2 + PCLMULQDQ structural brace skipping**: classifies quotes,
//!   braces, comments, and escapes 64 bytes at a time, computes the in-string
//!   bitmask with a single carry-less multiply (`_mm_clmulepi64_si128`), and
//!   tracks brace depth via `popcnt` when depth cannot hit zero in the block.
//! - **4-lane striped parallel chunk hashing**: breaks FNV-1a's serial multiply
//!   dependency chain and scales across Rayon workers for source staleness
//!   verification.
//! - **Direct ASCII `f64` parsing**: exact IEEE-754 Clinger fast path (up to 15
//!   significant digits and `10^-22..=10^22`, covering >99.99% of Liberty
//!   numbers) with bit-exact `f64::from_str` fallback, parsing straight from
//!   `&[u8]` inside `values(...)` / `index_1..3(...)` with zero `String`
//!   allocations.

use rayon::prelude::*;

use super::{
    CcsVectorEntry, CcsVectorSet, CellFilter, DeferredCell, FNV_OFFSET, FNV_PRIME, ParseError,
    TimingTableData, is_symbol, line_col_at, skip_ws_and_comments_slice,
};

// ---------------------------------------------------------------------------
// 1. Fast 4-lane striped source hash (sequential or parallel over 256 KiB chunks)
// ---------------------------------------------------------------------------

pub(super) const HASH_CHUNK_BYTES: usize = 256 * 1024;
const HASH_MIX: u64 = 0x9e37_79b9_7f4a_7c15;

#[inline]
pub(super) fn hash_chunk_4lane(chunk: &[u8]) -> u64 {
    let mut h0: u64 = FNV_OFFSET ^ 0x243f_6a88_85a3_08d3;
    let mut h1: u64 = FNV_OFFSET ^ 0x1319_8a2e_0370_7344;
    let mut h2: u64 = FNV_OFFSET ^ 0xa409_3822_299f_31d0;
    let mut h3: u64 = FNV_OFFSET ^ 0x082e_fa98_ec4e_6c89;

    let mut chunks32 = chunk.chunks_exact(32);
    for block in &mut chunks32 {
        let w0 = u64::from_le_bytes(block[0..8].try_into().unwrap());
        let w1 = u64::from_le_bytes(block[8..16].try_into().unwrap());
        let w2 = u64::from_le_bytes(block[16..24].try_into().unwrap());
        let w3 = u64::from_le_bytes(block[24..32].try_into().unwrap());
        h0 = (h0 ^ w0).wrapping_mul(FNV_PRIME);
        h1 = (h1 ^ w1).wrapping_mul(FNV_PRIME);
        h2 = (h2 ^ w2).wrapping_mul(FNV_PRIME);
        h3 = (h3 ^ w3).wrapping_mul(FNV_PRIME);
    }
    let mut rem = chunks32.remainder();
    while rem.len() >= 8 {
        let w = u64::from_le_bytes(rem[0..8].try_into().unwrap());
        h0 = (h0 ^ w).wrapping_mul(FNV_PRIME);
        rem = &rem[8..];
    }
    for &b in rem {
        h1 = (h1 ^ u64::from(b)).wrapping_mul(FNV_PRIME);
    }

    let mut combined = h0 ^ h1.rotate_left(17) ^ h2.rotate_left(31) ^ h3.rotate_left(47);
    combined ^= (chunk.len() as u64).wrapping_mul(HASH_MIX);
    combined = combined.wrapping_mul(FNV_PRIME);
    combined ^ (combined >> 33)
}

/// Deterministic fast hash of `data`, using the shared thread pool when
/// `parallel` is true and `data` spans multiple chunks.
pub(crate) fn fast_source_hash(data: &[u8], parallel: bool) -> u64 {
    if data.len() <= HASH_CHUNK_BYTES || !parallel {
        let mut acc = FNV_OFFSET ^ (data.len() as u64);
        for chunk in data.chunks(HASH_CHUNK_BYTES) {
            acc = (acc ^ hash_chunk_4lane(chunk)).wrapping_mul(FNV_PRIME);
        }
        return acc ^ (acc >> 33);
    }
    let chunk_hashes: Vec<u64> = data
        .par_chunks(HASH_CHUNK_BYTES)
        .map(hash_chunk_4lane)
        .collect();
    let mut acc = FNV_OFFSET ^ (data.len() as u64);
    for h in chunk_hashes {
        acc = (acc ^ h).wrapping_mul(FNV_PRIME);
    }
    acc ^ (acc >> 33)
}

// ---------------------------------------------------------------------------
// 2. Exact IEEE-754 fast ASCII float parser + direct parenthesized float list
// ---------------------------------------------------------------------------

/// Exact IEEE-754 powers of ten from `10^0` through `10^22` (`5^22 < 2^53`).
const POW10_EXACT: [f64; 23] = [
    1e0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15, 1e16,
    1e17, 1e18, 1e19, 1e20, 1e21, 1e22,
];

/// Maximum integer representable exactly in IEEE-754 binary64 (`2^53 - 1`).
const MAX_EXACT_MANTISSA: u64 = (1u64 << 53) - 1;

/// Parse an ASCII floating-point number with a Clinger exact fast path and
/// bit-exact `f64::from_str` fallback for long mantissas / extreme exponents.
#[inline]
pub(crate) fn parse_ascii_f64(bytes: &[u8]) -> Option<f64> {
    let mut i = 0;
    let len = bytes.len();
    while i < len && bytes[i].is_ascii_whitespace() {
        i += 1;
    }
    let mut end = len;
    while end > i && bytes[end - 1].is_ascii_whitespace() {
        end -= 1;
    }
    let slice = &bytes[i..end];
    if slice.is_empty() {
        return None;
    }
    parse_ascii_f64_trimmed(slice)
}

#[inline]
pub(crate) fn parse_ascii_f64_trimmed(slice: &[u8]) -> Option<f64> {
    let len = slice.len();
    let mut i = 0;
    let neg = match slice[0] {
        b'-' => {
            i = 1;
            true
        }
        b'+' => {
            i = 1;
            false
        }
        _ => false,
    };
    if i >= len {
        return None;
    }

    let mut mantissa: u64 = 0;
    let mut digits = 0usize;
    let mut frac_digits: i32 = 0;
    let mut overflow = false;

    // Integer part
    while i < len {
        let d = slice[i].wrapping_sub(b'0');
        if d >= 10 {
            break;
        }
        digits += 1;
        if !overflow {
            if mantissa <= (MAX_EXACT_MANTISSA - 9) / 10 {
                mantissa = mantissa * 10 + u64::from(d);
            } else if mantissa == 0 {
                // unreachable since mantissa <= limit above
            } else {
                overflow = true;
            }
        }
        i += 1;
    }

    // Fractional part
    if i < len && slice[i] == b'.' {
        i += 1;
        while i < len {
            let d = slice[i].wrapping_sub(b'0');
            if d >= 10 {
                break;
            }
            digits += 1;
            if !overflow {
                if mantissa <= (MAX_EXACT_MANTISSA - 9) / 10 {
                    mantissa = mantissa * 10 + u64::from(d);
                    frac_digits += 1;
                } else {
                    overflow = true;
                }
            }
            i += 1;
        }
    }

    if digits == 0 {
        return std::str::from_utf8(slice)
            .ok()
            .and_then(|s| s.parse::<f64>().ok());
    }

    // Optional exponent
    let mut exp: i32 = 0;
    if i < len && (slice[i] == b'e' || slice[i] == b'E') {
        i += 1;
        if i >= len {
            return None;
        }
        let exp_neg = match slice[i] {
            b'-' => {
                i += 1;
                true
            }
            b'+' => {
                i += 1;
                false
            }
            _ => false,
        };
        let exp_start = i;
        while i < len {
            let d = slice[i].wrapping_sub(b'0');
            if d >= 10 {
                break;
            }
            if exp < 10_000 {
                exp = exp * 10 + i32::from(d);
            }
            i += 1;
        }
        if i == exp_start {
            return None;
        }
        if exp_neg {
            exp = -exp;
        }
    }

    if i != len {
        return None;
    }

    if !overflow {
        if mantissa == 0 {
            return Some(if neg { -0.0 } else { 0.0 });
        }
        let exp10 = exp - frac_digits;
        if (0..=22).contains(&exp10) {
            let val = (mantissa as f64) * POW10_EXACT[exp10 as usize];
            return Some(if neg { -val } else { val });
        }
        if (-22..0).contains(&exp10) {
            let val = (mantissa as f64) / POW10_EXACT[(-exp10) as usize];
            return Some(if neg { -val } else { val });
        }
    }

    // Exact IEEE-754 fallback for >15 digits or |exp10| > 22
    std::str::from_utf8(slice)
        .ok()
        .and_then(|s| s.parse::<f64>().ok())
}

/// Directly parse a parenthesized Liberty float list `( "0.1, 0.2", \n "0.3, 0.4" )`
/// starting immediately AFTER the opening `(` at `pos` up to and including the
/// matching `)`, returning `(values, pos_after_close_paren)` with zero `String`
/// allocations.
pub(crate) fn parse_float_parens_slice(
    full: &[u8],
    mut pos: usize,
    limit: usize,
) -> Result<(Vec<f64>, usize), ParseError> {
    let mut out = Vec::new();
    let mut scratch: Vec<u8> = Vec::new();
    let mut reserved_multi = false;

    loop {
        pos = skip_ws_and_comments_slice(full, pos, limit).map_err(|err_pos| {
            let (line, column) = line_col_at(full, err_pos);
            ParseError::new(line, column, "unterminated block comment")
        })?;
        if pos >= limit {
            let (line, column) = line_col_at(full, pos);
            return Err(ParseError::new(line, column, "unexpected end of file"));
        }
        match full[pos] {
            b')' => return Ok((out, pos + 1)),
            b',' => {
                pos += 1;
                // Second row in a multi-row table (e.g. 7x7 NLDM or 11x11 CCSN dc_current):
                // estimate total elements to the closing ')' once to avoid repeated reallocs.
                if !reserved_multi {
                    reserved_multi = true;
                    let search_end = (pos + 32 * 1024).min(limit);
                    if let Some(close_off) = memchr::memchr(b')', &full[pos..search_end]) {
                        let est = (close_off / 9).max(8);
                        out.reserve(est);
                    }
                }
            }
            b'"' | b'\'' => {
                let quote = full[pos];
                let quote_start = pos;
                pos += 1;
                let Some(off) = memchr::memchr2(quote, b'\\', &full[pos..limit]) else {
                    let (line, column) = line_col_at(full, quote_start);
                    return Err(ParseError::new(line, column, "unterminated quoted string"));
                };
                if full[pos + off] == quote {
                    let inner = &full[pos..pos + off];
                    parse_csv_floats_into(inner, &mut out);
                    pos += off + 1;
                } else {
                    scratch.clear();
                    let mut p = pos;
                    loop {
                        let Some(o) = memchr::memchr2(quote, b'\\', &full[p..limit]) else {
                            let (line, column) = line_col_at(full, quote_start);
                            return Err(ParseError::new(
                                line,
                                column,
                                "unterminated quoted string",
                            ));
                        };
                        scratch.extend_from_slice(&full[p..p + o]);
                        p += o;
                        if full[p] == quote {
                            pos = p + 1;
                            break;
                        }
                        p += 1;
                        let Some(&esc) = full.get(p).filter(|_| p < limit) else {
                            let (line, column) = line_col_at(full, quote_start);
                            return Err(ParseError::new(
                                line,
                                column,
                                "unterminated quoted string",
                            ));
                        };
                        p += 1;
                        match esc {
                            b'\n' => {}
                            b'\r' => {
                                if p < limit && full[p] == b'\n' {
                                    p += 1;
                                }
                            }
                            other => scratch.push(other),
                        }
                    }
                    parse_csv_floats_into(&scratch, &mut out);
                }
            }
            b if is_symbol(b) => {
                let (line, column) = line_col_at(full, pos);
                return Err(ParseError::new(
                    line,
                    column,
                    "expected identifier or value",
                ));
            }
            _ => {
                let start = pos;
                pos += 1;
                while pos < limit {
                    let next = full[pos];
                    if next.is_ascii_whitespace()
                        || is_symbol(next)
                        || (next == b'/' && pos + 1 < limit && matches!(full[pos + 1], b'*' | b'/'))
                    {
                        break;
                    }
                    pos += 1;
                }
                if let Some(v) = parse_ascii_f64_trimmed(&full[start..pos]) {
                    out.push(v);
                }
            }
        }
    }
}

/// Single-pass parser for comma-separated ASCII floats directly into `out`.
/// Uses exact `reserve_exact(1)` for single-value axes (CCST/CCSN `index_1`/`index_2`)
/// and avoids double-scanning with `memchr` per short float.
#[inline]
pub(crate) fn parse_csv_floats_into(inner: &[u8], out: &mut Vec<f64>) {
    let len = inner.len();
    if len == 0 {
        return;
    }
    if out.is_empty() {
        if len <= 24 && !inner.contains(&b',') {
            if let Some(v) = parse_ascii_f64(inner) {
                out.reserve_exact(1);
                out.push(v);
            }
            return;
        }
        if len > 16 {
            out.reserve(len / 6 + 2);
        }
    }
    let mut i = 0usize;
    while i < len {
        while i < len && (inner[i].is_ascii_whitespace() || inner[i] == b',') {
            i += 1;
        }
        if i >= len {
            break;
        }
        let token_start = i;
        let neg = match inner[i] {
            b'-' => {
                i += 1;
                true
            }
            b'+' => {
                i += 1;
                false
            }
            _ => false,
        };
        let mut mantissa: u64 = 0;
        let mut sig_digits: u32 = 0;
        let mut frac_digits: i32 = 0;
        let mut any_digit = false;

        while i < len && inner[i] == b'0' {
            any_digit = true;
            i += 1;
        }
        while i < len {
            let d = inner[i].wrapping_sub(b'0');
            if d >= 10 {
                break;
            }
            any_digit = true;
            sig_digits += 1;
            if sig_digits <= 19 {
                mantissa = mantissa * 10 + u64::from(d);
            }
            i += 1;
        }
        if i < len && inner[i] == b'.' {
            i += 1;
            if mantissa == 0 {
                while i < len && inner[i] == b'0' {
                    any_digit = true;
                    frac_digits += 1;
                    i += 1;
                }
            }
            while i < len {
                let d = inner[i].wrapping_sub(b'0');
                if d >= 10 {
                    break;
                }
                any_digit = true;
                sig_digits += 1;
                if sig_digits <= 19 {
                    mantissa = mantissa * 10 + u64::from(d);
                    frac_digits += 1;
                }
                i += 1;
            }
        }
        let mut exp: i32 = 0;
        let mut bad_exp = false;
        if any_digit && i < len && (inner[i] == b'e' || inner[i] == b'E') {
            i += 1;
            let exp_neg = if i < len && inner[i] == b'-' {
                i += 1;
                true
            } else if i < len && inner[i] == b'+' {
                i += 1;
                false
            } else {
                false
            };
            let exp_start = i;
            while i < len {
                let d = inner[i].wrapping_sub(b'0');
                if d >= 10 {
                    break;
                }
                if exp < 10_000 {
                    exp = exp * 10 + i32::from(d);
                }
                i += 1;
            }
            if i == exp_start {
                bad_exp = true;
            } else if exp_neg {
                exp = -exp;
            }
        }
        let at_delim = i == len || inner[i] == b',' || inner[i].is_ascii_whitespace();
        if any_digit && !bad_exp && at_delim {
            if mantissa == 0 {
                out.push(if neg { -0.0 } else { 0.0 });
                continue;
            }
            if sig_digits <= 15 || (sig_digits <= 16 && mantissa <= MAX_EXACT_MANTISSA) {
                let exp10 = exp - frac_digits;
                if (0..=22).contains(&exp10) {
                    let val = (mantissa as f64) * POW10_EXACT[exp10 as usize];
                    out.push(if neg { -val } else { val });
                    continue;
                }
                if (-22..0).contains(&exp10) {
                    let val = (mantissa as f64) / POW10_EXACT[(-exp10) as usize];
                    out.push(if neg { -val } else { val });
                    continue;
                }
            }
            if let Some(v) = std::str::from_utf8(&inner[token_start..i])
                .ok()
                .and_then(|s| s.parse::<f64>().ok())
            {
                out.push(v);
            }
        } else {
            while i < len && inner[i] != b',' {
                i += 1;
            }
            let mut end = i;
            while end > token_start && inner[end - 1].is_ascii_whitespace() {
                end -= 1;
            }
            if let Some(v) = std::str::from_utf8(&inner[token_start..end])
                .ok()
                .and_then(|s| s.parse::<f64>().ok())
            {
                out.push(v);
            }
        }
    }
}

// ---------------------------------------------------------------------------
// 3. Simdjson-inspired AVX2 + PCLMULQDQ structural brace scanner
// ---------------------------------------------------------------------------

/// Skip bytes from `pos` within `full[..limit]` until brace nesting `depth`
/// reaches zero. Exact match with `Lexer::skip_braces` (honoring `"..."`,
/// `'...'`, `#`, `//`, `/* */`, `A'` bare words, and bare-word `\` escapes),
/// accelerated with 64-byte AVX2 + PCLMULQDQ structural bitmasks on x86_64.
pub(crate) fn skip_braces_fast(
    full: &[u8],
    pos: usize,
    limit: usize,
    depth: usize,
) -> Result<usize, ParseError> {
    skip_braces_with_progress(full, pos, limit, depth, None)
}

pub(super) fn skip_braces_with_progress(
    full: &[u8],
    pos: usize,
    limit: usize,
    depth: usize,
    progress: Option<&mut super::ProgressCursor<'_>>,
) -> Result<usize, ParseError> {
    #[cfg(target_arch = "x86_64")]
    {
        if limit.saturating_sub(pos) >= 128
            && std::is_x86_feature_detected!("avx2")
            && std::is_x86_feature_detected!("pclmulqdq")
        {
            // SAFETY: runtime feature check above guarantees AVX2 + PCLMULQDQ.
            return unsafe { skip_braces_avx2(full, pos, limit, depth, progress) };
        }
    }
    skip_braces_scalar(full, pos, limit, depth, progress)
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,pclmulqdq")]
unsafe fn skip_braces_avx2(
    full: &[u8],
    mut pos: usize,
    limit: usize,
    mut depth: usize,
    mut progress: Option<&mut super::ProgressCursor<'_>>,
) -> Result<usize, ParseError> {
    use std::arch::x86_64::*;

    let v_quote = _mm256_set1_epi8(b'"' as i8);
    let v_squote = _mm256_set1_epi8(b'\'' as i8);
    let v_bs = _mm256_set1_epi8(b'\\' as i8);
    let v_open = _mm256_set1_epi8(b'{' as i8);
    let v_close = _mm256_set1_epi8(b'}' as i8);
    let v_hash = _mm256_set1_epi8(b'#' as i8);
    let v_slash = _mm256_set1_epi8(b'/' as i8);
    let v_lf = _mm256_set1_epi8(b'\n' as i8);
    let v_cr = _mm256_set1_epi8(b'\r' as i8);
    let all_ones = _mm_set1_epi8(-1);

    let start_pos = pos;
    let mut prev_in_string: u64 = 0;
    let mut open_quote_pos: usize = pos;

    while depth > 0 && pos + 64 <= limit {
        if let Some(cursor) = progress.as_deref_mut() {
            cursor.checkpoint(pos)?;
        }
        // SAFETY: loop condition guarantees `pos + 64 <= limit <= full.len()`.
        let (v0, v1) = unsafe {
            let ptr = full.as_ptr().add(pos);
            (
                _mm256_loadu_si256(ptr as *const __m256i),
                _mm256_loadu_si256(ptr.add(32) as *const __m256i),
            )
        };

        let c_q0 = _mm256_cmpeq_epi8(v0, v_quote);
        let c_q1 = _mm256_cmpeq_epi8(v1, v_quote);
        let c_bs0 = _mm256_cmpeq_epi8(v0, v_bs);
        let c_bs1 = _mm256_cmpeq_epi8(v1, v_bs);

        // If we are ALREADY inside a double-quoted string, comments ('#', '/', '\'')
        // are inert until the closing unescaped '"'.
        if prev_in_string != 0 {
            let any_q_bs =
                _mm256_or_si256(_mm256_or_si256(c_q0, c_q1), _mm256_or_si256(c_bs0, c_bs1));
            if _mm256_movemask_epi8(any_q_bs) == 0 {
                pos += 64;
                continue;
            }
            // Close the active string with memchr2 and resume at token boundary.
            pos = skip_double_quoted_body(full, pos, limit, open_quote_pos)?;
            prev_in_string = 0;
            continue;
        }

        // Outside a string: merge comments ('#', '/') and single quotes ('\'') into
        // a single `vpmovmskb` (replaces 6 `vpmovmskb` port-2 instructions).
        let sp0 = _mm256_or_si256(
            _mm256_cmpeq_epi8(v0, v_squote),
            _mm256_or_si256(
                _mm256_cmpeq_epi8(v0, v_hash),
                _mm256_cmpeq_epi8(v0, v_slash),
            ),
        );
        let sp1 = _mm256_or_si256(
            _mm256_cmpeq_epi8(v1, v_squote),
            _mm256_or_si256(
                _mm256_cmpeq_epi8(v1, v_hash),
                _mm256_cmpeq_epi8(v1, v_slash),
            ),
        );
        let has_special = _mm256_movemask_epi8(_mm256_or_si256(sp0, sp1));

        // Check for backslashes that are NOT line continuations (`\` + `\n` or `\r`).
        // Bit 63 of `m_eol >> 1` is always 0, so a trailing `\` at byte 63 forces fallback.
        let non_eol_bs = if _mm256_movemask_epi8(_mm256_or_si256(c_bs0, c_bs1)) != 0 {
            let m_bs = (_mm256_movemask_epi8(c_bs0) as u32 as u64)
                | ((_mm256_movemask_epi8(c_bs1) as u32 as u64) << 32);
            let eol0 = _mm256_or_si256(_mm256_cmpeq_epi8(v0, v_lf), _mm256_cmpeq_epi8(v0, v_cr));
            let eol1 = _mm256_or_si256(_mm256_cmpeq_epi8(v1, v_lf), _mm256_cmpeq_epi8(v1, v_cr));
            let m_eol = (_mm256_movemask_epi8(eol0) as u32 as u64)
                | ((_mm256_movemask_epi8(eol1) as u32 as u64) << 32);
            m_bs & !(m_eol >> 1)
        } else {
            0
        };

        if has_special == 0 && non_eol_bs == 0 {
            // Pure fast path (>99% of CCST/CCSN table chunks!):
            // No comments, no single quotes, no non-EOL backslashes.
            let m_quote = (_mm256_movemask_epi8(c_q0) as u32 as u64)
                | ((_mm256_movemask_epi8(c_q1) as u32 as u64) << 32);
            let in_str = if m_quote != 0 {
                let clmul = _mm_clmulepi64_si128(_mm_cvtsi64_si128(m_quote as i64), all_ones, 0x00);
                let mask = _mm_cvtsi128_si64(clmul) as u64;
                prev_in_string = ((mask as i64) >> 63) as u64;
                if prev_in_string != 0 {
                    open_quote_pos = pos + (63 - m_quote.leading_zeros() as usize);
                }
                mask
            } else {
                prev_in_string = 0;
                0
            };

            let m_open = ((_mm256_movemask_epi8(_mm256_cmpeq_epi8(v0, v_open)) as u32 as u64)
                | ((_mm256_movemask_epi8(_mm256_cmpeq_epi8(v1, v_open)) as u32 as u64) << 32))
                & !in_str;
            let m_close = ((_mm256_movemask_epi8(_mm256_cmpeq_epi8(v0, v_close)) as u32 as u64)
                | ((_mm256_movemask_epi8(_mm256_cmpeq_epi8(v1, v_close)) as u32 as u64) << 32))
                & !in_str;

            if m_close == 0 {
                depth += m_open.count_ones() as usize;
                pos += 64;
                continue;
            }

            let closes = m_close.count_ones() as usize;
            if depth > closes {
                depth = depth + m_open.count_ones() as usize - closes;
                pos += 64;
                continue;
            }

            // Depth can reach 0 inside this 64-byte block; step exact brace bits.
            let mut braces = m_open | m_close;
            while braces != 0 {
                let bit = braces.trailing_zeros() as usize;
                let mask = 1u64 << bit;
                if (m_open & mask) != 0 {
                    depth += 1;
                } else {
                    depth -= 1;
                    if depth == 0 {
                        return Ok(pos + bit + 1);
                    }
                }
                braces &= braces - 1;
            }
            pos += 64;
            continue;
        }

        // Slow path for a 64-byte block containing a comment, single quote, or
        // non-EOL backslash: first back up to the start of any bare word straddling
        // `pos` (e.g. `A'` where `A` was byte 63 of the previous block), then step
        // scalar tokens until we pass `block_end` (or finish the group).
        while pos > start_pos {
            let prev = full[pos - 1];
            if prev.is_ascii_whitespace()
                || is_symbol(prev)
                || prev == b'"'
                || prev == b'\''
                || prev == b'#'
                || prev == b'/'
                || prev == b'\\'
            {
                break;
            }
            pos -= 1;
        }
        let block_end = (pos + 64).min(limit);
        let (new_pos, new_depth) =
            skip_braces_scalar_until(full, pos, limit, block_end, depth, progress.as_deref_mut())?;
        pos = new_pos;
        depth = new_depth;
        if depth == 0 {
            return Ok(pos);
        }
    }

    if depth == 0 {
        return Ok(pos);
    }

    // Tail (< 64 bytes left)
    if prev_in_string != 0 {
        pos = skip_double_quoted_body(full, pos, limit, open_quote_pos)?;
    } else {
        while pos > start_pos {
            let prev = full[pos - 1];
            if prev.is_ascii_whitespace()
                || is_symbol(prev)
                || prev == b'"'
                || prev == b'\''
                || prev == b'#'
                || prev == b'/'
                || prev == b'\\'
            {
                break;
            }
            pos -= 1;
        }
    }
    skip_braces_scalar(full, pos, limit, depth, progress)
}

#[inline]
fn skip_double_quoted_body(
    full: &[u8],
    mut pos: usize,
    limit: usize,
    err_pos: usize,
) -> Result<usize, ParseError> {
    loop {
        let Some(off) = memchr::memchr2(b'"', b'\\', &full[pos..limit]) else {
            let (line, column) = line_col_at(full, err_pos);
            return Err(ParseError::new(line, column, "unterminated quoted string"));
        };
        pos += off;
        if full[pos] == b'"' {
            return Ok(pos + 1);
        }
        pos += 1;
        if pos < limit {
            pos += 1;
        }
    }
}

/// Scalar brace skipper stepping until either `depth == 0` or `pos >= target`.
fn skip_braces_scalar_until(
    full: &[u8],
    mut pos: usize,
    limit: usize,
    target: usize,
    mut depth: usize,
    mut progress: Option<&mut super::ProgressCursor<'_>>,
) -> Result<(usize, usize), ParseError> {
    while depth > 0 && pos < target {
        if let Some(cursor) = progress.as_deref_mut() {
            cursor.checkpoint(pos)?;
        }
        pos = skip_ws_and_comments_slice(full, pos, limit).map_err(|err_pos| {
            let (line, column) = line_col_at(full, err_pos);
            ParseError::new(line, column, "unterminated block comment")
        })?;
        if pos >= limit {
            let (line, column) = line_col_at(full, pos);
            return Err(ParseError::new(
                line,
                column,
                "unexpected end of file while skipping group",
            ));
        }
        if pos >= target {
            break;
        }
        let tok_start = pos;
        let byte = full[pos];
        pos += 1;
        match byte {
            b'{' => depth += 1,
            b'}' => depth -= 1,
            b'"' | b'\'' => loop {
                let Some(off) = memchr::memchr2(byte, b'\\', &full[pos..limit]) else {
                    let (line, column) = line_col_at(full, tok_start);
                    return Err(ParseError::new(line, column, "unterminated quoted string"));
                };
                pos += off;
                if full[pos] == byte {
                    pos += 1;
                    break;
                }
                pos += 1;
                if pos < limit {
                    pos += 1;
                }
            },
            other if is_symbol(other) => {}
            _ => {
                while pos < limit {
                    let next = full[pos];
                    if next.is_ascii_whitespace()
                        || is_symbol(next)
                        || (next == b'/' && pos + 1 < limit && matches!(full[pos + 1], b'*' | b'/'))
                    {
                        break;
                    }
                    pos += 1;
                    if next == b'\\' && pos < limit {
                        let esc = full[pos];
                        pos += 1;
                        if esc == b'\r' && pos < limit && full[pos] == b'\n' {
                            pos += 1;
                        }
                    }
                }
            }
        }
    }
    Ok((pos, depth))
}

fn skip_braces_scalar(
    full: &[u8],
    pos: usize,
    limit: usize,
    depth: usize,
    progress: Option<&mut super::ProgressCursor<'_>>,
) -> Result<usize, ParseError> {
    let (end, rem) = skip_braces_scalar_until(full, pos, limit, limit, depth, progress)?;
    if rem != 0 {
        let (line, column) = line_col_at(full, end);
        return Err(ParseError::new(
            line,
            column,
            "unexpected end of file while skipping group",
        ));
    }
    Ok(end)
}

// ---------------------------------------------------------------------------
// 4. Direct &[u8] slice fast-path for timing/CCST/CCSN tables & vectors
// ---------------------------------------------------------------------------

#[inline(always)]
fn skip_ws_and_cont_fast(full: &[u8], mut pos: usize, limit: usize) -> Option<usize> {
    loop {
        while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
            pos += 1;
        }
        if pos >= limit {
            return Some(pos);
        }
        let b = full[pos];
        if b == b'\\' && pos + 1 < limit {
            if full[pos + 1] == b'\n' {
                pos += 2;
                continue;
            }
            if full[pos + 1] == b'\r' {
                pos += 2;
                if pos < limit && full[pos] == b'\n' {
                    pos += 1;
                }
                continue;
            }
        }
        if b == b'#' || (b == b'/' && pos + 1 < limit && matches!(full[pos + 1], b'/' | b'*')) {
            pos = skip_ws_and_comments_slice(full, pos, limit).ok()?;
            continue;
        }
        return Some(pos);
    }
}

/// Parse a single ASCII float inside a quoted CSV string starting at `pos`
/// (which is NOT `"` or `\` or whitespace/comma). Returns `(value, next_pos)`.
///
/// Uses a branchless sign + zero-counter wrapping-multiply digit loop for
/// <= 15 total digits (exact IEEE-754 Clinger fast path), falling back to
/// `f64::from_str` for >= 16 digits or exponents outside `10^-22..=10^22`.
#[inline(always)]
fn parse_quoted_float_fast(full: &[u8], mut pos: usize, limit: usize) -> Option<(f64, usize)> {
    let token_start = pos;
    let b0 = full[pos];
    let is_neg = b0 == b'-';
    let sign_mask = (is_neg as u64) << 63;
    pos += usize::from(is_neg || b0 == b'+');
    if pos >= limit {
        return None;
    }

    let num_start = pos;
    let mut mantissa: u64 = 0;

    while pos < limit {
        let d = full[pos].wrapping_sub(b'0');
        if d >= 10 {
            break;
        }
        mantissa = mantissa.wrapping_mul(10).wrapping_add(u64::from(d));
        pos += 1;
    }

    let mut frac_digits: i32 = 0;
    let mut has_dot: usize = 0;
    if pos < limit && full[pos] == b'.' {
        has_dot = 1;
        pos += 1;
        let frac_start = pos;
        while pos < limit {
            let d = full[pos].wrapping_sub(b'0');
            if d >= 10 {
                break;
            }
            mantissa = mantissa.wrapping_mul(10).wrapping_add(u64::from(d));
            pos += 1;
        }
        frac_digits = (pos - frac_start) as i32;
    }

    let total_digits = (pos - num_start) - has_dot;
    if total_digits == 0 {
        return None;
    }

    let mut exp: i32 = 0;
    if pos < limit && (full[pos] | 0x20) == b'e' {
        pos += 1;
        if pos >= limit {
            return None;
        }
        let eb = full[pos];
        let exp_neg = eb == b'-';
        pos += usize::from(exp_neg || eb == b'+');
        let exp_start = pos;
        while pos < limit {
            let d = full[pos].wrapping_sub(b'0');
            if d >= 10 {
                break;
            }
            if exp < 10_000 {
                exp = exp * 10 + i32::from(d);
            }
            pos += 1;
        }
        if pos == exp_start {
            return None;
        }
        if exp_neg {
            exp = -exp;
        }
    }

    if pos >= limit {
        return None;
    }
    let delim = full[pos];
    if delim != b','
        && delim != b'"'
        && delim != b' '
        && delim != b'\t'
        && delim != b'\n'
        && delim != b'\r'
    {
        return None;
    }

    let val = if total_digits <= 15 {
        if mantissa == 0 {
            f64::from_bits(sign_mask)
        } else {
            let exp10 = exp - frac_digits;
            if (-22..0).contains(&exp10) {
                let v = (mantissa as f64) / POW10_EXACT[(-exp10) as usize];
                f64::from_bits(v.to_bits() | sign_mask)
            } else if (0..=22).contains(&exp10) {
                let v = (mantissa as f64) * POW10_EXACT[exp10 as usize];
                f64::from_bits(v.to_bits() | sign_mask)
            } else {
                std::str::from_utf8(&full[token_start..pos])
                    .ok()?
                    .parse::<f64>()
                    .ok()?
            }
        }
    } else {
        std::str::from_utf8(&full[token_start..pos])
            .ok()?
            .parse::<f64>()
            .ok()?
    };
    Some((val, pos))
}

/// Fused single-pass parser for parenthesized double-quoted Liberty float lists
/// `( "0.1, 0.2", \n "0.3, 0.4" )` starting immediately AFTER `(`.
#[inline]
fn parse_float_parens_fast(full: &[u8], mut pos: usize, limit: usize) -> Option<(Vec<f64>, usize)> {
    let mut out: Vec<f64> = Vec::new();
    let mut reserved_multi = false;

    loop {
        pos = skip_ws_and_cont_fast(full, pos, limit)?;
        if pos >= limit {
            return None;
        }
        match full[pos] {
            b')' => return Some((out, pos + 1)),
            b',' => {
                pos += 1;
                if !reserved_multi {
                    reserved_multi = true;
                    let search_end = (pos + 32 * 1024).min(limit);
                    if let Some(close_off) = memchr::memchr(b')', &full[pos..search_end]) {
                        // Liberty's rectangular tables normally keep the same
                        // width across rows. Growth still handles ragged lists.
                        let rows =
                            memchr::memchr_iter(b'"', &full[pos..pos + close_off]).count() / 2;
                        let estimate = rows.saturating_mul(out.len()).min(close_off);
                        out.reserve_exact(estimate);
                    }
                }
            }
            b'"' => {
                pos += 1;
                loop {
                    while pos < limit && matches!(full[pos], b' ' | b',' | b'\t' | b'\n' | b'\r') {
                        pos += 1;
                    }
                    if pos >= limit {
                        return None;
                    }
                    let first = full[pos];
                    if first == b'"' {
                        pos += 1;
                        break;
                    }
                    if first == b'\\' {
                        return None;
                    }
                    let (val, next_pos) = parse_quoted_float_fast(full, pos, limit)?;
                    pos = next_pos;
                    if out.is_empty() {
                        if full[pos] == b'"' {
                            let after_q = skip_ws_and_cont_fast(full, pos + 1, limit)?;
                            if after_q < limit && full[after_q] == b')' {
                                return Some((vec![val], after_q + 1));
                            }
                        }
                        out.reserve(16);
                    }
                    out.push(val);
                }
            }
            _ => return None,
        }
    }
}

#[inline(always)]
pub(super) fn is_fast_ident_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

#[inline(always)]
pub(super) fn scan_simple_token_fast(
    full: &[u8],
    pos: usize,
    limit: usize,
) -> Option<(&[u8], usize)> {
    if pos >= limit {
        return None;
    }
    let first = full[pos];
    if first == b'"' {
        let start = pos + 1;
        let mut p = start;
        while p < limit {
            let b = full[p];
            if b == b'"' {
                return Some((&full[start..p], p + 1));
            }
            if b == b'\\' {
                return None;
            }
            p += 1;
        }
        None
    } else if first == b'\'' || first == b'\\' || first == b'#' || is_symbol(first) {
        None
    } else {
        let mut p = pos;
        while p < limit {
            let b = full[p];
            if b.is_ascii_whitespace()
                || is_symbol(b)
                || b == b'"'
                || b == b'\''
                || b == b'\\'
                || b == b'#'
                || (b == b'/' && p + 1 < limit && matches!(full[p + 1], b'/' | b'*'))
            {
                break;
            }
            p += 1;
        }
        if p == pos {
            None
        } else {
            Some((&full[pos..p], p))
        }
    }
}

/// Parse a parenthesized double-quoted Liberty float list directly into an
/// existing flat `out: &mut Vec<f64>` pool (zero allocations per vector!).
#[inline(always)]
fn parse_float_parens_into_pool(
    full: &[u8],
    mut pos: usize,
    limit: usize,
    out: &mut Vec<f64>,
) -> Option<usize> {
    loop {
        while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
            pos += 1;
        }
        if pos >= limit {
            return None;
        }
        let b = full[pos];
        if b == b'"' {
            pos += 1;
            loop {
                while pos < limit && matches!(full[pos], b' ' | b',' | b'\t' | b'\n' | b'\r') {
                    pos += 1;
                }
                if pos >= limit {
                    return None;
                }
                let first = full[pos];
                if first == b'"' {
                    pos += 1;
                    break;
                }
                if first == b'\\' {
                    return None;
                }
                let (val, next_pos) = parse_quoted_float_fast(full, pos, limit)?;
                pos = next_pos;
                out.push(val);
            }
        } else if b == b')' {
            return Some(pos + 1);
        } else if b == b',' {
            pos += 1;
        } else if b == b'\\' || b == b'#' || b == b'/' {
            pos = skip_ws_and_cont_fast(full, pos, limit)?;
        } else {
            return None;
        }
    }
}

/// Parse a single CCS `vector (...) { ... }` body directly into a flat
/// [`CcsVectorSet`] with zero per-vector heap allocations.
///
/// Requires canonical axis order (`index_1`, `index_2`, `index_3`, `values`,
/// with any subset omitted); returns `None` on out-of-order/duplicate axes or
/// unusual items so the container falls back to the general parser.
#[inline]
fn parse_vector_into_compact_set(
    full: &[u8],
    mut pos: usize,
    limit: usize,
    set: &mut CcsVectorSet,
    vtemplate: Option<&str>,
) -> Option<usize> {
    let data_start = u32::try_from(set.pool.len()).ok()?;
    let template_slot = match vtemplate {
        Some(name) => set.intern_template(name)?,
        None => 0,
    };

    let mut stage: u8 = 0; // 0: before index_1, 1: after index_1, 2: after index_2, 3: after index_3, 4: after values
    let mut index_1_len: u16 = 0;
    let mut index_2_len: u16 = 0;
    let mut index_3_len: u16 = 0;
    let mut values_len: u32 = 0;
    let mut flags: u16 = template_slot << 4;
    let mut reference_time: f64 = 0.0;

    loop {
        while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
            pos += 1;
        }
        if pos >= limit {
            return None;
        }
        match full[pos] {
            b'}' => {
                set.entries.push(CcsVectorEntry {
                    reference_time,
                    data_start,
                    values_len,
                    index_1_len,
                    index_2_len,
                    index_3_len,
                    flags_and_template: flags,
                });
                return Some(pos + 1);
            }
            b'i' if pos + 7 <= limit && &full[pos..pos + 6] == b"index_" => {
                let axis = full[pos + 6];
                pos += 7;
                if pos < limit && is_fast_ident_byte(full[pos]) {
                    return None;
                }
                while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
                    pos += 1;
                }
                if pos >= limit || full[pos] != b'(' {
                    return None;
                }
                let before = set.pool.len();
                let after_paren =
                    parse_float_parens_into_pool(full, pos + 1, limit, &mut set.pool)?;
                pos = after_paren;
                while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
                    pos += 1;
                }
                if pos < limit && full[pos] == b'{' {
                    return None;
                }
                let count = u16::try_from(set.pool.len() - before).ok()?;
                match axis {
                    b'1' if stage == 0 => {
                        index_1_len = count;
                        flags |= 0x1;
                        stage = 1;
                    }
                    b'2' if stage <= 1 => {
                        index_2_len = count;
                        flags |= 0x2;
                        stage = 2;
                    }
                    b'3' if stage <= 2 => {
                        index_3_len = count;
                        flags |= 0x4;
                        stage = 3;
                    }
                    _ => return None,
                }
                if pos < limit && full[pos] == b';' {
                    pos += 1;
                }
            }
            b'v' if stage <= 3 && pos + 6 <= limit && &full[pos..pos + 6] == b"values" => {
                pos += 6;
                if pos < limit && is_fast_ident_byte(full[pos]) {
                    return None;
                }
                while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
                    pos += 1;
                }
                if pos >= limit || full[pos] != b'(' {
                    return None;
                }
                let before = set.pool.len();
                let after_paren =
                    parse_float_parens_into_pool(full, pos + 1, limit, &mut set.pool)?;
                pos = after_paren;
                while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
                    pos += 1;
                }
                if pos < limit && full[pos] == b'{' {
                    return None;
                }
                values_len = u32::try_from(set.pool.len() - before).ok()?;
                stage = 4;
                if pos < limit && full[pos] == b';' {
                    pos += 1;
                }
            }
            b'r' if pos + 14 <= limit && &full[pos..pos + 14] == b"reference_time" => {
                pos += 14;
                if pos < limit && is_fast_ident_byte(full[pos]) {
                    return None;
                }
                while pos < limit && matches!(full[pos], b' ' | b'\t' | b'\n' | b'\r') {
                    pos += 1;
                }
                if pos >= limit || full[pos] != b':' {
                    return None;
                }
                let next = skip_ws_and_cont_fast(full, pos + 1, limit)?;
                let (tok, after_tok) = scan_simple_token_fast(full, next, limit)?;
                let after_ws = skip_ws_and_cont_fast(full, after_tok, limit)?;
                if after_ws >= limit || full[after_ws] != b';' {
                    return None;
                }
                if let Some(rt) = parse_ascii_f64(tok) {
                    reference_time = rt;
                    flags |= 0x8;
                } else {
                    flags &= !0x8;
                }
                pos = after_ws + 1;
            }
            b'\\' | b'#' | b'/' => {
                let next = skip_ws_and_cont_fast(full, pos, limit)?;
                if next == pos {
                    return None;
                }
                pos = next;
            }
            _ => return None,
        }
    }
}

/// Direct `&[u8]` fast-path parser for a Liberty timing / CCST / CCSN table body
/// (starting at the first byte inside `{`, stopping right after the matching `}`).
///
/// Bypasses `Lexer::next_token()`, `Option<Token>` lookahead, and `Cow` wrapping
/// across all nested `vector` sub-tables, packing CCS vectors into a flat
/// [`CcsVectorSet`] with zero per-vector heap allocations. On any unrecognized
/// construct, escape, or syntax error, returns `Err((name, template))` with zero
/// side effects so `Parser::parse_timing_table_body` can fall back cleanly to
/// the full lexer.
pub(crate) fn try_parse_timing_table_slice(
    full: &[u8],
    mut pos: usize,
    limit: usize,
    name: String,
    template: Option<String>,
) -> Result<(TimingTableData, usize), (String, Option<String>)> {
    let mut axes: [Option<Vec<f64>>; 3] = [None, None, None];
    let mut sigma_type: Option<String> = None;
    let mut values: Vec<f64> = Vec::new();
    let mut reference_time: Option<f64> = None;
    let mut compact_vectors = CcsVectorSet::default();
    let mut override_name: Option<String> = None;

    macro_rules! bail {
        () => {
            return Err((name, template))
        };
    }

    loop {
        let Some(next) = skip_ws_and_cont_fast(full, pos, limit) else {
            bail!();
        };
        pos = next;
        if pos >= limit {
            bail!();
        }
        if full[pos] == b'}' {
            let local_axes = axes.each_ref().map(Option::is_some);
            let [index_1, index_2, index_3] = axes.map(Option::unwrap_or_default);
            return Ok((
                TimingTableData {
                    name: override_name.unwrap_or(name),
                    sigma_type,
                    index_1,
                    index_2,
                    index_3,
                    values,
                    template,
                    axis_vars: [None, None, None],
                    reference_time,
                    vectors: Vec::new(),
                    compact_vectors,
                    local_axes,
                    shared_text: None,
                    shared_grid: None,
                    encoding: None,
                },
                pos + 1,
            ));
        }

        let ident_start = pos;
        while pos < limit && is_fast_ident_byte(full[pos]) {
            pos += 1;
        }
        if pos == ident_start {
            bail!();
        }
        let ident = &full[ident_start..pos];

        let Some(next) = skip_ws_and_cont_fast(full, pos, limit) else {
            bail!();
        };
        pos = next;
        if pos >= limit {
            bail!();
        }

        match ident {
            b"index_1" | b"index_2" | b"index_3" | b"values" => {
                if full[pos] != b'(' {
                    bail!();
                }
                let Some((parsed_vals, after_paren)) =
                    parse_float_parens_fast(full, pos + 1, limit)
                else {
                    bail!();
                };
                let Some(next) = skip_ws_and_cont_fast(full, after_paren, limit) else {
                    bail!();
                };
                pos = next;
                if pos < limit && full[pos] == b'{' {
                    bail!();
                }
                match ident {
                    b"index_1" => axes[0] = Some(parsed_vals),
                    b"index_2" => axes[1] = Some(parsed_vals),
                    b"index_3" => axes[2] = Some(parsed_vals),
                    b"values" => values = parsed_vals,
                    _ => {}
                }
                if pos < limit && full[pos] == b';' {
                    pos += 1;
                }
            }
            b"vector" => {
                if full[pos] != b'(' {
                    bail!();
                }
                let Some(next) = skip_ws_and_cont_fast(full, pos + 1, limit) else {
                    bail!();
                };
                pos = next;
                if pos >= limit {
                    bail!();
                }
                let vtemplate: Option<&str> = if full[pos] == b')' {
                    pos += 1;
                    None
                } else {
                    let Some((tok, after_tok)) = scan_simple_token_fast(full, pos, limit) else {
                        bail!();
                    };
                    let Ok(s) = std::str::from_utf8(tok) else {
                        bail!();
                    };
                    let Some(after_ws) = skip_ws_and_cont_fast(full, after_tok, limit) else {
                        bail!();
                    };
                    if after_ws >= limit || full[after_ws] != b')' {
                        bail!();
                    }
                    pos = after_ws + 1;
                    Some(s)
                };
                let Some(next) = skip_ws_and_cont_fast(full, pos, limit) else {
                    bail!();
                };
                pos = next;
                if pos >= limit || full[pos] != b'{' {
                    bail!();
                }
                if compact_vectors.is_empty() {
                    let is_ccst = name.starts_with("output_current_");
                    compact_vectors
                        .entries
                        .reserve(if is_ccst { 64 } else { 4 });
                    compact_vectors
                        .pool
                        .reserve(if is_ccst { 1536 } else { 64 });
                }
                let Some(after_vec) = parse_vector_into_compact_set(
                    full,
                    pos + 1,
                    limit,
                    &mut compact_vectors,
                    vtemplate,
                ) else {
                    bail!();
                };
                let Some(next) = skip_ws_and_cont_fast(full, after_vec, limit) else {
                    bail!();
                };
                pos = next;
                if pos < limit && full[pos] == b';' {
                    pos += 1;
                }
            }
            b"reference_time" => {
                if full[pos] != b':' {
                    bail!();
                }
                let Some(next) = skip_ws_and_cont_fast(full, pos + 1, limit) else {
                    bail!();
                };
                let Some((tok, after_tok)) = scan_simple_token_fast(full, next, limit) else {
                    bail!();
                };
                let Some(after_ws) = skip_ws_and_cont_fast(full, after_tok, limit) else {
                    bail!();
                };
                if after_ws >= limit || full[after_ws] != b';' {
                    bail!();
                }
                reference_time = parse_ascii_f64(tok);
                pos = after_ws + 1;
            }
            b"sigma_type" | b"driver_waveform_name" => {
                if full[pos] != b':' {
                    bail!();
                }
                let Some(next) = skip_ws_and_cont_fast(full, pos + 1, limit) else {
                    bail!();
                };
                let Some((tok, after_tok)) = scan_simple_token_fast(full, next, limit) else {
                    bail!();
                };
                let Ok(s) = std::str::from_utf8(tok) else {
                    bail!();
                };
                let Some(after_ws) = skip_ws_and_cont_fast(full, after_tok, limit) else {
                    bail!();
                };
                if after_ws >= limit || full[after_ws] != b';' {
                    bail!();
                }
                if ident == b"sigma_type" {
                    sigma_type = Some(s.to_owned());
                } else {
                    override_name = Some(s.to_owned());
                }
                pos = after_ws + 1;
            }
            _ => bail!(),
        }
    }
}

// ---------------------------------------------------------------------------
// 5. Speculative parallel Stage-1 cell-boundary scanner (inductively verified)
// ---------------------------------------------------------------------------

/// Minimum remaining slice size before engaging speculative parallel Stage-1
/// cell-boundary discovery.
pub(crate) const PARALLEL_SCAN_MIN_BYTES: usize = 4 * 1024 * 1024;
const PARALLEL_SCAN_MIN_CHUNK: usize = 2 * 1024 * 1024;

/// Locate a candidate top-level `cell (` line start at or after `from` within
/// `search_end`, verifying that only spaces/tabs precede `cell` on its line and
/// `(` follows optional spaces/tabs.
fn find_candidate_cell_split(full: &[u8], from: usize, search_end: usize) -> Option<usize> {
    let finder = memchr::memmem::Finder::new(b"cell");
    let mut cursor = from;
    while cursor < search_end {
        let off = finder.find(&full[cursor..search_end])?;
        let pos = cursor + off;
        cursor = pos + 4;
        // Must be preceded by start-of-line + optional spaces/tabs (rules out
        // `test_cell`, `scaled_cell`, `cell_rise`, etc.).
        if pos == 0 {
            continue;
        }
        let mut back = pos;
        let mut ok_prefix = false;
        while back > 0 {
            back -= 1;
            let b = full[back];
            if b == b'\n' {
                ok_prefix = true;
                break;
            }
            if b != b' ' && b != b'\t' && b != b'\r' {
                break;
            }
        }
        if !ok_prefix {
            continue;
        }
        // Must be followed by optional spaces/tabs then '('.
        let mut after = pos + 4;
        while after < search_end && matches!(full[after], b' ' | b'\t') {
            after += 1;
        }
        if after < search_end && full[after] == b'(' {
            return Some(pos);
        }
    }
    None
}

struct ChunkScanResult {
    cells: Vec<DeferredCell>,
    end_pos: usize,
    valid: bool,
}

fn scan_cell_chunk(
    full: &[u8],
    start: usize,
    chunk_end: usize,
    limit: usize,
    filter: Option<&CellFilter>,
    progress: Option<&super::ParseProgress>,
) -> ChunkScanResult {
    let mut cells = Vec::new();
    let mut pos = start;
    let mut valid = true;
    let mut cursor = progress.map(|p| super::ProgressCursor::new(p, &p.scanned, start));

    loop {
        if super::ParseProgress::is_cancelled(progress) {
            break;
        }
        let Ok(next_pos) = skip_ws_and_comments_slice(full, pos, limit) else {
            valid = false;
            break;
        };
        pos = next_pos;
        if pos >= chunk_end || pos >= limit {
            break;
        }
        if full[pos] == b'}' {
            break;
        }
        // Check for top-level `cell (...) { ... }`.
        if pos + 4 <= limit
            && &full[pos..pos + 4] == b"cell"
            && (pos + 4 == limit || !is_fast_ident_byte(full[pos + 4]))
        {
            let item_start = pos;
            let Ok(after_kw) = skip_ws_and_comments_slice(full, pos + 4, limit) else {
                valid = false;
                break;
            };
            if after_kw >= limit || full[after_kw] != b'(' {
                break;
            }
            let Ok(arg_start) = skip_ws_and_comments_slice(full, after_kw + 1, limit) else {
                valid = false;
                break;
            };
            let Some((tok, after_tok)) = scan_simple_token_fast(full, arg_start, limit) else {
                break;
            };
            let Ok(cell_name) = std::str::from_utf8(tok) else {
                break;
            };
            let Ok(after_arg) = skip_ws_and_comments_slice(full, after_tok, limit) else {
                valid = false;
                break;
            };
            if after_arg >= limit || full[after_arg] != b')' {
                break;
            }
            let Ok(before_brace) = skip_ws_and_comments_slice(full, after_arg + 1, limit) else {
                valid = false;
                break;
            };
            if before_brace >= limit || full[before_brace] != b'{' {
                break;
            }
            let body_start = before_brace + 1;
            let Ok(body_end) =
                skip_braces_with_progress(full, body_start, limit, 1, cursor.as_mut())
            else {
                // Leave `pos = item_start` so sequential parser re-parses and
                // reports the exact ParseError with line/column.
                valid = false;
                break;
            };
            if filter.is_none_or(|f| f.matches(cell_name)) {
                cells.push(DeferredCell {
                    name: cell_name.to_owned(),
                    item_start,
                    body_start,
                    body_end,
                });
            }
            pos = body_end;
            if let Ok(after_ws) = skip_ws_and_comments_slice(full, pos, limit)
                && after_ws < limit
                && full[after_ws] == b';'
            {
                pos = after_ws + 1;
            }
        } else {
            // Non-cell top-level item (e.g., template, scaled_cell, attribute):
            // stop cleanly at `pos` so `parse_library_body` handles it.
            break;
        }
    }
    if let Some(cursor) = cursor.as_mut() {
        let _ = cursor.publish(pos);
    }

    ChunkScanResult {
        cells,
        end_pos: pos,
        valid,
    }
}

/// Speculatively scan top-level `cell (...) { ... }` byte spans in parallel
/// starting from a proven top-level position `start_pos` inside `library { ... }`.
///
/// Each worker runs `skip_braces_fast` over its chunk; results are inductively
/// verified from chunk 0 so only chunks whose starting offset was proven exact
/// by the preceding chunk are accepted. Returns `(accepted_cells, verified_pos)`.
pub(super) fn parallel_scan_deferred_cells(
    full: &[u8],
    start_pos: usize,
    limit: usize,
    filter: Option<&CellFilter>,
    progress: Option<&super::ParseProgress>,
) -> (Vec<DeferredCell>, usize) {
    let remaining = limit.saturating_sub(start_pos);
    let max_chunks = crate::threads::budget().min(16);
    let n_chunks = (remaining / PARALLEL_SCAN_MIN_CHUNK).min(max_chunks);
    if n_chunks < 2 {
        let res = scan_cell_chunk(full, start_pos, limit, limit, filter, progress);
        return (res.cells, res.end_pos);
    }

    let mut splits = Vec::with_capacity(n_chunks + 1);
    splits.push(start_pos);
    let stride = remaining / n_chunks;
    for i in 1..n_chunks {
        let approx = start_pos + i * stride;
        let search_end = (approx + stride / 2).min(limit);
        if let Some(cand) = find_candidate_cell_split(full, approx, search_end)
            && cand > *splits.last().unwrap()
        {
            splits.push(cand);
        }
    }
    splits.push(limit);

    let chunk_count = splits.len() - 1;
    let results: Vec<ChunkScanResult> = crate::threads::install(|| {
        (0..chunk_count)
            .into_par_iter()
            .map(|k| scan_cell_chunk(full, splits[k], splits[k + 1], limit, filter, progress))
            .collect()
    });

    let total_est: usize = results.iter().map(|r| r.cells.len()).sum();
    let mut accepted = Vec::with_capacity(total_est);
    let mut verified_pos = start_pos;

    for (k, res) in results.into_iter().enumerate() {
        if k > 0 {
            let aligned = verified_pos == splits[k]
                || skip_ws_and_comments_slice(full, verified_pos, limit) == Ok(splits[k]);
            if !aligned {
                break;
            }
        }
        accepted.extend(res.cells);
        verified_pos = res.end_pos;
        if !res.valid {
            break;
        }
    }

    (accepted, verified_pos)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_ascii_f64_is_bit_exact_with_stdlib() {
        let cases = [
            "0",
            "-0",
            "0.0",
            "-0.0",
            "+0.0",
            "1",
            "-1",
            "0.000421",
            "-0.000389",
            "0.012345",
            "125.0",
            "1e-15",
            "-1.23456e-04",
            "9.87654321e+12",
            "1.0e-22",
            "1.0e+22",
            "1.0e-23",
            "1.0e+23",
            "1e-308",
            "1e-315",
            "1.7976931348623157e+308",
            "0.0000000000000000001",
            "123456789012345",
            "1234567890123456789",
            "0.12345678901234567",
            "9007199254740991",
            "9007199254740992",
            "9007199254740993",
            ".5",
            "-.25",
            "5.",
            "1.5E-03",
            "1.5e+03",
            "  -3.14159265  ",
        ];
        for s in cases {
            let expected: f64 = s.trim().parse().unwrap();
            let got = parse_ascii_f64(s.as_bytes()).unwrap_or_else(|| panic!("failed on {s:?}"));
            assert_eq!(
                got.to_bits(),
                expected.to_bits(),
                "bit mismatch on {s:?}: got={got:?} expected={expected:?}"
            );
        }
        assert!(parse_ascii_f64(b"").is_none());
        assert!(parse_ascii_f64(b"abc").is_none());
        assert!(parse_ascii_f64(b"1.2.3").is_none());
        assert!(parse_ascii_f64(b"1e").is_none());
    }

    #[test]
    fn parse_float_parens_slice_matches_legacy_on_escapes_comments_and_continuations() {
        let input = b"( \"0.1, 0.2\", \\\n  /* comment */ \"0.3, -4.5e-6\", // line\n  \"7.8\\\n9, 10\" ) ;";
        let (vals, after) = parse_float_parens_slice(input, 1, input.len()).unwrap();
        assert_eq!(vals, vec![0.1, 0.2, 0.3, -4.5e-6, 7.89, 10.0]);
        assert_eq!(&input[after..], b" ;");
    }

    #[test]
    fn skip_braces_fast_matches_scalar_at_all_64byte_alignments() {
        let body = concat!(
            "area : 1.5;\n",
            "pin (A) { direction : input; function : A'; /* } comment */ }\n",
            "pin (Y) {\n",
            "  timing () {\n",
            "    related_pin : \"A\";\n",
            "    cell_rise (t) {\n",
            "      values (\"0.1, 0.2\", \\\n",
            "              \"0.3, } inside quote {\", \\\n",
            "              \"escaped \\\" } \\\" quote\", \\\n",
            "              \"0.4, 0.5\"); # } hash comment\n",
            "    }\n",
            "    // } line comment\n",
            "    other : foo\\{bar;\n",
            "    single : ' } single quote ';\n",
            "  }\n",
            "}\n",
            "} trailing_after_cell"
        );
        for pad in 0..130 {
            let mut buf = vec![b' '; pad];
            buf.extend_from_slice(body.as_bytes());
            let scalar = skip_braces_scalar(&buf, 0, buf.len(), 1, None).unwrap();
            let fast = skip_braces_fast(&buf, 0, buf.len(), 1).unwrap();
            assert_eq!(fast, scalar, "mismatch at padding {pad}");
            assert_eq!(&buf[fast..], b" trailing_after_cell");
        }
    }

    #[test]
    fn fast_source_hash_agrees_between_sequential_and_parallel() {
        let data: Vec<u8> = (0..(HASH_CHUNK_BYTES * 3 + 12345))
            .map(|i| (i.wrapping_mul(31) ^ (i >> 7)) as u8)
            .collect();
        let seq = fast_source_hash(&data, false);
        let par = fast_source_hash(&data, true);
        assert_eq!(seq, par);
        let mut mutated = data.clone();
        mutated[HASH_CHUNK_BYTES + 42] ^= 1;
        assert_ne!(fast_source_hash(&mutated, true), par);
    }

    #[test]
    fn skip_braces_fast_matches_scalar_on_errors_at_all_64byte_alignments() {
        let cases = [
            "pin (A) { function : \"unterminated across 64 bytes",
            "pin (A) { /* unterminated block comment with } inside",
            "pin (A) { nested { missing close brace }",
        ];
        for body in cases {
            for pad in 0..70 {
                let mut buf = vec![b' '; pad];
                buf.extend_from_slice(body.as_bytes());
                let scalar_err = skip_braces_scalar(&buf, 0, buf.len(), 1, None).unwrap_err();
                let fast_err = skip_braces_fast(&buf, 0, buf.len(), 1).unwrap_err();
                assert_eq!(
                    fast_err.to_string(),
                    scalar_err.to_string(),
                    "error mismatch at pad {pad} on {body:?}"
                );
            }
        }
    }

    #[test]
    fn parse_quoted_float_fast_matches_stdlib_bit_exact() {
        let samples = [
            "0",
            "-0",
            "0.0",
            "-0.0",
            "+0.0",
            "0.005",
            "0.0005",
            "-0.055123",
            ".5",
            "-.25",
            "5.",
            "1e-22",
            "1e+22",
            "1e-23",
            "1e+23",
            "5e-324",
            "2.2250738585072014e-308",
            "1.7976931348623157e+308",
            "123456789012345",
            "1234567890123456",
            "0.1234567890123456789",
            "00000000000000000001.25",
            "-1.23456789012345e-07",
            "9007199254740991",
            "9007199254740992",
            "9007199254740993",
        ];
        for s in samples {
            let quoted = format!("\"{s}\"");
            let bytes = quoted.as_bytes();
            let (got, next) = parse_quoted_float_fast(bytes, 1, bytes.len())
                .unwrap_or_else(|| panic!("parse_quoted_float_fast failed on {s:?}"));
            assert_eq!(next, bytes.len() - 1);
            let expected: f64 = s.parse().unwrap();
            assert_eq!(
                got.to_bits(),
                expected.to_bits(),
                "bit mismatch on {s:?}: got={got:?} expected={expected:?}"
            );
        }
    }

    #[test]
    fn compact_ccs_vectors_match_streaming_parser_including_fallbacks() {
        let lib = r#"
library (ccs_parity) {
  time_unit : "1ns";
  voltage_unit : "1V";
  current_unit : "1mA";
  capacitive_load_unit (1, pf);
  output_current_template (ccst_t) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    variable_3 : time;
    index_1 ("0.01");
    index_2 ("0.02");
  }
  output_current_template (ccsn_t) {
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    variable_3 : time;
  }
  cell (C1) {
    pin (Y) {
      direction : output;
      timing () {
        related_pin : "A";
        output_current_rise () {
          vector (ccst_t) {
            reference_time : 0.0052;
            index_1 ("0.005");
            index_2 ("0.0005");
            index_3 ("0.01, 0.02, 0.03");
            values ("-0.1, -0.2, -0.3");
          }
          vector (ccst_t) {
            /* missing index_1 & index_2: must inherit from template! */
            index_3 ("0.04, 0.05");
            values ("-0.4, -0.5");
          }
        }
        output_current_fall () {
          vector (ccst_t) {
            /* out-of-order axes: triggers fallback to general lexer cleanly */
            values ("0.1, 0.2");
            index_3 ("0.01, 0.02");
            index_2 ("0.001");
            index_1 ("0.005");
          }
        }
        ccsn_first_stage () {
          output_voltage_rise () {
            vector (ccsn_t) {
              index_1 ("0.005");
              index_2 ("0.0005");
              index_3 ("0.002, 0.008");
              values ("0.0, 0.8");
            }
          }
          output_voltage_fall () {
            vector (ccsn_t) {
              index_1 ("0.005");
              index_2 ("0.0005");
              index_3 ("0.002, 0.008");
              values ("0.8, 0.0");
            }
          }
        }
      }
    }
  }
}
"#;
        let stream_doc =
            super::super::Parser::new(Box::new(std::io::Cursor::new(lib.as_bytes())), None, false)
                .unwrap()
                .parse_document()
                .unwrap();
        let slice_doc = super::super::parse_slice_document(
            lib.as_bytes(),
            None,
            super::super::TableLoading::raw(),
            false,
            None,
            true,
        )
        .unwrap();

        let s_arc = &stream_doc.cells[0].pins[0].timing_arcs[0];
        let f_arc = &slice_doc.cells[0].pins[0].timing_arcs[0];

        // Compact path used for canonical output_current_rise
        assert!(f_arc.tables[0].vectors.is_empty());
        assert_eq!(f_arc.tables[0].compact_vectors.len(), 2);
        let materialized = f_arc.tables[0].compact_vectors.materialize_all();
        assert_eq!(materialized.len(), s_arc.tables[0].vectors.len());
        for (got, exp) in materialized.iter().zip(s_arc.tables[0].vectors.iter()) {
            assert_eq!(got.name, exp.name);
            assert_eq!(got.template, exp.template);
            assert_eq!(got.axis_vars, exp.axis_vars);
            assert_eq!(got.reference_time, exp.reference_time);
            assert_eq!(got.index_1, exp.index_1);
            assert_eq!(got.index_2, exp.index_2);
            assert_eq!(got.index_3, exp.index_3);
            assert_eq!(got.values, exp.values);
        }

        // Out-of-order output_current_fall fell back cleanly to `vectors`
        assert!(f_arc.tables[1].compact_vectors.is_empty());
        assert_eq!(f_arc.tables[1].vectors.len(), 1);
        assert_eq!(f_arc.tables[1].vectors[0].values, vec![0.1, 0.2]);
        assert_eq!(f_arc.tables[1].vectors[0].index_1, vec![0.005]);

        // CCSN output_voltage_rise/fall compact parity
        let s_stage = &s_arc.ccsn_stages[0];
        let f_stage = &f_arc.ccsn_stages[0];
        assert_eq!(f_stage.compact_output_voltage_rise.len(), 1);
        let rise_mat = f_stage.compact_output_voltage_rise.materialize_one(0);
        assert_eq!(rise_mat.axis_vars, s_stage.output_voltage_rise[0].axis_vars);
        assert_eq!(rise_mat.values, s_stage.output_voltage_rise[0].values);
        let fall_mat = f_stage.compact_output_voltage_fall.materialize_one(0);
        assert_eq!(fall_mat.values, s_stage.output_voltage_fall[0].values);
    }

    #[test]
    fn parallel_stage1_scan_handles_comments_strings_late_templates_and_errors() {
        use std::fmt::Write as _;

        // Build a > 4 MiB library so `parallel_scan_deferred_cells` activates.
        let mut lib = String::with_capacity(5 * 1024 * 1024);
        lib.push_str(
            "library (par_stage1) {\n  time_unit : \"1ns\";\n  voltage_unit : \"1V\";\n  current_unit : \"1mA\";\n",
        );
        let pad_vals = "\"0.001, 0.002, 0.003, 0.004, 0.005, 0.006, 0.007, 0.008\"";
        let mut cell_body = String::new();
        for _ in 0..80 {
            let _ = writeln!(
                cell_body,
                "          vector (late_tmpl) {{ index_1 (\"0.01\"); index_2 (\"0.02\"); index_3 ({pad_vals}); values ({pad_vals}); }}"
            );
        }
        // ~350 cells * ~14 KB ~= 4.9 MiB
        for i in 0..350 {
            if i == 120 {
                // Adversarial fake cell inside a block comment right near a split point!
                lib.push_str("  /*\n  cell (FAKE_IN_COMMENT) {\n    area : 99.0;\n  }\n  */\n");
            }
            if i == 240 {
                // Non-cell top-level item (`scaled_cell`) in the middle of cells!
                lib.push_str("  scaled_cell (SCALED_MID, slow) { area : 2.0; }\n");
            }
            let _ = writeln!(
                lib,
                "  cell (C{i:04}) {{\n    area : {i}.5;\n    comment : \"\\n  cell (FAKE_IN_STRING) {{ }}\";\n    pin (Y) {{\n      direction : output;\n      timing () {{\n        related_pin : \"A\";\n        output_current_rise () {{\n{cell_body}        }}\n      }}\n    }}\n  }}"
            );
        }
        // Template declared AFTER all cells!
        lib.push_str(
            "  output_current_template (late_tmpl) {\n    variable_1 : input_net_transition;\n    variable_2 : total_output_net_capacitance;\n    variable_3 : time;\n  }\n}\n",
        );
        assert!(lib.len() > PARALLEL_SCAN_MIN_BYTES);

        let bytes = lib.as_bytes();
        let seq = super::super::parse_slice_document(
            bytes,
            None,
            super::super::TableLoading::raw(),
            false,
            None,
            true,
        )
        .unwrap();
        let par = super::super::parse_slice_document(
            bytes,
            None,
            super::super::TableLoading::raw(),
            true,
            None,
            true,
        )
        .unwrap();

        assert_eq!(par.cells.len(), 350);
        assert_eq!(seq.cells.len(), 350);
        assert_eq!(par.scaled_cells.len(), 1);
        assert_eq!(par.scaled_cells[0].0, "slow");
        assert_eq!(par.scaled_cells[0].1.name, "SCALED_MID");
        assert_eq!(par.source_hash, seq.source_hash);

        for (p, s) in par.cells.iter().zip(seq.cells.iter()) {
            assert_eq!(p.name, s.name);
            assert_eq!(p.area, s.area);
            let pt = &p.pins[0].timing_arcs[0].tables[0];
            let st = &s.pins[0].timing_arcs[0].tables[0];
            assert_eq!(pt.compact_vectors.len(), 80);
            assert_eq!(
                pt.compact_vectors.materialize_one(0).axis_vars,
                [
                    Some("input_net_transition".to_string()),
                    Some("total_output_net_capacitance".to_string()),
                    Some("time".to_string()),
                ]
            );
            assert_eq!(
                pt.compact_vectors.materialize_one(0).values,
                st.compact_vectors.materialize_one(0).values
            );
        }

        // Empty-match filter must not loop or fail.
        let empty_filter = CellFilter::Names(["DOES_NOT_EXIST".to_string()].into_iter().collect());
        let filtered = super::super::parse_slice_document(
            bytes,
            Some(&empty_filter),
            super::super::TableLoading::raw(),
            true,
            None,
            true,
        )
        .unwrap();
        assert!(filtered.cells.is_empty());

        // Error parity across seq and par:
        // 1) Syntax error inside a cell body mid-file (balanced braces)
        let mut broken_syntax = lib.clone();
        let target = "cell (C0200) {";
        let idx = broken_syntax.find(target).unwrap();
        broken_syntax.replace_range(idx..idx + target.len(), "cell (C0200) { bad_tok ;");
        let seq_err = super::super::parse_slice_document(
            broken_syntax.as_bytes(),
            None,
            super::super::TableLoading::raw(),
            false,
            None,
            true,
        )
        .unwrap_err();
        let par_err = super::super::parse_slice_document(
            broken_syntax.as_bytes(),
            None,
            super::super::TableLoading::raw(),
            true,
            None,
            true,
        )
        .unwrap_err();
        assert_eq!(par_err.to_string(), seq_err.to_string());

        // 2) Unterminated block comment mid-file
        let mut broken_comment = lib.clone();
        let idx = broken_comment.find(target).unwrap();
        broken_comment.replace_range(idx..idx + target.len(), "cell (C0200) { /* unterminated");
        let seq_err = super::super::parse_slice_document(
            broken_comment.as_bytes(),
            None,
            super::super::TableLoading::raw(),
            false,
            None,
            true,
        )
        .unwrap_err();
        let par_err = super::super::parse_slice_document(
            broken_comment.as_bytes(),
            None,
            super::super::TableLoading::raw(),
            true,
            None,
            true,
        )
        .unwrap_err();
        assert_eq!(par_err.to_string(), seq_err.to_string());

        // 3) Extra '}' closing library early mid-file
        let mut broken_brace = lib.clone();
        let idx = broken_brace.find(target).unwrap();
        broken_brace.insert_str(idx, "}\n");
        let seq_err = super::super::parse_slice_document(
            broken_brace.as_bytes(),
            None,
            super::super::TableLoading::raw(),
            false,
            None,
            true,
        )
        .unwrap_err();
        let par_err = super::super::parse_slice_document(
            broken_brace.as_bytes(),
            None,
            super::super::TableLoading::raw(),
            true,
            None,
            true,
        )
        .unwrap_err();
        assert_eq!(par_err.to_string(), seq_err.to_string());
    }
}
