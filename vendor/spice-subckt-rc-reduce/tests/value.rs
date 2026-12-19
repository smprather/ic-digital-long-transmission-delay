use rcreduce::value::{format_value, parse_value};

fn approx(left: f64, right: f64) {
    let tol = right.abs().max(1.0) * 1e-9;
    assert!((left - right).abs() <= tol, "{left} != {right}");
}

#[test]
fn parses_plain_numbers_and_suffixes() {
    approx(parse_value("100").unwrap(), 100.0);
    approx(parse_value("2.5").unwrap(), 2.5);
    approx(parse_value("1e-12").unwrap(), 1e-12);
    approx(parse_value("10K").unwrap(), 10e3);
    approx(parse_value("10k").unwrap(), 10e3);
    approx(parse_value("1.5MEG").unwrap(), 1.5e6);
    approx(parse_value("1.5meg").unwrap(), 1.5e6);
    approx(parse_value("10M").unwrap(), 10e-3);
    approx(parse_value("4.7P").unwrap(), 4.7e-12);
    approx(parse_value("100N").unwrap(), 100e-9);
    approx(parse_value("1U").unwrap(), 1e-6);
    approx(parse_value("10F").unwrap(), 10e-15);
    approx(parse_value("1T").unwrap(), 1e12);
    approx(parse_value("2.5G").unwrap(), 2.5e9);
    approx(parse_value("1MIL").unwrap(), 25.4e-6);
    approx(parse_value("1MEG").unwrap(), 1e6);
    approx(parse_value("2MIL").unwrap(), 2.0 * 25.4e-6);
    approx(parse_value("  10K  ").unwrap(), 10e3);
    approx(parse_value("-5K").unwrap(), -5e3);
    approx(parse_value(".5K").unwrap(), 500.0);
    approx(parse_value("1e2K").unwrap(), 100e3);
}

#[test]
fn rejects_bad_values() {
    assert!(parse_value("abc").is_err());
    assert!(parse_value("").is_err());
}

#[test]
fn formats_values() {
    assert_eq!(format_value(0.0), "0");
    assert_eq!(format_value(10000.0), "10K");
    assert_eq!(format_value(1e-12), "1P");
    assert_eq!(format_value(100e-9), "100N");
    assert_eq!(format_value(1e6), "1MEG");

    let result = format_value(4.7e-12);
    assert!(result.contains("4.7"));
    assert!(result.ends_with('P'));

    for value in [100.0, 1e3, 4.7e-12, 1e6, 0.001, 1e-15] {
        let result = parse_value(&format_value(value)).unwrap();
        let tol = value.abs().max(1.0) * 1e-3;
        assert!((result - value).abs() <= tol);
    }
}

#[test]
fn parses_values_carrying_unit_text() {
    // SPICE ignores whatever follows the scale suffix, so unit-tagged values
    // must not silently fail to parse.
    approx(parse_value("1.5pF").unwrap(), 1.5e-12);
    approx(parse_value("1.5PF").unwrap(), 1.5e-12);
    approx(parse_value("10nH").unwrap(), 10e-9);
    approx(parse_value("1kohm").unwrap(), 1e3);
    approx(parse_value("2.2uF").unwrap(), 2.2e-6);
    approx(parse_value("50ohm").unwrap(), 50.0);
    approx(parse_value("1.5megohm").unwrap(), 1.5e6);
    approx(parse_value("3mil").unwrap(), 3.0 * 25.4e-6);
    // A bare F is femto, matching SPICE, not farads.
    approx(parse_value("10F").unwrap(), 10e-15);
}

#[test]
fn parses_exponents_without_mistaking_them_for_suffixes() {
    approx(parse_value("1e-12").unwrap(), 1e-12);
    approx(parse_value("1E12").unwrap(), 1e12);
    approx(parse_value("2.5e+3").unwrap(), 2.5e3);
    approx(parse_value("-1.5e-9").unwrap(), -1.5e-9);
    approx(parse_value(".5").unwrap(), 0.5);
    // A trailing 'e' with no digits is unit text, not an exponent.
    approx(parse_value("5eV").unwrap(), 5.0);
}

#[test]
fn still_rejects_values_with_no_number() {
    assert!(parse_value("res_mod").is_err());
    assert!(parse_value("{expr}").is_err());
    assert!(parse_value(".").is_err());
    assert!(parse_value("-").is_err());
}

#[test]
fn never_emits_the_ambiguous_milli_suffix() {
    // SPICE reads M as milli but most engineers and some simulators read it as
    // mega, and case-insensitivity means m cannot disambiguate. Plain decimals
    // are used across the whole milli decade instead.
    assert_eq!(format_value(0.6), "0.6");
    assert_eq!(format_value(1.2), "1.2");
    assert_eq!(format_value(0.001), "0.001");
    assert_eq!(format_value(0.0999), "0.0999");
    assert_eq!(format_value(-0.6), "-0.6");
    assert_eq!(format_value(999.0), "999");

    for value in [0.6, 1.2, 0.001, 0.0015, 0.25, 999.0, -0.6, 0.0012345] {
        let text = format_value(value);
        assert!(
            !text.to_ascii_uppercase().ends_with('M'),
            "{value} formatted as {text}"
        );
    }

    // Just below the band, micro is unambiguous and still used.
    assert_eq!(format_value(0.0005), "500U");
}

#[test]
fn keeps_four_significant_digits_below_one() {
    assert_eq!(format_value(0.0012345), "0.001234");
    assert_eq!(format_value(0.12345), "0.1235");
    assert_eq!(format_value(1.2345), "1.234");
}

#[test]
fn formatted_values_round_trip() {
    for value in [
        0.6, 1.2, 0.001, 0.0012345, 0.25, 999.0, 1e3, 1e6, 4.7e-12, 1e-15, 25.4e-6, 1e12,
    ] {
        let text = format_value(value);
        let back = parse_value(&text).unwrap();
        let tol = value.abs() * 1e-3;
        assert!((back - value).abs() <= tol, "{value} -> {text} -> {back}");
    }
}

#[test]
fn netlist_output_keeps_the_exact_computed_value() {
    use rcreduce::value::format_netlist_value;
    for value in [0.00123456789, 1.23456789, 47.123456e-15, 1e45] {
        assert_eq!(parse_value(&format_netlist_value(value)).unwrap(), value);
    }
}

#[test]
fn parses_the_atto_suffix() {
    // Issue #4: without atto, `100a` silently read as 100 (farads).
    approx(parse_value("100a").unwrap(), 1e-16);
    approx(parse_value("50aF").unwrap(), 5e-17);
    approx(parse_value("2.5A").unwrap(), 2.5e-18);
}

#[test]
fn atto_values_round_trip_through_netlist_output() {
    use rcreduce::value::format_netlist_value;
    for value in [1e-16, 3e-16, 5e-17, 2.5e-18] {
        assert_eq!(parse_value(&format_netlist_value(value)).unwrap(), value);
    }
}

#[test]
fn rejects_tails_that_are_not_unit_text() {
    // Issue #5: an expression or a digit-led model name used to parse as its
    // leading number, so distinct values compared equal.
    for text in [
        "1u*2", "1f+2f", "2*nf", "2r_poly", "1u/2", "1u-2", "3(", "1u'", "1u2", "1k ohm",
    ] {
        assert!(parse_value(text).is_err(), "{text:?} parsed as a number");
    }
}
