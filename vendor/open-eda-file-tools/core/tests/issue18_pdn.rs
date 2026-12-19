use std::collections::HashSet;
use std::fmt::Write as _;
use std::io::{self, Cursor, Read};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::sync::atomic::{AtomicUsize, Ordering};

use open_eda_file_tools_core::{
    def::{self, NetUse, PdnParseOptions, RouteStatus, SpecialShapeKind},
    input, lef, threads,
};

fn fixture(text: &str) -> PathBuf {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let path = std::env::temp_dir().join(format!(
        "issue18-pdn-{}-{}.def",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    ));
    std::fs::write(&path, text).unwrap();
    path
}

const PDN: &str = r#"
DESIGN chip ;
UNITS DISTANCE MICRONS 1000 ;
DIEAREA ( -50 -50 ) ( 1000 1000 ) ;
ROW row0 core 0 0 N DO 2 BY 1 STEP 10 0 ;
VIAS 1 ;
- V12 + VIARULE vr + CUTSIZE 4 6 + LAYERS M1 V1 M2
  + CUTSPACING 2 2 + ENCLOSURE 1 1 2 2 ;
END VIAS
NONDEFAULTRULES 1 ;
- wide + LAYER M1 WIDTH 20 ;
END NONDEFAULTRULES
SPECIALNETS 2 ;
- VDD ( * VPWR + SYNTHESIZED ) + USE POWER + VOLTAGE 800 + SOURCE USER + ORIGINAL supply
  + FIXED M1 10 + SHAPE RING ( 0 0 ) ( 20 * ) ( * 20 )
  + ROUTED M1 10 TAPERRULE wide ( 100 0 ) ( 120 * ) MASK 21 V12 FN DO 2 BY 3 STEP 40 50 ( * * 4 ) ( * 30 )
  + FIXED + SHAPE STRIPE + MASK 3 + POLYGON M2 ( 200 0 ) ( 210 * ) ( * 10 ) ( 205 20 )
  + VIA V12 N ( 250 50 ) ( * 60 )
  + SUBNET child ( * VDD ) ROUTED M2 8 ( 300 0 ) ( 320 * )
  + ROUTED M9 8 + SHAPE FOLLOWPIN ( 0 60 ) ( 10 * ) ;
- VSS + ROUTED M2 8 ( 0 100 ) ( 10 * ) + USE GROUND ;
END SPECIALNETS
NETS this section is deliberately malformed
"#;

static THREAD_LIMIT: Mutex<()> = Mutex::new(());

#[test]
fn combined_component_batch_boundaries_match_separate_readers() {
    let _lock = THREAD_LIMIT.lock().unwrap();
    let lef = fixture("MACRO BUF SIZE 2 BY 3 ; END BUF");
    let library = lef::parse_cell_lef(&[lef.clone()]).unwrap();
    std::fs::remove_file(lef).unwrap();
    let options = PdnParseOptions::default();
    for count in [0, 1, 65_535, 65_536, 65_537] {
        let (header, suffix) = PDN.split_once("SPECIALNETS 2 ;").unwrap();
        let mut design = format!("{header}COMPONENTS {count} ;\n");
        for index in 0..count {
            let placement = match index % 4 {
                0 => "+ PLACED ( 20 40 ) N",
                1 => "+ FIXED ( 30 60 ) FS",
                2 => "+ COVER ( 40 80 ) W",
                _ => "+ UNPLACED",
            };
            writeln!(design, "- u{index} BUF {placement} ;").unwrap();
        }
        writeln!(design, "END COMPONENTS\nSPECIALNETS 2 ;{suffix}").unwrap();
        let path = fixture(&design);
        let expected = def::scan_instance_bboxes_with_library(&path, &library)
            .unwrap()
            .collect::<Result<Vec<_>, _>>()
            .unwrap();
        let expected_grid = def::read_special_nets_pdn(&path, Some(&library), &options).unwrap();
        for workers in [1, 4] {
            threads::set_threads(Some(workers)).unwrap();
            let (observed, grid) =
                def::read_def_instances_and_pdn(&path, &library, &options).unwrap();
            assert_eq!(observed, expected, "{count} components, {workers} workers");
            assert_eq!(grid.nets, expected_grid.nets);
            assert_eq!(grid.layer_names(), expected_grid.layer_names());
            assert!(grid.wires.iter().eq(expected_grid.wires.iter()));
            assert_eq!(grid.via_placements, expected_grid.via_placements);
            assert_eq!(grid.polygons, expected_grid.polygons);
            assert_eq!(grid.skipped, expected_grid.skipped);
            assert_eq!(grid.unresolved_vias, expected_grid.unresolved_vias);
        }
        std::fs::remove_file(path).unwrap();
    }
    threads::set_threads(None).unwrap();
}

