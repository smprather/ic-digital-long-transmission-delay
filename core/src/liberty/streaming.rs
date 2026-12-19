//! Bounded-memory Liberty parsing: `memory="low"` (issue #55).
//!
//! The fast readers hold the whole decompressed text (plus the compressed
//! bytes for gzip) while cells parse, so a selective parse of a multi-GB
//! library costs gigabytes to return a document of megabytes. This reader
//! streams the decoded text through one fixed window instead:
//!
//! - a top-level scanner (strings, comments and bare-word escapes exactly as
//!   `Lexer::skip_braces`) finds each library-level group; `skip_braces_fast`
//!   jumps over a group whole when it ends inside the window, and the
//!   byte-level state machine carries the one group that straddles a window
//!   boundary;
//! - the library header, every non-cell library-level item (templates, late
//!   declarations, attributes) and the cells the filter selects are copied
//!   into a compacted text; an unselected `cell` / `scaled_cell` group is
//!   replaced by its newlines only, so parse errors keep their line numbers;
//! - the compacted text parses with the ordinary slice parser, and the
//!   document is mapped back: cell spans to source offsets, and the source
//!   length, writer hash and digest of the full input, so the surgical writer
//!   works unchanged.
//!
//! Peak memory: the window, plus the compacted text (header and selected
//! cells), plus the document. Without a cell filter everything is kept and
//! the saving is only the compressed buffer of a gzip input.

use std::io::Read;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

use super::simd_scan::{HASH_CHUNK_BYTES, hash_chunk_4lane, skip_braces_fast};
use super::{
    CellFilter, Document, FNV_OFFSET, FNV_PRIME, ParseError, ParseLoadError, ParseProgress,
    TableLoading, is_symbol, parse_slice_document, skip_ws_and_comments_slice,
};

/// Largest window of decoded bytes streamed at a time.
pub const STREAM_WINDOW_BYTES: usize = 64 * 1024 * 1024;
/// Smallest window: small inputs stream in an eighth of their text.
const MIN_WINDOW_BYTES: usize = 1024 * 1024;

/// The writer fingerprint (`simd_scan::fast_source_hash`) of a stream.
struct SourceHasher {
    partial: Vec<u8>,
    hashes: Vec<u64>,
    len: u64,
}

impl SourceHasher {
    fn new() -> Self {
        Self {
            partial: Vec::new(),
            hashes: Vec::new(),
            len: 0,
        }
    }

    fn update(&mut self, mut bytes: &[u8]) {
        self.len += bytes.len() as u64;
        if !self.partial.is_empty() {
            let take = (HASH_CHUNK_BYTES - self.partial.len()).min(bytes.len());
            self.partial.extend_from_slice(&bytes[..take]);
            bytes = &bytes[take..];
            if self.partial.len() == HASH_CHUNK_BYTES {
                self.hashes.push(hash_chunk_4lane(&self.partial));
                self.partial.clear();
            }
        }
        let mut chunks = bytes.chunks_exact(HASH_CHUNK_BYTES);
        for chunk in &mut chunks {
            self.hashes.push(hash_chunk_4lane(chunk));
        }
        self.partial.extend_from_slice(chunks.remainder());
    }

    fn finish(mut self) -> u64 {
        if !self.partial.is_empty() {
            self.hashes.push(hash_chunk_4lane(&self.partial));
        }
        let mut acc = FNV_OFFSET ^ self.len;
        for h in self.hashes {
            acc = (acc ^ h).wrapping_mul(FNV_PRIME);
        }
        acc ^ (acc >> 33)
    }
}

/// Lexical state of the byte-level scanner, carried across windows.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Lex {
    /// Between tokens.
    Normal,
    /// Inside a bare word.
    Word,
    /// After `\` inside a bare word: the next byte is literal.
    WordEscape,
    /// Inside a quoted string (the quote byte).
    Str(u8),
    /// After `\` inside a string.
    StrEscape(u8),
    LineComment,
    Block,
    /// After `*` inside a block comment.
    BlockStar,
    /// After `/` (between tokens, or inside a word): a comment or a word byte.
    Slash,
    /// After `\` between tokens: a line continuation or a word start.
    Backslash,
}

