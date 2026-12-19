/// SPICE scale suffixes, longest first so `MEG`/`MIL` win over `M`.
const SUFFIXES: &[(&str, f64)] = &[
    ("MEG", 1e6),
    ("MIL", 25.4e-6),
    ("T", 1e12),
    ("G", 1e9),
    ("K", 1e3),
    ("M", 1e-3),
    ("U", 1e-6),
    ("N", 1e-9),
    ("P", 1e-12),
    ("F", 1e-15),
    ("A", 1e-18),
];

/// Output bands as `(match threshold, divisor, suffix)`. The divisor is listed
/// separately from the threshold so the unsuffixed band can span three decades:
/// milli is deliberately never emitted, because `M` means milli in SPICE but
/// reads as mega to most people and to some simulators, and the language is
/// case-insensitive so `m` cannot disambiguate it. Values from 0.001 up to
/// 999.9 are written as plain decimals instead. `M` is still accepted on input.
/// Atto is likewise accepted on input but never emitted, because not every
/// simulator knows the `A` suffix: values below femto use scientific notation.
const FORMAT_TABLE: &[(f64, f64, &str)] = &[
    (1e12, 1e12, "T"),
    (1e9, 1e9, "G"),
    (1e6, 1e6, "MEG"),
    (1e3, 1e3, "K"),
    (1e-3, 1e0, ""),
    (1e-6, 1e-6, "U"),
    (1e-9, 1e-9, "N"),
    (1e-12, 1e-12, "P"),
    (1e-15, 1e-15, "F"),
];

/// Parses a SPICE value: a number, an optional scale suffix, and optional
/// trailing unit text. Like SPICE, letters after the scale suffix are
/// ignored, so `1.5pF`, `1kOhm` and `10nH` all parse.
///
/// The tail must be letters only. An operator, digit, underscore, quote or
/// paren means the token is an expression (`1u*2`) or a model name
/// (`2r_poly`), and reading its leading number would silently make distinct
/// values compare equal.
pub fn parse_value(input: &str) -> Result<f64, String> {
    let s = input.trim();
    let (number, tail) = split_number(s)
        .filter(|(_, tail)| tail.bytes().all(|byte| byte.is_ascii_alphabetic()))
        .ok_or_else(|| format!("Cannot parse SPICE value: {input:?}"))?;

    Ok(number * scale_of(tail))
}

/// Splits a leading floating-point number off `s`, returning it with the
/// remaining text. Only consumes an `e`/`E` exponent when it is well formed,
/// so `1E12` reads as a number while `1Erbium` reads as 1 with tail `Erbium`.
fn split_number(s: &str) -> Option<(f64, &str)> {
    let bytes = s.as_bytes();
    let mut end = 0;

    if end < bytes.len() && (bytes[end] == b'+' || bytes[end] == b'-') {
        end += 1;
    }

    let digits_start = end;
    while end < bytes.len() && bytes[end].is_ascii_digit() {
        end += 1;
    }
    if end < bytes.len() && bytes[end] == b'.' {
        end += 1;
        while end < bytes.len() && bytes[end].is_ascii_digit() {
            end += 1;
        }
    }
    if end == digits_start || (end == digits_start + 1 && bytes[digits_start] == b'.') {
        return None;
    }

    if let Some(exponent_end) = exponent_end(bytes, end) {
        end = exponent_end;
    }

    s[..end]
        .parse::<f64>()
        .ok()
        .map(|number| (number, &s[end..]))
}

/// Returns the index just past a well-formed `e[+-]?digits` exponent at `start`.
fn exponent_end(bytes: &[u8], start: usize) -> Option<usize> {
    if start >= bytes.len() || !matches!(bytes[start], b'e' | b'E') {
        return None;
    }

    let mut end = start + 1;
    if end < bytes.len() && (bytes[end] == b'+' || bytes[end] == b'-') {
        end += 1;
    }

    let digits_start = end;
    while end < bytes.len() && bytes[end].is_ascii_digit() {
        end += 1;
    }

    (end > digits_start).then_some(end)
}

/// Multiplier for the scale suffix that `tail` starts with, or 1 when `tail`
/// is a bare unit such as `Ohm`.
fn scale_of(tail: &str) -> f64 {
    let upper = tail.trim().to_ascii_uppercase();
    for (suffix, multiplier) in SUFFIXES {
        if upper.starts_with(suffix) {
            return *multiplier;
        }
    }
    1.0
}

pub(crate) fn uses_milli_suffix(input: &str) -> bool {
    split_number(input).is_some_and(|(_, tail)| scale_of(tail) == 1e-3)
}

/// Preserve the numeric precision of written passives, preferring the usual
/// engineering notation when it represents the value exactly.
pub fn format_netlist_value(value: f64) -> String {
    let formatted = format_value(value);
    if parse_value(&formatted) == Ok(value) {
        formatted
    } else {
        format!("{value:e}")
    }
}

pub fn format_value(value: f64) -> String {
    if value == 0.0 {
        return "0".to_string();
    }

    let abs_value = value.abs();
    for (threshold, divisor, suffix) in FORMAT_TABLE {
        if abs_value >= threshold * 0.9999 {
            let scaled = value / divisor;
            if scaled == scaled.trunc() && scaled.abs() < i64::MAX as f64 {
                return format!("{}{}", scaled as i64, suffix);
            }
            if !scaled.is_finite() || scaled.abs() >= i64::MAX as f64 {
                return format!("{value:e}");
            }
            return format!("{}{}", format_significant(scaled, 4), suffix);
        }
    }

    format!("{value:.6e}")
}

fn trim_float(mut s: String) -> String {
    if s.contains('.') {
        while s.ends_with('0') {
            s.pop();
        }
        if s.ends_with('.') {
            s.pop();
        }
    }
    s
}

fn format_significant(value: f64, digits: i32) -> String {
    if value == 0.0 {
        return "0".to_string();
    }

    // Significant digits, not decimal places: the unsuffixed band now reaches
    // down to 0.001, where a fixed decimal count would silently drop precision
    // (0.0012345 would round to 0.0012).
    let exponent = value.abs().log10().floor() as i32;
    let decimals = (digits - 1 - exponent).max(0) as usize;
    trim_float(format!("{value:.decimals$}"))
}