#[test]
fn combined_component_errors_follow_file_order() {
    let _lock = THREAD_LIMIT.lock().unwrap();
    let library = lef::parse_cell_lef(&[]).unwrap();
    let mut records =
        String::from("COMPONENTS 3005 ;\n- first MissingFirst + PLACED ( 0 0 ) N ;\n");
    for index in 1..3004 {
        writeln!(records, "- u{index} unplaced + UNPLACED ;").unwrap();
    }
    records.push_str("- late MissingLate + PLACED ( 0 0 ) N ;\n");
    for end in ["END COMPONENTS", "END DESIGN"] {
        let path = fixture(&format!("{records}{end}\n"));
        let mut errors = Vec::new();
        for workers in [1, 4] {
            threads::set_threads(Some(workers)).unwrap();
            errors.push(
                def::read_def_instances_and_pdn(&path, &library, &Default::default())
                    .unwrap_err()
                    .to_string(),
            );
        }
        assert_eq!(errors[0], errors[1]);
        assert!(errors[0].contains("MissingFirst"), "{}", errors[0]);
        std::fs::remove_file(path).unwrap();
    }
    threads::set_threads(None).unwrap();
}

#[test]
fn extracts_compact_geometry_metadata_filters_and_via_arrays() {
    let path = fixture(PDN);
    let options = PdnParseOptions {
        include_followpins: false,
        use_filter: Some(vec![NetUse::Power]),
        ..PdnParseOptions::default()
    };
    let result = def::read_special_nets_pdn(&path, None, &options);
    std::fs::remove_file(path).unwrap();
    let pdn = result.unwrap();
    assert_eq!(pdn.floorplan.design_name.as_deref(), Some("chip"));
    assert_eq!(pdn.floorplan.rows.len(), 1);
    assert_eq!(pdn.nets.len(), 1);
    let net = &pdn.nets[0];
    assert_eq!(net.name, "VDD");
    assert_eq!(net.use_kind, Some(NetUse::Power));
    assert_eq!(net.voltage, Some(800.0));
    assert_eq!(net.source.as_deref(), Some("USER"));
    assert_eq!(net.original.as_deref(), Some("supply"));
    assert_eq!(pdn.skipped, def::SkippedRoutes::default());
    assert_eq!(pdn.layer_names(), ["M1", "V1", "M2"]);
    let shapes: Vec<_> = pdn.wires.iter().collect();
    assert_eq!(shapes.len(), 6);
    assert!(shapes.iter().all(|shape| shape.net_id == net.id));
    assert_eq!(shapes[0].shape_kind, SpecialShapeKind::Ring);
    assert_eq!(shapes[0].status, RouteStatus::Fixed);
    assert_eq!(shapes[0].bbox(), [0, -5, 25, 5]);
    assert_eq!(shapes[1].bbox(), [15, -5, 25, 20]);
    assert_eq!(shapes[2].width, 20);
    assert_eq!(shapes[2].bbox(), [100, -10, 120, 10]);
    assert_eq!(pdn.layer_name(shapes[3].layer_id), Some("M2"));
    assert_eq!(shapes[3].bbox(), [110, -4, 130, 30]);
    let polygon = &shapes[4];
    assert_eq!(polygon.shape_kind, SpecialShapeKind::Stripe);
    assert_eq!(polygon.status, RouteStatus::Fixed);
    assert_eq!(polygon.mask, 3);
    assert_eq!(polygon.bbox(), [200, 0, 210, 20]);
    assert_eq!(
        pdn.polygons[polygon.polygon_index.unwrap() as usize],
        [(200, 0), (210, 0), (210, 10), (205, 20)]
    );
    assert_eq!(shapes[5].bbox(), [300, -4, 320, 4]);
    assert_eq!(pdn.via_placements.len(), 3);
    let placement = &pdn.via_placements[0];
    assert_eq!(
        (placement.x, placement.y, placement.num_x, placement.num_y),
        (120, 0, 2, 3)
    );
    assert_eq!(placement.cut_mask, 2);
    assert_eq!(placement.overall_bbox(&pdn.via_table), [116, -5, 164, 105]);
    assert_eq!(placement.cuts(&pdn.via_table).count(), 6);
}