/// A brace or statement end the scanner reports to the compactor.
enum Event {
    Open,
    Close,
    Semicolon,
}

/// Advance the lexer over one byte, returning a structural event. A byte
/// that must be read again in a new state returns `Err(())`.
#[inline]
fn step(lex: &mut Lex, byte: u8) -> Result<Option<Event>, ()> {
    match *lex {
        Lex::Normal => match byte {
            b'{' => return Ok(Some(Event::Open)),
            b'}' => return Ok(Some(Event::Close)),
            b';' => return Ok(Some(Event::Semicolon)),
            b'#' => *lex = Lex::LineComment,
            b'/' => *lex = Lex::Slash,
            b'"' | b'\'' => *lex = Lex::Str(byte),
            b'\\' => *lex = Lex::Backslash,
            b if b.is_ascii_whitespace() || is_symbol(b) => {}
            _ => *lex = Lex::Word,
        },
        Lex::Word => match byte {
            b'/' => *lex = Lex::Slash,
            b'\\' => *lex = Lex::WordEscape,
            b if b.is_ascii_whitespace() || is_symbol(b) => {
                *lex = Lex::Normal;
                return Err(());
            }
            _ => {}
        },
        Lex::WordEscape => *lex = Lex::Word,
        Lex::Str(quote) => {
            if byte == quote {
                *lex = Lex::Normal;
            } else if byte == b'\\' {
                *lex = Lex::StrEscape(quote);
            }
        }
        Lex::StrEscape(quote) => *lex = Lex::Str(quote),
        Lex::LineComment => {
            if byte == b'\n' {
                *lex = Lex::Normal;
            }
        }
        Lex::Block => {
            if byte == b'*' {
                *lex = Lex::BlockStar;
            }
        }
        Lex::BlockStar => match byte {
            b'/' => *lex = Lex::Normal,
            b'*' => {}
            _ => *lex = Lex::Block,
        },
        Lex::Slash => match byte {
            b'*' => *lex = Lex::Block,
            b'/' => *lex = Lex::LineComment,
            _ => {
                // The `/` was a word byte; read this one as part of the word.
                *lex = Lex::Word;
                return Err(());
            }
        },
        Lex::Backslash => match byte {
            b'\n' | b'\r' => *lex = Lex::Normal,
            _ => {
                *lex = Lex::Word;
                return Err(());
            }
        },
    }
    Ok(None)
}

/// The cell name a library-level group head declares, for `cell (NAME)` and
/// `scaled_cell (NAME, ...)`; `None` for any other group.
fn group_cell_name(head: &[u8]) -> Option<String> {
    let mut pos = skip_ws_and_comments_slice(head, 0, head.len()).ok()?;
    let word_end = |mut p: usize| {
        while p < head.len() && !head[p].is_ascii_whitespace() && !is_symbol(head[p]) {
            p += 1;
        }
        p
    };
    let end = word_end(pos);
    let keyword = &head[pos..end];
    if keyword != b"cell" && keyword != b"scaled_cell" {
        return None;
    }
    pos = skip_ws_and_comments_slice(head, end, head.len()).ok()?;
    if head.get(pos) != Some(&b'(') {
        return None;
    }
    pos = skip_ws_and_comments_slice(head, pos + 1, head.len()).ok()?;
    let name = match head.get(pos)? {
        b'"' => {
            let close = memchr::memchr(b'"', &head[pos + 1..])?;
            &head[pos + 1..pos + 1 + close]
        }
        _ => &head[pos..word_end(pos)],
    };
    Some(String::from_utf8_lossy(name).into_owned())
}

