use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use open_eda_file_tools_core::{
    def::{PdnParseOptions, ViaId, read_special_nets_pdn},
    lef::{LefParseOptions, parse_lef_with_options},
};

static NEXT: AtomicUsize = AtomicUsize::new(0);

struct Fixture(PathBuf);

impl Fixture {
    fn new(suffix: &str, contents: &str) -> Self {
        let path = std::env::temp_dir().join(format!(
            "issue18-vias-{}-{}.{}",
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

#[test]
fn def_fixed_via_overrides_lef_by_name_and_uses_the_technology_stack() {
    let lef = Fixture::new(
        "lef",
        r#"
        VERSION 5.8 ;
        LAYER M1 TYPE ROUTING ; END M1
        LAYER V1 TYPE CUT ; END V1
        LAYER M2 TYPE ROUTING ; END M2
        VIA FIX
          LAYER M1 ; RECT -0.05 -0.05 0.05 0.05 ;
          LAYER V1 ; RECT -0.03 -0.03 0.03 0.03 ;
          LAYER M2 ; RECT -0.05 -0.05 0.05 0.05 ;
        END FIX
        VIA LEF_ONLY
          LAYER M1 ; RECT -0.00425 -0.0061 0.00725 0.008 ;
          LAYER V1 ; RECT MASK 3 -0.002 -0.002 0.003 0.003 ;
          LAYER M2 ; RECT -0.004 -0.004 0.004 0.004 ;
        END LEF_ONLY
        END LIBRARY
        "#,
    );
    let library = parse_lef_with_options(
        &[lef.0.clone()],
        &LefParseOptions {
            parse_layers: true,
            parse_vias: true,
            ..LefParseOptions::default()
        },
    )
    .unwrap();
    let def = Fixture::new(
        "def",
        r#"
        VERSION 5.8 ;
        DESIGN vias ;
        UNITS DISTANCE MICRONS 2000 ;
        VIAS 1 ;
        - FIX
          + RECT M2 ( -4 -4 ) ( 4 4 )
          + RECT M1 ( -7 -8 ) ( 7 8 )
          + POLYGON V1 + MASK 2 ( -3 -2 ) ( 1 * ) ( * 5 ) ( -3 * ) ;
        END VIAS
        SPECIALNETS 1 ;
        - core ( * core ) + USE POWER
          + ROUTED M1 4 ( 0 0 ) FIX ( 10 0 ) ;
        END SPECIALNETS
        END DESIGN
        "#,
    );
    let design =
        read_special_nets_pdn(&def.0, Some(&library), &PdnParseOptions::default()).unwrap();
    let table = &design.via_table;
    assert_eq!(table.id("FIX"), Some(ViaId(0)));
    assert_eq!(table.id("LEF_ONLY"), Some(ViaId(1)));
    let fixed = table.get(ViaId(0)).unwrap();
    assert_eq!(fixed.bot_routing_layer.as_deref(), Some("M1"));
    assert_eq!(fixed.cut_layer.as_deref(), Some("V1"));
    assert_eq!(fixed.top_routing_layer.as_deref(), Some("M2"));
    let polygon = &fixed
        .layers
        .iter()
        .find(|layer| layer.name == "V1")
        .unwrap()
        .shapes[0];
    assert_eq!(polygon.bbox, [-3, -2, 1, 5]);
    assert_eq!(polygon.points, [(-3, -2), (1, -2), (1, 5), (-3, 5)]);
    let lef_only = table.get(ViaId(1)).unwrap();
    assert_eq!(lef_only.layers[0].shapes[0].bbox, [-9, -13, 15, 16]);
    let placement = &design.via_placements[0];
    let cut = placement.cuts(table).next().unwrap();
    assert_eq!(cut.bbox, [-3, -2, 1, 5]);
    assert_eq!(cut.mask, Some(2));
    assert_eq!(placement.overall_bbox(table), [-7, -8, 7, 8]);
}

#[test]
fn generated_via_keeps_sparse_cuts_and_bounds_oriented_repetitions() {
    let def = Fixture::new(
        "def",
        r#"
        VERSION 5.8 ;
        DESIGN vias ;
        UNITS DISTANCE MICRONS 1000 ;
        VIAS 1 ;
        - GEN + VIARULE R + CUTSIZE 3 5 + LAYERS M1 V1 M2
          + CUTSPACING 2 1 + ENCLOSURE 2 1 1 3 + ROWCOL 2 3
          + ORIGIN 4 -7 + OFFSET 1 -2 -4 5 + PATTERN 1_A_1_4 ;
        END VIAS
        SPECIALNETS 1 ;
        - core ( * core ) + USE POWER
          + ROUTED M1 4 ( 101 201 ) GEN W DO 2 BY 2 STEP -40 70 ( 120 201 ) ;
        END SPECIALNETS
        END DESIGN
        "#,
    );
    let design = read_special_nets_pdn(&def.0, None, &PdnParseOptions::default()).unwrap();
    let table = &design.via_table;
    assert_eq!(design.via_placements.len(), 1);
    let placement = &design.via_placements[0];
    assert_eq!(placement.overall_bbox(table), [54, 193, 117, 285]);
    let cut_array = table
        .get(placement.via_id)
        .unwrap()
        .cut_array
        .as_ref()
        .unwrap();
    assert_eq!((cut_array.rows, cut_array.cols), (2, 3));
    let cuts: Vec<_> = placement.cuts(table).collect();
    assert_eq!(cuts.len(), 12);
    assert_eq!(cuts[0].layer, "V1");
    assert_eq!(cuts[0].bbox, [108, 198, 114, 202]);
    assert_eq!(cuts[1].bbox, [108, 208, 114, 212]);
    assert_eq!(cuts[2].bbox, [102, 203, 108, 207]);
    assert_eq!(cuts[3].bbox, [68, 198, 74, 202]);

    let mut outside = *placement;
    outside.num_x = u32::MAX;
    outside.step_x = i64::MAX;
    assert_eq!(outside.try_overall_bbox(table), None);
    assert_eq!(outside.overall_bbox(table)[2], i64::MAX);
}

#[test]
fn lef_generated_via_preserves_fractional_cut_pitch_at_def_scale() {
    let lef = Fixture::new(
        "lef",
        r#"
        VERSION 5.8 ;
        VIA GEN
          VIARULE R ;
          CUTSIZE 0.003 0.005 ;
          LAYERS M1 V1 M2 ;
          CUTSPACING 0.0021 0.0014 ;
          ENCLOSURE 0 0 0 0 ;
          ROWCOL 2 3 ;
          ORIGIN 0.004 -0.007 ;
          PATTERN 1_C_1_2_MC ;
        END GEN
        END LIBRARY
        "#,
    );
    let library = parse_lef_with_options(&[lef.0.clone()], &LefParseOptions::default()).unwrap();
    let def = Fixture::new(
        "def",
        r#"
        VERSION 5.8 ;
        DESIGN vias ;
        UNITS DISTANCE MICRONS 1000 ;
        SPECIALNETS 1 ;
        - core ( * core ) + USE POWER
          + ROUTED M1 4 ( 0 0 ) GEN ( 10 0 ) ;
        END SPECIALNETS
        END DESIGN
        "#,
    );
    let design =
        read_special_nets_pdn(&def.0, Some(&library), &PdnParseOptions::default()).unwrap();
    let cut_bboxes = design.via_placements[0]
        .cuts(&design.via_table)
        .map(|cut| cut.bbox)
        .collect::<Vec<_>>();
    assert_eq!(
        cut_bboxes,
        [[-3, -13, 1, -7], [2, -13, 6, -7], [7, -7, 11, -1]]
    );
}