#[test]
fn legacy_geometry_uses_regular_caps_and_joins_special_bends() {
    let path = fixture(
        "SPECIALNETS 1 ; - power + ROUTED M1 10 ( 0 0 ) ( 20 * ) ( * 20 ) ;\n\
         END SPECIALNETS\nNETS 1 ; - signal + ROUTED M1 10 ( 0 0 0 ) ( 20 * ) ;\nEND NETS",
    );
    let boxes = |net| {
        def::scan_net_shapes(&path, net, "M1")
            .unwrap()
            .map(|row| {
                let row = row.unwrap();
                [row.llx, row.lly, row.urx, row.ury]
            })
            .collect::<Vec<_>>()
    };
    let special = boxes("power");
    let regular = boxes("signal");
    std::fs::remove_file(path).unwrap();
    assert_eq!(special, [[0, -5, 25, 5], [15, -5, 25, 20]]);
    assert_eq!(regular, [[0, -5, 25, 5]]);
}

#[test]
fn regular_taper_rules_supply_widths_for_direct_and_cached_queries() {
    let path = fixture(
        "PROPERTYDEFINITIONS NET NONDEFAULTRULES STRING ; END PROPERTYDEFINITIONS\n\
         NONDEFAULTRULES 3 ; - base + LAYER M1 WIDTH 16.25 ; - wide + LAYER M1 WIDTH 19.7 ;\n\
         - DEFAULT + LAYER M1 WIDTH 12 ;\n\
         END NONDEFAULTRULES\nNETS 1 ; - signal + NONDEFAULTRULE base\n\
         + ROUTED M1 TAPERRULE wide ( 0 0 ) ( 20 * )\n\
         NEW M1 TAPERRULE unknown ( 40 0 ) ( 60 * )\n\
         NEW M1 TAPER ( 80 0 ) ( 100 * ) ; END NETS\nEND DESIGN",
    );
    let cache = path.with_extension("cache");
    let direct = path.with_extension("direct.csv");
    let cached = path.with_extension("cached.csv");
    def::write_def_cache_impl(&path, &cache).unwrap();
    def::write_net_shapes_csv_impl(&path, "signal", "M1", Some(&direct)).unwrap();
    def::write_net_shapes_csv_from_cache_impl(&cache, "signal", "M1", Some(&cached)).unwrap();
    let direct_rows = std::fs::read_to_string(&direct).unwrap();
    let cached_rows = std::fs::read_to_string(&cached).unwrap();
    std::fs::remove_dir_all(cache).unwrap();
    for file in [path, direct, cached] {
        std::fs::remove_file(file).unwrap();
    }
    assert_eq!(direct_rows, cached_rows);
    let rows: Vec<_> = direct_rows.lines().skip(1).collect();
    assert_eq!(
        rows,
        [
            "signal,NETS,ROUTED,,M1,20,0,0,20,0,-10,-10,30,10",
            "signal,NETS,ROUTED,,M1,16,40,0,60,0,32,-8,68,8",
            "signal,NETS,ROUTED,,M1,12,80,0,100,0,74,-6,106,6",
        ]
    );
}