fn newlines(bytes: &[u8]) -> usize {
    memchr::memchr_iter(b'\n', bytes).count()
}

/// One library-level `cell` / `scaled_cell` group seen by a recording
/// [`Compactor`]: its source range (from the statement start after the
/// previous item) and where it sits in the compacted text.
pub(super) struct CellRecord {
    pub(super) name: String,
    pub(super) src_start: u64,
    pub(super) src_end: u64,
    pub(super) newlines: u64,
    pub(super) kept_start: usize,
    pub(super) kept_end: usize,
}

/// Builds the compacted text from successive windows.
pub(super) struct Compactor<'f> {
    filter: Option<&'f CellFilter>,
    lex: Lex,
    depth: usize,
    kept: Vec<u8>,
    /// `(kept offset, source offset)` where each copied run starts.
    segments: Vec<(usize, u64)>,
    /// Kept offset where the current library-level statement began.
    stmt_out: usize,
    /// Source offset of `kept[stmt_out]`.
    stmt_src: u64,
    /// Whether to record every cell group in `cells`.
    record: bool,
    pub(super) cells: Vec<CellRecord>,
    /// The cell group being scanned: name, source start, kept start.
    open: Option<(String, u64, usize)>,
    /// Newlines of the unselected group being dropped, when dropping.
    dropping: Option<usize>,
    /// Source offset of the current window's first byte.
    base: u64,
}

impl<'f> Compactor<'f> {
    fn new(filter: Option<&'f CellFilter>) -> Self {
        Self {
            filter,
            lex: Lex::Normal,
            depth: 0,
            kept: Vec::new(),
            segments: vec![(0, 0)],
            stmt_out: 0,
            stmt_src: 0,
            record: false,
            cells: Vec::new(),
            open: None,
            dropping: None,
            base: 0,
        }
    }

    /// A compactor that also records every cell group (for an index).
    pub(super) fn recording(filter: Option<&'f CellFilter>) -> Self {
        Self {
            record: true,
            ..Self::new(filter)
        }
    }

    /// The next statement starts at kept end, source offset `src`.
    fn statement_at(&mut self, src: u64) {
        self.stmt_out = self.kept.len();
        self.stmt_src = src;
    }

    /// A library-level group ended at source offset `src_end`.
    fn group_ended(&mut self, src_end: u64) {
        if let Some((name, src_start, kept_start)) = self.open.take() {
            self.cells.push(CellRecord {
                name,
                src_start,
                src_end,
                newlines: newlines(&self.kept[kept_start..]) as u64,
                kept_start,
                kept_end: self.kept.len(),
            });
        }
        self.statement_at(src_end);
    }

    /// Whether the group whose head is `kept[stmt_out..]` is an unselected
    /// cell; a recording compactor remembers the cell it opens.
    fn drops_group(&mut self) -> bool {
        if self.filter.is_none() && !self.record {
            return false;
        }
        let Some(name) = group_cell_name(&self.kept[self.stmt_out..]) else {
            return false;
        };
        let drop = self.filter.is_some_and(|filter| !filter.matches(&name));
        if self.record {
            self.open = Some((name, self.stmt_src, self.stmt_out));
        }
        drop
    }

    /// Start dropping the group whose `{` is at window offset `at`.
    fn begin_drop(&mut self) {
        let head_lines = newlines(&self.kept[self.stmt_out..]);
        self.kept.truncate(self.stmt_out);
        self.dropping = Some(head_lines);
    }

    /// Finish a drop whose last byte is at window offset `end - 1`.
    fn end_drop(&mut self, lines: usize, end: usize) {
        self.kept.resize(self.kept.len() + lines, b'\n');
        self.segments
            .push((self.kept.len(), self.base + end as u64));
        self.dropping = None;
        self.group_ended(self.base + end as u64);
    }

