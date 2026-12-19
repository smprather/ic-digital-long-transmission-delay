use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};

use open_eda_file_tools_core::lef::{
    LefParseOptions, ObsFilter, PinGeometryFilter, parse_cell_lef, parse_cell_lef_metadata,
    parse_lef_with_options,
};

struct Scratch(PathBuf);

impl Scratch {
    fn new() -> Self {
        static NEXT_ID: AtomicU64 = AtomicU64::new(0);
        let dir = std::env::temp_dir().join(format!(
            "open_eda_issue18_lef_{}_{}",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::Relaxed),
        ));
        std::fs::create_dir(&dir).unwrap();
        Self(dir)
    }

    fn write(&self, name: &str, input: &str) -> PathBuf {
        let path = self.0.join(name);
        std::fs::write(&path, input).unwrap();
        path
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[test]
fn fixed_vias_use_the_merged_layer_stack_without_reordering_shapes() {
    let tmp = Scratch::new();
    let vias = tmp.write(
        "vias.lef",
        "
VIA FIXED DEFAULT
  RESISTANCE .5 ;
  LAYER M2 ;
  POLYGON MASK 3 -1 0 0 -1 2 1 0 2 ;
  LAYER C1 ;
  RECT MASK 2 .2 .1 -.2 -.1 ;
  LAYER M1 ;
  RECT -1 -2 1 2 ;
END FIXED
VIARULE named
  LAYER M1 ; DIRECTION HORIZONTAL ;
  LAYER M2 ; DIRECTION VERTICAL ;
  VIA FIXED ;
END named
",
    );
    let tech = tmp.write(
        "technology.lef",
        "
LAYER M1 TYPE ROUTING ; END M1
LAYER C1 TYPE CUT ; END C1
LAYER M2 TYPE ROUTING ; END M2
",
    );
    let library = parse_lef_with_options(&[vias, tech], &LefParseOptions::default()).unwrap();
    let via = library.via("FIXED").unwrap();
    assert_eq!(library.vias().len(), 1);
    assert!(library.via("fixed").is_none());
    assert!(via.is_default);
    assert_eq!(via.resistance, Some(0.5));
    assert_eq!(via.bot_routing_layer.as_deref(), Some("M1"));
    assert_eq!(via.cut_layer.as_deref(), Some("C1"));
    assert_eq!(via.top_routing_layer.as_deref(), Some("M2"));
    assert!(via.cut_array.is_none());
    assert_eq!(via.layers[0].name, "M2");
    let polygon = &via.layers[0].shapes[0];
    assert_eq!(polygon.mask, Some(3));
    assert_eq!(polygon.bbox, [-1.0, -1.0, 2.0, 2.0]);
    assert_eq!(
        polygon.points,
        [(-1.0, 0.0), (0.0, -1.0), (2.0, 1.0), (0.0, 2.0)]
    );
    let cut = &via.layers[1].shapes[0];
    assert_eq!(cut.mask, Some(2));
    assert_eq!(cut.bbox, [-0.2, -0.1, 0.2, 0.1]);
    assert!(cut.points.is_empty());
    assert!(library.via_rules().is_empty());
}

#[test]
fn generated_vias_keep_compact_cuts_and_apply_origin_and_metal_offsets() {
    let tmp = Scratch::new();
    let tech = tmp.write(
        "generated.lef",
        "
VIA ARRAY
  VIARULE RULE ;
  CUTSIZE 2 4 ;
  LAYERS M1 C1 M2 ;
  CUTSPACING 2 2 ;
  ENCLOSURE 1 2 3 4 ;
  ROWCOL 2 3 ;
  ORIGIN 10 20 ;
  OFFSET -2 1 3 -4 ;
  RESISTANCE .25 ;
END ARRAY
VIA ONE
  VIARULE RULE ;
  CUTSIZE 2 4 ;
  LAYERS M1 C1 M2 ;
  CUTSPACING 2 2 ;
  ENCLOSURE 1 2 3 4 ;
END ONE
VIARULE RULE GENERATE DEFAULT
  LAYER M1 ;
    ENCLOSURE .3 .1 ;
  LAYER M2 ;
    ENCLOSURE .5 .2 ;
  LAYER C1 ;
    RECT -1 -2 1 2 ;
    SPACING 4 BY 6 ;
    RESISTANCE .125 ;
END RULE
",
    );
    let library = parse_lef_with_options(
        &[tech],
        &LefParseOptions {
            parse_layers: false,
            ..LefParseOptions::default()
        },
    )
    .unwrap();
    let via = library.via("ARRAY").unwrap();
    assert_eq!(via.rule.as_deref(), Some("RULE"));
    assert_eq!(via.resistance, Some(0.25));
    assert_eq!(via.bot_routing_layer.as_deref(), Some("M1"));
    assert_eq!(via.cut_layer.as_deref(), Some("C1"));
    assert_eq!(via.top_routing_layer.as_deref(), Some("M2"));
    let array = via.cut_array.as_ref().unwrap();
    assert_eq!(array.cut_layer, "C1");
    assert_eq!((array.rows, array.cols), (2, 3));
    assert_eq!((array.cut_w, array.cut_h), (2.0, 4.0));
    assert_eq!((array.pitch_x, array.pitch_y), (4.0, 6.0));
    assert_eq!((array.first_center_x, array.first_center_y), (6.0, 17.0));
    let bboxes: Vec<_> = via
        .layers
        .iter()
        .map(|layer| {
            assert_eq!(layer.shapes.len(), 1);
            (layer.name.as_str(), layer.shapes[0].bbox)
        })
        .collect();
    assert_eq!(
        bboxes,
        [
            ("M1", [2.0, 14.0, 14.0, 28.0]),
            ("C1", [5.0, 15.0, 15.0, 25.0]),
            ("M2", [5.0, 7.0, 21.0, 25.0]),
        ]
    );
    let one = library.via("ONE").unwrap().cut_array.as_ref().unwrap();
    assert_eq!((one.rows, one.cols), (1, 1));
    assert_eq!((one.first_center_x, one.first_center_y), (0.0, 0.0));
    let rule = library.via_rule("RULE").unwrap();
    assert!(rule.is_default);
    assert_eq!(
        (
            rule.bot_layer.as_str(),
            rule.cut_layer.as_deref(),
            rule.top_layer.as_str()
        ),
        ("M1", Some("C1"), "M2")
    );
    assert_eq!(rule.cut_rect, Some([-1.0, -2.0, 1.0, 2.0]));
    assert_eq!(rule.cut_spacing, Some([4.0, 6.0]));
    assert_eq!(rule.enclosure, Some([0.3, 0.1, 0.5, 0.2]));
}

#[test]
fn pg_filter_handles_use_after_ports_and_ignores_signal_geometry() {
    let tmp = Scratch::new();
    let cells = tmp.write(
        "pins.lef",
        "
MACRO BLOCK
  SIZE 6 BY 8 ;
  PIN VDD
    PORT
      LAYER M1 ;
      RECT MASK 2 1 3 -1 -2 ;
      POLYGON MASK 3 -1 0 2 0 2 3 0 3 ;
    END
    USE POWER ;
    PORT LAYER M2 ; RECT 0 1 2 3 ; END
  END VDD
  PIN VSS
    USE GROUND ;
    PORT LAYER M1 ; RECT 0 1 2 3 ; END
  END VSS
  PIN SIGNAL
    PORT LAYER M1 ; RECT ignored coordinates ; END
    USE SIGNAL ;
  END SIGNAL
  CLASS BLOCK SOFT ;
END BLOCK
",
    );
    let library = parse_lef_with_options(
        &[cells],
        &LefParseOptions {
            pin_geometry: PinGeometryFilter::PowerGroundOnly,
            ..LefParseOptions::default()
        },
    )
    .unwrap();
    let cell = library.macro_by_name("BLOCK").unwrap();
    assert_eq!(
        cell.pin("SIGNAL").unwrap().use_kind.as_deref(),
        Some("signal")
    );
    assert!(cell.pin("SIGNAL").unwrap().ports.is_empty());
    assert_eq!(cell.pin("VSS").unwrap().ports.len(), 1);
    let pg = cell.pin("VDD").unwrap();
    assert_eq!(pg.ports.len(), 2);
    assert!(!pg.ports[0].unsupported);
    assert_eq!(pg.ports[0].rects[0].layer, "M1");
    assert_eq!(pg.ports[0].rects[0].mask, Some(2));
    assert_eq!(pg.ports[0].rects[0].x0, -1.0);
    assert_eq!(pg.ports[1].rects[0].layer, "M2");
    let polygon = &pg.ports[0].polygons[0];
    assert_eq!(polygon.layer, "M1");
    assert_eq!(polygon.mask, Some(3));
    assert_eq!(polygon.bbox, [-1.0, 0.0, 2.0, 3.0]);
    assert_eq!(
        polygon.points,
        [(-1.0, 0.0), (2.0, 0.0), (2.0, 3.0), (0.0, 3.0)]
    );
}

#[test]
fn block_filters_handle_late_class_and_keep_geometry_group_order() {
    let tmp = Scratch::new();
    let cells = tmp.write(
        "macros.lef",
        "
MACRO STD
  SIZE 1 BY 1 ;
  PIN A PORT LAYER M1 ; RECT skipped ; END END A
  OBS LAYER M1 ; POLYGON skipped ; END
  CLASS CORE ;
END STD
MACRO HARD
  SIZE 3 BY 4 ;
  PIN A PORT LAYER M1 ; RECT 0 0 1 1 ; END END A
  OBS LAYER M1 ; POLYGON -1 1 2 1 2 3 0 3 ; END
  CLASS BLOCK BLACKBOX ;
  PIN B PORT LAYER M2 ; RECT 0 0 1 1 ; END END B
  OBS LAYER M2 ; RECT 0 0 2 2 ; END
END HARD
MACRO IO
  CLASS PAD INPUT ;
  SIZE 1 BY 1 ;
  OBS LAYER M3 ; RECT 0 0 1 1 ; END
END IO
MACRO SEAL
  CLASS RING ;
  SIZE 2 BY 2 ;
  OBS LAYER M4 ; RECT 0 0 2 2 ; END
END SEAL
",
    );
    let library = parse_lef_with_options(
        &[cells],
        &LefParseOptions {
            pin_geometry: PinGeometryFilter::MacroBlockOnly,
            parse_obs: ObsFilter::MacroBlockOnly,
            ..LefParseOptions::default()
        },
    )
    .unwrap();
    let std = library.macro_by_name("STD").unwrap();
    assert!(std.pin("A").unwrap().ports.is_empty());
    assert!(std.obstructions().is_empty());
    let hard = library.macro_by_name("HARD").unwrap();
    assert_eq!(hard.pin("A").unwrap().ports[0].rects[0].layer, "M1");
    assert_eq!(hard.pin("B").unwrap().ports[0].rects[0].layer, "M2");
    assert_eq!(hard.obstructions().len(), 2);
    assert_eq!(
        hard.obstructions()[0].polygons[0].bbox,
        [-1.0, 1.0, 2.0, 3.0]
    );
    assert_eq!(hard.obstructions()[1].rects[0].layer, "M2");
    assert_eq!(library.macro_by_name("IO").unwrap().obstructions().len(), 1);
    assert_eq!(
        library.macro_by_name("SEAL").unwrap().obstructions().len(),
        1
    );
}

#[test]
fn full_options_parse_polygons_and_obs_through_the_new_entry_point() {
    let tmp = Scratch::new();
    let cells = tmp.write(
        "ports.lef",
        "
LAYER BAD WIDTH ignored ; END BAD
VIA IGNORED LAYER BAD ; RECT ignored ; END IGNORED
MACRO STD CLASS CORE ; SIZE 1 BY 1 ;
  PIN A PORT LAYER M1 ; POLYGON 0 0 2 0 1 1 ; END END A
  OBS LAYER M1 ; RECT 1 1 2 2 ; END
END STD
",
    );
    let options = LefParseOptions {
        parse_layers: false,
        parse_vias: false,
        pin_geometry: PinGeometryFilter::All,
        parse_obs: ObsFilter::All,
    };
    let library = parse_lef_with_options(std::slice::from_ref(&cells), &options).unwrap();
    assert!(library.layers().is_empty());
    assert!(library.vias().is_empty());
    let cell = library.macro_by_name("STD").unwrap();
    assert_eq!(cell.pin("A").unwrap().ports[0].polygons.len(), 1);
    assert_eq!(cell.obstructions()[0].rects.len(), 1);

    let library = parse_cell_lef(&[cells]).unwrap();
    let cell = library.macro_by_name("STD").unwrap();
    assert!(!cell.pin("A").unwrap().ports[0].unsupported);
    assert_eq!(cell.pin("A").unwrap().ports[0].polygons.len(), 1);
    assert_eq!(
        cell.pin("A").unwrap().ports[0].polygons[0].points,
        [(0.0, 0.0), (2.0, 0.0), (1.0, 1.0)]
    );
    assert!(cell.obstructions().is_empty());
}

#[test]
fn metadata_keeps_its_existing_technology_scope() {
    let tmp = Scratch::new();
    let path = tmp.write(
        "metadata.lef",
        "LAYER M1 TYPE ROUTING ; END M1 VIA V LAYER M1 ; RECT ignored ; END V",
    );
    let metadata = parse_cell_lef_metadata(&[path], true).unwrap();
    assert!(metadata.layer("M1").is_some());
    assert!(metadata.vias().is_empty());
}

#[test]
fn extracted_port_and_obstruction_rectangles_transform_with_macro_origin() {
    use open_eda_file_tools_core::Orient;

    let tmp = Scratch::new();
    let cells = tmp.write(
        "oriented_macro.lef",
        "
MACRO HARD
  CLASS BLOCK ;
  ORIGIN 1 -.5 ;
  SIZE 6 BY 4 ;
  PIN VDD
    USE POWER ;
    PORT LAYER M1 ; RECT 0 0 2 1 ; END
  END VDD
  OBS LAYER M2 ; RECT -1 2 1 3 ; END
END HARD
",
    );
    let library = parse_lef_with_options(
        &[cells],
        &LefParseOptions {
            pin_geometry: PinGeometryFilter::PowerGroundOnly,
            parse_obs: ObsFilter::MacroBlockOnly,
            ..LefParseOptions::default()
        },
    )
    .unwrap();
    let cell = library.macro_by_name("HARD").unwrap();
    let pin = &cell.pin("VDD").unwrap().ports[0].rects[0];
    let obs = &cell.obstructions()[0].rects[0];
    let dbu = |microns: f64| (microns * 10.0).round() as i64;
    let origin = (dbu(cell.origin_x), dbu(cell.origin_y));
    let size = (dbu(cell.width), dbu(cell.height));
    let placement = (100, 200);
    let pin_rect = [pin.x0, pin.y0, pin.x1, pin.y1].map(dbu);
    let obs_rect = [obs.x0, obs.y0, obs.x1, obs.y1].map(dbu);
    for (orient, expected_pin, expected_obs) in [
        (Orient::N, [110, 195, 130, 205], [100, 215, 120, 225]),
        (Orient::S, [130, 235, 150, 245], [140, 215, 160, 225]),
        (Orient::E, [95, 230, 105, 250], [115, 240, 125, 260]),
        (Orient::W, [135, 210, 145, 230], [115, 200, 125, 220]),
        (Orient::FN, [130, 195, 150, 205], [140, 215, 160, 225]),
        (Orient::FS, [110, 235, 130, 245], [100, 215, 120, 225]),
        (Orient::FE, [135, 230, 145, 250], [115, 240, 125, 260]),
        (Orient::FW, [95, 210, 105, 230], [115, 200, 125, 220]),
    ] {
        assert_eq!(
            orient.transform_rect(pin_rect, placement, origin, size),
            Some(expected_pin),
            "{orient:?} port"
        );
        assert_eq!(
            orient.transform_rect(obs_rect, placement, origin, size),
            Some(expected_obs),
            "{orient:?} obstruction"
        );
    }
}
