//! Time materialized DEF instances and PDN geometry with a pre-parsed LEF.
use std::hash::{DefaultHasher, Hash, Hasher};
use std::path::{Path, PathBuf};
use std::{env, thread, time::Instant};

use open_eda_file_tools_core::{Error, def, lef, threads};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut args = env::args_os().skip(1);
    let strategy = args.next().ok_or("missing strategy")?;
    let workers: usize = args
        .next()
        .ok_or("missing worker count")?
        .to_string_lossy()
        .parse()?;
    let design = args.next().ok_or("missing DEF path")?;
    let design = Path::new(&design);
    let lefs: Vec<_> = args.map(PathBuf::from).collect();
    let lib = lef::parse_lef_with_options(&lefs, &Default::default())?;
    let options = def::PdnParseOptions::default();
    threads::set_threads(Some(workers))?;

    let instances =
        || def::scan_instance_bboxes_with_library(design, &lib)?.collect::<Result<Vec<_>, _>>();
    let pdn = || def::read_special_nets_pdn(design, Some(&lib), &options);
    let start = Instant::now();
    let (boxes, grid) = match strategy.to_str() {
        Some("combined") => def::read_def_instances_and_pdn(design, &lib, &options)?,
        Some("separate") => (instances()?, pdn()?),
        Some("parallel") => thread::scope(|scope| {
            let boxes = scope.spawn(instances);
            let grid = pdn();
            Ok::<_, Error>((boxes.join().expect("instance worker panicked")?, grid?))
        })?,
        _ => return Err("choose combined, separate, or parallel".into()),
    };
    let elapsed = start.elapsed().as_secs_f64();

    let mut hash = DefaultHasher::new();
    for bbox in &boxes {
        (
            &bbox.instance,
            &bbox.macro_name,
            &bbox.status,
            &bbox.orient,
            bbox.llx,
            bbox.lly,
            bbox.urx,
            bbox.ury,
        )
            .hash(&mut hash);
    }
    grid.layer_names().hash(&mut hash);
    for net in &grid.nets {
        format_args!("{net:?}").to_string().hash(&mut hash);
    }
    for wire in grid.wires.iter() {
        format_args!("{wire:?}").to_string().hash(&mut hash);
    }
    for via in &grid.via_placements {
        format_args!("{via:?}").to_string().hash(&mut hash);
    }
    grid.polygons.hash(&mut hash);
    format_args!("{:?}", grid.skipped)
        .to_string()
        .hash(&mut hash);
    println!(
        "{elapsed:.6} {} {} {} {} {}",
        boxes.len(),
        grid.wires.len(),
        grid.via_placements.len(),
        grid.unresolved_vias,
        hash.finish()
    );
    Ok(())
}