    pub(super) fn window(&mut self, w: &[u8]) {
        let mut i = 0;
        // Start of the bytes still to copy (when keeping) or to count
        // newlines in (when dropping).
        let mut run = 0;
        while i < w.len() {
            // A library-level group opening between tokens: try to jump over
            // it whole with the SIMD skipper.
            if self.lex == Lex::Normal && self.depth == 1 && self.dropping.is_none() && w[i] == b'{'
            {
                self.kept.extend_from_slice(&w[run..i]);
                run = i;
                let drop = self.drops_group();
                match skip_braces_fast(w, i + 1, w.len(), 1) {
                    Ok(end) => {
                        if drop {
                            let lines =
                                newlines(&self.kept[self.stmt_out..]) + newlines(&w[i..end]);
                            self.kept.truncate(self.stmt_out);
                            self.end_drop(lines, end);
                        } else {
                            self.kept.extend_from_slice(&w[i..end]);
                            self.group_ended(self.base + end as u64);
                        }
                        run = end;
                        i = end;
                        continue;
                    }
                    Err(_) => {
                        // The group runs past this window: scan byte by byte.
                        if drop {
                            self.begin_drop();
                        }
                        self.depth = 2;
                        i += 1;
                        continue;
                    }
                }
            }
            let byte = w[i];
            let event = match step(&mut self.lex, byte) {
                Ok(event) => event,
                Err(()) => continue, // re-read `byte` in the new state
            };
            i += 1;
            match event {
                Some(Event::Open) => {
                    self.depth += 1;
                    if self.depth == 1 && self.dropping.is_none() {
                        // The library group opened: statements start here.
                        self.kept.extend_from_slice(&w[run..i]);
                        run = i;
                        self.statement_at(self.base + i as u64);
                    }
                }
                Some(Event::Close) => {
                    self.depth = self.depth.saturating_sub(1);
                    if self.depth == 1 {
                        if let Some(lines) = self.dropping {
                            let lines = lines + newlines(&w[run..i]);
                            self.end_drop(lines, i);
                        } else {
                            self.kept.extend_from_slice(&w[run..i]);
                            self.group_ended(self.base + i as u64);
                        }
                        run = i;
                    }
                }
                Some(Event::Semicolon) if self.depth == 1 && self.dropping.is_none() => {
                    self.kept.extend_from_slice(&w[run..i]);
                    run = i;
                    self.statement_at(self.base + i as u64);
                }
                _ => {}
            }
        }
        match self.dropping.as_mut() {
            Some(lines) => *lines += newlines(&w[run..]),
            None => self.kept.extend_from_slice(&w[run..]),
        }
        self.base += w.len() as u64;
    }

    /// The compacted text and its `(kept, source)` run starts.
    pub(super) fn into_parts(self) -> (Vec<u8>, Vec<(usize, u64)>, Vec<CellRecord>) {
        (self.kept, self.segments, self.cells)
    }
}

/// The window for a streamed input: an eighth of the text, 1-64 MiB, so a
/// small file does not pay for a window larger than holding it whole.
pub(super) fn window_len(text_bytes: Option<u64>) -> usize {
    text_bytes.map_or(STREAM_WINDOW_BYTES, |text| {
        ((text / 8) as usize).clamp(MIN_WINDOW_BYTES, STREAM_WINDOW_BYTES)
    })
}

/// A decoded input streamed through a [`Compactor`].
pub(super) struct Streamed<'f> {
    pub(super) compactor: Compactor<'f>,
    pub(super) source_len: usize,
    pub(super) source_hash: u64,
    /// BLAKE3 of the decoded text, when asked for.
    pub(super) text_digest: Option<String>,
}

