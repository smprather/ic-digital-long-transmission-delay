//! Streaming LEF/DEF tokenizer shared by both native backends.
//!
//! The hot paths scan the read buffer as slices (memchr for record ends, a
//! byte-class table for word ends) instead of one byte per call; at hundreds
//! of MB per design the per-byte calls were the dominant cost of every DEF
//! query.

use memchr::{memchr, memchr2, memchr3};
use std::io::{self, Read};
use std::path::Path;

const LEXER_BUF_SIZE: usize = 1024 * 1024;

pub struct Token {
    pub text: String,
    pub offset: u64,
    quoted: bool,
}

impl Token {
    pub(crate) fn is_keyword(&self, keyword: &str) -> bool {
        !self.quoted && self.text.eq_ignore_ascii_case(keyword)
    }
}

pub fn open_input(path: &Path) -> io::Result<Box<dyn Read + Send>> {
    Ok(crate::input::open(path)?)
}

/// Word boundaries and the escape marker. A plus inside a word is literal.
const WORD_END: [bool; 256] = {
    let mut table = [false; 256];
    let ends = b" \t\n\r\x0c();#\\";
    let mut index = 0;
    while index < ends.len() {
        table[ends[index] as usize] = true;
        index += 1;
    }
    table
};

/// Single-pass SIMD finder for the first byte in `{ ';', '"', '#', '\\' }`.
/// Replaces the double `memchr3(b';', b'"', b'#')` + `memchr(b'\\')` scan on
/// every DEF record.
#[inline]
pub(crate) fn find_delim4(chunk: &[u8]) -> Option<usize> {
    #[cfg(target_arch = "x86_64")]
    {
        if chunk.len() >= 32 && is_x86_feature_detected!("avx2") {
            // SAFETY: AVX2 support verified above.
            return unsafe { find_delim4_avx2(chunk) };
        }
    }
    let d3 = memchr3(b';', b'"', b'#', chunk);
    memchr(b'\\', &chunk[..d3.unwrap_or(chunk.len())]).or(d3)
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn find_delim4_avx2(chunk: &[u8]) -> Option<usize> {
    use std::arch::x86_64::*;

    let v_semi = _mm256_set1_epi8(b';' as i8);
    let v_quote = _mm256_set1_epi8(b'"' as i8);
    let v_hash = _mm256_set1_epi8(b'#' as i8);
    let v_bs = _mm256_set1_epi8(b'\\' as i8);

    let len = chunk.len();
    let ptr = chunk.as_ptr();
    let mut i = 0usize;

    while i + 32 <= len {
        // SAFETY: `i + 32 <= len`.
        let v = unsafe { _mm256_loadu_si256(ptr.add(i) as *const __m256i) };
        let m0 = _mm256_or_si256(_mm256_cmpeq_epi8(v, v_semi), _mm256_cmpeq_epi8(v, v_quote));
        let m1 = _mm256_or_si256(_mm256_cmpeq_epi8(v, v_hash), _mm256_cmpeq_epi8(v, v_bs));
        let mask = _mm256_movemask_epi8(_mm256_or_si256(m0, m1)) as u32;
        if mask != 0 {
            return Some(i + mask.trailing_zeros() as usize);
        }
        i += 32;
    }

    if i < len {
        let tail = &chunk[i..];
        let d3 = memchr3(b';', b'"', b'#', tail);
        return memchr(b'\\', &tail[..d3.unwrap_or(tail.len())])
            .or(d3)
            .map(|off| i + off);
    }
    None
}

/// Single-pass SIMD finder for the first byte in `{ ';', '"', '#', '\\', '+' }`.
/// Prevents quadratic buffer rescans when skipping connection lists that contain
/// frequent backslash escapes (`\[0\]`) before a distant `+` routing clause.
#[inline]
pub(crate) fn find_delim5(chunk: &[u8]) -> Option<usize> {
    #[cfg(target_arch = "x86_64")]
    {
        if chunk.len() >= 32 && is_x86_feature_detected!("avx2") {
            // SAFETY: AVX2 support verified above.
            return unsafe { find_delim5_avx2(chunk) };
        }
    }
    let d3 = memchr3(b';', b'"', b'#', chunk);
    let prefix = &chunk[..d3.unwrap_or(chunk.len())];
    memchr2(b'\\', b'+', prefix).or(d3)
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn find_delim5_avx2(chunk: &[u8]) -> Option<usize> {
    use std::arch::x86_64::*;

    let v_semi = _mm256_set1_epi8(b';' as i8);
    let v_quote = _mm256_set1_epi8(b'"' as i8);
    let v_hash = _mm256_set1_epi8(b'#' as i8);
    let v_bs = _mm256_set1_epi8(b'\\' as i8);
    let v_plus = _mm256_set1_epi8(b'+' as i8);

    let len = chunk.len();
    let ptr = chunk.as_ptr();
    let mut i = 0usize;

    while i + 32 <= len {
        // SAFETY: `i + 32 <= len`.
        let v = unsafe { _mm256_loadu_si256(ptr.add(i) as *const __m256i) };
        let m0 = _mm256_or_si256(_mm256_cmpeq_epi8(v, v_semi), _mm256_cmpeq_epi8(v, v_quote));
        let m1 = _mm256_or_si256(_mm256_cmpeq_epi8(v, v_hash), _mm256_cmpeq_epi8(v, v_bs));
        let m2 = _mm256_cmpeq_epi8(v, v_plus);
        let mask = _mm256_movemask_epi8(_mm256_or_si256(_mm256_or_si256(m0, m1), m2)) as u32;
        if mask != 0 {
            return Some(i + mask.trailing_zeros() as usize);
        }
        i += 32;
    }

    if i < len {
        let tail = &chunk[i..];
        let d3 = memchr3(b';', b'"', b'#', tail);
        let prefix = &tail[..d3.unwrap_or(tail.len())];
        return memchr2(b'\\', b'+', prefix).or(d3).map(|off| i + off);
    }
    None
}

/// Count `(` and `)` bytes in `chunk` in a single AVX2 pass.
#[inline]
fn count_parens(chunk: &[u8]) -> (usize, usize) {
    #[cfg(target_arch = "x86_64")]
    {
        if chunk.len() >= 32 && is_x86_feature_detected!("avx2") {
            // SAFETY: AVX2 support verified above.
            return unsafe { count_parens_avx2(chunk) };
        }
    }
    (
        memchr::memchr_iter(b'(', chunk).count(),
        memchr::memchr_iter(b')', chunk).count(),
    )
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2")]
unsafe fn count_parens_avx2(chunk: &[u8]) -> (usize, usize) {
    use std::arch::x86_64::*;

    let v_open = _mm256_set1_epi8(b'(' as i8);
    let v_close = _mm256_set1_epi8(b')' as i8);
    let len = chunk.len();
    let ptr = chunk.as_ptr();
    let mut i = 0usize;
    let mut opens = 0usize;
    let mut closes = 0usize;

    while i + 32 <= len {
        // SAFETY: `i + 32 <= len`.
        let v = unsafe { _mm256_loadu_si256(ptr.add(i) as *const __m256i) };
        let mo = _mm256_movemask_epi8(_mm256_cmpeq_epi8(v, v_open)) as u32;
        let mc = _mm256_movemask_epi8(_mm256_cmpeq_epi8(v, v_close)) as u32;
        opens += mo.count_ones() as usize;
        closes += mc.count_ones() as usize;
        i += 32;
    }

    for &b in &chunk[i..] {
        opens += usize::from(b == b'(');
        closes += usize::from(b == b')');
    }
    (opens, closes)
}

pub struct Lexer<R: Read> {
    reader: R,
    buffer: Vec<u8>,
    pos: usize,
    end: usize,
    /// File offset of `buffer[0]`.
    base: u64,
}

impl<R: Read> Lexer<R> {
    pub fn new(reader: R) -> Self {
        Self::with_buffer_limit(reader, LEXER_BUF_SIZE)
    }

    pub(crate) fn with_buffer_limit(reader: R, limit: usize) -> Self {
        Self {
            reader,
            buffer: vec![0; limit.clamp(1, LEXER_BUF_SIZE)],
            pos: 0,
            end: 0,
            base: 0,
        }
    }

    pub(crate) fn byte_offset(&self) -> u64 {
        self.base + self.pos as u64
    }

    pub(crate) fn with_base_offset(mut self, base: u64) -> Self {
        self.base = base;
        self
    }

    pub fn next_token(&mut self) -> io::Result<Option<Token>> {
        let mut scratch = Vec::with_capacity(16);
        let Some((offset, quoted)) = self.next_token_into(&mut scratch)? else {
            return Ok(None);
        };
        Ok(Some(Token {
            text: into_text(scratch),
            offset,
            quoted,
        }))
    }

    /// Zero-allocation tokenizer: writes the next token's bytes into `out`
    /// (clearing it first) and returns `Ok(Some((offset, quoted)))`.
    pub(crate) fn next_token_into(&mut self, out: &mut Vec<u8>) -> io::Result<Option<(u64, bool)>> {
        out.clear();
        loop {
            while self.pos < self.end && self.buffer[self.pos].is_ascii_whitespace() {
                self.pos += 1;
            }
            if self.pos >= self.end && !self.refill()? {
                return Ok(None);
            }
            let byte = self.buffer[self.pos];
            if byte.is_ascii_whitespace() {
                self.pos += 1;
                continue;
            }
            if byte == b'#' {
                self.pos += 1;
                self.skip_comment()?;
                continue;
            }
            let offset = self.base + self.pos as u64;
            self.pos += 1;
            if matches!(byte, b'+' | b'-') {
                if let Some((next, _)) = self.next_byte()? {
                    self.unread();
                    if next.is_ascii_digit() || next == b'.' {
                        self.read_word_into(byte, out)?;
                        return Ok(Some((offset, false)));
                    }
                }
                out.push(byte);
                return Ok(Some((offset, false)));
            }
            if matches!(byte, b'(' | b')' | b';') {
                out.push(byte);
                return Ok(Some((offset, false)));
            }
            if byte == b'"' {
                self.read_quoted_into(out)?;
                return Ok(Some((offset, true)));
            }
            self.read_word_into(byte, out)?;
            return Ok(Some((offset, false)));
        }
    }

    fn read_word_into(&mut self, first: u8, bytes: &mut Vec<u8>) -> io::Result<()> {
        bytes.push(first);
        if first == b'\\' {
            self.copy_escaped_byte(Some(bytes))?;
        }
        loop {
            if self.pos >= self.end && !self.refill()? {
                break;
            }
            let chunk = &self.buffer[self.pos..self.end];
            let length = chunk
                .iter()
                .position(|&byte| WORD_END[byte as usize])
                .unwrap_or(chunk.len());
            bytes.extend_from_slice(&chunk[..length]);
            self.pos += length;
            if self.pos < self.end {
                // The delimiter stays unread, except a comment, which ends
                // the word and is consumed with it.
                match self.buffer[self.pos] {
                    b'#' => {
                        self.pos += 1;
                        self.skip_comment()?;
                    }
                    b'\\' => {
                        self.pos += 1;
                        bytes.push(b'\\');
                        self.copy_escaped_byte(Some(bytes))?;
                        continue;
                    }
                    _ => {}
                }
                break;
            }
        }
        Ok(())
    }

    fn read_quoted_into(&mut self, bytes: &mut Vec<u8>) -> io::Result<()> {
        loop {
            if self.pos >= self.end && !self.refill()? {
                break;
            }
            let chunk = &self.buffer[self.pos..self.end];
            match memchr2(b'"', b'\\', chunk) {
                Some(index) => {
                    let delimiter = chunk[index];
                    bytes.extend_from_slice(&chunk[..index]);
                    self.pos += index + 1;
                    if delimiter == b'"' {
                        break;
                    }
                    bytes.push(b'\\');
                    self.copy_escaped_byte(Some(bytes))?;
                }
                None => {
                    bytes.extend_from_slice(chunk);
                    self.pos = self.end;
                }
            }
        }
        Ok(())
    }

    /// Zero-allocation fast path for finding the next `-` record start inside a
    /// `-`-record DEF section, consuming `END <section>` and returning `None`
    /// at the section end.
    pub(crate) fn next_record_start(
        &mut self,
        section: &str,
        strict: bool,
    ) -> io::Result<Option<u64>> {
        let mut scratch = Vec::new();
        loop {
            while self.pos < self.end && self.buffer[self.pos].is_ascii_whitespace() {
                self.pos += 1;
            }
            if self.pos + 1 < self.end {
                let b = self.buffer[self.pos];
                if b == b'-' {
                    let next = self.buffer[self.pos + 1];
                    if !(next.is_ascii_digit() || next == b'.') {
                        let offset = self.base + self.pos as u64;
                        self.pos += 1;
                        return Ok(Some(offset));
                    }
                }
            }
            let Some((offset, quoted)) = self.next_token_into(&mut scratch)? else {
                if strict {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        format!("expected END {section}"),
                    ));
                }
                return Ok(None);
            };
            if !quoted && scratch.as_slice() == b"-" {
                return Ok(Some(offset));
            }
            if !quoted && scratch.eq_ignore_ascii_case(b"END") {
                let Some((_, sec_quoted)) = self.next_token_into(&mut scratch)? else {
                    return if strict {
                        Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!("expected END {section}"),
                        ))
                    } else {
                        Ok(None)
                    };
                };
                if !sec_quoted && scratch.eq_ignore_ascii_case(section.as_bytes()) {
                    return Ok(None);
                }
                if strict {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        format!("expected END {section}"),
                    ));
                }
                return Ok(None);
            }
            if strict {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("expected DEF {section} record at byte {offset}"),
                ));
            }
        }
    }

    /// Skip an entire `-`-record DEF section (e.g. `COMPONENTS`, `SPECIALNETS`,
    /// `NETS`, `FILLS`, `PINS`) up through `END <section>` using single-pass
    /// AVX2 delimiter scanning and zero per-record heap allocations.
    pub(crate) fn skip_section_fast(&mut self, section: &str) -> io::Result<()> {
        let mut scratch = Vec::new();
        loop {
            while self.pos < self.end && self.buffer[self.pos].is_ascii_whitespace() {
                self.pos += 1;
            }
            while self.pos + 1 < self.end
                && self.buffer[self.pos] == b'-'
                && !(self.buffer[self.pos + 1].is_ascii_digit()
                    || self.buffer[self.pos + 1] == b'.')
            {
                self.pos += 1;
                if let Some(idx) = find_delim4(&self.buffer[self.pos..self.end])
                    && self.buffer[self.pos + idx] == b';'
                {
                    self.pos += idx + 1;
                } else {
                    self.scan_record(None, false)?;
                }
                while self.pos < self.end && self.buffer[self.pos].is_ascii_whitespace() {
                    self.pos += 1;
                }
            }
            let Some((offset, quoted)) = self.next_token_into(&mut scratch)? else {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("expected END {section}"),
                ));
            };
            if !quoted && scratch.as_slice() == b"-" {
                self.scan_record(None, false)?;
                continue;
            }
            if !quoted && scratch.eq_ignore_ascii_case(b"END") {
                if self
                    .next_token_into(&mut scratch)?
                    .is_some_and(|(_, q)| !q && scratch.eq_ignore_ascii_case(section.as_bytes()))
                {
                    return Ok(());
                }
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("expected END {section}"),
                ));
            }
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("expected DEF {section} record at byte {offset}"),
            ));
        }
    }

    /// Read up to `max_items` `- ... ;` records of `section` directly into a
    /// flat contiguous `data` buffer + `(start, end, file_offset)` `spans`,
    /// with zero per-record heap allocations and single-pass AVX2 delimiter
    /// scanning. Returns `Ok(true)` when `END <section>` is reached.
    pub(crate) fn read_records_into_flat_batch(
        &mut self,
        max_items: usize,
        section: &str,
        strict: bool,
        data: &mut Vec<u8>,
        spans: &mut Vec<(usize, usize, u64)>,
    ) -> io::Result<bool> {
        const MAX_BATCH_BYTES: usize = 64 * 1024 * 1024;
        let mut scratch = Vec::new();
        while spans.len() < max_items && data.len() < MAX_BATCH_BYTES {
            while self.pos < self.end && self.buffer[self.pos].is_ascii_whitespace() {
                self.pos += 1;
            }
            while spans.len() < max_items
                && data.len() < MAX_BATCH_BYTES
                && self.pos + 1 < self.end
                && self.buffer[self.pos] == b'-'
                && !(self.buffer[self.pos + 1].is_ascii_digit()
                    || self.buffer[self.pos + 1] == b'.')
            {
                let offset = self.base + self.pos as u64;
                self.pos += 1;
                let start = data.len();
                data.push(b'-');
                if let Some(idx) = find_delim4(&self.buffer[self.pos..self.end])
                    && self.buffer[self.pos + idx] == b';'
                {
                    data.extend_from_slice(&self.buffer[self.pos..self.pos + idx]);
                    self.pos += idx + 1;
                } else {
                    self.scan_record(Some(data), false)?;
                }
                spans.push((start, data.len(), offset));
                while self.pos < self.end && self.buffer[self.pos].is_ascii_whitespace() {
                    self.pos += 1;
                }
            }
            if spans.len() >= max_items || data.len() >= MAX_BATCH_BYTES {
                return Ok(false);
            }
            let Some((offset, quoted)) = self.next_token_into(&mut scratch)? else {
                return Err(io::Error::new(
                    if strict {
                        io::ErrorKind::InvalidData
                    } else {
                        io::ErrorKind::UnexpectedEof
                    },
                    if strict {
                        format!("expected END {section}")
                    } else {
                        format!("missing END {section}")
                    },
                ));
            };
            if !quoted && scratch.as_slice() == b"-" {
                let start = data.len();
                data.push(b'-');
                self.scan_record(Some(data), false)?;
                spans.push((start, data.len(), offset));
                continue;
            }
            if !quoted && scratch.eq_ignore_ascii_case(b"END") {
                let is_section = self
                    .next_token_into(&mut scratch)?
                    .is_some_and(|(_, q)| !q && scratch.eq_ignore_ascii_case(section.as_bytes()));
                if is_section {
                    return Ok(true);
                }
                return Err(io::Error::new(
                    if strict {
                        io::ErrorKind::InvalidData
                    } else {
                        io::ErrorKind::UnexpectedEof
                    },
                    if strict {
                        format!("expected END {section}")
                    } else {
                        format!("missing END {section}")
                    },
                ));
            }
            if strict {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("expected DEF {section} record at byte {offset}"),
                ));
            }
        }
        Ok(false)
    }

    fn copy_escaped_byte(&mut self, out: Option<&mut Vec<u8>>) -> io::Result<()> {
        if let Some((byte, _)) = self.next_byte()?
            && let Some(out) = out
        {
            out.push(byte);
        }
        Ok(())
    }

    fn skip_comment(&mut self) -> io::Result<()> {
        loop {
            if self.pos >= self.end && !self.refill()? {
                return Ok(());
            }
            match memchr(b'\n', &self.buffer[self.pos..self.end]) {
                Some(index) => {
                    self.pos += index + 1;
                    return Ok(());
                }
                None => self.pos = self.end,
            }
        }
    }

    fn next_byte(&mut self) -> io::Result<Option<(u8, u64)>> {
        if self.pos >= self.end && !self.refill()? {
            return Ok(None);
        }
        let byte = self.buffer[self.pos];
        let offset = self.base + self.pos as u64;
        self.pos += 1;
        Ok(Some((byte, offset)))
    }

    /// Step back over the byte `next_byte` just returned. Always valid: a
    /// refill happens only when the buffer is exhausted, so the byte just
    /// read is still at `pos - 1`.
    fn unread(&mut self) {
        self.pos -= 1;
    }

    /// Read the next chunk. Returns `false` at end of input.
    fn refill(&mut self) -> io::Result<bool> {
        self.base += self.end as u64;
        self.pos = 0;
        self.end = 0;
        loop {
            match self.reader.read(&mut self.buffer) {
                Ok(count) => {
                    self.end = count;
                    return Ok(count > 0);
                }
                Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
                Err(err) => return Err(err),
            }
        }
    }

    /// Append the rest of a `;`-terminated record to `out`, without the `;`.
    /// Quoted text is copied verbatim; a `#` comment becomes one space.
    pub fn read_until_semicolon(&mut self, out: &mut Vec<u8>) -> io::Result<()> {
        self.scan_record(Some(out), false).map(|_| ())
    }

    /// Consume the rest of a `;`-terminated record without copying it.
    pub fn skip_until_semicolon(&mut self) -> io::Result<()> {
        self.scan_record(None, false).map(|_| ())
    }

    /// Like `read_until_semicolon`, but stop after the first `+` outside
    /// quotes and outside parentheses (`( inst pin + SYNTHESIZED )` is part of
    /// the connection list). Returns `true` when it stopped at a `+`: the
    /// record continues and the caller must consume the rest.
    pub fn read_until_plus_or_semicolon(&mut self, out: &mut Vec<u8>) -> io::Result<bool> {
        self.scan_record(Some(out), true)
    }

    /// Skip a record's connection list without copying it.
    pub(crate) fn skip_until_plus_or_semicolon(&mut self) -> io::Result<bool> {
        self.scan_record(None, true)
    }

    fn scan_record(
        &mut self,
        mut out: Option<&mut Vec<u8>>,
        stop_at_plus: bool,
    ) -> io::Result<bool> {
        let mut in_quote = false;
        let mut in_comment = false;
        let mut depth = 0usize;
        let mut previous = None;
        loop {
            if self.pos >= self.end && !self.refill()? {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "unterminated component record",
                ));
            }
            let chunk = &self.buffer[self.pos..self.end];
            if in_comment {
                match memchr(b'\n', chunk) {
                    Some(index) => {
                        self.pos += index + 1;
                        in_comment = false;
                        previous = Some(b' ');
                        if let Some(out) = out.as_deref_mut() {
                            out.push(b' ');
                        }
                    }
                    None => self.pos = self.end,
                }
                continue;
            }
            if in_quote {
                let hit = memchr2(b'"', b'\\', chunk);
                let length = hit.map_or(chunk.len(), |index| index + 1);
                let delimiter = hit.map(|index| chunk[index]);
                if let Some(out) = out.as_deref_mut() {
                    out.extend_from_slice(&chunk[..length]);
                }
                self.pos += length;
                if delimiter == Some(b'\\') {
                    self.copy_escaped_byte(out.as_deref_mut())?;
                } else if delimiter == Some(b'"') {
                    in_quote = false;
                    previous = Some(b'"');
                }
                continue;
            }
            let hit = if stop_at_plus {
                find_delim5(chunk)
            } else {
                find_delim4(chunk)
            };
            let skipped = &chunk[..hit.unwrap_or(chunk.len())];
            if stop_at_plus {
                let (opens, closes) = count_parens(skipped);
                depth = (depth + opens).saturating_sub(closes);
            }
            match hit {
                Some(index) => {
                    let byte = chunk[index];
                    let before = skipped.last().copied().or(previous);
                    if let Some(out) = out.as_deref_mut() {
                        out.extend_from_slice(&chunk[..index]);
                    }
                    self.pos += index + 1;
                    previous = Some(byte);
                    match byte {
                        b';' => return Ok(false),
                        b'+' if depth == 0
                            && before
                                .is_none_or(|byte| byte.is_ascii_whitespace() || byte == b')') =>
                        {
                            return Ok(true);
                        }
                        b'+' | b'"' | b'\\' => {
                            if let Some(out) = out.as_deref_mut() {
                                out.push(byte);
                            }
                            if byte == b'\\' {
                                self.copy_escaped_byte(out.as_deref_mut())?;
                            }
                            in_quote = byte == b'"';
                        }
                        _ => in_comment = true,
                    }
                }
                None => {
                    if let Some(out) = out.as_deref_mut() {
                        out.extend_from_slice(chunk);
                    }
                    previous = chunk.last().copied().or(previous);
                    self.pos = self.end;
                }
            }
        }
    }
}

