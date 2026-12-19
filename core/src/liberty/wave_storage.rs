//! Separate the CCS coordinate grid, time samples, and amplitude samples.

use std::ops::Range;
use std::sync::{Arc, OnceLock};

use super::dense_ccs::DenseCcs;
use super::number_storage::{FloatValues, PackedValues};
use super::table_storage::{Grid, Interner};
use super::{CcsTemplate, CcsVectorEntry, CcsVectorSet, missing_ccs_axes};

#[derive(Debug, Clone)]
pub(super) enum Stream {
    Raw(Box<[f64]>),
    Packed(Box<PackedValues>),
    Repeated(Arc<[f64]>),
}

impl Stream {
    fn new(raw: Vec<f64>, packed: Option<PackedValues>) -> Self {
        match packed {
            Some(packed) => Self::Packed(Box::new(packed)),
            None => Self::Raw(raw.into_boxed_slice()),
        }
    }

    fn window(&self, range: Range<usize>) -> FloatValues<'_> {
        match self {
            Self::Raw(values) => FloatValues::Raw(&values[range]),
            Self::Packed(values) => values.window(range),
            Self::Repeated(values) => FloatValues::Raw(values),
        }
    }

    pub(super) fn len(&self) -> usize {
        match self {
            Self::Raw(values) => values.len(),
            Self::Packed(values) => values.len(),
            Self::Repeated(values) => values.len(),
        }
    }

    pub(super) fn full(&self) -> FloatValues<'_> {
        self.window(0..self.len())
    }
}

fn stream_fingerprint(times: &Stream, values: &Stream) -> u64 {
    fn mix(hash: &mut u64, word: u64) {
        *hash = (hash.rotate_left(5) ^ word).wrapping_mul(0x517c_c1b7_2722_0a95);
    }
    fn mix_stream(hash: &mut u64, stream: &Stream) {
        // Repeated streams may only ever match other Repeated streams (see
        // streams_equal), so the kind class is part of the fingerprint.
        mix(hash, u64::from(matches!(stream, Stream::Repeated(_))));
        let values = stream.full();
        mix(hash, values.len() as u64);
        if values.is_empty() {
            return;
        }
        let step = (values.len() / 8).max(1);
        let mut index = 0;
        while index < values.len() {
            mix(hash, values.get(index).unwrap().to_bits());
            index += step;
        }
        mix(hash, values.get(values.len() - 1).unwrap().to_bits());
    }
    let mut hash = 0x9e37_79b9_7f4a_7c15u64;
    mix_stream(&mut hash, times);
    mix_stream(&mut hash, values);
    hash
}

/// The concatenated time and amplitude streams of one wave set. Identical
/// stream pairs are hash-consed library-wide during the share pass, so a
/// set keeps only an `Arc` to the shared pair.
#[derive(Debug, Clone)]
pub(super) struct WaveStreams {
    pub(super) times: Stream,
    pub(super) values: Stream,
    pub(super) fingerprint: u64,
}

impl WaveStreams {
    fn new(times: Stream, values: Stream) -> Self {
        let fingerprint = stream_fingerprint(&times, &values);
        Self {
            times,
            values,
            fingerprint,
        }
    }

    fn matches(&self, times: &Stream, values: &Stream) -> bool {
        streams_equal(&self.times, times) && streams_equal(&self.values, values)
    }

    fn same_content(&self, other: &Self) -> bool {
        self.matches(&other.times, &other.values)
    }
}

pub(super) struct WaveStreamsKey(pub(super) Arc<WaveStreams>);

impl PartialEq for WaveStreamsKey {
    fn eq(&self, other: &Self) -> bool {
        self.0.same_content(&other.0)
    }
}

impl Eq for WaveStreamsKey {}

impl std::hash::Hash for WaveStreamsKey {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        state.write_u64(self.0.fingerprint);
    }
}

pub(super) struct WaveStreamsView<'a> {
    pub(super) fingerprint: u64,
    pub(super) times: &'a Stream,
    pub(super) values: &'a Stream,
}

