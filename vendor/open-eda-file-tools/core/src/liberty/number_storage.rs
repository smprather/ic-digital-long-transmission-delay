//! Bit-exact packed storage for immutable `f64` value lists.
//!
//! Liberty timing and power tables are lists of short decimal literals.
//! Each such value can be stored exactly as an integer multiple of a power
//! of ten: for a scale `s` in `{1, 10, ..., 10^15}`, the integer `n` is
//! accepted only when `n as f64 / s` reproduces the original value bit for
//! bit. Values are packed in independent blocks of at most 256 entries.
//! A decimal block stores a base integer, an optional linear slope (which
//! collapses arithmetic axis progressions to a few bits per entry), the
//! scale, a bit width, and bit-packed unsigned deltas from the prediction.
//! Random access is O(1): one header lookup and one unaligned bit-field
//! extraction per read. A block that no scale represents exactly, or that
//! would not shrink, is stored raw inside the same container, so negative
//! zero, non-finite values, and subnormals keep their exact IEEE bits.
//! [`PackedValues::try_pack`] returns `None` when the packed form is not
//! smaller than the raw `f64` slice; callers then keep a plain slice behind
//! [`FloatValues::Raw`]. Encoding is dependency-free and does bounded work:
//! at most 16 scales per block and one slope candidate. Large blocks use
//! an 8-point sample to discard unsuitable scales.
//!
//! A third block kind, sparse, rescues blocks that no single scale
//! represents exactly: when at least 90% of a block's values are exact at
//! the first such scale, the exact subset is packed with the same
//! base/slope predictor (slope times the original index) and the remaining
//! exceptions are stored as raw `f64` bit patterns. The block words are
//! `[bitmap words][packed residuals][exception words]`; bitmap bit `i` is
//! set when value `i` is exact. Sparse encoding is attempted wherever the
//! decimal encoder falls back to a raw block, and as a min-choice against
//! an accepted decimal block of at least 64 values when it is strictly
//! smaller. Exceptions keep their exact IEEE bits, so specials (NaN
//! payloads, infinities, negative zero, subnormals) round-trip through
//! sparse blocks.

use std::ops::Range;

/// Maximum number of values per independently encoded block.
const BLOCK: usize = 256;
/// `BLOCK` is a power of two; block index and intra-block index are shifts.
const BLOCK_SHIFT: u32 = 8;
const FLOAT_BYTES: usize = size_of::<f64>();
const WORD_BYTES: usize = size_of::<u64>();
const KIND_RAW: u8 = 0;
const KIND_DECIMAL: u8 = 1;
const KIND_SPARSE: u8 = 2;
/// Exact decimal scales, smallest first: the first exact scale also gives
/// the narrowest integers, so the search stops there.
const SCALES: [f64; 16] = [
    1.0, 1e1, 1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9, 1e10, 1e11, 1e12, 1e13, 1e14, 1e15,
];
/// Integers are capped at 2^53 in magnitude so every step (`as f64`, the
/// division by the scale, and the i64 arithmetic) is exact.
const MAX_INTEGER: f64 = (1u64 << 53) as f64;
/// Upper bound on packed words in one block: 255 entries of at most 56 bits
/// (residual ranges stay below 2^56) need fewer than 224 words.
const MAX_WORDS: usize = 256;

/// Per-block metadata. Exactly 24 bytes: raw blocks use only `offset`
/// (index into the raw arena); decimal and sparse blocks use every field,
/// with `offset` indexing the shared word arena (for sparse blocks, the
/// first bitmap word). The block value count is derived from the total
/// length (every block but the last holds `BLOCK` values), so it is not
/// stored.
#[derive(Clone, Copy, Debug)]
struct BlockHeader {
    /// Decimal: minimum residual. Prediction at `i` is `base + slope * i`.
    base: i64,
    /// Decimal: linear slope per intra-block index; 0 when unused.
    slope: i64,
    /// Raw: first value index in the raw arena. Decimal: first word index
    /// in the word arena.
    offset: u32,
    /// Decimal: bits per delta, 0 for a constant block.
    width: u8,
    /// Decimal: index into [`SCALES`].
    scale_idx: u8,
    /// [`KIND_RAW`], [`KIND_DECIMAL`], or [`KIND_SPARSE`].
    kind: u8,
    _pad: u8,
}

/// Packed immutable `f64` values with O(1) random access.
///
/// Produced by [`PackedValues::try_pack`]; see the module documentation for
/// the encoding. Every value round-trips with its exact IEEE bits, including
/// negative zero, non-finite values, and subnormals (those force raw blocks).
#[derive(Debug, Clone)]
pub struct PackedValues {
    len: usize,
    blocks: Box<[BlockHeader]>,
    words: Box<[u64]>,
    raw: Box<[f64]>,
}

/// A borrowed view over a raw slice or a [`PackedValues`].
#[derive(Clone, Copy, Debug)]
pub enum FloatValues<'a> {
    /// Values borrowed unchanged from a plain slice.
    Raw(&'a [f64]),
    /// Values borrowed from their packed form.
    Packed(&'a PackedValues),
    /// A single waveform within a packed stream.
    Window(PackedWindow<'a>),
}

#[derive(Clone, Copy, Debug)]
pub struct PackedWindow<'a> {
    values: &'a PackedValues,
    start: usize,
    len: usize,
}

/// Sequential iterator over [`FloatValues`]; see [`FloatValues::iter`].
pub struct FloatValuesIter<'a> {
    values: FloatValues<'a>,
    index: usize,
}

impl PackedValues {
    /// Packs `values` when the packed form is strictly smaller than the
    /// raw slice (`values.len() * 8` bytes). Returns `None` for inputs too
    /// small to amortize the metadata and whenever packing saves nothing;
    /// the caller keeps the raw slice in that case. Sparse blocks rescue
    /// raw-fallback chunks and may replace an accepted decimal block
    /// when strictly smaller (min-choice); see [`PackedValues::try_pack_strict`]
    /// for the production-first variant without min-choice.
    pub fn try_pack(values: &[f64]) -> Option<Self> {
        Self::try_pack_inner(values, true)
    }

