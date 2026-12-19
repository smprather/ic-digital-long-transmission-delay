use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};

use open_eda_file_tools_core::lef::{
    LefParseOptions, ObsFilter, PinGeometryFilter, parse_cell_lef, parse_lef_with_options,
};

struct Scratch(PathBuf);

impl Scratch {
    fn new(input: &str) -> Self {
        static NEXT_ID: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "open_eda_issue19_lef_{}_{}.lef",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::Relaxed),
        ));
        std::fs::write(&path, input).unwrap();
        Self(path)
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

#[test]
fn generated_rule_preserves_cut_spacing_with_trailing_qualifiers() {
    for qualifier in ["CENTERTOCENTER", "ADJACENTCUTS 3 WITHIN .5"] {
        let tech = Scratch::new(&format!(
            "VIARULE R GENERATE
              LAYER M1 ;
              LAYER M2 ;
              LAYER C1 ;
                SPACING .2 BY .3 {qualifier} ;
                RECT -.05 -.1 .05 .1 ;
            END R"
        ));
        let library =
            parse_lef_with_options(std::slice::from_ref(&tech.0), &LefParseOptions::default())
                .unwrap();
        let rule = library.via_rule("R").unwrap();
        assert_eq!(rule.cut_layer.as_deref(), Some("C1"));
        assert_eq!(rule.cut_spacing, Some([0.2, 0.3]));
        assert_eq!(rule.cut_rect, Some([-0.05, -0.1, 0.05, 0.1]));
    }
}

#[test]
fn generated_rule_preserves_enclosures_with_trailing_qualifiers() {
    let tech = Scratch::new(
        "VIARULE R GENERATE
          LAYER M1 ;
            ENCLOSURE .02 .04 WIDTH .25 EXCEPTEXTRACUT .05 ;
          LAYER M2 ;
            ENCLOSURE .03 .06 WIDTH .5 ;
          LAYER C1 ;
            SPACING .2 BY .3 ;
        END R",
    );
    let library =
        parse_lef_with_options(std::slice::from_ref(&tech.0), &LefParseOptions::default()).unwrap();
    assert_eq!(
        library.via_rule("R").unwrap().enclosure,
        Some([0.02, 0.04, 0.03, 0.06]),
    );
}

#[test]
fn generated_rule_still_requires_operands_and_statement_terminators() {
    for statement in [
        "SPACING .2 .3 CENTERTOCENTER ;",
        "SPACING .2 BY CENTERTOCENTER ;",
        "ENCLOSURE .02 WIDTH .25 ;",
        "SPACING .2 BY .3 CENTERTOCENTER",
        "ENCLOSURE .02 .04 WIDTH .25",
    ] {
        let tech = Scratch::new(&format!(
            "VIARULE R GENERATE
              LAYER M1 ;
              LAYER M2 ;
              LAYER C1 ;
                {statement}
                RECT -.05 -.1 .05 .1 ;
            END R"
        ));
        let result =
            parse_lef_with_options(std::slice::from_ref(&tech.0), &LefParseOptions::default());
        assert!(result.is_err(), "accepted malformed statement {statement}");
    }
}

#[test]
fn macro_timing_group_does_not_terminate_the_macro() {
    let cells = Scratch::new(
        "MACRO DFF
           SIZE 4 BY 10 ;
           PIN Q DIRECTION OUTPUT ;
             PORT
               LAYER M2 ;
                 RECT 0 0 1 1 ;
             END
           END Q
           TIMING
             FROMPIN D ;
             TOPIN Q ;
           END TIMING
           OBS
             LAYER M1 ;
               RECT 2 2 3 3 ;
           END
         END DFF",
    );
    let options = LefParseOptions {
        pin_geometry: PinGeometryFilter::All,
        parse_obs: ObsFilter::All,
        ..LefParseOptions::default()
    };
    let library = parse_lef_with_options(std::slice::from_ref(&cells.0), &options).unwrap();
    let cell = library.macro_by_name("DFF").unwrap();
    assert!(cell.has_size);
    assert_eq!((cell.width, cell.height), (4.0, 10.0));
    assert_eq!(cell.pins().len(), 1);
    assert_eq!(cell.obstructions()[0].rects[0].x0, 2.0);
    let legacy = parse_cell_lef(std::slice::from_ref(&cells.0)).unwrap();
    let cell = legacy.macro_by_name("DFF").unwrap();
    assert_eq!((cell.width, cell.height), (4.0, 10.0));
    assert_eq!(cell.pins().len(), 1);
}