/// Stream `reader` through `compactor`, one window at a time.
pub(super) fn stream<'f>(
    reader: &mut dyn Read,
    mut compactor: Compactor<'f>,
    window_len: usize,
    hash_text: bool,
    progress: Option<&ParseProgress>,
    raw_read: &AtomicUsize,
) -> Result<Streamed<'f>, ParseLoadError> {
    let parallel = crate::threads::budget() > 1;
    let mut text_digest = hash_text.then(blake3::Hasher::new);
    let mut hasher = SourceHasher::new();
    let mut window = vec![0u8; window_len];
    loop {
        ParseProgress::check_io(progress).map_err(ParseLoadError::Io)?;
        let mut filled = 0;
        while filled < window.len() {
            match reader.read(&mut window[filled..]) {
                Ok(0) => break,
                Ok(n) => filled += n,
                Err(err) if err.kind() == std::io::ErrorKind::Interrupted => {}
                Err(err) => return Err(ParseLoadError::Io(err)),
            }
        }
        if filled == 0 {
            break;
        }
        let w = &window[..filled];
        hasher.update(w);
        if let Some(text_digest) = text_digest.as_mut() {
            if parallel {
                text_digest.update_rayon(w);
            } else {
                text_digest.update(w);
            }
        }
        compactor.window(w);
        if let Some(p) = progress {
            p.inflated.store(raw_read.load(Relaxed), Relaxed);
        }
        if filled < window.len() {
            break;
        }
    }
    if let Some(lines) = compactor.dropping {
        let line = newlines(&compactor.kept) + lines + 1;
        return Err(ParseLoadError::Parse(ParseError::new(
            line,
            1,
            "unexpected end of file while skipping group",
        )));
    }
    Ok(Streamed {
        compactor,
        source_len: hasher.len as usize,
        source_hash: hasher.finish(),
        text_digest: text_digest.map(|hash| crate::input::format_digest(hash.finalize())),
    })
}

/// Map a compacted offset back to its source offset through `(kept, source)`
/// run starts.
pub(super) fn map_offset(segments: &[(usize, u64)], out: usize) -> usize {
    let index = segments.partition_point(|&(start, _)| start <= out) - 1;
    let (start, src) = segments[index];
    (src + (out - start) as u64) as usize
}

/// Parse a compacted text and describe the full input it came from: cell
/// spans in source offsets, its length, writer fingerprint and digest.
#[allow(clippy::too_many_arguments)]
pub(super) fn finish(
    kept: &[u8],
    segments: &[(usize, u64)],
    filter: Option<&CellFilter>,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    source_len: usize,
    source_hash: u64,
    digest: Option<String>,
) -> Result<Document, ParseLoadError> {
    let parallel = crate::threads::budget() > 1;
    let mut document = parse_slice_document(kept, filter, tables, parallel, progress, false)
        .map_err(ParseLoadError::Parse)?;
    for span in &mut document.cell_spans {
        let start = map_offset(segments, span.1);
        span.2 = start + (span.2 - span.1);
        span.1 = start;
    }
    document.source_len = source_len;
    document.source_hash = Some(source_hash);
    document.digest = digest;
    Ok(document)
}