impl std::hash::Hash for WaveStreamsView<'_> {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        state.write_u64(self.fingerprint);
    }
}

impl hashbrown::Equivalent<WaveStreamsKey> for WaveStreamsView<'_> {
    fn equivalent(&self, key: &WaveStreamsKey) -> bool {
        key.0.fingerprint == self.fingerprint && key.0.matches(self.times, self.values)
    }
}

fn bits_equal(a: &[f64], b: &[f64]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    // SAFETY: f64 and u64 have the same size and alignment, and both slices
    // hold initialized values, so the bit view compares exact IEEE bits.
    let a: &[u64] = unsafe { std::slice::from_raw_parts(a.as_ptr().cast(), a.len()) };
    let b: &[u64] = unsafe { std::slice::from_raw_parts(b.as_ptr().cast(), b.len()) };
    a == b
}

/// Exact decoded-content equality, with one safety rule: `Repeated` stores
/// a single wave and its `window` ignores ranges, so it may only match
/// another `Repeated` stream. `Raw` and `Packed` may match each other.
fn streams_equal(a: &Stream, b: &Stream) -> bool {
    match (a, b) {
        (Stream::Repeated(x), Stream::Repeated(y)) => bits_equal(x, y),
        (Stream::Repeated(_), _) | (_, Stream::Repeated(_)) => false,
        (Stream::Raw(x), Stream::Raw(y)) => bits_equal(x, y),
        (Stream::Packed(x), Stream::Packed(y)) => {
            // Cheap structural reject before paying for the decode compare;
            // PackedValues exposes no structural equality.
            x.len() == y.len()
                && x.storage_bytes() == y.storage_bytes()
                && FloatValues::Packed(x)
                    .iter()
                    .zip(FloatValues::Packed(y).iter())
                    .all(|(u, v)| u.to_bits() == v.to_bits())
        }
        _ => {
            let (a, b) = (a.full(), b.full());
            a.len() == b.len()
                && a.iter()
                    .zip(b.iter())
                    .all(|(x, y)| x.to_bits() == y.to_bits())
        }
    }
}

#[derive(Debug, Clone)]
enum Layout {
    Dense {
        grid: Arc<Grid>,
        reference_times: Option<Box<[f64]>>,
        flags: u16,
    },
    Explicit {
        axes: Box<[f64]>,
        entries: Box<[CcsVectorEntry]>,
    },
}

#[derive(Debug, Clone)]
pub(super) struct FrozenWaves {
    layout: Layout,
    // The end of one wave is the start of the next. The final pair is a
    // sentinel so that short and irregular waves need no separate lengths.
    offsets: Box<[[u32; 2]]>,
    streams: Arc<WaveStreams>,
    templates: Vec<CcsTemplate>,
}