    /// Strict production-first packing: identical to [`PackedValues::try_pack`]
    /// except sparse blocks are attempted only where the production decimal
    /// encoder falls back to a raw block. Accepted decimal blocks are
    /// never replaced, so clean inputs stay byte-identical to the
    /// pre-sparse encoding and encode does no sparse search on them.
    pub(super) fn try_pack_strict(values: &[f64]) -> Option<Self> {
        Self::try_pack_inner(values, false)
    }

    fn try_pack_inner(values: &[f64], allow_min_choice: bool) -> Option<Self> {
        let len = values.len();
        if len * FLOAT_BYTES <= size_of::<Self>() + size_of::<BlockHeader>() {
            return None;
        }
        let mut integers = [0i64; BLOCK];
        let mut exact = [false; BLOCK];
        let mut scratch = [0u64; MAX_WORDS];
        let mut sparse_scratch = [0u64; MAX_WORDS];
        let mut blocks: Vec<BlockHeader> = Vec::with_capacity(len.div_ceil(BLOCK));
        let mut words: Vec<u64> = Vec::new();
        let mut raw: Vec<f64> = Vec::new();
        for chunk in values.chunks(BLOCK) {
            match encode_chunk(
                chunk,
                &mut integers,
                &mut exact,
                &mut scratch,
                &mut sparse_scratch,
                allow_min_choice,
            ) {
                Some((block, from_sparse)) => {
                    let offset = u32::try_from(words.len()).ok()?;
                    let source = if from_sparse {
                        &sparse_scratch
                    } else {
                        &scratch
                    };
                    words.extend_from_slice(&source[..block.word_count]);
                    blocks.push(block.header(offset));
                }
                None => {
                    let offset = u32::try_from(raw.len()).ok()?;
                    raw.extend_from_slice(chunk);
                    blocks.push(BlockHeader {
                        base: 0,
                        slope: 0,
                        offset,
                        width: 0,
                        scale_idx: 0,
                        kind: KIND_RAW,
                        _pad: 0,
                    });
                }
            }
        }
        let packed = Self {
            len,
            blocks: blocks.into_boxed_slice(),
            words: words.into_boxed_slice(),
            raw: raw.into_boxed_slice(),
        };
        (packed.storage_bytes() < len * FLOAT_BYTES).then_some(packed)
    }

    /// Number of packed values.
    #[inline]
    pub fn len(&self) -> usize {
        self.len
    }

    /// Whether the packed list is empty. `try_pack` never produces an
    /// empty value, so this is false for every constructed instance.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    /// Bytes occupied by this packed form: the struct itself, one 24-byte
    /// header per block, the packed words, and any raw fallback values.
    /// Compare against `len * 8` for the equivalent raw slice.
    pub fn storage_bytes(&self) -> usize {
        size_of::<Self>()
            + self.blocks.len() * size_of::<BlockHeader>()
            + self.words.len() * WORD_BYTES
            + self.raw.len() * FLOAT_BYTES
    }

    /// Value at `index` with its exact original bits, or `None` when
    /// `index` is out of range.
    #[inline]
    pub fn get(&self, index: usize) -> Option<f64> {
        if index >= self.len {
            return None;
        }
        let block_index = index >> BLOCK_SHIFT;
        let header = &self.blocks[block_index];
        let intra = index & (BLOCK - 1);
        Some(match header.kind {
            KIND_RAW => self.raw[header.offset as usize + intra],
            KIND_SPARSE => {
                let block_len = (self.len - block_index * BLOCK).min(BLOCK);
                decode_sparse_value(header, &self.words, intra, block_len)
            }
            _ => decode_decimal(header, &self.words, intra),
        })
    }

    /// Materializes every value with exact bits, in order. Block-decoded
    /// in bulk; prefer [`PackedValues::get`] for random access.
    pub fn to_vec(&self) -> Vec<f64> {
        self.decode_range(0, self.len)
    }

    pub(super) fn window(&self, range: Range<usize>) -> FloatValues<'_> {
        debug_assert!(range.start <= range.end && range.end <= self.len);
        FloatValues::Window(PackedWindow {
            values: self,
            start: range.start,
            len: range.len(),
        })
    }

    fn decode_range(&self, start: usize, len: usize) -> Vec<f64> {
        let mut out: Vec<f64> = Vec::with_capacity(len);
        if len == 0 {
            return out;
        }
        let end = start + len;
        for block_index in start / BLOCK..end.div_ceil(BLOCK) {
            let header = &self.blocks[block_index];
            let origin = block_index * BLOCK;
            let low = start.saturating_sub(origin);
            let high = (end - origin).min(BLOCK);
            match header.kind {
                KIND_RAW => {
                    let offset = header.offset as usize;
                    out.extend_from_slice(&self.raw[offset + low..offset + high]);
                }
                KIND_SPARSE => {
                    let block_len = (self.len - origin).min(BLOCK);
                    decode_sparse_range(header, &self.words, low, high, block_len, &mut out);
                }
                _ => {
                    let scale = SCALES[header.scale_idx as usize];
                    let width = header.width as usize;
                    if width == 0 {
                        for i in low..high {
                            let integer = header.base + header.slope * i as i64;
                            out.push(integer as f64 / scale);
                        }
                        continue;
                    }
                    debug_assert!(width < 64);
                    let mask = (1_u64 << width) - 1;
                    let base_word = header.offset as usize;
                    let mut bit_pos = low * width;
                    for i in low..high {
                        let word = base_word + (bit_pos >> 6);
                        let shift = bit_pos & 63;
                        let mut delta = self.words[word] >> shift;
                        if shift + width > 64 {
                            delta |= self.words[word + 1] << (64 - shift);
                        }
                        delta &= mask;
                        let integer = header.base + header.slope * i as i64 + delta as i64;
                        out.push(integer as f64 / scale);
                        bit_pos += width;
                    }
                }
            }
        }
        out
    }
}

impl<'a> FloatValues<'a> {
    /// Number of values.
    #[inline]
    pub fn len(&self) -> usize {
        match self {
            Self::Raw(values) => values.len(),
            Self::Packed(values) => values.len(),
            Self::Window(window) => window.len,
        }
    }