/// Parse `path` streaming, holding the window, the compacted text and the
/// document instead of the whole input.
pub(super) fn parse_streaming(
    path: &Path,
    filter: Option<&CellFilter>,
    tables: TableLoading,
    progress: Option<&ParseProgress>,
    digest: bool,
) -> Result<Document, ParseLoadError> {
    let raw_read = Arc::new(AtomicUsize::new(0));
    let file_len = std::fs::metadata(path)
        .map(|m| m.len() as usize)
        .unwrap_or(0);
    if let Some(p) = progress {
        p.read_len.store(1, Relaxed);
        p.read.store(1, Relaxed);
        p.inflate_len.store(file_len.max(1), Relaxed);
    }
    let input = crate::input::open_streaming(path, Arc::clone(&raw_read), digest)
        .map_err(ParseLoadError::Io)?;
    let mut reader = input.reader;
    let window = window_len(
        super::input_info(path)
            .ok()
            .and_then(|info| info.text_bytes),
    );
    let hash_text = digest && input.gzip_digest.is_none();
    let streamed = stream(
        &mut reader,
        Compactor::new(filter),
        window,
        hash_text,
        progress,
        &raw_read,
    )?;
    drop(reader);
    let digest = match input.gzip_digest {
        Some(gzip) => Some(gzip.finish().map_err(ParseLoadError::Io)?),
        None => streamed.text_digest,
    };
    let compactor = streamed.compactor;
    finish(
        &compactor.kept,
        &compactor.segments,
        filter,
        tables,
        progress,
        streamed.source_len,
        streamed.source_hash,
        digest,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn compact<'a>(text: &str, filter: Option<&'a CellFilter>, window: usize) -> Compactor<'a> {
        let mut c = Compactor::new(filter);
        for w in text.as_bytes().chunks(window) {
            c.window(w);
        }
        c
    }

    const LIB: &str = "library (l) {\n  time_unit : \"1ns\";\n  /* } { */\n  cell (A) {\n    area : 1;\n    pin (Z) { function : \"}\"; }\n  }\n  # cell (B) {\n  cell (\"B\") { area : 2; // }\n  }\n  lu_table_template (t) { variable_1 : x; }\n  cell (C) { area : 3; }\n}\n";

    #[test]
    fn source_hasher_matches_fast_source_hash_at_any_split() {
        let data: Vec<u8> = (0..(HASH_CHUNK_BYTES * 2 + 777))
            .map(|i| (i * 7 % 251) as u8)
            .collect();
        let want = super::super::simd_scan::fast_source_hash(&data, false);
        for split in [1, 1000, HASH_CHUNK_BYTES, HASH_CHUNK_BYTES + 3] {
            let mut h = SourceHasher::new();
            for chunk in data.chunks(split) {
                h.update(chunk);
            }
            assert_eq!(h.finish(), want, "split {split}");
        }
    }

    #[test]
    fn unfiltered_compaction_keeps_every_byte_at_any_window() {
        for window in [1, 2, 3, 7, 64, 1 << 20] {
            let c = compact(LIB, None, window);
            assert_eq!(c.kept, LIB.as_bytes(), "window {window}");
            assert!(c.dropping.is_none());
        }
    }

    #[test]
    fn unselected_cells_leave_only_their_newlines() {
        let filter = CellFilter::Names(["B".to_string()].into_iter().collect());
        for window in [1, 2, 5, 13, 64, 1 << 20] {
            let c = compact(LIB, Some(&filter), window);
            let kept = String::from_utf8(c.kept.clone()).unwrap();
            assert!(!kept.contains("cell (A)"), "window {window}: {kept}");
            assert!(!kept.contains("cell (C)"), "window {window}");
            assert!(kept.contains("cell (\"B\") { area : 2;"), "window {window}");
            assert!(kept.contains("lu_table_template (t)"), "window {window}");
            assert!(kept.contains("time_unit"), "window {window}");
            assert_eq!(
                newlines(&c.kept),
                newlines(LIB.as_bytes()),
                "window {window}"
            );
            // Kept text maps back to the same source bytes.
            let at = kept.find("cell (\"B\")").unwrap();
            let src = map_offset(&c.segments, at);
            assert_eq!(
                &LIB.as_bytes()[src..src + 10],
                &c.kept[at..at + 10],
                "window {window}"
            );
        }
    }

    #[test]
    fn group_heads_name_cells_and_scaled_cells_only() {
        assert_eq!(
            group_cell_name(b"\n  cell ( INV_X1 )"),
            Some("INV_X1".into())
        );
        assert_eq!(
            group_cell_name(b" /* c */ cell(\"A B\")"),
            Some("A B".into())
        );
        assert_eq!(
            group_cell_name(b" scaled_cell (INV, oc1)"),
            Some("INV".into())
        );
        assert_eq!(group_cell_name(b" lu_table_template (t)"), None);
        assert_eq!(group_cell_name(b" cellx (A)"), None);
    }
}