impl FrozenWaves {
    pub(super) fn freeze(set: &mut CcsVectorSet) {
        if set.frozen.is_some() || set.entries.is_empty() || set.pool.len() > u32::MAX as usize {
            return;
        }

        if set.entries.len() < 3 && set.pool.len() < 64 {
            return;
        }
        let dense = DenseCcs::recognize(&set.pool, &set.entries);
        let (time_len, value_len) = set.entries.iter().fold((0, 0), |(time, value), entry| {
            (
                time + entry.index_3_len as usize,
                value + entry.values_len as usize,
            )
        });
        let raw_bytes = (time_len + value_len) * size_of::<f64>();
        let extra_bytes = (set.entries.len() + 1) * size_of::<[u32; 2]>()
            + size_of::<Self>()
            + size_of::<WaveStreams>();
        if dense.is_none() && raw_bytes <= extra_bytes {
            return;
        }
        let mut times = Vec::with_capacity(time_len);
        let mut values = Vec::with_capacity(value_len);
        let mut offsets = Vec::with_capacity(set.entries.len() + 1);
        for entry in &set.entries {
            let time_start =
                entry.data_start as usize + entry.index_1_len as usize + entry.index_2_len as usize;
            let value_start = time_start + entry.index_3_len as usize;
            offsets.push([times.len() as u32, values.len() as u32]);
            times.extend_from_slice(&set.pool[time_start..value_start]);
            values
                .extend_from_slice(&set.pool[value_start..value_start + entry.values_len as usize]);
        }
        offsets.push([times.len() as u32, values.len() as u32]);

        let packed_times = PackedValues::try_pack_strict(&times);
        // A short voltage waveform often uses the same voltage levels for
        // every slew. Keep a single copy, later shared across wave sets.
        let repeated = if value_len <= 64 && set.entries.len() > 1 {
            let width = set.entries[0].values_len as usize;
            width > 0
                && set
                    .entries
                    .iter()
                    .all(|entry| entry.values_len as usize == width)
                && values.chunks_exact(width).skip(1).all(|wave| {
                    wave.iter()
                        .zip(&values[..width])
                        .all(|(a, b)| a.to_bits() == b.to_bits())
                })
        } else {
            false
        };
        let packed_values = if repeated {
            None
        } else {
            // Wave streams use strict production-first sparse rescue: sparse
            // blocks replace only raw fallbacks, never accepted decimal
            // blocks. Min-choice on large tables is handled by table_storage.
            PackedValues::try_pack_strict(&values)
        };
        let layout = if let Some(dense) = dense {
            Layout::Dense {
                grid: Arc::new([dense.slews.into(), dense.loads.into(), Arc::default()]),
                reference_times: dense.reference_times.map(Vec::into_boxed_slice),
                flags: set.entries[0].flags_and_template,
            }
        } else {
            let coordinate_len = set.pool.len() - time_len - value_len;
            let amplitudes = if repeated {
                set.entries[0].values_len as usize
            } else {
                value_len
            };
            let packed_bytes = packed_times
                .as_ref()
                .map_or(time_len * size_of::<f64>(), PackedValues::storage_bytes)
                + packed_values
                    .as_ref()
                    .map_or(amplitudes * size_of::<f64>(), PackedValues::storage_bytes);
            if raw_bytes - packed_bytes <= extra_bytes {
                return;
            }
            let mut axes = Vec::with_capacity(coordinate_len);
            let mut entries = std::mem::take(&mut set.entries);
            for entry in &mut entries {
                let start = entry.data_start as usize;
                let end = start + entry.index_1_len as usize + entry.index_2_len as usize;
                entry.data_start = axes.len() as u32;
                axes.extend_from_slice(&set.pool[start..end]);
            }
            Layout::Explicit {
                axes: axes.into_boxed_slice(),
                entries: entries.into_boxed_slice(),
            }
        };
        let values = if repeated {
            Stream::Repeated(Arc::from(&values[..(offsets[1][1] as usize)]))
        } else {
            Stream::new(values, packed_values)
        };
        let streams = Arc::new(WaveStreams::new(Stream::new(times, packed_times), values));
        set.frozen = Some(Arc::new(Self {
            layout,
            offsets: offsets.into_boxed_slice(),
            streams,
            templates: std::mem::take(&mut set.templates),
        }));
        set.pool = Vec::new();
        set.entries = Vec::new();
    }

    pub(super) fn len(&self) -> usize {
        self.offsets.len() - 1
    }

    pub(super) fn templates_for_resolution(&mut self) -> (&mut [CcsTemplate], u16) {
        let missing = match &self.layout {
            Layout::Dense { flags, .. } => !flags & 0x7,
            Layout::Explicit { entries, .. } => missing_ccs_axes(entries),
        };
        (&mut self.templates, missing)
    }

    pub(super) fn share(&mut self, interner: &mut Interner) {
        if let Layout::Dense { grid, .. } = &mut self.layout {
            *grid = interner.share_grid(grid.each_ref().map(Arc::clone));
        }
        if let Some(streams) = Arc::get_mut(&mut self.streams) {
            if let Stream::Repeated(values) = &mut streams.values {
                // Content-identical replacement; the freeze-time fingerprint
                // over these values remains valid.
                *values = interner.share_numbers(Arc::clone(values));
            }
        }
        interner.share_wave_streams(&mut self.streams);
    }