    /// Whether the list is empty.
    #[inline]
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Value at `index` with exact bits (for `Packed`, the decoded value),
    /// or `None` when `index` is out of range.
    #[inline]
    pub fn get(&self, index: usize) -> Option<f64> {
        match self {
            Self::Raw(values) => values.get(index).copied(),
            Self::Packed(values) => values.get(index),
            Self::Window(window) => {
                if index < window.len {
                    window.values.get(window.start + index)
                } else {
                    None
                }
            }
        }
    }

    /// Sequential iterator over the values in order.
    pub fn iter(&self) -> FloatValuesIter<'a> {
        FloatValuesIter {
            values: *self,
            index: 0,
        }
    }

    /// Materializes every value with exact bits, in order.
    pub fn to_vec(&self) -> Vec<f64> {
        match self {
            Self::Raw(values) => values.to_vec(),
            Self::Packed(values) => values.to_vec(),
            Self::Window(window) => window.values.decode_range(window.start, window.len),
        }
    }
}

impl Iterator for FloatValuesIter<'_> {
    type Item = f64;

    #[inline]
    fn next(&mut self) -> Option<f64> {
        let value = self.values.get(self.index)?;
        self.index += 1;
        Some(value)
    }

    #[inline]
    fn size_hint(&self) -> (usize, Option<usize>) {
        let remaining = self.values.len() - self.index;
        (remaining, Some(remaining))
    }

    #[inline]
    fn count(self) -> usize {
        self.values.len() - self.index
    }
}

impl ExactSizeIterator for FloatValuesIter<'_> {}

impl std::iter::FusedIterator for FloatValuesIter<'_> {}

struct EncodedBlock {
    base: i64,
    slope: i64,
    scale_idx: u8,
    width: u8,
    kind: u8,
    word_count: usize,
}

impl EncodedBlock {
    fn header(&self, offset: u32) -> BlockHeader {
        BlockHeader {
            base: self.base,
            slope: self.slope,
            offset,
            width: self.width,
            scale_idx: self.scale_idx,
            kind: self.kind,
            _pad: 0,
        }
    }
}

/// The unique integer `n` with `n as f64 / scale` bit-equal to `value`, or
/// `None`. The bit comparison is the correctness guard: it rejects negative
/// zero (`0 / scale` is positive zero), non-finite and subnormal values,
/// and any value that is not the correctly rounded quotient of an integer
/// within 2^53 at this scale.
#[inline]
fn exact_integer(value: f64, scale: f64) -> Option<i64> {
    let integer = (value * scale).round();
    if !integer.is_finite() || integer.abs() > MAX_INTEGER {
        return None;
    }
    let encoded = integer as i64;
    ((encoded as f64 / scale).to_bits() == value.to_bits()).then_some(encoded)
}

/// Bits needed for the unsigned range `min..=max`; 0 when `min == max`.
/// Callers keep both bounds within 2^53, so `max - min` cannot overflow.
#[inline]
fn bit_width(min: i64, max: i64) -> u32 {
    u64::BITS - ((max - min) as u64).leading_zeros()
}

fn words_needed(width: u32, count: usize) -> usize {
    (width as usize * count).div_ceil(64)
}

/// Encodes one block at the smallest exact scale. Returns `None` when no
/// scale represents every value exactly, or when the packed words would
/// not be smaller than the raw block bytes (larger scales only widen the
/// integers, so the first exact scale decides). On `Some`, `scratch` holds
/// the first `word_count` packed words. Large blocks sample eight positions
/// per scale to limit encoding work. A successful scale takes one full
/// conversion pass and evaluates one slope candidate.
fn encode_block(
    chunk: &[f64],
    integers: &mut [i64; BLOCK],
    scratch: &mut [u64; MAX_WORDS],
) -> Option<EncodedBlock> {
    let count = chunk.len();
    debug_assert!((1..=BLOCK).contains(&count));
    for (scale_idx, &scale) in SCALES.iter().enumerate() {
        let step = count.div_ceil(8).max(1);
        if count >= 128
            && chunk
                .iter()
                .step_by(step)
                .any(|&value| exact_integer(value, scale).is_none())
        {
            continue;
        }
        let mut min = i64::MAX;
        let mut max = i64::MIN;
        let mut valid = true;
        for (slot, &value) in integers.iter_mut().zip(chunk) {
            match exact_integer(value, scale) {
                Some(integer) => {
                    *slot = integer;
                    min = min.min(integer);
                    max = max.max(integer);
                }
                None => {
                    valid = false;
                    break;
                }
            }
        }
        if !valid {
            continue;
        }
        let integers = &integers[..count];
        let mut base = min;
        let mut slope: i64 = 0;
        let mut width = bit_width(min, max);
        if count >= 2 {
            let candidate = (integers[count - 1] - integers[0]) / (count as i64 - 1);
            if candidate != 0 {
                let mut residual_min = i64::MAX;
                let mut residual_max = i64::MIN;
                for (index, &integer) in integers.iter().enumerate() {
                    let residual = integer - candidate * index as i64;
                    residual_min = residual_min.min(residual);
                    residual_max = residual_max.max(residual);
                }
                let residual_width = bit_width(residual_min, residual_max);
                if words_needed(residual_width, count) < words_needed(width, count) {
                    base = residual_min;
                    slope = candidate;
                    width = residual_width;
                }
            }
        }
        let word_count = words_needed(width, count);
        debug_assert!(word_count <= MAX_WORDS);
        if word_count * WORD_BYTES >= count * FLOAT_BYTES {
            return None;
        }
        scratch[..word_count].fill(0);
        if width != 0 {
            let width = width as usize;
            for (index, &integer) in integers.iter().enumerate() {
                let offset = index * width;
                let word = offset >> 6;
                let shift = offset & 63;
                let delta = (integer - slope * index as i64 - base) as u64;
                scratch[word] |= delta << shift;
                if shift + width > 64 {
                    scratch[word + 1] |= delta >> (64 - shift);
                }
            }
        }
        return Some(EncodedBlock {
            base,
            slope,
            scale_idx: u8::try_from(scale_idx).expect("16 scales fit in u8"),
            width: u8::try_from(width).expect("widths fit in u8"),
            kind: KIND_DECIMAL,
            word_count,
        });
    }
    None
}

