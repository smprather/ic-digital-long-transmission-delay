use super::CcsVectorEntry;

/// Dense rectangular coordinates of one CCS timing wave set.
///
/// `slews` and `loads` are the distinct `index_1` / `index_2` coordinates in
/// source (first-appearance) order; `reference_times` holds one entry per
/// slew row when every vector carries a `reference_time`. Coordinates are
/// recovered bit-for-bit from the pool and are never reordered, so the
/// caller can intern the two axes directly. Vectors that do not form a
/// complete slew-outer / load-inner rectangle simply do not recognize and
/// keep their existing explicit storage as the fallback.
#[derive(Debug, Clone)]
pub(super) struct DenseCcs {
    pub(super) slews: Vec<f64>,
    pub(super) loads: Vec<f64>,
    pub(super) reference_times: Option<Vec<f64>>,
}

const LOCAL_INDEX_1: u16 = 0x1;
const LOCAL_INDEX_2: u16 = 0x2;
const HAS_REFERENCE_TIME: u16 = 0x8;

fn bits_to_f64s(bits: &[u64]) -> Vec<f64> {
    bits.iter().map(|&bits| f64::from_bits(bits)).collect()
}

fn bits_distinct(bits: &[u64]) -> bool {
    if bits.len() <= 32 {
        (0..bits.len()).all(|i| !bits[..i].contains(&bits[i]))
    } else {
        let mut seen = std::collections::HashSet::with_capacity(bits.len());
        bits.iter().all(|&bits| seen.insert(bits))
    }
}

impl DenseCcs {
    /// Validate `entries` (in source order) over `pool` as a dense rectangle.
    ///
    /// Every vector must carry a local singleton slew (`index_1`) and load
    /// (`index_2`), share one `flags_and_template` (local-axis bits,
    /// reference-time bit and template slot), and appear in complete
    /// slew-outer / load-inner order with no duplicate coordinate key.
    /// `reference_time` is optionally shared bit-identically across the
    /// loads of each slew row. Any irregularity returns `None`.
    pub(super) fn recognize(pool: &[f64], entries: &[CcsVectorEntry]) -> Option<Self> {
        let first = entries.first()?;
        let flags = first.flags_and_template;
        if flags & (LOCAL_INDEX_1 | LOCAL_INDEX_2) != (LOCAL_INDEX_1 | LOCAL_INDEX_2) {
            return None;
        }
        if entries.len() == 49 {
            Self::recognize_7x7(pool, entries, flags)
                .or_else(|| Self::recognize_rect(pool, entries, flags))
        } else {
            Self::recognize_rect(pool, entries, flags)
        }
    }

    /// Slew/load bit patterns of one entry, bounds-checked against `pool`.
    ///
    /// The pool layout is `[index_1, index_2, index_3, values]` from
    /// `data_start`; with both singleton lengths verified the load sits at
    /// `data_start + 1`. The full claimed extent must fit the pool, so a
    /// truncated or corrupt descriptor yields `None` instead of a panic.
    #[inline]
    fn slew_load_bits(pool: &[f64], entry: &CcsVectorEntry) -> Option<(u64, u64)> {
        if entry.index_1_len != 1 || entry.index_2_len != 1 {
            return None;
        }
        let start = entry.data_start as usize;
        let total = (entry.index_1_len as usize)
            .checked_add(entry.index_2_len as usize)?
            .checked_add(entry.index_3_len as usize)?
            .checked_add(entry.values_len as usize)?;
        if start.checked_add(total)? > pool.len() {
            return None;
        }
        let slew = pool.get(start)?;
        let load = pool.get(start + 1)?;
        Some((slew.to_bits(), load.to_bits()))
    }