    fn flags(&self, i: usize) -> u16 {
        match &self.layout {
            Layout::Dense { flags, .. } => *flags,
            Layout::Explicit { entries, .. } => entries[i].flags_and_template,
        }
    }
}

#[derive(Debug, Clone)]
pub(super) struct WaveView {
    waves: Arc<FrozenWaves>,
    index: usize,
    // Python can enumerate waves and read samples without decoding a time
    // axis. Calls that need a contiguous time axis cache just this wave.
    time: OnceLock<Box<[f64]>>,
}

impl WaveView {
    pub(super) fn new(waves: &Arc<FrozenWaves>, index: usize) -> Self {
        assert!(index < waves.len());
        Self {
            waves: Arc::clone(waves),
            index,
            time: OnceLock::new(),
        }
    }

    fn flags(&self) -> u16 {
        self.waves.flags(self.index)
    }

    pub(super) fn reference_time(&self) -> Option<f64> {
        if self.flags() & 0x8 == 0 {
            return None;
        }
        match &self.waves.layout {
            Layout::Dense {
                grid,
                reference_times,
                ..
            } => Some(reference_times.as_ref().unwrap()[self.index / grid[1].len()]),
            Layout::Explicit { entries, .. } => Some(entries[self.index].reference_time),
        }
    }

    pub(super) fn template(&self) -> Option<&CcsTemplate> {
        let slot = (self.flags() >> 4) as usize;
        slot.checked_sub(1)
            .map(|index| &self.waves.templates[index])
    }

    pub(super) fn local_axes(&self) -> [bool; 3] {
        let flags = self.flags();
        [0, 1, 2].map(|axis| flags & (1 << axis) != 0)
    }

    fn range(&self, stream: usize) -> Range<usize> {
        self.waves.offsets[self.index][stream] as usize
            ..self.waves.offsets[self.index + 1][stream] as usize
    }

    fn inherited_axis(&self, axis: usize) -> &[f64] {
        self.template().map_or(&[], |template| &template.2[axis])
    }

    fn local_coordinate(&self, axis: usize) -> &[f64] {
        match &self.waves.layout {
            Layout::Dense { grid, .. } => {
                let width = grid[1].len();
                let position = if axis == 0 {
                    self.index / width
                } else {
                    self.index % width
                };
                std::slice::from_ref(&grid[axis][position])
            }
            Layout::Explicit { axes, entries } => {
                let entry = &entries[self.index];
                let start = entry.data_start as usize;
                let mid = start + entry.index_1_len as usize;
                if axis == 0 {
                    &axes[start..mid]
                } else {
                    &axes[mid..mid + entry.index_2_len as usize]
                }
            }
        }
    }

    pub(super) fn axis_lengths(&self) -> [usize; 3] {
        [0, 1, 2].map(|axis| {
            if self.flags() & (1 << axis) == 0 {
                self.inherited_axis(axis).len()
            } else if axis == 2 {
                self.range(0).len()
            } else {
                self.local_coordinate(axis).len()
            }
        })
    }

    pub(super) fn axis(&self, axis: usize) -> &[f64] {
        if self.flags() & (1 << axis) == 0 {
            return self.inherited_axis(axis);
        }
        if axis < 2 {
            return self.local_coordinate(axis);
        }
        match self.waves.streams.times.window(self.range(0)) {
            FloatValues::Raw(times) => times,
            times => self.time.get_or_init(|| times.to_vec().into_boxed_slice()),
        }
    }

    pub(super) fn values(&self) -> FloatValues<'_> {
        self.waves.streams.values.window(self.range(1))
    }
}

#[cfg(test)]
mod tests {
    use std::hint::black_box;
    use std::time::Instant;

    use super::*;