#[test]
fn macro_without_size_defaults_to_zero() {
    let cells = Scratch::new(
        "MACRO BLACKBOX CLASS BLOCK ;
         END BLACKBOX
         MACRO SIZED
           SIZE 2 BY 3 ;
         END SIZED",
    );
    let library =
        parse_lef_with_options(std::slice::from_ref(&cells.0), &LefParseOptions::default())
            .unwrap();
    let blackbox = library.macro_by_name("BLACKBOX").unwrap();
    assert!(!blackbox.has_size);
    assert_eq!((blackbox.width, blackbox.height), (0.0, 0.0));
    let sized = library.macro_by_name("SIZED").unwrap();
    assert!(sized.has_size);
    assert_eq!((sized.width, sized.height), (2.0, 3.0));
}

#[test]
fn generated_rule_accepts_parenthesized_rect_points() {
    let tech = Scratch::new(
        "VIARULE R GENERATE
          LAYER M1 ;
            ENCLOSURE .02 .04 ;
          LAYER M2 ;
            ENCLOSURE .03 .06 ;
          LAYER C1 ;
            RECT ( -0.05 -0.1 ) ( 0.05 0.1 ) ;
            SPACING .2 BY .3 ;
        END R",
    );
    let library =
        parse_lef_with_options(std::slice::from_ref(&tech.0), &LefParseOptions::default()).unwrap();
    let rule = library.via_rule("R").unwrap();
    assert_eq!(rule.cut_rect, Some([-0.05, -0.1, 0.05, 0.1]));
    assert_eq!(rule.cut_spacing, Some([0.2, 0.3]));
    assert_eq!(rule.enclosure, Some([0.02, 0.04, 0.03, 0.06]));
}

#[test]
fn generated_rule_accepts_two_routing_layers() {
    let tech = Scratch::new(
        "VIARULE R GENERATE
          LAYER M1 ;
            DIRECTION HORIZONTAL ;
            OVERHANG 1.4 ;
            WIDTH .1 TO 1.9 ;
          LAYER M2 ;
            DIRECTION VERTICAL ;
            OVERHANG 1.5 ;
            WIDTH .2 TO 2.9 ;
        END R",
    );
    let library =
        parse_lef_with_options(std::slice::from_ref(&tech.0), &LefParseOptions::default()).unwrap();
    let rule = library.via_rule("R").unwrap();
    assert_eq!(rule.bot_layer, "M1");
    assert_eq!(rule.top_layer, "M2");
    assert_eq!(rule.cut_layer, None);
    assert_eq!(rule.cut_rect, None);
    assert_eq!(rule.cut_spacing, None);
}

#[test]
fn two_layer_generated_rule_rejects_cut_geometry() {
    let tech = Scratch::new(
        "VIARULE R GENERATE
          LAYER M1 ;
          LAYER M2 ;
            RECT -0.1 -0.1 0.1 0.1 ;
        END R",
    );
    let result = parse_lef_with_options(std::slice::from_ref(&tech.0), &LefParseOptions::default());
    assert!(result.is_err(), "accepted cut geometry on a two-layer rule");
}