/// Minimum exact fraction for a sparse block, in permille.
const MIN_EXACT_PERMILLE: usize = 900;

/// Chooses the encoding for one chunk under the sparse policy: production
/// decimal first; when it falls back to a raw block, always attempt a
/// sparse block; with `allow_min_choice`, on an accepted decimal block of
/// at least 64 values with
/// nonzero width, also attempt sparse and keep it only when its total
/// words are strictly fewer. Returns the encoded block plus which scratch
/// arena holds its words, or `None` for a raw block.
fn encode_chunk(
    chunk: &[f64],
    integers: &mut [i64; BLOCK],
    exact: &mut [bool; BLOCK],
    scratch: &mut [u64; MAX_WORDS],
    sparse_scratch: &mut [u64; MAX_WORDS],
    allow_min_choice: bool,
) -> Option<(EncodedBlock, bool)> {
    match encode_block(chunk, integers, scratch) {
        Some(decimal) => {
            // Min-choice: sparse can only win at a strictly smaller scale
            // than the decimal block's (an equal or larger scale widens or
            // equals the residuals and still pays the bitmap), and only
            // when the decimal words alone exceed the bitmap size.
            let bitmap_words = chunk.len().div_ceil(64);
            if allow_min_choice
                && chunk.len() >= 64
                && decimal.width != 0
                && decimal.scale_idx > 0
                && decimal.word_count > bitmap_words
                && let Some(sparse) = encode_sparse_block(
                    chunk,
                    integers,
                    exact,
                    sparse_scratch,
                    decimal.scale_idx as usize,
                    decimal.word_count,
                )
            {
                return Some((sparse, true));
            }
            Some((decimal, false))
        }
        None => encode_sparse_block(
            chunk,
            integers,
            exact,
            sparse_scratch,
            SCALES.len(),
            usize::MAX,
        )
        .map(|s| (s, true)),
    }
}

/// Encodes one sparse-exception block at the first scale below
/// `scale_limit` where at least [`MIN_EXACT_PERMILLE`] of the values are
/// exact and the total words (bitmap + residuals + exceptions) are
/// smaller than both the raw block and `max_words`. Candidates that
/// cannot beat `max_words` are rejected before any packing work.
/// `scratch` receives `[bitmap][residuals][exception bit patterns]`.
/// Returns `None` when no scale qualifies.
fn encode_sparse_block(
    chunk: &[f64],
    integers: &mut [i64; BLOCK],
    exact: &mut [bool; BLOCK],
    scratch: &mut [u64; MAX_WORDS],
    scale_limit: usize,
    max_words: usize,
) -> Option<EncodedBlock> {
    let count = chunk.len();
    debug_assert!((1..=BLOCK).contains(&count));
    let needed = (count * MIN_EXACT_PERMILLE).div_ceil(1000);
    let bitmap_words = count.div_ceil(64);
    for (scale_idx, &scale) in SCALES[..scale_limit].iter().enumerate() {
        let mut exact_count = 0usize;
        let mut viable = true;
        for (index, &value) in chunk.iter().enumerate() {
            match exact_integer(value, scale) {
                Some(integer) => {
                    integers[index] = integer;
                    exact[index] = true;
                    exact_count += 1;
                }
                None => {
                    exact[index] = false;
                    if exact_count + (count - index - 1) < needed {
                        viable = false;
                        break;
                    }
                }
            }
        }
        if !viable || exact_count < needed {
            continue;
        }
        let (mut first, mut last) = (0usize, 0usize);
        let (mut min, mut max) = (i64::MAX, i64::MIN);
        for index in 0..count {
            if exact[index] {
                if min == i64::MAX {
                    first = index;
                }
                last = index;
                min = min.min(integers[index]);
                max = max.max(integers[index]);
            }
        }
        debug_assert!(exact_count > 0);
        let mut base = min;
        let mut slope: i64 = 0;
        let mut width = bit_width(min, max);
        if exact_count >= 2 && last > first {
            let candidate = (integers[last] - integers[first]) / (last - first) as i64;
            if candidate != 0 {
                let mut residual_min = i64::MAX;
                let mut residual_max = i64::MIN;
                for index in 0..count {
                    if exact[index] {
                        let residual = integers[index] - candidate * index as i64;
                        residual_min = residual_min.min(residual);
                        residual_max = residual_max.max(residual);
                    }
                }
                let residual_width = bit_width(residual_min, residual_max);
                if words_needed(residual_width, exact_count) < words_needed(width, exact_count) {
                    base = residual_min;
                    slope = candidate;
                    width = residual_width;
                }
            }
        }
        let residual_words = words_needed(width, exact_count);
        let exceptions = count - exact_count;
        let word_count = bitmap_words + residual_words + exceptions;
        if word_count * WORD_BYTES >= count * FLOAT_BYTES
            || word_count > MAX_WORDS
            || word_count >= max_words
        {
            continue;
        }
        scratch[..word_count].fill(0);
        for (index, &is_exact) in exact[..count].iter().enumerate() {
            if is_exact {
                scratch[index / 64] |= 1u64 << (index % 64);
            }
        }
        if width != 0 {
            let width = width as usize;
            let mut rank = 0usize;
            for index in 0..count {
                if exact[index] {
                    let delta = (integers[index] - slope * index as i64 - base) as u64;
                    let offset = rank * width;
                    let word = bitmap_words + (offset >> 6);
                    let shift = offset & 63;
                    scratch[word] |= delta << shift;
                    if shift + width > 64 {
                        scratch[word + 1] |= delta >> (64 - shift);
                    }
                    rank += 1;
                }
            }
        }
        let exceptions_start = bitmap_words + residual_words;
        let mut exc_rank = 0usize;
        for (index, &is_exact) in exact[..count].iter().enumerate() {
            if !is_exact {
                scratch[exceptions_start + exc_rank] = chunk[index].to_bits();
                exc_rank += 1;
            }
        }
        return Some(EncodedBlock {
            base,
            slope,
            scale_idx: u8::try_from(scale_idx).expect("16 scales fit in u8"),
            width: u8::try_from(width).expect("widths fit in u8"),
            kind: KIND_SPARSE,
            word_count,
        });
    }
    None
}