    fn rectangle(slews: u16, loads: u16, samples: u16) -> CcsVectorSet {
        let mut set = CcsVectorSet::default();
        let slot = set.intern_template("ccs").unwrap();
        set.templates[0].1[2] = Some("time".to_owned());
        set.templates[0].2[2] = vec![0.125, 0.25, 0.375];
        for slew in 0..slews {
            for load in 0..loads {
                set.entries.push(CcsVectorEntry {
                    reference_time: slew as f64 / 1000.0,
                    data_start: set.pool.len() as u32,
                    values_len: u32::from(samples),
                    index_1_len: 1,
                    index_2_len: 1,
                    index_3_len: samples,
                    flags_and_template: (slot << 4) | 0xf,
                });
                set.pool.extend([slew as f64 / 10.0, load as f64 / 100.0]);
                set.pool
                    .extend((0..samples).map(|sample| (slew + sample) as f64 / 1000.0));
                set.pool
                    .extend((0..samples).map(|sample| (load + sample) as f64 / 10_000.0));
            }
        }
        set
    }

    #[test]
    #[ignore = "local release-mode benchmark for CCS packing and waveform access"]
    fn wave_storage_performance() {
        let dense = rectangle(7, 7, 23);
        let mut explicit = dense.clone();
        explicit.entries.swap(1, 4);
        // Inherit the time axis of one irregular wave. Its pool still
        // contains values only after the two coordinates.
        let first = &mut explicit.entries[0];
        first.values_len += u32::from(first.index_3_len);
        first.index_3_len = 0;
        first.flags_and_template &= !0x4;

        for (label, raw) in [
            ("dense", dense),
            ("explicit", explicit),
            ("repeated", rectangle(3, 1, 5)),
        ] {
            let mut sets = vec![raw.clone(); 512];
            let started = Instant::now();
            for set in &mut sets {
                FrozenWaves::freeze(black_box(set));
            }
            let packed = started.elapsed();
            let mut interner = Interner::default();
            let mut first_grid = None;
            let mut first_samples = None;
            for set in &mut sets {
                let waves = Arc::get_mut(set.frozen.as_mut().unwrap()).unwrap();
                waves.share(&mut interner);
                if let Layout::Dense { grid, .. } = &waves.layout {
                    assert!(Arc::ptr_eq(
                        first_grid.get_or_insert_with(|| Arc::clone(grid)),
                        grid
                    ));
                }
                if label == "repeated" {
                    let Stream::Repeated(samples) = &waves.streams.values else {
                        panic!("repeated amplitudes should be shared");
                    };
                    assert!(Arc::ptr_eq(
                        first_samples.get_or_insert_with(|| Arc::clone(samples)),
                        samples
                    ));
                }
            }
            let frozen = &sets[0];
            for (index, old) in raw.materialize_all().into_iter().enumerate() {
                let new = frozen.view_one(index);
                assert_eq!(new.table_name(), old.name);
                assert_eq!(new.table_template(), old.template.as_deref());
                assert_eq!(new.table_axis_vars(), &old.axis_vars);
                assert_eq!(
                    new.reference_time.map(f64::to_bits),
                    old.reference_time.map(f64::to_bits)
                );
                for (axis, original) in
                    new.table_axes()
                        .into_iter()
                        .zip([old.index_1, old.index_2, old.index_3])
                {
                    assert!(
                        axis.iter()
                            .map(|v| v.to_bits())
                            .eq(original.into_iter().map(f64::to_bits))
                    );
                }
                assert!(
                    new.table_values()
                        .iter()
                        .map(f64::to_bits)
                        .eq(old.values.into_iter().map(f64::to_bits))
                );
            }
            let views: Vec<_> = sets
                .iter()
                .flat_map(|set| (0..set.len()).map(|i| set.view_one(i)))
                .collect();
            let started = Instant::now();
            let mut sum = 0.0;
            let sample_count = views[0].table_values().len();
            for i in 0..500_000 {
                sum += views[i % views.len()]
                    .table_values()
                    .get(black_box(i % sample_count.min(23)))
                    .unwrap();
            }
            black_box(sum);
            println!(
                "{label}: {} groups packed in {packed:?}, {:.1} ns/value",
                sets.len(),
                started.elapsed().as_nanos() as f64 / 500_000.0
            );
        }
    }
    fn share_set(set: &mut CcsVectorSet, interner: &mut Interner) {
        let waves = Arc::get_mut(set.frozen.as_mut().unwrap()).expect("unique frozen waves");
        waves.share(interner);
    }

