use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use open_eda_file_tools_core::def::{self, DefPinStatus, PdnParseOptions};

struct Fixture(PathBuf);

impl Fixture {
    fn new(content: &str) -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "issue19-pins-{}-{}.def",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed),
        ));
        std::fs::write(&path, content).unwrap();
        Self(path)
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

#[test]
fn pg_pin_ports_accept_mixed_shape_modifiers_and_vias() {
    let fixture = Fixture::new(
        r#"
        PINS 1 ;
        - vdd + NET VDD
          + PORT
            + LAYER M2 + MASK 2 + DESIGNRULEWIDTH 80 ( -1 -2 ) ( 4 7 )
            + VIA VIA23 + MASK 123 ( 1 2 )
            + FIXED ( 30 50 ) N
          + PORT
            + VIA VIA34 MASK 321 ( 0 0 )
            + POLYGON M3 SPACING 9 + MASK 3 ( 1 2 ) ( 4 * ) ( * 5 )
            + VIA VIA45 ( 2 3 )
            + LAYER M4 + SPACING 12 DESIGNRULEWIDTH 90 MASK 1 ( 3 4 ) ( 5 6 )
            + PLACED ( 80 110 ) N
          + USE POWER ;
        END PINS
        END DESIGN
        "#,
    );

    let floorplan = def::read_def_floorplan(&fixture.0).unwrap();
    let [pin] = floorplan.pg_pins.as_slice() else {
        panic!("expected one PG pin");
    };
    assert_eq!(pin.net.as_deref(), Some("VDD"));
    let [first, second] = pin.ports.as_slice() else {
        panic!("expected two ports");
    };
    assert_eq!(first.placement.unwrap().status, DefPinStatus::Fixed);
    let [rect] = first.shapes.as_slice() else {
        panic!("expected one rectangle");
    };
    assert_eq!(rect.layer, "M2");
    assert_eq!(rect.mask, Some(2));
    assert_eq!(rect.geometry.bbox, [29, 48, 34, 57]);

    assert_eq!(second.placement.unwrap().status, DefPinStatus::Placed);
    let [polygon, rect] = second.shapes.as_slice() else {
        panic!("expected one polygon and one rectangle");
    };
    assert_eq!(polygon.layer, "M3");
    assert_eq!(polygon.mask, Some(3));
    assert_eq!(polygon.geometry.points, [(81, 112), (84, 112), (84, 115)]);
    assert_eq!(rect.layer, "M4");
    assert_eq!(rect.mask, Some(1));
    assert_eq!(rect.geometry.bbox, [83, 114, 85, 116]);
}

#[test]
fn pdn_classifies_pins_before_parsing_geometry() {
    let fixture = Fixture::new(
        r#"
        PINS 3 ;
        - data + NET DATA
          + PROPERTY note "+ SPECIAL ; + USE POWER" other "+" SPECIAL
          # + SPECIAL ; + USE GROUND
          + EXTENSION ( payload + SPECIAL + USE POWER )
          + LAYER M1 ( 0 0 ) ( exotic 2 ) + USE SIGNAL ;
        - vss + NET VSS + LAYER M1 ( 0 0 ) ( 4 5 ) + USE ground ;
        - ref + NET REF + LAYER M2 ( 0 0 ) ( 3 4 ) + SPECIAL ;
        END PINS
        SPECIALNETS 0 ;
        END SPECIALNETS
        END DESIGN
        "#,
    );

    let options = PdnParseOptions {
        include_pg_pins: true,
        ..PdnParseOptions::default()
    };
    let design = def::read_special_nets_pdn(&fixture.0, None, &options).unwrap();
    let [ground, special] = design.floorplan.pg_pins.as_slice() else {
        panic!("expected one ground pin and one special pin");
    };
    assert_eq!(ground.name, "vss");
    assert_eq!(ground.ports[0].shapes[0].geometry.bbox, [0, 0, 4, 5]);
    assert_eq!(special.name, "ref");
    assert!(special.special);
    assert_eq!(special.ports[0].shapes[0].geometry.bbox, [0, 0, 3, 4]);
}