fn into_text(bytes: Vec<u8>) -> String {
    String::from_utf8(bytes)
        .unwrap_or_else(|err| String::from_utf8_lossy(err.as_bytes()).into_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A reader that returns at most `step` bytes per call, so tokens and
    /// records straddle buffer refills.
    struct Trickle<'a> {
        data: &'a [u8],
        step: usize,
    }

    impl Read for Trickle<'_> {
        fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
            let count = self.step.min(self.data.len()).min(buf.len());
            buf[..count].copy_from_slice(&self.data[..count]);
            self.data = &self.data[count..];
            Ok(count)
        }
    }

    const SAMPLE: &[u8] = b"UNITS DISTANCE MICRONS 1000 ; # c ; omment\n\
        - u1 BUF + PLACED ( -10 +20 ) N + PROPERTY p \"a;b # c\" # x ; y\n ;\n\
        A+B ( x#y\n) \"q\"";

    fn tokens(step: usize) -> Vec<(String, u64)> {
        let mut lexer = Lexer::new(Trickle { data: SAMPLE, step });
        let mut out = Vec::new();
        while let Some(token) = lexer.next_token().unwrap() {
            out.push((token.text, token.offset));
        }
        out
    }

    #[test]
    fn tokens_do_not_depend_on_read_size() {
        let whole = tokens(SAMPLE.len());
        for step in 1..8 {
            assert_eq!(tokens(step), whole, "step {step}");
        }
        let texts: Vec<&str> = whole.iter().map(|(text, _)| text.as_str()).collect();
        assert_eq!(&texts[..5], ["UNITS", "DISTANCE", "MICRONS", "1000", ";"]);
        assert!(texts.contains(&"-10") && texts.contains(&"+20"));
        assert!(texts.contains(&"a;b # c"));
        assert_eq!(&texts[texts.len() - 5..], ["A+B", "(", "x", ")", "q"]);
    }

    #[test]
    fn token_offsets_are_file_offsets() {
        for (text, offset) in tokens(3) {
            let start = offset as usize;
            let expected = if SAMPLE[start] == b'"' {
                format!("\"{text}")
            } else {
                text.clone()
            };
            assert!(
                SAMPLE[start..].starts_with(expected.as_bytes()),
                "{text} at {offset}"
            );
        }
    }

    #[test]
    fn records_do_not_depend_on_read_size() {
        let data: &[u8] =
            b"- u1 BUF + PROPERTY p \"a;b # c\" # x ; y\n + PLACED ( 1 2 ) N ;- u2 X ;";
        for step in [1, 2, 3, 5, 7, data.len()] {
            let mut lexer = Lexer::new(Trickle { data, step });
            let mut first = Vec::new();
            lexer.read_until_semicolon(&mut first).unwrap();
            assert_eq!(
                first, b"- u1 BUF + PROPERTY p \"a;b # c\"   + PLACED ( 1 2 ) N ",
                "step {step}"
            );
            lexer.skip_until_semicolon().unwrap();
            assert!(lexer.next_token().unwrap().is_none());
        }
    }

    #[test]
    fn connection_part_stops_at_the_first_plus() {
        let data: &[u8] =
            b"- n1 ( u1 A ) ( \"x+y\" B ) # c+\n + ROUTED M1 ( 0 0 ) ;- n2 ( u2 Z ) ;";
        for step in [1, 2, 3, 5, data.len()] {
            let mut lexer = Lexer::new(Trickle { data, step });
            let mut first = Vec::new();
            assert!(lexer.read_until_plus_or_semicolon(&mut first).unwrap());
            assert_eq!(first, b"- n1 ( u1 A ) ( \"x+y\" B )   ", "step {step}");
            lexer.skip_until_semicolon().unwrap();
            let mut second = Vec::new();
            assert!(!lexer.read_until_plus_or_semicolon(&mut second).unwrap());
            assert_eq!(second, b"- n2 ( u2 Z ) ");
        }
    }

    #[test]
    fn connection_part_skips_plus_inside_parentheses() {
        let data: &[u8] = b"- n1 ( u1 A + SYNTHESIZED ) ( u2 B ) + ROUTED M1 ( 0 0 ) ;";
        for step in [1, 2, 3, 5, data.len()] {
            let mut lexer = Lexer::new(Trickle { data, step });
            let mut out = Vec::new();
            assert!(lexer.read_until_plus_or_semicolon(&mut out).unwrap());
            assert_eq!(out, b"- n1 ( u1 A + SYNTHESIZED ) ( u2 B ) ", "step {step}");
            lexer.skip_until_semicolon().unwrap();
        }
    }

    #[test]
    fn escaped_delimiters_and_exponents_survive_buffer_boundaries() {
        let data =
            br#"rail\+a\(b\) ( u\(x A\+Z\[0\] ) + VOLTAGE 7.5e+02 + PROPERTY p "word \" ; + #" ;"#;
        for step in [1, 2, 3, 5, data.len()] {
            let mut lexer = Lexer::new(Trickle { data, step });
            assert_eq!(lexer.next_token().unwrap().unwrap().text, r"rail\+a\(b\)");
            let mut leading = Vec::new();
            assert!(lexer.read_until_plus_or_semicolon(&mut leading).unwrap());
            assert_eq!(leading, br" ( u\(x A\+Z\[0\] ) ");
            assert_eq!(lexer.next_token().unwrap().unwrap().text, "VOLTAGE");
            assert_eq!(lexer.next_token().unwrap().unwrap().text, "7.5e+02");
            let mut tail = Vec::new();
            lexer.read_until_semicolon(&mut tail).unwrap();
            assert_eq!(tail, br#" + PROPERTY p "word \" ; + #" "#);
        }
    }

    #[test]
    fn unterminated_record_is_an_error() {
        let mut lexer = Lexer::new(Trickle {
            data: b"- u1 \"open;",
            step: 2,
        });
        let mut out = Vec::new();
        let err = lexer.read_until_semicolon(&mut out).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::UnexpectedEof);
    }

    #[test]
    fn simd_delim_finders_and_paren_counter_match_scalar_at_all_alignments() {
        for len in 0..=96usize {
            let mut buf = vec![b'a'; len];
            assert_eq!(find_delim4(&buf), None);
            assert_eq!(find_delim5(&buf), None);
            assert_eq!(count_parens(&buf), (0, 0));

            for pos in 0..len {
                for &d in &[b';', b'"', b'#', b'\\', b'+'] {
                    buf[pos] = d;
                    let expected4 = if d == b'+' { None } else { Some(pos) };
                    assert_eq!(find_delim4(&buf), expected4, "len={len} pos={pos} d={d}");
                    assert_eq!(find_delim5(&buf), Some(pos), "len={len} pos={pos} d={d}");
                    buf[pos] = b'a';
                }
            }

            let mut exp_open = 0usize;
            let mut exp_close = 0usize;
            for (i, slot) in buf.iter_mut().enumerate() {
                if i % 5 == 0 {
                    *slot = b'(';
                    exp_open += 1;
                } else if i % 7 == 0 {
                    *slot = b')';
                    exp_close += 1;
                }
            }
            assert_eq!(count_parens(&buf), (exp_open, exp_close), "len={len}");
        }
    }

    #[test]
    fn skip_section_fast_and_flat_batch_handle_quotes_comments_escapes_and_end_names() {
        let section = concat!(
            "  - END_cell M1 + PROPERTY p \"a;b # c\" # comment ; END COMPONENTS\n",
            "    + PLACED ( 10 20 ) N ;\n",
            "  - bus\\[0\\]\\;x M2 + FIXED ( -5 30 ) FS ;\n",
            "END COMPONENTS\n",
            "NETS 0 ;\n"
        );
        let bytes = section.as_bytes();
        for step in [1, 3, 7, 31, bytes.len()] {
            // skip_section_fast leaves the lexer positioned right at `NETS`
            let mut lex = Lexer::with_buffer_limit(Trickle { data: bytes, step }, 37);
            lex.skip_section_fast("COMPONENTS").unwrap();
            assert_eq!(lex.next_token().unwrap().unwrap().text, "NETS");

            // read_records_into_flat_batch preserves exact record text and file offsets
            let mut lex = Lexer::with_buffer_limit(Trickle { data: bytes, step }, 37);
            let mut data = Vec::new();
            let mut spans = Vec::new();
            let ended = lex
                .read_records_into_flat_batch(10, "COMPONENTS", true, &mut data, &mut spans)
                .unwrap();
            assert!(ended, "step={step}");
            assert_eq!(spans.len(), 2, "step={step}");
            assert_eq!(spans[0].2, 2);
            let r0 = &data[spans[0].0..spans[0].1];
            let r1 = &data[spans[1].0..spans[1].1];
            assert!(r0.starts_with(b"- END_cell M1"));
            assert!(r0.ends_with(b"+ PLACED ( 10 20 ) N "));
            assert_eq!(r1, br"- bus\[0\]\;x M2 + FIXED ( -5 30 ) FS ");
            assert_eq!(lex.next_token().unwrap().unwrap().text, "NETS");
        }
    }
}