    fn streams_of(set: &CcsVectorSet) -> &Arc<WaveStreams> {
        &set.frozen.as_ref().unwrap().streams
    }

    fn wave_bits(set: &CcsVectorSet) -> Vec<(Vec<u64>, Vec<u64>)> {
        (0..set.len())
            .map(|i| {
                let view = set.view_one(i);
                (
                    view.table_axes()[2].iter().map(|v| v.to_bits()).collect(),
                    view.table_values().iter().map(|v| v.to_bits()).collect(),
                )
            })
            .collect()
    }

    #[test]
    fn duplicate_sets_share_streams() {
        let raw = rectangle(2, 2, 23);
        let mut a = raw.clone();
        let mut b = raw.clone();
        FrozenWaves::freeze(&mut a);
        FrozenWaves::freeze(&mut b);
        let mut interner = Interner::default();
        share_set(&mut a, &mut interner);
        share_set(&mut b, &mut interner);
        assert!(Arc::ptr_eq(streams_of(&a), streams_of(&b)));
        assert_eq!(wave_bits(&a), wave_bits(&b));
        assert_eq!(wave_bits(&a), wave_bits(&raw));
    }

    #[test]
    fn distinct_sets_stay_distinct() {
        let mut a = rectangle(2, 2, 23);
        let mut b = rectangle(2, 2, 23);
        b.pool[10] += 1.0;
        FrozenWaves::freeze(&mut a);
        FrozenWaves::freeze(&mut b);
        let mut interner = Interner::default();
        share_set(&mut a, &mut interner);
        share_set(&mut b, &mut interner);
        assert!(!Arc::ptr_eq(streams_of(&a), streams_of(&b)));
        assert_ne!(wave_bits(&a), wave_bits(&b));
    }

    #[test]
    fn repeated_sets_share_streams() {
        let mut a = rectangle(3, 1, 5);
        let mut b = rectangle(3, 1, 5);
        FrozenWaves::freeze(&mut a);
        FrozenWaves::freeze(&mut b);
        // Both take the Repeated values path.
        assert!(matches!(streams_of(&a).values, Stream::Repeated(_)));
        let mut interner = Interner::default();
        share_set(&mut a, &mut interner);
        share_set(&mut b, &mut interner);
        assert!(Arc::ptr_eq(streams_of(&a), streams_of(&b)));
        assert_eq!(wave_bits(&a), wave_bits(&b));
    }

    fn manual_set(times: Stream, values: Stream) -> CcsVectorSet {
        let mut set = CcsVectorSet::default();
        set.frozen = Some(Arc::new(FrozenWaves {
            layout: Layout::Explicit {
                axes: Box::new([]),
                entries: Box::new([]),
            },
            offsets: Box::new([[0, 0], [4, 4]]),
            streams: Arc::new(WaveStreams::new(times, values)),
            templates: Vec::new(),
        }));
        set
    }

    #[test]
    fn raw_and_packed_same_content_share() {
        let times = [0.0, 0.25, 0.5, 0.75];
        let values: Vec<f64> = (0..4).map(|i| i as f64 / 1000.0).collect();
        let mut a = manual_set(
            Stream::Raw(times.into()),
            Stream::new(values.clone(), PackedValues::try_pack(&values)),
        );
        let mut b = manual_set(
            Stream::new(times.to_vec(), PackedValues::try_pack(&times)),
            Stream::Raw(values.into()),
        );
        let mut interner = Interner::default();
        share_set(&mut a, &mut interner);
        share_set(&mut b, &mut interner);
        assert!(Arc::ptr_eq(streams_of(&a), streams_of(&b)));
    }