#[test]
fn fixed_via_accepts_parenthesized_rect_points() {
    let tech = Scratch::new(
        "VIA V DEFAULT
          LAYER M1 ; RECT ( -0.1 -0.2 ) ( 0.3 0.4 ) ;
          LAYER V1 ; RECT ( -0.05 -0.05 ) ( 0.05 0.05 ) ;
          LAYER M2 ; RECT ( -0.1 -0.2 ) ( 0.3 0.4 ) ;
        END V",
    );
    let library =
        parse_lef_with_options(std::slice::from_ref(&tech.0), &LefParseOptions::default()).unwrap();
    let via = library.via("V").unwrap();
    assert_eq!(via.layers.len(), 3);
    assert_eq!(via.layers[0].shapes[0].bbox, [-0.1, -0.2, 0.3, 0.4]);
    assert_eq!(via.layers[1].shapes[0].bbox, [-0.05, -0.05, 0.05, 0.05]);
}

#[test]
fn options_parse_accepts_parenthesized_port_obs_and_polygon_points() {
    let cells = Scratch::new(
        "MACRO STD CLASS CORE ; SIZE 4 BY 4 ;
          PIN A
            PORT
              LAYER M1 ;
                RECT MASK 2 ( 0.1 0.2 ) ( 1.3 1.4 ) ;
                POLYGON MASK 3 ( 0 0 ) ( 2 0 ) ( 1 1 ) ;
            END
          END A
          OBS
            LAYER M2 ;
              RECT ( -0.1 -0.2 ) ( 0.3 0.4 ) ;
          END
        END STD",
    );
    let options = LefParseOptions {
        parse_layers: false,
        parse_vias: false,
        pin_geometry: PinGeometryFilter::All,
        parse_obs: ObsFilter::All,
    };
    let library = parse_lef_with_options(std::slice::from_ref(&cells.0), &options).unwrap();
    let cell = library.macro_by_name("STD").unwrap();
    let port = &cell.pin("A").unwrap().ports[0];
    assert_eq!(port.rects[0].mask, Some(2));
    assert_eq!(
        [
            port.rects[0].x0,
            port.rects[0].y0,
            port.rects[0].x1,
            port.rects[0].y1
        ],
        [0.1, 0.2, 1.3, 1.4]
    );
    assert_eq!(port.polygons[0].mask, Some(3));
    assert_eq!(
        port.polygons[0].points,
        vec![(0.0, 0.0), (2.0, 0.0), (1.0, 1.0)]
    );
    let obs = &cell.obstructions()[0];
    assert_eq!(
        [
            obs.rects[0].x0,
            obs.rects[0].y0,
            obs.rects[0].x1,
            obs.rects[0].y1
        ],
        [-0.1, -0.2, 0.3, 0.4]
    );
}

#[test]
fn legacy_cell_parser_accepts_parenthesized_port_rect_points() {
    let cells = Scratch::new(
        "MACRO M
          SIZE 4 BY 4 ;
          PIN A
            PORT
              LAYER M1 ;
                RECT ( 1 2 ) ( 3 4 ) ;
            END
          END A
        END M",
    );
    let library = parse_cell_lef(std::slice::from_ref(&cells.0)).unwrap();
    let port = &library.macro_by_name("M").unwrap().pin("A").unwrap().ports[0];
    let rect = &port.rects[0];
    assert_eq!([rect.x0, rect.y0, rect.x1, rect.y1], [1.0, 2.0, 3.0, 4.0]);
    assert!(!port.unsupported);
}

#[test]
fn parenthesized_rect_points_must_be_balanced() {
    for statement in ["RECT ( 0 0 ( 1 1 ) ;", "RECT ) 0 0 1 1 ;"] {
        let tech = Scratch::new(&format!(
            "MACRO M
              SIZE 4 BY 4 ;
              PIN A
                PORT
                  LAYER M1 ;
                    {statement}
                END
              END A
            END M"
        ));
        let options = LefParseOptions {
            pin_geometry: PinGeometryFilter::All,
            ..LefParseOptions::default()
        };
        let result = parse_lef_with_options(std::slice::from_ref(&tech.0), &options);
        assert!(result.is_err(), "accepted malformed RECT {statement}");
    }
}