#[test]
fn keeps_diagonal_centerlines_and_accounts_for_explicit_extensions() {
    let path = fixture(
        "SPECIALNETS 1 ; - VDD + ROUTED M1 10 ( 0 0 10 ) ( 100 100 )\n\
         NEW M1 10 ( 0 100 ) ( 100 0 ) ; END SPECIALNETS",
    );
    let result = def::read_special_nets_pdn(&path, None, &PdnParseOptions::default());
    std::fs::remove_file(path).unwrap();
    let pdn = result.unwrap();
    let rising = pdn.wires.get(0).unwrap();
    let falling = pdn.wires.get(1).unwrap();
    assert_eq!(rising.bbox(), [-11, -11, 104, 104]);
    assert_eq!(falling.bbox(), [-4, -4, 104, 104]);
    let rising = rising.diagonal.unwrap();
    let falling = falling.diagonal.unwrap();
    assert_eq!(
        (rising.start, rising.end, rising.start_extension),
        ((0, 0), (100, 100), 10)
    );
    assert_eq!(
        (falling.start, falling.end, falling.start_extension),
        ((0, 100), (100, 0), 0)
    );
}

#[test]
fn keeps_path_patches_and_counts_only_unresolved_route_geometry() {
    let path = fixture(
        "SPECIALNETS 1 ;\n\
         - VDD + PROPERTY comment \"+ FIXED NEW\"\n\
           + ROUTED M1 8 ( 0 0 ) ( 20 * ) MISSING ( * 10 )\n\
           NEW M2 6 ( 40 0 ) POLYGON ( 40 0 ) ( 50 * ) ( * 20 )\n\
           + FIXED M3 8 TAPERRULE UNDEFINED ( 60 0 ) MASK 2 ( 80 * ) ;\n\
         END SPECIALNETS\n",
    );
    let result = def::read_special_nets_pdn(&path, None, &PdnParseOptions::default());
    std::fs::remove_file(path).unwrap();
    let pdn = result.unwrap();
    assert_eq!(pdn.skipped.after_via, 1);
    assert_eq!(pdn.unresolved_vias, 1);
    assert_eq!(pdn.wires.len(), 3);
    let patch = pdn.wires.get(1).unwrap();
    assert_eq!(patch.shape_kind, SpecialShapeKind::PolygonPatch);
    assert_eq!(patch.bbox(), [40, 0, 50, 20]);
    let wire = pdn.wires.get(2).unwrap();
    assert_eq!((wire.width, wire.mask), (8, 2));
    assert_eq!(wire.bbox(), [60, -4, 80, 4]);
}

#[test]
fn turn_via_keeps_the_route_on_its_only_layer() {
    let path = fixture(
        "VIAS 1 ; - TURN + RECT M1 ( -2 -2 ) ( 2 2 ) ; END VIAS\n\
         SPECIALNETS 1 ; - VDD + ROUTED M1 10 ( 0 0 ) ( 10 * ) TURN ( * 20 ) ;\n\
         END SPECIALNETS",
    );
    let result = def::read_special_nets_pdn(&path, None, &PdnParseOptions::default());
    std::fs::remove_file(path).unwrap();
    let pdn = result.unwrap();
    assert_eq!(pdn.skipped.after_via, 0);
    assert_eq!(pdn.via_placements.len(), 1);
    let after = pdn.wires.get(1).unwrap();
    assert_eq!(pdn.layer_name(after.layer_id), Some("M1"));
    assert_eq!(after.bbox(), [5, 0, 15, 20]);
}

