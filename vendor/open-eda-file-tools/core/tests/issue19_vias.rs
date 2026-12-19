use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use open_eda_file_tools_core::{
    def::{PdnDesign, PdnParseOptions, read_special_nets_pdn},
    lef::{LefParseOptions, LibraryData, parse_lef_with_options},
};

static NEXT: AtomicUsize = AtomicUsize::new(0);

struct Fixture(PathBuf);

impl Fixture {
    fn new(suffix: &str, contents: &str) -> Self {
        let path = std::env::temp_dir().join(format!(
            "issue19-vias-{}-{}.{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed),
            suffix,
        ));
        std::fs::write(&path, contents).unwrap();
        Self(path)
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn read_vias(vias: &str, library: Option<&LibraryData>) -> PdnDesign {
    let file = Fixture::new(
        "def",
        &format!(
            "VERSION 5.8 ;\nDESIGN vias ;\nUNITS DISTANCE MICRONS 1000 ;\n{vias}\nEND DESIGN\n"
        ),
    );
    read_special_nets_pdn(&file.0, library, &PdnParseOptions::default()).unwrap()
}

#[test]
fn via_extensions_preserve_geometry_and_following_records() {
    let design = read_vias(
        r#"
        VIAS 2 ;
        - GEN + VIARULE R + CUTMASK 000123aBCDEF123456789ABCDEF123456789
          + MASK 123 + CUTSIZE 4 6 + LAYERS M1 V1 M2 + CUTSPACING 2 2
          + RESISTANCE 7.5e+02 + ENCLOSURE 1 2 3 4 + ROWCOL 1 2
          + PROPERTY PLUS "+" SEMICOLON ";" CLOSE ")" OPEN "("
          + FOUNDRY_EXT ( 1 ( 2 + RECT ) 3 ) ";" ;
        - FIX + RECT M1 ( -3 -3 ) ( 3 3 )
          + CUTMASK 0x00F + RESISTANCE 1.5
          + RECT V1 + MASK 2 ( -1 -1 ) ( 1 1 )
          + RECT M2 ( -2 -2 ) ( 2 2 ) ;
        END VIAS
        "#,
        None,
    );
    let [generated, fixed] = design.via_table.vias() else {
        panic!("expected two via masters");
    };
    assert_eq!(generated.name, "GEN");
    assert_eq!(
        generated.cut_mask.as_deref(),
        Some("000123aBCDEF123456789ABCDEF123456789")
    );
    assert_eq!(generated.bbox(), Some([-8, -7, 8, 7]));
    assert_eq!(generated.cut_array.as_ref().unwrap().cols, 2);
    assert_eq!(fixed.name, "FIX");
    assert_eq!(fixed.cut_mask.as_deref(), Some("0x00F"));
    assert_eq!(fixed.layers[1].shapes[0].mask, Some(2));
}

#[test]
fn fixed_via_infers_cut_layer_from_standard_names_without_technology() {
    let design = read_vias(
        r#"
        VIAS 5 ;
        - FIRST + RECT VIA_01 ( -1 -1 ) ( 1 1 )
          + RECT M1 ( -2 -2 ) ( 2 2 ) + RECT M2 ( -3 -3 ) ( 3 3 ) ;
        - LAST + RECT M1 ( -2 -2 ) ( 2 2 ) + RECT M2 ( -3 -3 ) ( 3 3 )
          + RECT v12_x ( -1 -1 ) ( 1 1 ) ;
        - CUT_FIRST + RECT CUT1 ( -1 -1 ) ( 1 1 )
          + RECT M1 ( -2 -2 ) ( 2 2 ) + RECT M2 ( -3 -3 ) ( 3 3 ) ;
        - UNRECOGNIZED + RECT M1 ( -2 -2 ) ( 2 2 ) + RECT CONTACT ( -1 -1 ) ( 1 1 )
          + RECT M2 ( -3 -3 ) ( 3 3 ) ;
        - AMBIGUOUS + RECT VIA_WIRE ( -2 -2 ) ( 2 2 ) + RECT CONTACT ( -1 -1 ) ( 1 1 )
          + RECT CUT_WIRE ( -3 -3 ) ( 3 3 ) ;
        END VIAS
        "#,
        None,
    );
    let roles: Vec<_> = design
        .via_table
        .vias()
        .iter()
        .map(|via| {
            (
                via.bot_routing_layer.as_deref(),
                via.cut_layer.as_deref(),
                via.top_routing_layer.as_deref(),
            )
        })
        .collect();
    assert_eq!(
        roles,
        [
            (Some("M1"), Some("VIA_01"), Some("M2")),
            (Some("M1"), Some("v12_x"), Some("M2")),
            (Some("M1"), Some("CUT1"), Some("M2")),
            (Some("M1"), Some("CONTACT"), Some("M2")),
            (Some("VIA_WIRE"), Some("CONTACT"), Some("CUT_WIRE")),
        ]
    );
}

#[test]
fn fixed_via_uses_technology_cut_layer_over_name() {
    let lef = Fixture::new(
        "lef",
        r#"
        VERSION 5.8 ;
        LAYER VIA_WIRE TYPE ROUTING ; END VIA_WIRE
        LAYER CONTACT TYPE CUT ; END CONTACT
        LAYER M2 TYPE ROUTING ; END M2
        END LIBRARY
        "#,
    );
    let library = parse_lef_with_options(
        &[lef.0.clone()],
        &LefParseOptions {
            parse_layers: true,
            ..LefParseOptions::default()
        },
    )
    .unwrap();
    let design = read_vias(
        r#"
        VIAS 1 ;
        - TECH + RECT CONTACT ( -1 -1 ) ( 1 1 )
          + RECT M2 ( -3 -3 ) ( 3 3 ) + RECT VIA_WIRE ( -2 -2 ) ( 2 2 ) ;
        END VIAS
        "#,
        Some(&library),
    );
    let via = &design.via_table.vias()[0];
    assert_eq!(via.bot_routing_layer.as_deref(), Some("VIA_WIRE"));
    assert_eq!(via.cut_layer.as_deref(), Some("CONTACT"));
    assert_eq!(via.top_routing_layer.as_deref(), Some("M2"));
}
