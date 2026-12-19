use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};

use open_eda_file_tools_core::def;

struct Fixture(PathBuf);

impl Fixture {
    fn new(extension: &str, content: &str) -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "issue18-floorplan-{}-{}.{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed),
            extension,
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

const ORIENTATIONS: [&str; 8] = ["N", "S", "E", "W", "FN", "FS", "FE", "FW"];
const BOUNDS: [[i64; 4]; 8] = [
    [100, 200, 110, 220],
    [100, 200, 110, 220],
    [100, 200, 120, 210],
    [100, 200, 120, 210],
    [100, 200, 110, 220],
    [100, 200, 110, 220],
    [100, 200, 120, 210],
    [100, 200, 120, 210],
];

#[test]
fn component_boxes_anchor_the_origin_adjusted_size_at_the_def_placement() {
    let lef = Fixture::new("lef", "MACRO PAD ORIGIN 2 -3 ; SIZE 10 BY 20 ; END PAD");
    let mut def = "UNITS DISTANCE MICRONS 1 ; COMPONENTS 8 ;\n".to_owned();
    for orient in ORIENTATIONS {
        def.push_str(&format!(
            "- pad_{orient} PAD + PLACED ( 100 200 ) {orient} ;\n"
        ));
    }
    def.push_str("END COMPONENTS");
    let def = Fixture::new("def", &def);

    let instances: Vec<_> = def::scan_instance_bboxes(&def.0, std::slice::from_ref(&lef.0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(instances.len(), ORIENTATIONS.len());
    for ((row, orient), expected) in instances.iter().zip(ORIENTATIONS).zip(BOUNDS) {
        assert_eq!(row.orient, orient);
        assert_eq!([row.llx, row.lly, row.urx, row.ury], expected, "{orient}");
    }
}

#[test]
fn orient_places_macro_geometry_in_def_coordinates() {
    use open_eda_file_tools_core::Orient;

    let cases = [
        ((103, 202), [103, 202, 105, 203]),
        ((107, 218), [105, 217, 107, 218]),
        ((102, 207), [102, 205, 103, 207]),
        ((118, 203), [117, 203, 118, 205]),
        ((107, 202), [105, 202, 107, 203]),
        ((103, 218), [103, 217, 105, 218]),
        ((118, 207), [117, 205, 118, 207]),
        ((102, 203), [102, 203, 103, 205]),
    ];
    for (name, (vertex, bbox)) in ORIENTATIONS.into_iter().zip(cases) {
        let orient = Orient::from_name(name).unwrap();
        assert_eq!(orient.as_str(), name);
        assert_eq!(
            orient.transform_point((1, 5), (100, 200), (2, -3), (10, 20)),
            Some(vertex),
            "{name}",
        );
        assert_eq!(
            orient.transform_rect([1, 5, 3, 6], (100, 200), (2, -3), (10, 20)),
            Some(bbox),
            "{name}",
        );
        let points = orient
            .transform_polygon(&[(1, 5), (3, 6), (3, 5)], (100, 200), (2, -3), (10, 20))
            .unwrap();
        assert_eq!(points.len(), 3);
        assert_eq!(points[0], vertex);
        assert_eq!(points.iter().map(|p| p.0).min(), Some(bbox[0]));
        assert_eq!(points.iter().map(|p| p.1).min(), Some(bbox[1]));
        assert_eq!(points.iter().map(|p| p.0).max(), Some(bbox[2]));
        assert_eq!(points.iter().map(|p| p.1).max(), Some(bbox[3]));
    }
    assert_eq!(
        Orient::N.transform_point((1, 0), (i64::MAX, 0), (0, 0), (0, 0)),
        None
    );
}

#[test]
fn floorplan_preserves_rows_and_die_polygon() {
    use open_eda_file_tools_core::Orient;

    let fixture = Fixture::new(
        "def",
        r#"
        DESIGN chip ;
        PROPERTYDEFINITIONS
          COMPONENT marker STRING "COMPONENTS" ;
        END PROPERTYDEFINITIONS
        BEGINEXT "vendor"
          COMPONENTS "ENDEXT" ;
        ENDEXT
        UNITS DISTANCE MICRONS 2000 ;
        DIEAREA ( -10 -20 ) ( 300 * ) ( * 50 ) ( 180 * ) ( * 220 ) ( -10 * ) ;
        ROW main site -10 30 FN DO 5 BY 1 STEP 15 0 + PROPERTY p "ROW" ;
        ROW corner site 20 30 W ;
        ROW vertical site 40 50 S DO 1 BY 4 ;
        COMPONENTS invalid_tail
        "#,
    );
    let floorplan = def::read_def_floorplan(&fixture.0).unwrap();
    assert_eq!(floorplan.design_name.as_deref(), Some("chip"));
    assert_eq!(floorplan.dbu_per_micron, 2000);
    let area = floorplan.die_area.unwrap();
    assert_eq!(area.bbox, [-10, -20, 300, 220]);
    assert_eq!(
        area.points,
        [
            (-10, -20),
            (300, -20),
            (300, 50),
            (180, 50),
            (180, 220),
            (-10, 220)
        ]
    );
    let [main, corner, vertical] = floorplan.rows.as_slice() else {
        panic!("expected three rows");
    };
    assert_eq!(main.name, "main");
    assert_eq!(main.site, "site");
    assert_eq!(
        (main.orig_x, main.orig_y, main.orient),
        (-10, 30, Orient::FN)
    );
    assert_eq!(
        (main.num_x, main.num_y, main.step_x, main.step_y),
        (5, 1, 15, 0)
    );
    assert_eq!(corner.orient, Orient::W);
    assert_eq!(
        (corner.num_x, corner.num_y, corner.step_x, corner.step_y),
        (1, 1, 0, 0)
    );
    assert_eq!(
        (
            vertical.num_x,
            vertical.num_y,
            vertical.step_x,
            vertical.step_y
        ),
        (1, 4, 0, 0)
    );
}

#[test]
fn floorplan_places_each_pg_port_and_filters_signal_pins() {
    use open_eda_file_tools_core::def::DefPinStatus;

    let fixture = Fixture::new(
        "def",
        r#"
        DIEAREA ( 0 0 ) ( 200 400 ) ;
        PINS 4 ;
        - signal + NET signal + USE SIGNAL + LAYER M1 ( 0 0 ) ( 20 40 )
          + PLACED ( 10 30 ) N ;
        - vdd + NET VDDA + USE POWER
          + PORT + LAYER M2 MASK 2 DESIGNRULEWIDTH 8 ( -1 -2 ) ( 4 7 )
          + PLACED ( 30 50 ) W
          + PORT + POLYGON M3 ( 1 2 ) ( 4 * ) ( * 5 )
          + FIXED ( 80 110 ) FE ;
        - vss + NET VSS + USE GROUND + LAYER M3 ( -3 5 ) ( 5 8 )
          + COVER ( 100 100 ) FN ;
        - vref + NET VREF + SPECIAL ;
        END PINS
        END DESIGN
        "#,
    );
    let floorplan = def::read_def_floorplan(&fixture.0).unwrap();
    assert_eq!(floorplan.dbu_per_micron, 1000);
    let area = floorplan.die_area.unwrap();
    assert_eq!(area.points, [(0, 0), (200, 400)]);
    assert_eq!(area.bbox, [0, 0, 200, 400]);
    let [vdd, vss, vref] = floorplan.pg_pins.as_slice() else {
        panic!("expected three PG pins");
    };
    assert_eq!(vdd.name, "vdd");
    assert_eq!(vdd.net.as_deref(), Some("VDDA"));
    assert_eq!(vdd.use_kind.as_deref(), Some("POWER"));
    let [west, flipped] = vdd.ports.as_slice() else {
        panic!("expected two VDD ports");
    };
    assert_eq!(west.placement.unwrap().status, DefPinStatus::Placed);
    assert_eq!(west.shapes[0].geometry.bbox, [23, 49, 32, 54]);
    assert_eq!(west.shapes[0].layer, "M2");
    assert_eq!(west.shapes[0].mask, Some(2));
    assert!(west.shapes[0].geometry.points.is_empty());
    assert_eq!(flipped.placement.unwrap().status, DefPinStatus::Fixed);
    assert_eq!(flipped.shapes[0].geometry.bbox, [75, 106, 78, 109]);
    assert_eq!(
        flipped.shapes[0].geometry.points,
        [(78, 109), (78, 106), (75, 106)]
    );
    assert_eq!(vss.ports[0].placement.unwrap().status, DefPinStatus::Cover);
    assert_eq!(vss.ports[0].shapes[0].geometry.bbox, [95, 105, 103, 108]);
    assert!(vref.special);
    assert!(vref.ports.is_empty());
}

#[test]
fn floorplan_retains_routing_and_placement_blockages() {
    use open_eda_file_tools_core::def::DefBlockageKind;

    let fixture = Fixture::new(
        "def",
        r#"
        BLOCKAGES 3 ;
        - LAYER M4 + SLOTS + PUSHDOWN RECT ( 0 0 ) ( 10 20 )
          POLYGON ( 30 30 ) ( 35 35 ) ( 40 30 ) ;
        - PLACEMENT + SOFT RECT ( 5 10 ) ( 30 40 ) ;
        - PLACEMENT + PARTIAL 45.5 RECT ( 9 12 ) ( 30 45 ) ;
        END BLOCKAGES
        END DESIGN
        "#,
    );
    let floorplan = def::read_def_floorplan(&fixture.0).unwrap();
    let [routing, soft, partial] = floorplan.blockages.as_slice() else {
        panic!("expected three blockages");
    };
    assert_eq!(
        routing.kind,
        DefBlockageKind::Routing { layer: "M4".into() }
    );
    assert!(routing.slots);
    assert!(routing.pushdown);
    assert_eq!(routing.geometries[0].bbox, [0, 0, 10, 20]);
    assert_eq!(routing.geometries[1].bbox, [30, 30, 40, 35]);
    assert_eq!(routing.geometries[1].points, [(30, 30), (35, 35), (40, 30)]);
    assert_eq!(soft.kind, DefBlockageKind::Placement);
    assert!(soft.soft);
    assert_eq!(partial.partial_density, Some(45.5));
}

#[test]
fn floorplan_stops_at_the_components_keyword() {
    use std::io::{self, Read};
    use std::path::Path;

    use open_eda_file_tools_core::input;

    struct HeaderOnly(&'static [u8]);

    impl Read for HeaderOnly {
        fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            if self.0.is_empty() {
                return Err(io::Error::other("read past the COMPONENTS keyword"));
            }
            self.0.read(buffer)
        }
    }

    let path = Path::new("test/floorplan-header.def.xz");
    input::set_stream_opener(Box::new(move |requested| {
        let reader: Box<dyn Read + Send> = Box::new(HeaderOnly(
            b"DESIGN chip ; DIEAREA ( 0 0 ) ( 10 20 ) ; COMPONENTS ",
        ));
        Ok((requested == path).then_some(reader))
    }))
    .unwrap();
    let floorplan = def::read_def_floorplan(path).unwrap();
    assert_eq!(floorplan.die_area.unwrap().bbox, [0, 0, 10, 20]);
}