#[test]
fn parallel_chunks_keep_geometry_and_layer_ids_in_source_order() {
    let _lock = THREAD_LIMIT.lock().unwrap();
    let count = 55_000;
    let mut text = "SPECIALNETS 2 ;\n- VDD ( * VDD ) + USE POWER\n".to_owned();
    for index in 0..count {
        if index == 0 {
            text.push_str("+ ROUTED M0 6 ( 0 0 ) ( 20 0 )\n");
        } else {
            use std::fmt::Write;
            writeln!(text, "NEW M{} 6 ( 0 {index} ) ( 20 * )", index % 7).unwrap();
        }
    }
    text.push_str(
        ";\n- VSS + USE GROUND + ROUTED EXCLUDED 6 ( 0 0 ) ( 20 0 ) ;\nEND SPECIALNETS\n",
    );
    let path = fixture(&text);
    let options = PdnParseOptions {
        net_filter: Some(HashSet::from(["VDD".to_owned()])),
        ..PdnParseOptions::default()
    };
    threads::set_threads(Some(1)).unwrap();
    let serial = def::read_special_nets_pdn(&path, None, &options);
    threads::set_threads(Some(3)).unwrap();
    let parallel = def::read_special_nets_pdn(&path, None, &options);
    threads::set_threads(None).unwrap();
    std::fs::remove_file(path).unwrap();
    let serial = serial.unwrap();
    let parallel = parallel.unwrap();
    assert_eq!(serial.wires.len(), count);
    assert_eq!(
        serial.layer_names(),
        ["M0", "M1", "M2", "M3", "M4", "M5", "M6"]
    );
    assert_eq!(parallel.layer_names(), serial.layer_names());
    assert!(serial.wires.iter().eq(parallel.wires.iter()));
    assert_eq!(
        serial.wires.get(count - 1).unwrap().bbox(),
        [0, 54996, 20, 55002]
    );
}

struct StopAtSpecialNets(Cursor<&'static [u8]>);

impl Read for StopAtSpecialNets {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        match self.0.read(bytes)? {
            0 => Err(io::Error::other("read beyond END SPECIALNETS")),
            read => Ok(read),
        }
    }
}

#[test]
fn combined_scan_opens_once_and_stops_before_regular_nets() {
    static OPENS: AtomicUsize = AtomicUsize::new(0);
    input::set_stream_opener(Box::new(|path| {
        let bytes: &[u8] = match path.to_str() {
            Some("virtual/issue18.lef") => b"MACRO BUF SIZE 2 BY 3 ; END BUF",
            Some("virtual/issue18.def") => {
                OPENS.fetch_add(1, Ordering::Relaxed);
                b"UNITS DISTANCE MICRONS 1000 ;\n\
                  COMPONENTS 1 ; - u BUF + PLACED ( 100 200 ) N ; END COMPONENTS\n\
                  PINS 1 ; - ground + NET VSS + USE GROUND\n\
                  + LAYER M1 ( 0 0 ) ( 10 5 ) + PLACED ( 50 50 ) W ; END PINS\n\
                  BLOCKAGES 1 ; - LAYER M1 + SLOTS RECT ( 1 1 ) ( 4 5 ) ; END BLOCKAGES\n\
                  SPECIALNETS 1 ; - VSS + USE GROUND + ROUTED M1 10 ( 10 10 ) ( 30 * ) ;\n\
                  END SPECIALNETS\n"
            }
            _ => return Ok(None),
        };
        if path.ends_with("issue18.def") {
            Ok(Some(Box::new(StopAtSpecialNets(Cursor::new(bytes)))))
        } else {
            Ok(Some(Box::new(Cursor::new(bytes))))
        }
    }))
    .unwrap();
    let library = lef::parse_cell_lef(&[PathBuf::from("virtual/issue18.lef")]).unwrap();
    let (instances, pdn) = def::read_def_instances_and_pdn(
        Path::new("virtual/issue18.def"),
        &library,
        &PdnParseOptions {
            include_pg_pins: true,
            include_blockages: true,
            ..Default::default()
        },
    )
    .unwrap();
    assert_eq!(OPENS.load(Ordering::Relaxed), 1);
    assert_eq!(instances.len(), 1);
    assert_eq!((instances[0].llx, instances[0].ury), (100, 3200));
    assert_eq!(pdn.nets[0].use_kind, Some(NetUse::Ground));
    assert_eq!(pdn.wires.get(0).unwrap().bbox(), [10, 5, 30, 15]);
    let pin = &pdn.floorplan.pg_pins[0];
    assert_eq!(pin.name, "ground");
    assert_eq!(pin.ports[0].shapes[0].geometry.bbox, [45, 50, 50, 60]);
    assert!(pdn.floorplan.blockages[0].slots);
    assert_eq!(pdn.floorplan.blockages[0].geometries[0].bbox, [1, 1, 4, 5]);
}
