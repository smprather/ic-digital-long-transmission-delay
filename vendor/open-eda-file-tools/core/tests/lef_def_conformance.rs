//! Small reduced fixtures derived from the OpenROAD reference corpus.
//!
//! The reference parser treats DEF section record counts as advisory and
//! parses to each section's `END` marker. These cases were isolated from
//! the Cadence `complete.5.8` LEF/DEF inputs at OpenROAD revision
//! `95c00ae6cde8dc2b63fa5a1663c2de5c103f478a`.
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use open_eda_file_tools_core::{def, lef};

fn fixture(text: &str) -> PathBuf {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let path = std::env::temp_dir().join(format!(
        "lef-def-conformance-{}-{}.def",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    std::fs::write(&path, text).unwrap();
    path
}

#[test]
fn lef_readers_find_macros_at_top_level_statement_boundaries() {
    let path = fixture(
        r#"
VERSION 5.8 ;
LAYER MACRO
  TYPE ROUTING ;
  DIRECTION HORIZONTAL ;
  WIDTH 0.2 ;
  PITCH 1 ;
END MACRO
BEGINEXT "producer"
  MACRO PHANTOM
    SIZE 2 BY 2 ;
  END PHANTOM
ENDEXT
MACRO CELL
  SIZE 2 BY 3 ;
END CELL
END LIBRARY
"#,
    );
    let paths = std::slice::from_ref(&path);
    let full = lef::parse_cell_lef(paths).unwrap();
    let metadata = lef::parse_cell_lef_metadata(paths, false).unwrap();
    for library in [full, metadata] {
        assert_eq!(library.macros().len(), 1);
        let cell = library.macro_by_name("CELL").unwrap();
        assert_eq!((cell.width, cell.height), (2.0, 3.0));
    }
    std::fs::remove_file(path).unwrap();
}

#[test]
fn stale_record_counts_parse_until_end() {
    let path = fixture(
        r#"
DESIGN chip ;
UNITS DISTANCE MICRONS 1000 ;
COMPONENTS 1 ;
- I1 B + PLACED ( 0 0 ) N ;
- I2 B + PLACED ( 10 0 ) N ;
END COMPONENTS
PINS 1 ;
- P1 + NET VDD + DIRECTION INPUT + USE POWER ;
- P2 + NET VSS + DIRECTION INPUT + USE GROUND ;
END PINS
VIAS 1 ;
- V12 + VIARULE vr + CUTSIZE 4 6 + LAYERS M1 V1 M2 + CUTSPACING 2 2 + ENCLOSURE 1 1 2 2 ;
- V34 + VIARULE vr + CUTSIZE 4 6 + LAYERS M1 V1 M2 + CUTSPACING 2 2 + ENCLOSURE 1 1 2 2 ;
END VIAS
NONDEFAULTRULES 1 ;
- wide + LAYER M1 WIDTH 20 ;
- wider + LAYER M1 WIDTH 40 ;
END NONDEFAULTRULES
NETS 1 ;
- clk ( * CK ) ;
- rst ( * R ) ;
END NETS
SPECIALNETS 1 ;
- VDD + USE POWER + ROUTED M1 10 ( 0 0 ) ( 10 * ) ;
- VSS + USE GROUND + ROUTED M1 10 ( 0 10 ) ( 10 * ) ;
END SPECIALNETS
END DESIGN
"#,
    );
    let options = def::PdnParseOptions {
        include_pg_pins: true,
        ..def::PdnParseOptions::default()
    };
    let pdn =
        def::read_special_nets_pdn(&path, None, &options).unwrap_or_else(|error| panic!("{error}"));
    std::fs::remove_file(path).unwrap();
    assert_eq!(pdn.nets.len(), 2, "both SPECIALNETS records retained");
    assert_eq!(pdn.via_table.vias().len(), 2, "both VIAS records retained");
    assert_eq!(pdn.floorplan.pg_pins.len(), 2, "both PINS records retained");
    assert_eq!(pdn.wires.len(), 2);
    assert_eq!(pdn.unresolved_vias, 0);
}

#[test]
fn stale_specialnets_count_preserves_route_order() {
    let path = fixture(
        r#"
DESIGN chip ;
SPECIALNETS 1 ;
- VDD + USE POWER
  + ROUTED M1 10 ( 0 0 ) ( 10 * ) ;
- VSS + USE GROUND
  + ROUTED M1 10 ( 0 20 ) ( 10 * ) ;
END SPECIALNETS
END DESIGN
"#,
    );
    let pdn = def::read_special_nets_pdn(&path, None, &def::PdnParseOptions::default()).unwrap();
    std::fs::remove_file(path).unwrap();
    let nets: Vec<_> = pdn.nets.iter().map(|net| net.name.as_str()).collect();
    assert_eq!(nets, ["VDD", "VSS"]);
    let bboxes: Vec<_> = pdn.wires.iter().map(|wire| wire.bbox()).collect();
    assert_eq!(bboxes, [[0, -5, 10, 5], [0, 15, 10, 25]]);
}