    /// Fast path for the common 7x7 CCST grid: stack buffers only, one
    /// allocation per output vector after validation succeeds.
    fn recognize_7x7(pool: &[f64], entries: &[CcsVectorEntry], flags: u16) -> Option<Self> {
        debug_assert_eq!(entries.len(), 49);
        let has_reference = flags & HAS_REFERENCE_TIME != 0;
        let mut slew_bits = [0u64; 7];
        let mut load_bits = [0u64; 7];
        let mut reference_bits = [0u64; 7];
        let mut row = 0usize;
        let mut col = 0usize;
        for entry in entries {
            if entry.flags_and_template != flags {
                return None;
            }
            let (slew, load) = Self::slew_load_bits(pool, entry)?;
            if col == 0 {
                if slew_bits[..row].contains(&slew) {
                    return None;
                }
                slew_bits[row] = slew;
                if has_reference {
                    reference_bits[row] = entry.reference_time.to_bits();
                }
            } else if slew != slew_bits[row] {
                return None;
            }
            if row == 0 {
                if load_bits[..col].contains(&load) {
                    return None;
                }
                load_bits[col] = load;
            } else if load != load_bits[col] {
                return None;
            }
            if has_reference && col > 0 && entry.reference_time.to_bits() != reference_bits[row] {
                return None;
            }
            col += 1;
            if col == 7 {
                col = 0;
                row += 1;
            }
        }
        Some(Self {
            slews: bits_to_f64s(&slew_bits),
            loads: bits_to_f64s(&load_bits),
            reference_times: has_reference.then(|| bits_to_f64s(&reference_bits)),
        })
    }

