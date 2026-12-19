//! Opt-in differential checks against the pinned OpenROAD reference corpus.
//!
//! Set `LEFDEF_TOOLS_COLLATERAL` to a directory holding the files listed in
//! `docs/test-collateral.md` (`gcd_pdn.def`, `Nangate45.lef`,
//! `Nangate45_stdcell.lef`, `complete.5.8.lef`, `complete.5.8.def`). Without
//! the variable the tests pass without asserting anything, so default CI
//! needs no external files; the reduced cases live in
//! `lef_def_conformance.rs` and the issue19 suites.
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use open_eda_file_tools_core::{def, lef};

fn collateral() -> Option<PathBuf> {
    let root = PathBuf::from(std::env::var_os("LEFDEF_TOOLS_COLLATERAL")?);
    ["gcd_pdn.def", "Nangate45.lef", "Nangate45_stdcell.lef"]
        .iter()
        .all(|name| root.join(name).is_file())
        .then_some(root)
}

fn nangate45(root: &Path) -> lef::LibraryData {
    lef::parse_lef_with_options(
        &[
            root.join("Nangate45.lef"),
            root.join("Nangate45_stdcell.lef"),
        ],
        &lef::LefParseOptions {
            parse_obs: lef::ObsFilter::All,
            ..lef::LefParseOptions::default()
        },
    )
    .unwrap()
}

fn gcd_pdn(root: &Path, lib: Option<&lef::LibraryData>) -> def::PdnDesign {
    def::read_special_nets_pdn(
        &root.join("gcd_pdn.def"),
        lib,
        &def::PdnParseOptions {
            include_pg_pins: true,
            include_blockages: true,
            ..def::PdnParseOptions::default()
        },
    )
    .unwrap()
}

#[test]
fn gcd_pdn_wires_and_vias_match_opendb() {
    let Some(root) = collateral() else {
        eprintln!("skip: set LEFDEF_TOOLS_COLLATERAL to run reference tests");
        return;
    };
    let lib = nangate45(&root);
    let pdn = gcd_pdn(&root, Some(&lib));
    let mut actual = BTreeSet::new();
    for wire in pdn.wires.iter() {
        let [x0, y0, x1, y1] = wire.bbox();
        actual.insert(format!(
            "wire {} {} {x0} {y0} {x1} {y1}",
            pdn.net(wire.net_id).unwrap().name,
            pdn.layer_name(wire.layer_id).unwrap(),
        ));
    }
    for via in &pdn.via_placements {
        actual.insert(format!(
            "via {} {} {} {}",
            pdn.net(via.net_id).unwrap().name,
            pdn.via_table.get(via.via_id).unwrap().name,
            via.x,
            via.y,
        ));
    }
    let expected: BTreeSet<String> = include_str!("data/gcd_pdn_geometry.txt")
        .lines()
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
        .map(str::to_owned)
        .collect();
    assert_eq!(actual.len(), 340, "wire + via placement count");
    assert_eq!(actual, expected, "geometry differs from OpenDB");
    assert_eq!(pdn.unresolved_vias, 0);
}

#[test]
fn gcd_pdn_checkpoints_match_opendb() {
    let Some(root) = collateral() else {
        eprintln!("skip: set LEFDEF_TOOLS_COLLATERAL to run reference tests");
        return;
    };
    let lib = nangate45(&root);
    let pdn = gcd_pdn(&root, Some(&lib));
    let vdd = pdn
        .nets
        .iter()
        .find(|net| net.name == "VDD")
        .expect("VDD net");
    assert_eq!(
        pdn.floorplan.rows.len(),
        0,
        "the DEF has no ROW records; OpenDB synthesizes 112 rows from the site"
    );
    assert_eq!(pdn.floorplan.design_name.as_deref(), Some("gcd"));
    assert!(
        pdn.via_table.vias().len() >= 33,
        "LEF-derived plus DEF-declared via masters"
    );
    let followpin = pdn
        .wires
        .iter()
        .find(|wire| {
            wire.net_id == vdd.id
                && wire.bbox() == [20140, 22230, 180120, 22570]
                && pdn.layer_name(wire.layer_id) == Some("metal1")
        })
        .expect("rail FOLLOWPIN");
    assert_eq!(followpin.shape_kind, def::SpecialShapeKind::FollowPin);
    assert_eq!(followpin.width, 340);
    let stripe = pdn
        .wires
        .iter()
        .find(|wire| {
            wire.net_id == vdd.id
                && wire.bbox() == [23660, 22400, 24620, 179200]
                && pdn.layer_name(wire.layer_id) == Some("metal4")
        })
        .expect("metal4 STRIPE");
    assert_eq!(stripe.shape_kind, def::SpecialShapeKind::Stripe);
    assert_eq!(stripe.width, 960);
    let via = pdn
        .via_placements
        .iter()
        .find(|placement| {
            placement.net_id == vdd.id
                && (placement.x, placement.y) == (24140, 22400)
                && pdn.via_table.get(placement.via_id).unwrap().name == "via2_960x340"
        })
        .expect("via2_960x340 placement");
    assert_eq!(
        via.cuts(&pdn.via_table).count(),
        3,
        "cut shapes; OpenDB's box count of 5 also includes the two metal layers"
    );
    assert_eq!(pdn.nets.len(), 2, "VDD and VSS");
}

#[test]
fn complete_5_8_lef_parses_fully() {
    let Some(root) = collateral() else {
        eprintln!("skip: set LEFDEF_TOOLS_COLLATERAL to run reference tests");
        return;
    };
    let path = root.join("complete.5.8.lef");
    if !path.is_file() {
        eprintln!("skip: {} missing", path.display());
        return;
    }
    let library = lef::parse_lef_with_options(
        &[path],
        &lef::LefParseOptions {
            pin_geometry: lef::PinGeometryFilter::All,
            parse_obs: lef::ObsFilter::All,
            ..lef::LefParseOptions::default()
        },
    )
    .unwrap();
    assert_eq!(library.macros().len(), 14);
    assert_eq!(library.vias().len(), 10);
    assert_eq!(library.via_rules().len(), 8);
    assert_eq!(library.layers().len(), 26);
}

#[test]
fn complete_5_8_def_parses() {
    let Some(root) = collateral() else {
        eprintln!("skip: set LEFDEF_TOOLS_COLLATERAL to run reference tests");
        return;
    };
    let path = root.join("complete.5.8.def");
    if !path.is_file() {
        eprintln!("skip: {} missing", path.display());
        return;
    }
    let pdn = def::read_special_nets_pdn(
        &path,
        None,
        &def::PdnParseOptions {
            include_pg_pins: true,
            include_blockages: true,
            ..def::PdnParseOptions::default()
        },
    )
    .unwrap();
    assert_eq!(pdn.floorplan.dbu_per_micron, 1000);
    assert_eq!(pdn.nets.len(), 6);
    assert_eq!(pdn.via_table.vias().len(), 11);
}
