use std::collections::BTreeMap;

/// Inverts a square matrix with Gauss-Jordan elimination and partial pivoting.
fn invert(matrix: &[Vec<f64>]) -> Option<Vec<Vec<f64>>> {
    let count = matrix.len();
    if matrix.iter().any(|row| row.len() != count) {
        return None;
    }
    let mut work: Vec<Vec<f64>> = matrix
        .iter()
        .enumerate()
        .map(|(row, values)| {
            let mut line = values.clone();
            line.extend((0..count).map(|column| if column == row { 1.0 } else { 0.0 }));
            line
        })
        .collect();
    for column in 0..count {
        let pivot = (column..count).max_by(|&left, &right| {
            work[left][column]
                .abs()
                .total_cmp(&work[right][column].abs())
        })?;
        if !work[pivot][column].is_finite() || work[pivot][column] == 0.0 {
            return None;
        }
        work.swap(column, pivot);
        let divisor = work[column][column];
        for value in &mut work[column] {
            *value /= divisor;
        }
        for row in 0..count {
            if row == column {
                continue;
            }
            let factor = work[row][column];
            if factor == 0.0 {
                continue;
            }
            for index in 0..2 * count {
                work[row][index] -= factor * work[column][index];
            }
        }
    }
    Some(work.into_iter().map(|row| row[count..].to_vec()).collect())
}

/// Solves `a x = b` for a square `a`, or returns `None` when it is singular.
pub fn solve(a: &[Vec<f64>], b: &[f64]) -> Option<Vec<f64>> {
    if b.len() != a.len() {
        return None;
    }
    let inverse = invert(a)?;
    Some(
        inverse
            .iter()
            .map(|row| row.iter().zip(b).map(|(value, rhs)| value * rhs).sum())
            .collect(),
    )
}

/// Effective resistance between every pair of terminals of a grounded
/// conductance matrix. Terminal 0 is the reference.
pub fn effective_resistances(conductance: &[Vec<f64>]) -> Option<Vec<Vec<f64>>> {
    let count = conductance.len();
    if conductance.iter().any(|row| row.len() != count) {
        return None;
    }
    if count < 2 {
        return Some(vec![vec![0.0; count]; count]);
    }
    let size = count - 1;
    let mut block = vec![vec![0.0; size]; size];
    for (row, line) in block.iter_mut().enumerate() {
        for (column, value) in line.iter_mut().enumerate() {
            let entry = conductance[row + 1][column + 1];
            if !entry.is_finite() {
                return None;
            }
            *value = entry;
        }
    }
    let inverse = invert(&block)?;
    let impedance = |node: usize| {
        if node == 0 {
            0.0
        } else {
            inverse[node - 1][node - 1]
        }
    };
    let transfer = |left: usize, right: usize| {
        if left == 0 || right == 0 {
            0.0
        } else {
            inverse[left - 1][right - 1]
        }
    };
    let mut resistances = vec![vec![0.0; count]; count];
    for (left, row) in resistances.iter_mut().enumerate() {
        for (right, value) in row.iter_mut().enumerate() {
            if left == right {
                continue;
            }
            let resistance = impedance(left) + impedance(right) - 2.0 * transfer(left, right);
            if !resistance.is_finite() {
                return None;
            }
            *value = resistance;
        }
    }
    Some(resistances)
}

