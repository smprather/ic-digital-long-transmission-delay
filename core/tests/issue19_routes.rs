use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use open_eda_file_tools_core::def::{self, NetUse, PdnDesign, PdnParseOptions};

struct Fixture(PathBuf);

impl Fixture {
    fn new(text: &str) -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "issue19-routes-{}-{}.def",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::write(&path, text).unwrap();
        Self(path)
    }

    fn scan(&self, options: &PdnParseOptions) -> PdnDesign {
        def::read_special_nets_pdn(&self.0, None, options).unwrap()
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

const DUPLICATES: &str = r#"
SPECIALNETS 5 ;
- VDD + VOLTAGE 750 + ROUTED M1 6 ( 0 0 ) ( 20 * ) ;
- VSS + USE GROUND + ROUTED M2 6 ( 0 10 ) ( 20 * ) ;
- VDD + USE POWER + VOLTAGE 900 + SOURCE USER + ORIGINAL supply
    + POLYGON M3 ( 0 20 ) ( 20 * ) ( * 30 ) ;
- VDD + USE SIGNAL + SOURCE TIMING + ROUTED M4 6 ( 0 40 ) ( 20 * ) ;
- UNUSED + ROUTED M5 6 ( 0 50 ) ( 20 * ) ;
END SPECIALNETS
"#;

#[test]
fn explicit_wire_widths_round_and_respect_the_row_range() {
    let fixture = Fixture::new(
        "SPECIALNETS 1 ;\n- a + ROUTED M1 12.5 ( 0 0 ) ( 20 0 ) \
         NEW M1 0 ( 0 30 ) ( 20 30 ) NEW M1 19.5 ( 0 60 ) ( 20 60 ) ;\nEND SPECIALNETS\n",
    );
    let pdn = fixture.scan(&PdnParseOptions::default());
    assert_eq!(
        pdn.wires.iter().map(|wire| wire.width).collect::<Vec<_>>(),
        [13, 0, 20]
    );
    for width in [
        "-1",
        "NaN",
        "+inf",
        "-inf",
        "2147483647.5",
        "9223372036854775808",
    ] {
        let fixture = Fixture::new(&format!(
            "SPECIALNETS 1 ;\n- a + ROUTED M1 {width} ( 0 0 ) ( 20 0 ) ;\nEND SPECIALNETS\n"
        ));
        let err = def::read_special_nets_pdn(&fixture.0, None, &PdnParseOptions::default())
            .err()
            .unwrap()
            .to_string();
        assert!(
            err.contains("width") && err.contains("DEF byte"),
            "{width}: {err}"
        );
    }
}

#[test]
fn merges_duplicate_records_and_fills_only_missing_metadata() {
    let pdn = Fixture::new(DUPLICATES).scan(&PdnParseOptions::default());
    assert_eq!(pdn.nets.len(), 3);
    let net = &pdn.nets[0];
    assert_eq!(net.name, "VDD");
    assert_eq!(net.use_kind, Some(NetUse::Power));
    assert_eq!(net.voltage, Some(750.0));
    assert_eq!(net.source.as_deref(), Some("USER"));
    assert_eq!(net.original.as_deref(), Some("supply"));
    let names: Vec<_> = pdn
        .wires
        .iter()
        .map(|wire| pdn.net(wire.net_id).unwrap().name.as_str())
        .collect();
    assert_eq!(names, ["VDD", "VSS", "VDD", "VDD", "UNUSED"]);
    assert_eq!(pdn.wires.get(2).unwrap().polygon_index, Some(0));
}

#[test]
fn use_filter_applies_to_the_merged_net_without_reordering_records() {
    let pdn = Fixture::new(DUPLICATES).scan(&PdnParseOptions {
        use_filter: Some(vec![NetUse::Power, NetUse::Ground]),
        ..Default::default()
    });
    assert_eq!(pdn.nets.len(), 2);
    let names: Vec<_> = pdn
        .wires
        .iter()
        .map(|wire| pdn.net(wire.net_id).unwrap().name.as_str())
        .collect();
    assert_eq!(names, ["VDD", "VSS", "VDD", "VDD"]);
    assert_eq!(pdn.layer_names(), ["M1", "M2", "M3", "M4"]);
}

#[test]
fn accepts_route_qualifiers_delta_rect_and_extended_tokens() {
    let def = Fixture::new(
        r#"
NONDEFAULTRULES 1 ;
- rule\+p\(x\) + LAYER M1 SPACING 1 WIDTH 20 + PROPERTY p "WIDTH 500 + LAYER fake" ;
END NONDEFAULTRULES
SPECIALNETS 1 ;
- rail\+top\(pad\)\[0\] ( block\(x A\+B\[0\] )
  + PROPERTY escaped key\+v\(q\)\[2\] quote "literal \" + USE SIGNAL"
  + VOLTAGE 7.5e+02 + USE POWER
  + ROUTED M1 10 + TAPERRULE rule\+p\(x\) (0 0) (20 *)
  + RECT ( -2 -4 2 4 )
  + TAPER (40 *)
  NEW M2 8 (0 20) (40 *) ;
END SPECIALNETS
"#,
    );
    let pdn = def.scan(&PdnParseOptions::default());
    assert_eq!(pdn.nets[0].name, r"rail\+top\(pad\)\[0\]");
    assert_eq!(pdn.nets[0].voltage, Some(750.0));
    assert_eq!(pdn.nets[0].use_kind, Some(NetUse::Power));
    let shapes: Vec<_> = pdn
        .wires
        .iter()
        .map(|wire| (wire.width, wire.bbox()))
        .collect();
    assert_eq!(
        shapes,
        [
            (20, [0, -10, 20, 10]),
            (0, [18, -4, 22, 4]),
            (20, [20, -10, 40, 10]),
            (8, [0, 16, 40, 24]),
        ]
    );
}

#[test]
fn skips_early_regular_nets_and_stops_after_special_nets() {
    let def = Fixture::new(
        r#"
NETS 1 ;
- SPECIALNETS ( deliberately malformed signals are skipped ) ;
- n + PROPERTY p "END NETS ;" ;
END NETS
SPECIALNETS 1 ;
- VDD + USE POWER + ROUTED M1 10 ( 0 0 ) ( 20 * ) ;
END SPECIALNETS
invalid and unterminated trailing data "never read
"#,
    );
    let pdn = def.scan(&PdnParseOptions::default());
    assert_eq!(pdn.nets[0].name, "VDD");
    assert_eq!(pdn.wires.get(0).unwrap().bbox(), [0, -5, 20, 5]);
}