    /// Bounds-safe recognition for any other rectangle size. The first
    /// row fixes the load count; every cell is then checked against its
    /// row slew, column load and row reference time by exact bits.
    fn recognize_rect(pool: &[f64], entries: &[CcsVectorEntry], flags: u16) -> Option<Self> {
        let count = entries.len();
        let (first_slew, _) = Self::slew_load_bits(pool, &entries[0])?;
        let mut num_loads = 0usize;
        while num_loads < count {
            let (slew, _) = Self::slew_load_bits(pool, &entries[num_loads])?;
            if slew != first_slew {
                break;
            }
            num_loads += 1;
        }
        if num_loads == 0 || count % num_loads != 0 {
            return None;
        }
        let num_slews = count / num_loads;
        let has_reference = flags & HAS_REFERENCE_TIME != 0;

        let mut load_bits = Vec::with_capacity(num_loads);
        for entry in &entries[..num_loads] {
            load_bits.push(Self::slew_load_bits(pool, entry)?.1);
        }
        let mut slew_bits = Vec::with_capacity(num_slews);
        let mut reference_bits = Vec::with_capacity(if has_reference { num_slews } else { 0 });
        for row in 0..num_slews {
            let head = &entries[row * num_loads];
            slew_bits.push(Self::slew_load_bits(pool, head)?.0);
            if has_reference {
                reference_bits.push(head.reference_time.to_bits());
            }
        }
        if !bits_distinct(&slew_bits) || !bits_distinct(&load_bits) {
            return None;
        }

        let mut index = 0usize;
        for row in 0..num_slews {
            for col in 0..num_loads {
                let entry = &entries[index];
                index += 1;
                if entry.flags_and_template != flags {
                    return None;
                }
                let (slew, load) = Self::slew_load_bits(pool, entry)?;
                if slew != slew_bits[row] || load != load_bits[col] {
                    return None;
                }
                if has_reference && entry.reference_time.to_bits() != reference_bits[row] {
                    return None;
                }
            }
        }
        Some(Self {
            slews: bits_to_f64s(&slew_bits),
            loads: bits_to_f64s(&load_bits),
            reference_times: has_reference.then(|| bits_to_f64s(&reference_bits)),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    const LOCAL: u16 = LOCAL_INDEX_1 | LOCAL_INDEX_2 | 0x4;
    const TEMPLATE_1: u16 = 1 << 4;

    /// Pool + entries for `(slew, load, reference)` triples in source order.
    /// Each vector stores `[slew, load, t0, t1, v0, v1]`.
    fn build(cells: &[(f64, f64, Option<f64>)], flags: u16) -> (Vec<f64>, Vec<CcsVectorEntry>) {
        let mut pool = Vec::with_capacity(cells.len() * 6);
        let mut entries = Vec::with_capacity(cells.len());
        for &(slew, load, reference) in cells {
            let data_start = pool.len() as u32;
            pool.extend_from_slice(&[slew, load, 0.01, 0.02, -0.1, -0.2]);
            entries.push(CcsVectorEntry {
                reference_time: reference.unwrap_or(0.0),
                data_start,
                values_len: 2,
                index_1_len: 1,
                index_2_len: 1,
                index_3_len: 2,
                flags_and_template: flags
                    | if reference.is_some() {
                        HAS_REFERENCE_TIME
                    } else {
                        0
                    },
            });
        }
        (pool, entries)
    }

    fn rect(slews: &[f64], loads: &[f64], refs: Option<&[f64]>) -> Vec<(f64, f64, Option<f64>)> {
        let mut cells = Vec::with_capacity(slews.len() * loads.len());
        for (row, &slew) in slews.iter().enumerate() {
            for &load in loads {
                cells.push((slew, load, refs.map(|refs| refs[row])));
            }
        }
        cells
    }

    fn bits(values: &[f64]) -> Vec<u64> {
        values.iter().map(|value| value.to_bits()).collect()
    }

    #[test]
    fn recognizes_7x7_with_reference_times() {
        let slews: Vec<f64> = (0..7).map(|i| 0.01 * (i + 1) as f64).collect();
        let loads: Vec<f64> = (0..7).map(|i| 0.001 * (i + 1) as f64).collect();
        let refs: Vec<f64> = (0..7).map(|i| 0.0005 * (i + 1) as f64).collect();
        let (pool, entries) = build(&rect(&slews, &loads, Some(&refs)), TEMPLATE_1 | LOCAL);
        let dense = DenseCcs::recognize(&pool, &entries).expect("7x7 dense set");
        assert_eq!(bits(&dense.slews), bits(&slews));
        assert_eq!(bits(&dense.loads), bits(&loads));
        assert_eq!(bits(dense.reference_times.as_deref().unwrap()), bits(&refs));
    }

    #[test]
    fn recognizes_rect_without_reference_and_single() {
        let (pool, entries) = build(
            &rect(&[0.02, 0.01], &[0.003, 0.001, 0.002], None),
            TEMPLATE_1 | LOCAL,
        );
        let dense = DenseCcs::recognize(&pool, &entries).expect("2x3 dense set");
        assert_eq!(dense.slews, [0.02, 0.01]);
        assert_eq!(dense.loads, [0.003, 0.001, 0.002]);
        assert_eq!(dense.reference_times, None);

        let (pool, entries) = build(&[(0.01, 0.001, Some(0.005))], LOCAL);
        let dense = DenseCcs::recognize(&pool, &entries).expect("1x1 dense set");
        assert_eq!(dense.slews, [0.01]);
        assert_eq!(dense.loads, [0.001]);
        assert_eq!(dense.reference_times.as_deref(), Some(&[0.005][..]));
    }

    #[test]
    fn preserves_exact_bits_and_source_order() {
        let slews = [0.03, 0.01, -0.0, 0.0];
        let loads = [0.5, 0.05];
        let (pool, entries) = build(&rect(&slews, &loads, None), LOCAL);
        let dense = DenseCcs::recognize(&pool, &entries).expect("unsorted dense set");
        assert_eq!(bits(&dense.slews), bits(&slews));
        assert_eq!(bits(&dense.loads), bits(&loads));
    }

    #[test]
    fn rejects_empty_non_singleton_and_inherited_axes() {
        assert!(DenseCcs::recognize(&[], &[]).is_none());
        let cells = rect(&[0.01, 0.02], &[0.001, 0.002], None);

        let (pool, mut entries) = build(&cells, LOCAL);
        entries[0].index_1_len = 2;
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        let (pool, entries) = build(&cells, LOCAL & !LOCAL_INDEX_2);
        assert!(DenseCcs::recognize(&pool, &entries).is_none());
    }

    #[test]
    fn rejects_template_flags_and_reference_mismatches() {
        let cells = rect(&[0.01, 0.02], &[0.001, 0.002], Some(&[0.005, 0.006]));

        let (pool, mut entries) = build(&cells, TEMPLATE_1 | LOCAL);
        entries[3].flags_and_template += 1 << 4;
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        let (pool, mut entries) = build(&cells, TEMPLATE_1 | LOCAL);
        entries[1].flags_and_template &= !0x4;
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        let (pool, mut entries) = build(&cells, TEMPLATE_1 | LOCAL);
        entries[1].reference_time = 0.007;
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        // Bit-identical means +0.0 does not stand in for -0.0.
        let zero_cells = rect(&[0.01], &[0.001, 0.002], Some(&[0.0]));
        let (pool, mut entries) = build(&zero_cells, LOCAL);
        entries[1].reference_time = -0.0;
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        // Reference presence must be uniform too.
        let mut mixed = rect(&[0.01], &[0.001, 0.002], Some(&[0.005]));
        mixed[1].2 = None;
        let (pool, entries) = build(&mixed, LOCAL);
        assert!(DenseCcs::recognize(&pool, &entries).is_none());
    }

    #[test]
    fn rejects_missing_duplicate_and_transposed_shapes() {
        let slews: Vec<f64> = (0..7).map(|i| 0.01 * (i + 1) as f64).collect();
        let loads: Vec<f64> = (0..7).map(|i| 0.001 * (i + 1) as f64).collect();
        let mut cells = rect(&slews, &loads, None);
        cells.pop();
        let (pool, entries) = build(&cells, LOCAL);
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        // A repeated slew row duplicates every coordinate key in it.
        let (pool, entries) = build(&rect(&[0.01, 0.02, 0.01], &[0.001, 0.002], None), LOCAL);
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        // Load-outer (transposed) order is not slew-outer dense order.
        let transposed = [
            (0.01, 0.001, None),
            (0.02, 0.001, None),
            (0.01, 0.002, None),
            (0.02, 0.002, None),
        ];
        let (pool, entries) = build(&transposed, LOCAL);
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        // A duplicated load inside the first row duplicates a key.
        let duplicated = [
            (0.01, 0.001, None),
            (0.01, 0.001, None),
            (0.02, 0.001, None),
            (0.02, 0.002, None),
        ];
        let (pool, entries) = build(&duplicated, LOCAL);
        assert!(DenseCcs::recognize(&pool, &entries).is_none());
    }

    #[test]
    fn rejects_truncated_pool_without_panicking() {
        let cells = rect(&[0.01, 0.02], &[0.001, 0.002], None);
        let (mut pool, entries) = build(&cells, LOCAL);
        pool.pop();
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        let (pool, mut entries) = build(&cells, LOCAL);
        entries[3].data_start = pool.len() as u32;
        assert!(DenseCcs::recognize(&pool, &entries).is_none());

        let (pool, mut entries) = build(&cells, LOCAL);
        entries[0].data_start = u32::MAX;
        assert!(DenseCcs::recognize(&pool, &entries).is_none());
    }

    #[test]
    #[ignore = "release-mode performance test; run explicitly on dense CCS changes"]
    fn dense_ccs_recognize_performance() {
        let slews: Vec<f64> = (0..7).map(|i| 0.01 * (i + 1) as f64).collect();
        let loads: Vec<f64> = (0..7).map(|i| 0.001 * (i + 1) as f64).collect();
        let refs: Vec<f64> = (0..7).map(|i| 0.0005 * (i + 1) as f64).collect();
        let cells = rect(&slews, &loads, Some(&refs));
        let groups: Vec<(Vec<f64>, Vec<CcsVectorEntry>)> = (0..5_050)
            .map(|_| build(&cells, TEMPLATE_1 | LOCAL))
            .collect();
        let mut invalid: Vec<(Vec<f64>, Vec<CcsVectorEntry>)> = (0..1_000)
            .map(|_| build(&cells, TEMPLATE_1 | LOCAL))
            .collect();
        for (_, entries) in &mut invalid {
            let last = entries.len() - 1;
            entries[last].reference_time = 0.009;
        }

        let rounds = 20;
        let start = Instant::now();
        let mut total = 0usize;
        for _ in 0..rounds {
            for (pool, entries) in &groups {
                let dense = DenseCcs::recognize(pool, entries).expect("valid 7x7");
                total += dense.slews.len() + dense.loads.len();
                std::hint::black_box(&dense);
            }
        }
        let valid = start.elapsed();
        assert_eq!(total, rounds * groups.len() * 14);

        let start = Instant::now();
        let mut rejected = 0usize;
        for _ in 0..rounds {
            for (pool, entries) in &invalid {
                rejected += usize::from(DenseCcs::recognize(pool, entries).is_none());
            }
        }
        let invalid_elapsed = start.elapsed();
        assert_eq!(rejected, rounds * invalid.len());

        let valid_calls = (rounds * groups.len()) as f64;
        let invalid_calls = (rounds * invalid.len()) as f64;
        println!(
            "dense 7x7 recognize: {:.1} ns/call valid, {:.1} ns/call invalid (last-cell reference mismatch)",
            valid.as_secs_f64() * 1e9 / valid_calls,
            invalid_elapsed.as_secs_f64() * 1e9 / invalid_calls,
        );
    }
}