/// Decodes one sparse-block value at intra-block `intra`.
#[inline]
fn decode_sparse_value(header: &BlockHeader, words: &[u64], intra: usize, block_len: usize) -> f64 {
    let offset = header.offset as usize;
    let bitmap_words = block_len.div_ceil(64);
    let word_index = intra / 64;
    let mut rank_exact = 0usize;
    for w in 0..word_index {
        rank_exact += words[offset + w].count_ones() as usize;
    }
    let bitmap_word = words[offset + word_index];
    let within_mask = if intra % 64 == 0 {
        0
    } else {
        (1u64 << (intra % 64)) - 1
    };
    rank_exact += (bitmap_word & within_mask).count_ones() as usize;
    let is_exact = (bitmap_word >> (intra % 64)) & 1 == 1;
    let scale = SCALES[header.scale_idx as usize];
    if !is_exact {
        let (_, _, residual_words) = sparse_layout_words(words, header, block_len);
        let exc_rank = intra - rank_exact;
        let word = offset + bitmap_words + residual_words + exc_rank;
        return f64::from_bits(words[word]);
    }
    let prediction = header.base + header.slope * intra as i64;
    let width = header.width as usize;
    if width == 0 {
        return prediction as f64 / scale;
    }
    debug_assert!(width < 64);
    let delta_offset = rank_exact * width;
    let word = offset + bitmap_words + (delta_offset >> 6);
    let shift = delta_offset & 63;
    let mut delta = words[word] >> shift;
    if shift + width > 64 {
        delta |= words[word + 1] << (64 - shift);
    }
    delta &= (1_u64 << width) - 1;
    (prediction + delta as i64) as f64 / scale
}

fn sparse_layout_words(
    words: &[u64],
    header: &BlockHeader,
    block_len: usize,
) -> (usize, usize, usize) {
    let bitmap_words = block_len.div_ceil(64);
    let offset = header.offset as usize;
    let mut exact_count = 0usize;
    for w in 0..bitmap_words {
        exact_count += words[offset + w].count_ones() as usize;
    }
    let residual_words = words_needed(header.width as u32, exact_count);
    (bitmap_words, exact_count, residual_words)
}

/// Bulk-decodes `low..high` of one sparse block in a single sequential
/// pass: the bitmap/residual layout is read once, exact and exception
/// ranks before `low` are precomputed by popcount, and residuals are
/// then extracted in order.
fn decode_sparse_range(
    header: &BlockHeader,
    words: &[u64],
    low: usize,
    high: usize,
    block_len: usize,
    out: &mut Vec<f64>,
) {
    let offset = header.offset as usize;
    let bitmap_words = block_len.div_ceil(64);
    let (_, _, residual_words) = sparse_layout_words(words, header, block_len);
    let scale = SCALES[header.scale_idx as usize];
    let width = header.width as usize;
    // Ranks before `low`: exact count from bitmap popcounts, exceptions
    // are the complement within the prefix.
    let low_word = low / 64;
    let mut rank_exact = 0usize;
    for w in 0..low_word {
        rank_exact += words[offset + w].count_ones() as usize;
    }
    if low % 64 != 0 {
        let mask = (1u64 << (low % 64)) - 1;
        rank_exact += (words[offset + low_word] & mask).count_ones() as usize;
    }
    let mut exc_rank = low - rank_exact;
    let residual_base = offset + bitmap_words;
    let exceptions_base = residual_base + residual_words;
    let mut bit_pos = rank_exact * width;
    for i in low..high {
        let is_exact = (words[offset + i / 64] >> (i % 64)) & 1 == 1;
        if is_exact {
            let integer = if width == 0 {
                header.base + header.slope * i as i64
            } else {
                debug_assert!(width < 64);
                let word = residual_base + (bit_pos >> 6);
                let shift = bit_pos & 63;
                let mut delta = words[word] >> shift;
                if shift + width > 64 {
                    delta |= words[word + 1] << (64 - shift);
                }
                delta &= (1_u64 << width) - 1;
                bit_pos += width;
                header.base + header.slope * i as i64 + delta as i64
            };
            out.push(integer as f64 / scale);
        } else {
            out.push(f64::from_bits(words[exceptions_base + exc_rank]));
            exc_rank += 1;
        }
    }
}