    #[test]
    fn specials_share_by_exact_bits() {
        fn raw(values: [f64; 4]) -> Stream {
            Stream::Raw(values.into())
        }
        let times = [0.0, 0.25, 0.5, 0.75];
        let nan_a = f64::from_bits(0x7ff8_0000_0000_0123);
        let nan_b = f64::from_bits(0x7ff8_0000_0000_0456);
        let cases: Vec<[f64; 4]> = vec![
            [nan_a, -0.0, 0.0, f64::MIN_POSITIVE / 2.0],
            [nan_a, -0.0, 0.0, f64::MIN_POSITIVE / 2.0],
            [nan_b, -0.0, 0.0, f64::MIN_POSITIVE / 2.0],
            [nan_a, 0.0, 0.0, f64::MIN_POSITIVE / 2.0],
        ];
        let mut sets: Vec<CcsVectorSet> = cases
            .iter()
            .map(|values| manual_set(raw(times), raw(*values)))
            .collect();
        let mut interner = Interner::default();
        for set in &mut sets {
            share_set(set, &mut interner);
        }
        let arc = |i: usize| streams_of(&sets[i]);
        assert!(Arc::ptr_eq(arc(0), arc(1)), "identical specials share");
        assert!(
            !Arc::ptr_eq(arc(0), arc(2)),
            "different NaN payloads differ"
        );
        assert!(!Arc::ptr_eq(arc(0), arc(3)), "-0.0 differs from 0.0");
        for (set, expected) in sets.iter().zip(&cases) {
            let got: Vec<u64> = streams_of(set)
                .values
                .full()
                .iter()
                .map(|v| v.to_bits())
                .collect();
            let want: Vec<u64> = expected.iter().map(|v| v.to_bits()).collect();
            assert_eq!(got, want);
        }
    }

    #[test]
    fn stage_compact_waves_share_with_table_waves() {
        use super::super::{CcsnStageData, TimingTableData};
        let raw = rectangle(2, 2, 23);
        let mut plain = raw.clone();
        let mut stage = CcsnStageData {
            name: String::new(),
            is_inverting: None,
            is_needed: None,
            is_pass_gate: None,
            stage_type: None,
            miller_cap_rise: None,
            miller_cap_fall: None,
            when: None,
            mode: None,
            dc_current: None,
            output_voltage_rise: Vec::<TimingTableData>::new(),
            output_voltage_fall: Vec::<TimingTableData>::new(),
            compact_output_voltage_rise: raw.clone(),
            compact_output_voltage_fall: CcsVectorSet::default(),
        };
        FrozenWaves::freeze(&mut plain);
        FrozenWaves::freeze(&mut stage.compact_output_voltage_rise);
        let mut interner = Interner::default();
        share_set(&mut plain, &mut interner);
        let waves =
            Arc::get_mut(stage.compact_output_voltage_rise.frozen.as_mut().unwrap()).unwrap();
        waves.share(&mut interner);
        assert!(Arc::ptr_eq(
            streams_of(&plain),
            streams_of(&stage.compact_output_voltage_rise)
        ));
        assert_eq!(
            wave_bits(&stage.compact_output_voltage_rise),
            wave_bits(&raw)
        );
    }

    fn manual_wave_set(
        times: Stream,
        values: Stream,
        offsets: &[[u32; 2]],
        waves: usize,
    ) -> CcsVectorSet {
        manual_wave_set_width(times, values, offsets, waves, 5)
    }