/// Least-squares spoke resistances matching `r_i + r_j` to the effective
/// resistance matrix, minimising the relative squared error with `r >= 0`.
/// Returns the spokes and the worst relative error over the pairs, or `None`
/// when the matrix is not a usable resistance matrix or the fit degenerates.
/// A caller that gets `None` must keep the island intact: an all-zero star
/// would short every endpoint together.
pub fn fit_spokes(effective: &[Vec<f64>]) -> Option<(Vec<f64>, f64)> {
    let count = effective.len();
    let scale = effective
        .iter()
        .flatten()
        .fold(0.0_f64, |scale, value| scale.max(value.abs()));
    let tolerance = scale * 1e-9;
    let mut pairs = Vec::new();
    for (left, row) in effective.iter().enumerate() {
        for (right, &resistance) in row.iter().enumerate().skip(left + 1) {
            if !resistance.is_finite() {
                return None;
            }
            if resistance < -tolerance {
                return None;
            }
            if resistance > 0.0 {
                pairs.push((left, right, resistance));
            }
        }
    }
    let mut spokes = vec![0.0; count];
    if pairs.is_empty() {
        return Some((spokes, 0.0));
    }
    if count == 3 {
        let (first, second, third) = (
            effective[0][1].max(0.0),
            effective[0][2].max(0.0),
            effective[1][2].max(0.0),
        );
        spokes = vec![
            (first + second - third) / 2.0,
            (first + third - second) / 2.0,
            (second + third - first) / 2.0,
        ];
        if spokes
            .iter()
            .any(|&spoke| !spoke.is_finite() || spoke < 0.0)
        {
            return None;
        }
        let worst = worst_error(&spokes, &pairs);
        return worst.is_finite().then_some((spokes, worst));
    }
    let mut fixed = vec![false; count];
    loop {
        let free: Vec<usize> = (0..count).filter(|&node| !fixed[node]).collect();
        if free.is_empty() {
            // Every spoke was driven to zero: the fit degenerated to a short.
            return None;
        }
        let position_of: BTreeMap<usize, usize> = free
            .iter()
            .enumerate()
            .map(|(position, &node)| (node, position))
            .collect();
        let mut matrix = vec![vec![0.0; free.len()]; free.len()];
        let mut rhs = vec![0.0; free.len()];
        for &(left, right, resistance) in &pairs {
            let weight = 1.0 / (resistance * resistance);
            for (node, other) in [(left, right), (right, left)] {
                let Some(&position) = position_of.get(&node) else {
                    continue;
                };
                matrix[position][position] += weight;
                rhs[position] += weight * resistance;
                if let Some(&other) = position_of.get(&other) {
                    matrix[position][other] += weight;
                }
            }
        }
        // Equilibrate the normal equations: a wide resistance range otherwise
        // makes them rank-deficient even though the network is well posed.
        let scaling: Vec<f64> = (0..free.len())
            .map(|index| matrix[index][index].sqrt())
            .collect();
        if scaling
            .iter()
            .any(|&value| !value.is_finite() || value <= 0.0)
        {
            return None;
        }
        for row in 0..free.len() {
            for column in 0..free.len() {
                matrix[row][column] /= scaling[row] * scaling[column];
            }
            rhs[row] /= scaling[row];
        }
        let solution = solve(&matrix, &rhs)?;
        let solution: Vec<f64> = solution
            .into_iter()
            .zip(&scaling)
            .map(|(value, scale)| value / scale)
            .collect();
        let mut negative: Option<(f64, usize)> = None;
        for (position, &value) in solution.iter().enumerate() {
            if !value.is_finite() {
                return None;
            }
            if value < 0.0 && negative.is_none_or(|(worst, _)| value < worst) {
                negative = Some((value, free[position]));
            }
        }
        match negative {
            Some((_, node)) => {
                fixed[node] = true;
                spokes[node] = 0.0;
            }
            None => {
                for (position, value) in solution.into_iter().enumerate() {
                    spokes[free[position]] = value;
                }
                break;
            }
        }
    }
    let worst = worst_error(&spokes, &pairs);
    worst.is_finite().then_some((spokes, worst))
}

/// Worst relative error of a set of spokes against the effective resistances.
/// Pair entries that are not finite and positive are skipped.
pub fn fit_error(effective: &[Vec<f64>], spokes: &[f64]) -> f64 {
    let mut worst: f64 = 0.0;
    for (left, row) in effective.iter().enumerate() {
        for (right, &resistance) in row.iter().enumerate().skip(left + 1) {
            if !resistance.is_finite() || resistance <= 0.0 {
                continue;
            }
            let Some(&left_spoke) = spokes.get(left) else {
                return f64::NAN;
            };
            let Some(&right_spoke) = spokes.get(right) else {
                return f64::NAN;
            };
            let error = (left_spoke + right_spoke - resistance).abs() / resistance;
            if error > worst {
                worst = error;
            }
        }
    }
    worst
}

fn worst_error(spokes: &[f64], pairs: &[(usize, usize, f64)]) -> f64 {
    pairs
        .iter()
        .map(|&(left, right, resistance)| {
            (spokes[left] + spokes[right] - resistance).abs() / resistance
        })
        .fold(0.0_f64, f64::max)
}