/// Decodes one decimal-block value at intra-block `intra`.
#[inline]
fn decode_decimal(header: &BlockHeader, words: &[u64], intra: usize) -> f64 {
    let scale = SCALES[header.scale_idx as usize];
    let prediction = header.base + header.slope * intra as i64;
    let width = header.width as usize;
    if width == 0 {
        return prediction as f64 / scale;
    }
    debug_assert!(width < 64);
    let offset = intra * width;
    let word = header.offset as usize + (offset >> 6);
    let shift = offset & 63;
    let mut delta = words[word] >> shift;
    if shift + width > 64 {
        delta |= words[word + 1] << (64 - shift);
    }
    delta &= (1_u64 << width) - 1;
    (prediction + delta as i64) as f64 / scale
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bits(values: &[f64]) -> Vec<u64> {
        values.iter().map(|value| value.to_bits()).collect()
    }

    fn assert_roundtrip(packed: &PackedValues, expected: &[f64]) {
        assert_eq!(packed.len(), expected.len());
        assert!(!packed.is_empty());
        for (index, &value) in expected.iter().enumerate() {
            assert_eq!(
                packed.get(index).map(|v| v.to_bits()),
                Some(value.to_bits()),
                "index {index}"
            );
        }
        assert_eq!(packed.get(expected.len()), None);
        assert_eq!(bits(&packed.to_vec()), bits(expected));
        let view = FloatValues::Packed(packed);
        assert_eq!(view.len(), expected.len());
        assert!(!view.is_empty());
        assert_eq!(bits(&view.to_vec()), bits(expected));
        let iterated: Vec<u64> = view.iter().map(|v| v.to_bits()).collect();
        assert_eq!(iterated, bits(expected));
        assert_eq!(view.iter().len(), expected.len());
        assert_eq!(view.iter().count(), expected.len());
    }

    #[test]
    fn decimal_tables_roundtrip_and_shrink() {
        // Monotonic axis values and decimal delays built as integer / scale
        // quotients, so an exact scale exists by construction.
        let mut values: Vec<f64> = (0..1000).map(|i| i as f64 / 1000.0).collect();
        values.extend((0..1000).map(|i| ((i * 37) % 100_003) as f64 / 10_000.0));
        values.extend((0..300).map(|_| 0.1234));
        let packed = PackedValues::try_pack(&values).expect("decimals pack");
        assert!(
            packed.storage_bytes() < values.len() * FLOAT_BYTES,
            "packed {} bytes for {} values",
            packed.storage_bytes(),
            values.len()
        );
        assert_roundtrip(&packed, &values);
    }

    #[test]
    fn specials_force_raw_blocks_but_keep_bits() {
        let specials: Vec<f64> = (0..BLOCK)
            .map(|index| match index % 7 {
                0 => -0.0,
                1 => f64::from_bits(0x7ff8_0000_0000_0123),
                2 => f64::INFINITY,
                3 => f64::MIN_POSITIVE / 2.0,
                4 => f64::NEG_INFINITY,
                5 => f64::MAX,
                _ => 0.0,
            })
            .collect();
        let decimals: Vec<f64> = (0..BLOCK).map(|i| (i as f64 - 125.0) / 100_000.0).collect();
        let mut values = specials.clone();
        values.extend(decimals);
        let packed = PackedValues::try_pack(&values).expect("mixed data packs");
        assert!(packed.storage_bytes() < values.len() * FLOAT_BYTES);
        assert_roundtrip(&packed, &values);
        assert_eq!(
            packed.get(0).map(|v| v.to_bits()),
            Some((-0.0f64).to_bits())
        );
    }

    #[test]
    fn raw_fallback_when_packing_cannot_save() {
        assert!(PackedValues::try_pack(&[]).is_none());
        assert!(PackedValues::try_pack(&[1.0]).is_none());
        assert!(PackedValues::try_pack(&[0.25, 0.5, 0.75]).is_none());
        // All negative zero: no exact scale (0 / scale is positive zero),
        // so every block is raw and the container cannot save bytes.
        assert!(PackedValues::try_pack(&[-0.0; BLOCK]).is_none());
        // Incompressible pseudo-random bit patterns.
        let mut state = 0x9e37_79b9_7f4a_7c15u64;
        let random: Vec<f64> = (0..1024)
            .map(|_| {
                state ^= state << 13;
                state ^= state >> 7;
                state ^= state << 17;
                f64::from_bits(state)
            })
            .collect();
        assert!(PackedValues::try_pack(&random).is_none());
    }

    #[test]
    fn float_values_raw_view() {
        let values = [0.0, -0.0, f64::NAN, 1.5];
        let view = FloatValues::Raw(&values);
        assert_eq!(view.len(), 4);
        assert!(!view.is_empty());
        assert_eq!(view.get(1).map(|v| v.to_bits()), Some((-0.0f64).to_bits()));
        assert_eq!(view.get(4), None);
        assert_eq!(bits(&view.to_vec()), bits(&values));
        let empty: [f64; 0] = [];
        let empty_view = FloatValues::Raw(&empty);
        assert_eq!(empty_view.len(), 0);
        assert!(empty_view.is_empty());
        assert_eq!(empty_view.get(0), None);
        assert_eq!(empty_view.iter().count(), 0);
    }

    fn sparse_fixture() -> Vec<f64> {
        let mut values: Vec<f64> = (0..BLOCK).map(|i| i as f64 / 1000.0).collect();
        values[0] = f64::from_bits(0x7ff8_0000_0000_0123);
        values[5] = f64::INFINITY;
        values[63] = f64::NEG_INFINITY;
        values[64] = -0.0;
        values[65] = f64::from_bits(1);
        values[200] = f64::MAX;
        values[255] = f64::from_bits(0xfff8_0000_0000_0456);
        values
    }

    #[test]
    fn sparse_rescue_poisoned_block_roundtrip() {
        let values = sparse_fixture();
        let packed = PackedValues::try_pack(&values).expect("sparse rescue packs");
        assert_eq!(packed.blocks[0].kind, KIND_SPARSE);
        assert!(packed.storage_bytes() < values.len() * FLOAT_BYTES);
        assert_roundtrip(&packed, &values);
        assert_eq!(
            packed.get(64).map(|v| v.to_bits()),
            Some((-0.0f64).to_bits())
        );
        assert_eq!(packed.get(usize::MAX), None);
    }

    #[test]
    fn sparse_specials_keep_exact_bits() {
        let specials = [
            f64::from_bits(0x7ff8_0000_0000_0123),
            f64::from_bits(0x7ff0_0000_0000_0001),
            f64::INFINITY,
            f64::NEG_INFINITY,
            -0.0,
            f64::from_bits(1),
            f64::from_bits(0x8000_0000_0000_0001),
            f64::MIN_POSITIVE / 2.0,
            f64::MAX,
        ];
        let mut values: Vec<f64> = (0..BLOCK).map(|i| i as f64 / 1000.0).collect();
        for (n, &special) in specials.iter().enumerate() {
            values[3 + n * 29] = special;
        }
        let packed = PackedValues::try_pack(&values).expect("sparse specials pack");
        assert_eq!(packed.blocks[0].kind, KIND_SPARSE);
        assert_roundtrip(&packed, &values);
    }

    #[test]
    fn sparse_width_zero_with_exceptions() {
        let mut values: Vec<f64> = (0..BLOCK).map(|i| (10 + 5 * i) as f64).collect();
        values[0] = f64::NAN;
        values[128] = -0.0;
        values[255] = f64::INFINITY;
        let packed = PackedValues::try_pack(&values).expect("width-zero sparse packs");
        assert_eq!(packed.blocks[0].kind, KIND_SPARSE);
        assert_eq!(packed.blocks[0].width, 0);
        assert_roundtrip(&packed, &values);
    }

    #[test]
    fn sparse_min_choice_beats_wide_decimal() {
        // Most values are exact at scale 100; a few carry six decimals, so
        // production must widen to scale 10^6 for the whole block. Sparse
        // keeps scale 100 and stores the wide values as exceptions.
        let mut values: Vec<f64> = (0..BLOCK)
            .map(|i| ((i * 37) % 500) as f64 / 100.0)
            .collect();
        for &index in [10usize, 50, 100, 150, 200].iter() {
            values[index] = 0.123456 + index as f64;
        }
        let packed = PackedValues::try_pack(&values).expect("min-choice packs");
        assert_eq!(packed.blocks[0].kind, KIND_SPARSE);
        // Found at the smaller scale (100), below production's 10^6.
        assert_eq!(packed.blocks[0].scale_idx, 2);
        assert!(packed.storage_bytes() < values.len() * FLOAT_BYTES);
        assert_roundtrip(&packed, &values);
    }

    #[test]
    fn sparse_partial_last_block_and_windows() {
        let mut values = sparse_fixture();
        let tail_poisons = [f64::INFINITY, -0.0, f64::from_bits(0x7ff8_0000_0000_0777)];
        let mut tail: Vec<f64> = (0..37).map(|i| i as f64 / 100.0).collect();
        tail[0] = tail_poisons[0];
        tail[18] = tail_poisons[1];
        tail[36] = tail_poisons[2];
        values.extend(tail);
        let packed = PackedValues::try_pack(&values).expect("partial-block sparse packs");
        assert_eq!(packed.blocks[1].kind, KIND_SPARSE);
        assert_roundtrip(&packed, &values);
        for range in [
            0..values.len(),
            3..70,
            60..130,
            250..270,
            BLOCK - 1..BLOCK + 2,
            values.len() - 1..values.len(),
        ] {
            let window = packed.window(range.clone());
            assert_eq!(
                bits(&window.to_vec()),
                bits(&values[range.clone()]),
                "window {range:?}"
            );
            assert_eq!(window.get(window.len()), None);
            let mid = window.len() / 2;
            assert_eq!(
                window.get(mid).map(|v| v.to_bits()),
                Some(values[range.start + mid].to_bits()),
                "window {range:?} mid"
            );
        }
    }

    #[test]
    fn sparse_bulk_windows_match_random_access() {
        // Exceptions before, inside, and after every probed window; bulk
        // range decoding must agree with per-index random access everywhere.
        let mut values = sparse_fixture();
        values.extend((0..100).map(|i| (i * 3) as f64 / 1000.0));
        values[BLOCK + 7] = f64::from_bits(0x7ff8_0000_0000_0999);
        let packed = PackedValues::try_pack(&values).expect("sparse windows pack");
        assert_eq!(packed.blocks[0].kind, KIND_SPARSE);
        for start in [
            0usize,
            1,
            5,
            63,
            64,
            65,
            127,
            128,
            200,
            254,
            BLOCK + 7,
            values.len() - 1,
        ] {
            for end in [start + 1, (start + 40).min(values.len()), values.len()] {
                let window = packed.window(start..end);
                let bulk = window.to_vec();
                assert_eq!(bulk.len(), end - start, "range {start}..{end}");
                for (offset, &value) in bulk.iter().enumerate() {
                    assert_eq!(
                        value.to_bits(),
                        values[start + offset].to_bits(),
                        "range {start}..{end} offset {offset}"
                    );
                    assert_eq!(
                        window.get(offset).map(|v| v.to_bits()),
                        Some(value.to_bits()),
                        "range {start}..{end} get {offset}"
                    );
                }
            }
        }
    }

    #[test]
    fn clean_decimal_blocks_stay_byte_identical() {
        // Min-choice must never replace a clean decimal block: with the
        // scale bound, sparse only searches scales below the decimal
        // block's, where production already proved values inexact.
        let mut values: Vec<f64> = (0..1000)
            .map(|i| ((i * 37) % 100_003) as f64 / 10_000.0)
            .collect();
        values.extend((0..300).map(|_| 0.1234));
        let packed = PackedValues::try_pack(&values).expect("clean packs");
        assert!(packed.blocks.iter().all(|b| b.kind == KIND_DECIMAL));
        // Byte-identical to encoding every chunk with encode_block alone.
        let mut integers = [0i64; BLOCK];
        let mut scratch = [0u64; MAX_WORDS];
        let mut expected =
            size_of::<PackedValues>() + packed.blocks.len() * size_of::<BlockHeader>();
        for chunk in values.chunks(BLOCK) {
            let block = encode_block(chunk, &mut integers, &mut scratch).expect("clean decimal");
            expected += block.word_count * WORD_BYTES;
        }
        assert_eq!(packed.storage_bytes(), expected);
        assert_roundtrip(&packed, &values);
    }

    #[test]
    fn scale_zero_and_width_zero_blocks_skip_sparse() {
        // Exact at scale 1: decimal scale_idx == 0, sparse search skipped.
        let integers: Vec<f64> = (0..BLOCK).map(|i| ((i * 7) % 1000) as f64).collect();
        let packed = PackedValues::try_pack(&integers).expect("scale-zero packs");
        assert_eq!(packed.blocks[0].kind, KIND_DECIMAL);
        assert_eq!(packed.blocks[0].scale_idx, 0);
        assert_roundtrip(&packed, &integers);
        // Constant block: width 0, sparse search skipped.
        let constant = vec![0.1234; BLOCK];
        let packed = PackedValues::try_pack(&constant).expect("constant packs");
        assert_eq!(packed.blocks[0].kind, KIND_DECIMAL);
        assert_eq!(packed.blocks[0].width, 0);
        assert_roundtrip(&packed, &constant);
    }

    #[test]
    fn strict_mode_never_replaces_accepted_decimal_blocks() {
        // Mixed-scale block where min-choice picks sparse (see
        // sparse_min_choice_beats_wide_decimal): strict must keep the
        // wide decimal block production chose.
        let mut values: Vec<f64> = (0..BLOCK)
            .map(|i| ((i * 37) % 500) as f64 / 100.0)
            .collect();
        for &index in [10usize, 50, 100, 150, 200].iter() {
            values[index] = 0.123456 + index as f64;
        }
        let min_choice = PackedValues::try_pack(&values).expect("min-choice packs");
        assert_eq!(min_choice.blocks[0].kind, KIND_SPARSE);
        let strict = PackedValues::try_pack_strict(&values).expect("strict packs");
        assert_eq!(strict.blocks[0].kind, KIND_DECIMAL);
        assert!(strict.storage_bytes() > min_choice.storage_bytes());
        assert_roundtrip(&strict, &values);
    }

    #[test]
    fn strict_mode_keeps_clean_blocks_byte_identical() {
        let mut values: Vec<f64> = (0..1000)
            .map(|i| ((i * 37) % 100_003) as f64 / 10_000.0)
            .collect();
        values.extend((0..300).map(|_| 0.1234));
        let min_choice = PackedValues::try_pack(&values).expect("min-choice packs");
        let strict = PackedValues::try_pack_strict(&values).expect("strict packs");
        assert!(strict.blocks.iter().all(|b| b.kind == KIND_DECIMAL));
        assert_eq!(strict.storage_bytes(), min_choice.storage_bytes());
        assert_eq!(bits(&strict.to_vec()), bits(&values));
    }

    #[test]
    fn strict_mode_still_rescues_poisoned_raw_blocks() {
        let values = sparse_fixture();
        let strict = PackedValues::try_pack_strict(&values).expect("strict rescue packs");
        assert_eq!(strict.blocks[0].kind, KIND_SPARSE);
        assert!(strict.storage_bytes() < values.len() * FLOAT_BYTES);
        assert_roundtrip(&strict, &values);
        // Incompressible input stays unpacked in both modes.
        let mut state = 0x9e37_79b9_7f4a_7c15u64;
        let random: Vec<f64> = (0..1024)
            .map(|_| {
                state ^= state << 13;
                state ^= state >> 7;
                state ^= state << 17;
                f64::from_bits(state)
            })
            .collect();
        assert!(PackedValues::try_pack_strict(&random).is_none());
        assert!(PackedValues::try_pack(&random).is_none());
    }

    #[test]
    fn small_clean_table_keeps_decimal_kind() {
        let values: Vec<f64> = (0..49).map(|i| i as f64 / 1000.0).collect();
        let packed = PackedValues::try_pack(&values).expect("small clean packs");
        assert_eq!(packed.blocks[0].kind, KIND_DECIMAL);
        assert_roundtrip(&packed, &values);
    }

    #[test]
    #[ignore = "performance probe: run with --ignored --nocapture"]
    fn perf_pack_and_access() {
        use std::hint::black_box;
        use std::time::Instant;

        // Liberty-like mix: monotonic axes, pseudo-random decimal delays,
        // constants, and a raw specials block every 64 blocks.
        let block_count = 1024usize;
        let mut values: Vec<f64> = Vec::with_capacity(block_count * BLOCK);
        for block in 0..block_count {
            for i in 0..BLOCK {
                let index = block * BLOCK + i;
                values.push(match block % 64 {
                    0 => match i % 7 {
                        0 => -0.0,
                        1 => f64::from_bits(0x7ff8_0000_0000_0123),
                        2 => f64::INFINITY,
                        3 => f64::MIN_POSITIVE / 2.0,
                        4 => f64::NEG_INFINITY,
                        5 => f64::MAX,
                        _ => 0.0,
                    },
                    1..=31 => ((block % 8) * 1000 + i) as f64 / 1000.0,
                    32..=62 => {
                        let mixed = (index.wrapping_mul(2654435761) >> 16) % 1_000_000;
                        mixed as f64 / 10_000.0
                    }
                    _ => 0.001234,
                });
            }
        }
        let start = Instant::now();
        let packed = PackedValues::try_pack(black_box(&values)).expect("mixed data packs");
        let pack_elapsed = start.elapsed();
        let raw_bytes = values.len() * FLOAT_BYTES;
        let packed_bytes = packed.storage_bytes();
        assert!(packed_bytes < raw_bytes * 3 / 4);
        assert_roundtrip(&packed, &values);
        for range in [0..0, 0..1, BLOCK - 3..BLOCK + 4, BLOCK..BLOCK * 2] {
            let window = packed.window(range.clone());
            assert_eq!(bits(&window.to_vec()), bits(&values[range]));
            assert_eq!(window.get(window.len()), None);
        }

        let start = Instant::now();
        let materialized = packed.to_vec();
        let to_vec_elapsed = start.elapsed();
        assert_eq!(bits(&materialized), bits(&values));

        let mut state = 0x243f_6a88_85a3_08d3u64;
        let mut checksum = 0u64;
        let start = Instant::now();
        for _ in 0..1_000_000 {
            state ^= state << 13;
            state ^= state >> 7;
            state ^= state << 17;
            let index = (state >> 11) as usize % values.len();
            checksum ^= packed.get(index).expect("in range").to_bits();
        }
        let random_get_elapsed = start.elapsed();
        assert_ne!(black_box(checksum), 0);
        let start = Instant::now();
        let iterated_checksum = FloatValues::Packed(&packed)
            .iter()
            .fold(0u64, |acc, value| acc ^ value.to_bits());
        let iter_elapsed = start.elapsed();
        assert_ne!(black_box(iterated_checksum), 0);
        println!(
            "values={} raw_bytes={} packed_bytes={} ratio={:.3} \
             pack={:?} ({:.1} ns/value) to_vec={:?} ({:.1} ns/value) \
             random_get={:?} ({:.1} ns/get) iter={:?} ({:.1} ns/value)",
            values.len(),
            raw_bytes,
            packed_bytes,
            packed_bytes as f64 / raw_bytes as f64,
            pack_elapsed,
            pack_elapsed.as_nanos() as f64 / values.len() as f64,
            to_vec_elapsed,
            to_vec_elapsed.as_nanos() as f64 / values.len() as f64,
            random_get_elapsed,
            random_get_elapsed.as_nanos() as f64 / 1_000_000.0,
            iter_elapsed,
            iter_elapsed.as_nanos() as f64 / values.len() as f64,
        );
    }
}