    fn manual_wave_set_width(
        times: Stream,
        values: Stream,
        offsets: &[[u32; 2]],
        waves: usize,
        width: u32,
    ) -> CcsVectorSet {
        let mut set = CcsVectorSet::default();
        let entries: Vec<CcsVectorEntry> = (0..waves)
            .map(|_| CcsVectorEntry {
                reference_time: 0.0,
                data_start: 0,
                values_len: width,
                index_1_len: 0,
                index_2_len: 0,
                index_3_len: 0,
                flags_and_template: 0x4,
            })
            .collect();
        set.frozen = Some(Arc::new(FrozenWaves {
            layout: Layout::Explicit {
                axes: Box::new([]),
                entries: entries.into_boxed_slice(),
            },
            offsets: offsets.to_vec().into_boxed_slice(),
            streams: Arc::new(WaveStreams::new(times, values)),
            templates: Vec::new(),
        }));
        set
    }

    #[test]
    fn repeated_never_merges_with_single_wave() {
        // 49 values so the Packed variant clears try_pack's internal floor.
        let stored: Vec<f64> = (0..49).map(|i| i as f64 / 1000.0).collect();
        let empty_times = || Stream::Raw(Box::new([]));
        let mut single = manual_wave_set_width(
            empty_times(),
            Stream::Raw(stored.clone().into()),
            &[[0, 0], [0, 49]],
            1,
            49,
        );
        let packed = PackedValues::try_pack(&stored);
        assert!(matches!(packed, Some(_)), "fixture values must pack");
        let mut packed_single = manual_wave_set_width(
            empty_times(),
            Stream::new(stored.clone(), packed),
            &[[0, 0], [0, 49]],
            1,
            49,
        );
        let mut repeated = manual_wave_set_width(
            empty_times(),
            Stream::Repeated(Arc::from(&stored[..])),
            &[[0, 0], [0, 49], [0, 98]],
            2,
            49,
        );
        let mut interner = Interner::default();
        // Intern the single-wave sets first: the hazardous order, where the
        // repeated set would adopt a 5-value Raw/Packed stream and then
        // window(5..10) on wave 1.
        share_set(&mut single, &mut interner);
        share_set(&mut packed_single, &mut interner);
        share_set(&mut repeated, &mut interner);
        assert!(
            !Arc::ptr_eq(streams_of(&repeated), streams_of(&single)),
            "repeated must not adopt single-wave raw streams"
        );
        assert!(!Arc::ptr_eq(
            streams_of(&repeated),
            streams_of(&packed_single)
        ));
        assert!(
            Arc::ptr_eq(streams_of(&single), streams_of(&packed_single)),
            "raw and packed single-wave sets still share"
        );
        let want: Vec<u64> = stored.iter().map(|v| v.to_bits()).collect();
        for i in 0..2 {
            let got: Vec<u64> = repeated
                .view_one(i)
                .table_values()
                .iter()
                .map(|v| v.to_bits())
                .collect();
            assert_eq!(got, want, "repeated wave {i}");
        }
        let got: Vec<u64> = single
            .view_one(0)
            .table_values()
            .iter()
            .map(|v| v.to_bits())
            .collect();
        assert_eq!(got, want, "single wave");
    }

    #[test]
    fn repeated_sets_with_equal_content_still_share() {
        let stored = [0.0, 0.25, 0.5, 0.75, 1.0];
        let empty_times = || Stream::Raw(Box::new([]));
        let mut a = manual_wave_set(
            empty_times(),
            Stream::Repeated(Arc::from(stored)),
            &[[0, 0], [0, 5], [0, 10]],
            2,
        );
        let mut b = manual_wave_set(
            empty_times(),
            Stream::Repeated(Arc::from(stored)),
            &[[0, 0], [0, 5], [0, 10], [0, 15]],
            3,
        );
        let mut interner = Interner::default();
        share_set(&mut a, &mut interner);
        share_set(&mut b, &mut interner);
        assert!(Arc::ptr_eq(streams_of(&a), streams_of(&b)));
        let want: Vec<u64> = stored.iter().map(|v| v.to_bits()).collect();
        for (set, waves) in [(&a, 2), (&b, 3)] {
            for i in 0..waves {
                let got: Vec<u64> = set
                    .view_one(i)
                    .table_values()
                    .iter()
                    .map(|v| v.to_bits())
                    .collect();
                assert_eq!(got, want);
            }
        }
    }
}
