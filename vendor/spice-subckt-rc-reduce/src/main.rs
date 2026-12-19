mod explain;

use rcreduce::device_merge::{DeviceMerge, MergeOptions, merge_parallel_devices_with};
use rcreduce::graph::{default_ground_set, from_subcircuit, to_subcircuit};
use rcreduce::lump::{LumpedGroup, StarSummary, reduce_ideal_cell, reduce_lump_with_report};
use rcreduce::merge::{reduce_capacitors, reduce_merge};
use rcreduce::parser::{Element, SpiceFile, Subcircuit, parse_file, write_to};
use rcreduce::ports::{
    BodyTie, DEFAULT_BODY_MAX_RESISTANCE, ResistorShorts, short_fet_bodies_with_report,
};
use rcreduce::ticer::{TicerOptions, reduce_ticer_with_options};
use rcreduce::value::format_netlist_value;
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::io::{self, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;

#[derive(Debug)]
struct Args {
    inputs: Vec<String>,
    output: Option<String>,
    output_dir: Option<String>,
    algorithm: String,
    tau: f64,
    max_fill: usize,
    r_threshold: f64,
    short_device_resistors: bool,
    merge_devices: Option<bool>,
    subckt: Option<String>,
    power_ports: PortList,
    ground_ports: PortList,
    jobs: Option<usize>,
    short_body_to_rail: bool,
    body_max_resistance: f64,
    fet_models: BTreeSet<String>,
    merge_options: MergeOptions,
    approximate: bool,
    explain: bool,
    verbose: bool,
}

#[derive(Clone, Debug)]
enum PortList {
    Auto,
    Explicit(BTreeSet<String>),
}

impl PortList {
    fn resolve(&self, auto_ports: &BTreeSet<String>) -> BTreeSet<String> {
        match self {
            Self::Auto => auto_ports.clone(),
            Self::Explicit(ports) => ports.clone(),
        }
    }
}

fn main() {
    match parse_args(env::args().skip(1).collect()) {
        Ok(args) => {
            if let Err(err) = run(args) {
                eprintln!("{err}");
                process::exit(1);
            }
        }
        Err(err) => {
            eprintln!("{err}");
            eprintln!("{}", usage());
            process::exit(2);
        }
    }
}

fn run(args: Args) -> Result<(), String> {
    if let Some(dir) = &args.output_dir {
        fs::create_dir_all(dir).map_err(|err| format!("{dir}: {err}"))?;
    }

    // Files are processed one at a time so peak memory stays bounded by the
    // largest file; the parallelism is over the subcircuits inside each one,
    // which is where the work actually is.
    // One bad file must not abandon the rest of the batch.
    let destinations = prepare_outputs(&args);
    let mut failed = 0usize;
    for (input, output) in args.inputs.iter().zip(destinations) {
        let result = output.and_then(|output| run_one(input, &output, &args));
        if let Err(err) = result {
            eprintln!("{input}: {err}");
            failed += 1;
        }
    }

    match failed {
        0 => Ok(()),
        1 => Err("1 file failed".to_string()),
        n => Err(format!("{n} files failed")),
    }
}

fn output_path(input: &str, args: &Args) -> Result<PathBuf, String> {
    let output = if let Some(dir) = &args.output_dir {
        let name = Path::new(input).file_name().ok_or("not a file path")?;
        Path::new(dir).join(name)
    } else {
        PathBuf::from(args.output.as_ref().expect("validated in parse_args"))
    };
    let name = output.file_name().ok_or("invalid output file path")?;
    let parent = output
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let parent = fs::canonicalize(parent).map_err(|err| format!("{}: {err}", parent.display()))?;
    Ok(parent.join(name))
}

/// Check every destination before writing. An output can alias a later input.
fn prepare_outputs(args: &Args) -> Vec<Result<PathBuf, String>> {
    let inputs: BTreeSet<_> = args
        .inputs
        .iter()
        .filter_map(|input| fs::canonicalize(input).ok())
        .collect();
    let input_ids: BTreeSet<_> = inputs
        .iter()
        .filter_map(|input| file_identity(input))
        .collect();
    let outputs: Vec<_> = args
        .inputs
        .iter()
        .map(|input| output_path(input, args))
        .collect();
    let mut counts = BTreeMap::new();
    for output in outputs.iter().filter_map(|output| output.as_ref().ok()) {
        *counts.entry(output.clone()).or_insert(0) += 1;
    }
    outputs
        .into_iter()
        .map(|output| {
            let output = output?;
            if inputs.contains(&output)
                || fs::canonicalize(&output).is_ok_and(|target| inputs.contains(&target))
                || file_identity(&output).is_some_and(|id| input_ids.contains(&id))
            {
                return Err(format!(
                    "{} would overwrite the input file",
                    output.display()
                ));
            }
            if counts[&output] > 1 {
                return Err(format!("multiple inputs map to {}", output.display()));
            }
            Ok(output)
        })
        .collect()
}

#[cfg(unix)]
fn file_identity(path: &Path) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    fs::metadata(path)
        .ok()
        .map(|metadata| (metadata.dev(), metadata.ino()))
}

#[cfg(not(unix))]
fn file_identity(_path: &Path) -> Option<(u64, u64)> {
    None
}

fn write_output(spice_file: &SpiceFile, path: &Path) -> io::Result<()> {
    static SEQUENCE: AtomicUsize = AtomicUsize::new(0);
    let existing_permissions = match fs::symlink_metadata(path) {
        Ok(metadata) if metadata.is_file() => Some(metadata.permissions()),
        Ok(_) => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "destination is not a regular file",
            ));
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => None,
        Err(error) => return Err(error),
    };
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    if existing_permissions.is_some() {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let (temporary, file) = loop {
        let serial = SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let temporary = path.with_file_name(format!(".rcreduce-{}-{serial}.tmp", process::id()));
        match options.open(&temporary) {
            Ok(file) => break (temporary, file),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error),
        }
    };
    let result = (|| {
        let mut out = BufWriter::new(file);
        write_to(spice_file, &mut out)?;
        out.flush()?;
        if let Some(permissions) = existing_permissions {
            out.get_ref().set_permissions(permissions)?;
        }
        drop(out);
        fs::rename(&temporary, path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(temporary);
    }
    result
}

fn run_one(input: &str, output: &Path, args: &Args) -> Result<(), String> {
    let mut spice_file = parse_file(input)?;
    for warning in &spice_file.warnings {
        eprintln!("warning: {input}: {warning}");
    }
    report_negatives(input, &spice_file.negatives);
    if spice_file.subcircuits.is_empty() {
        return Err("No subcircuits found in input file.".to_string());
    }

    let globals = spice_file
        .global_nodes()
        .map(str::to_ascii_lowercase)
        .collect();
    let reductions = reduce_all(&spice_file.subcircuits, args, &globals)?;

    if args.verbose && !args.explain && args.inputs.len() > 1 {
        println!("File: {input}");
    }
    for reduction in &reductions {
        if args.verbose && !args.explain {
            let subckt = &spice_file.subcircuits[reduction.index];
            println!("Subcircuit: {}", subckt.name);
            if !reduction.auto_ports.is_empty() {
                println!("  Auto P/G: {}", join_ports(&reduction.auto_ports));
            }
            println!(
                "  Nodes:    {} -> {}",
                reduction.nodes_before, reduction.nodes_after
            );
            println!(
                "  Elements: {} -> {}",
                reduction.elements_before, reduction.elements_after
            );
            for group in &reduction.merged_groups {
                println!(
                    "  Merged group: {} <- {}",
                    group.survivor,
                    group.members.join(", ")
                );
            }
            for merge in &reduction.merged_devices {
                println!(
                    "  Merged devices: {} <- {} (m={})",
                    merge.survivor,
                    merge.members.join(", "),
                    merge.m
                );
            }
            for star in &reduction.stars {
                println!(
                    "  Star: {} endpoints, centre {}, worst resistance error {:.3e}, \
                     unmatched capacitance {}",
                    star.endpoints,
                    star.center,
                    star.residual,
                    format_netlist_value(star.unmatched)
                );
            }
        }
    }
    let reports = args.explain.then(|| {
        reductions
            .iter()
            .map(|reduction| {
                explain::render(
                    input,
                    &spice_file.subcircuits[reduction.index].name,
                    reduction,
                )
            })
            .collect::<Vec<_>>()
    });
    for reduction in reductions {
        spice_file.subcircuits[reduction.index].elements = reduction.elements;
    }
    write_output(&spice_file, output).map_err(|err| format!("{}: {err}", output.display()))?;
    for report in reports.into_iter().flatten() {
        println!("{report}");
    }

    if args.verbose && !args.explain {
        println!("Output written to {}", output.display());
    }

    Ok(())
}

/// Negative passives are rewritten on the way in, and that is never allowed to
/// pass quietly: it changes the netlist, and the input that produced it is
/// almost certainly an extraction artifact worth chasing down.
fn report_negatives(input: &str, negatives: &[rcreduce::parser::NegativeValue]) {
    if negatives.is_empty() {
        return;
    }

    const SHOWN: usize = 10;
    let resistors = negatives.iter().filter(|n| n.element_type == "R").count();
    let capacitors = negatives.len() - resistors;

    eprintln!("!!! NEGATIVE VALUES REWRITTEN in {input}");
    if resistors > 0 {
        eprintln!("!!!   {resistors} negative resistor(s) replaced with their magnitude");
    }
    if capacitors > 0 {
        eprintln!("!!!   {capacitors} negative capacitor(s) commented out");
    }
    for negative in negatives.iter().take(SHOWN) {
        eprintln!("!!!     {}", negative.describe());
    }
    if let Some(rest) = negatives.len().checked_sub(SHOWN).filter(|rest| *rest > 0) {
        eprintln!("!!!     ... and {rest} more");
    }
    eprintln!("!!! These are extraction artifacts. Check the source netlist.");
}

/// The reduced form of one subcircuit, plus the statistics `-v` reports.
/// Carrying the new elements out separately lets every subcircuit be reduced
/// from a shared reference, which is what makes the work parallelisable.
#[derive(Default)]
struct Reduction {
    index: usize,
    elements: Vec<Element>,
    auto_ports: BTreeSet<String>,
    nodes_before: usize,
    nodes_after: usize,
    elements_before: usize,
    elements_after: usize,
    retained: BTreeMap<String, &'static str>,
    body_ties: Vec<BodyTie>,
    merged_groups: Vec<LumpedGroup>,
    merged_devices: Vec<DeviceMerge>,
    stars: Vec<StarSummary>,
}

/// Reduces every selected subcircuit, in parallel when there is more than one.
/// Subcircuits share no state, so results are identical to a sequential run;
/// they are returned in input order to keep output deterministic.
fn reduce_all(
    subcircuits: &[Subcircuit],
    args: &Args,
    globals: &BTreeSet<String>,
) -> Result<Vec<Reduction>, String> {
    let targets: Vec<usize> = subcircuits
        .iter()
        .enumerate()
        .filter(|(_, subckt)| {
            args.subckt
                .as_ref()
                .is_none_or(|target| target.eq_ignore_ascii_case(&subckt.name))
        })
        .map(|(index, _)| index)
        .collect();

    // Each in-flight subcircuit holds its own graph, so peak memory scales with
    // the worker count. `--jobs` is the knob for that trade.
    let workers = args
        .jobs
        .unwrap_or_else(|| {
            thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(1)
        })
        .min(targets.len());

    if workers <= 1 {
        return targets
            .into_iter()
            .map(|index| reduce_one(subcircuits, index, args, globals))
            .collect();
    }

    // A shared cursor rather than fixed chunks: subcircuit sizes vary by orders
    // of magnitude in real netlists, so threads must pull work as they finish.
    let cursor = AtomicUsize::new(0);
    let targets = &targets;
    let mut collected: Vec<Result<Reduction, String>> = thread::scope(|scope| {
        let handles: Vec<_> = (0..workers)
            .map(|_| {
                scope.spawn(|| {
                    let mut done = Vec::new();
                    loop {
                        let next = cursor.fetch_add(1, Ordering::Relaxed);
                        let Some(&index) = targets.get(next) else {
                            return done;
                        };
                        done.push(reduce_one(subcircuits, index, args, globals));
                    }
                })
            })
            .collect();

        handles
            .into_iter()
            .flat_map(|handle| handle.join().expect("reduction thread panicked"))
            .collect()
    });

    collected.sort_by_key(|result| match result {
        Ok(reduction) => reduction.index,
        Err(_) => usize::MAX,
    });
    collected.into_iter().collect()
}

fn reduce_one(
    subcircuits: &[Subcircuit],
    index: usize,
    args: &Args,
    globals: &BTreeSet<String>,
) -> Result<Reduction, String> {
    let original = &subcircuits[index];

    let report = args.verbose || args.explain;
    let auto_detect = (args.algorithm != "lump" || args.short_body_to_rail || report)
        && (matches!(args.power_ports, PortList::Auto)
            || matches!(args.ground_ports, PortList::Auto));
    let has_devices = original
        .elements
        .iter()
        .any(|element| matches!(element.element_type.as_str(), "M" | "X"));
    let mut shorts = (has_devices && (auto_detect || args.short_body_to_rail)).then(|| {
        ResistorShorts::with_options(
            original,
            args.body_max_resistance,
            &args.fet_models,
            globals,
        )
    });
    let auto_ports = if auto_detect && let Some(shorts) = &mut shorts {
        shorts.body_connected_ports(original)
    } else {
        BTreeSet::new()
    };
    let mut supplies: BTreeSet<_> = default_ground_set()
        .into_iter()
        .chain(args.power_ports.resolve(&auto_ports))
        .chain(args.ground_ports.resolve(&auto_ports))
        .map(|node| node.to_ascii_lowercase())
        .collect();
    let (shorted, body_ties) = if args.short_body_to_rail
        && let Some(shorts) = &mut shorts
    {
        let declared = original
            .ports
            .iter()
            .filter(|port| supplies.contains(&port.to_ascii_lowercase()))
            .cloned()
            .collect();
        let (shorted, ties) = short_fet_bodies_with_report(original, shorts, &declared);
        (Some(shorted), ties)
    } else {
        (None, Vec::new())
    };
    supplies.extend(globals.iter().cloned());

    let subckt = shorted.as_ref().unwrap_or(original);
    let lumped = match args.algorithm.as_str() {
        "ideal-cell" => reduce_ideal_cell(subckt, &supplies, report).map(Some),
        "lump" => reduce_lump_with_report(subckt, &supplies, None, report).map(Some),
        _ if args.short_device_resistors => {
            reduce_lump_with_report(subckt, &supplies, Some(args.r_threshold), report).map(Some)
        }
        _ => Ok(None),
    }
    .map_err(|error| format!("{}: {error}", subckt.name))?;
    let (transformed, merged_groups, stars) = if let Some(lumped) = lumped {
        (Some(lumped.subcircuit), lumped.groups, lumped.stars)
    } else {
        (None, Vec::new(), Vec::new())
    };
    let merge_devices = args
        .merge_devices
        .unwrap_or(matches!(args.algorithm.as_str(), "lump" | "ideal-cell"));
    if !report
        && args.algorithm == "lump"
        && let Some(lumped) = transformed
    {
        let lumped = if merge_devices {
            merge_parallel_devices_with(&lumped, &args.merge_options).subcircuit
        } else {
            lumped
        };
        // Lump already builds indexed connectivity. The general RC graph is
        // only needed for the optional before and after statistics.
        return Ok(Reduction {
            index,
            elements: lumped.elements,
            ..Reduction::default()
        });
    }
    let mut graph = from_subcircuit(subckt, Some(supplies.clone()));
    let nodes_before = graph.nodes.len();
    let elements_before = graph.elements.len();

    let mut retained = BTreeMap::new();
    let result = match args.algorithm.as_str() {
        "ticer" => {
            let reasons = reduce_ticer_with_options(
                &mut graph,
                TicerOptions {
                    tau_threshold: args.tau,
                    max_fill: args.max_fill,
                    approximate: args.approximate,
                    explain: args.explain,
                },
            );
            retained.extend(
                reasons
                    .into_iter()
                    .map(|(node, reason)| (node, reason.as_str())),
            );
            to_subcircuit(&graph, subckt)
        }
        "merge" => {
            if let Some(shorted) = &transformed {
                graph = from_subcircuit(shorted, Some(supplies));
                // The opt-in pass applies the threshold to the input resistors.
                // Finish with equivalent series and parallel combinations.
                reduce_merge(&mut graph, 0.0);
                to_subcircuit(&graph, shorted)
            } else {
                reduce_merge(&mut graph, args.r_threshold);
                to_subcircuit(&graph, subckt)
            }
        }
        "lump" | "ideal-cell" => {
            let lumped = transformed.expect("lump mode produced a subcircuit");
            graph = from_subcircuit(&lumped, Some(supplies));
            if args.algorithm == "ideal-cell" {
                reduce_capacitors(&mut graph);
                to_subcircuit(&graph, &lumped)
            } else {
                lumped
            }
        }
        _ => unreachable!("validated algorithm"),
    };

    let (result, merged_devices) = if merge_devices {
        let merged = merge_parallel_devices_with(&result, &args.merge_options);
        (merged.subcircuit, merged.merges)
    } else {
        (result, Vec::new())
    };

    if args.explain {
        let ports: BTreeSet<_> = subckt
            .ports
            .iter()
            .map(|port| port.to_ascii_lowercase())
            .collect();
        for node in &graph.nodes {
            let key = node.to_ascii_lowercase();
            let reason = if ports.contains(&key) {
                "port"
            } else if globals.contains(&key) {
                "global"
            } else if graph.is_ground(node) {
                "supply-or-ground"
            } else if !graph.is_internal(node) {
                "device-or-reference"
            } else if args.algorithm == "merge" {
                "no-eligible-merge"
            } else if matches!(args.algorithm.as_str(), "lump" | "ideal-cell") {
                "lumped-representative-or-feedthrough"
            } else {
                "no-eligible-elimination"
            };
            retained.entry(node.clone()).or_insert(reason);
        }
    }

    Ok(Reduction {
        index,
        elements: result.elements,
        auto_ports,
        nodes_before,
        nodes_after: graph.nodes.len(),
        elements_before,
        elements_after: graph.elements.len(),
        retained,
        body_ties,
        merged_groups,
        merged_devices,
        stars,
    })
}

fn parse_args(args: Vec<String>) -> Result<Args, String> {
    let mut inputs: Vec<String> = Vec::new();
    let mut output = None;
    let mut output_dir = None;
    let mut algorithm = "ticer".to_string();
    let mut tau = 1e-14;
    let mut max_fill = 6usize;
    let mut r_threshold = 0.0;
    let mut short_device_resistors = false;
    let mut merge_devices = None;
    let mut subckt = None;
    let mut power_ports = PortList::Auto;
    let mut ground_ports = PortList::Auto;
    let mut jobs = None;
    let mut short_body_to_rail = false;
    let mut body_max_resistance = DEFAULT_BODY_MAX_RESISTANCE;
    let mut fet_models = BTreeSet::new();
    let mut merge_key_params = None;
    let mut merge_bucket = None;
    let mut merge_sort_param = None;
    let mut approximate = false;
    let mut explain = false;
    let mut verbose = false;

    let mut i = 0;
    while i < args.len() {
        let arg = &args[i];
        if let Some((option, value)) = arg.split_once('=') {
            match option {
                "--output" => output = Some(value.to_string()),
                "--output-dir" => output_dir = Some(value.to_string()),
                "--algorithm" => {
                    algorithm = value.to_string();
                    if !matches!(
                        algorithm.as_str(),
                        "ticer" | "merge" | "lump" | "ideal-cell"
                    ) {
                        return Err(format!("invalid algorithm: {algorithm}"));
                    }
                }
                "--tau" => {
                    tau = value
                        .parse()
                        .map_err(|_| "--tau must be a number".to_string())?;
                }
                "--max-fill" => {
                    max_fill = value
                        .parse()
                        .map_err(|_| "--max-fill must be an integer".to_string())?;
                }
                "--r-threshold" => {
                    r_threshold = value
                        .parse()
                        .map_err(|_| "--r-threshold must be a number".to_string())?;
                }
                "--subckt" => subckt = Some(value.to_string()),
                "-j" | "--jobs" => jobs = Some(parse_jobs(value)?),
                "--power-ports" => power_ports = parse_port_list(value)?,
                "--ground-ports" => ground_ports = parse_port_list(value)?,
                "--body-max-resistance" => body_max_resistance = parse_body_resistance(value)?,
                "--fet-models" => fet_models = parse_names(value)?,
                "--merge-key-params" => merge_key_params = Some(parse_merge_keys(value)?),
                "--merge-bucket" => merge_bucket = Some(parse_merge_bucket(value)?),
                "--merge-sort-param" => merge_sort_param = Some(parse_sort_param(value)?),
                _ => return Err(format!("unknown option: {option}")),
            }
            i += 1;
            continue;
        }

        match arg.as_str() {
            "-h" | "--help" => {
                println!("{}", usage());
                process::exit(0);
            }
            "-o" | "--output" => {
                i += 1;
                output = Some(take_value(&args, i, "--output")?);
            }
            "--output-dir" => {
                i += 1;
                output_dir = Some(take_value(&args, i, "--output-dir")?);
            }
            "-a" | "--algorithm" => {
                i += 1;
                algorithm = take_value(&args, i, "--algorithm")?;
                if !matches!(
                    algorithm.as_str(),
                    "ticer" | "merge" | "lump" | "ideal-cell"
                ) {
                    return Err(format!("invalid algorithm: {algorithm}"));
                }
            }
            "--tau" => {
                i += 1;
                tau = take_value(&args, i, "--tau")?
                    .parse()
                    .map_err(|_| "--tau must be a number".to_string())?;
            }
            "--max-fill" => {
                i += 1;
                max_fill = take_value(&args, i, "--max-fill")?
                    .parse()
                    .map_err(|_| "--max-fill must be an integer".to_string())?;
            }
            "--r-threshold" => {
                i += 1;
                r_threshold = take_value(&args, i, "--r-threshold")?
                    .parse()
                    .map_err(|_| "--r-threshold must be a number".to_string())?;
            }
            "--subckt" => {
                i += 1;
                subckt = Some(take_value(&args, i, "--subckt")?);
            }
            "-j" | "--jobs" => {
                i += 1;
                jobs = Some(parse_jobs(&take_value(&args, i, "--jobs")?)?);
            }
            "--power-ports" => {
                i += 1;
                power_ports = parse_port_list(&take_value(&args, i, "--power-ports")?)?;
            }
            "--ground-ports" => {
                i += 1;
                ground_ports = parse_port_list(&take_value(&args, i, "--ground-ports")?)?;
            }
            "--body-max-resistance" => {
                i += 1;
                body_max_resistance =
                    parse_body_resistance(&take_value(&args, i, "--body-max-resistance")?)?;
            }
            "--fet-models" => {
                i += 1;
                fet_models = parse_names(&take_value(&args, i, "--fet-models")?)?;
            }
            "--merge-key-params" => {
                i += 1;
                merge_key_params = Some(parse_merge_keys(&take_value(
                    &args,
                    i,
                    "--merge-key-params",
                )?)?);
            }
            "--merge-bucket" => {
                i += 1;
                merge_bucket = Some(parse_merge_bucket(&take_value(
                    &args,
                    i,
                    "--merge-bucket",
                )?)?);
            }
            "--merge-sort-param" => {
                i += 1;
                merge_sort_param = Some(parse_sort_param(&take_value(
                    &args,
                    i,
                    "--merge-sort-param",
                )?)?);
            }
            "--short-body-to-rail" => short_body_to_rail = true,
            "--short-device-resistors" => short_device_resistors = true,
            "--merge-devices" => merge_devices = Some(true),
            "--no-merge-devices" => merge_devices = Some(false),
            "--approximate" => approximate = true,
            "--explain" => explain = true,
            "-v" | "--verbose" => verbose = true,
            value if value.starts_with('-') => return Err(format!("unknown option: {value}")),
            value => inputs.push(value.to_string()),
        }
        i += 1;
    }

    check_threshold("--tau", tau)?;
    check_threshold("--r-threshold", r_threshold)?;
    if short_device_resistors
        && (algorithm != "merge" || !r_threshold.is_finite() || r_threshold <= 0.0)
    {
        return Err(
            "--short-device-resistors requires merge and a finite positive --r-threshold"
                .to_string(),
        );
    }
    if approximate && algorithm != "ticer" {
        return Err("--approximate requires the ticer algorithm".to_string());
    }
    if merge_sort_param.is_some() && merge_bucket.is_none() {
        return Err("--merge-sort-param requires --merge-bucket".to_string());
    }

    if inputs.is_empty() {
        return Err("missing input file".to_string());
    }
    match (&output, &output_dir) {
        (None, None) => return Err("missing required --output or --output-dir".to_string()),
        (Some(_), Some(_)) => {
            return Err("--output and --output-dir are mutually exclusive".to_string());
        }
        (Some(_), None) if inputs.len() > 1 => {
            return Err(format!(
                "--output takes a single file but {} inputs were given; use --output-dir",
                inputs.len()
            ));
        }
        _ => {}
    }

    Ok(Args {
        inputs,
        output,
        output_dir,
        algorithm,
        tau,
        max_fill,
        r_threshold,
        short_device_resistors,
        merge_devices,
        subckt,
        power_ports,
        ground_ports,
        jobs,
        short_body_to_rail,
        body_max_resistance,
        merge_options: MergeOptions {
            fet_models: fet_models.clone(),
            key_params: merge_key_params,
            bucket: merge_bucket,
            sort_param: merge_sort_param,
        },
        fet_models,
        approximate,
        explain,
        verbose,
    })
}

/// A NaN threshold silently disables every comparison it takes part in, and a
/// negative one can never match, so both are rejected rather than quietly
/// turning reduction off.
fn check_threshold(option: &str, value: f64) -> Result<(), String> {
    if value.is_nan() {
        return Err(format!("{option} must be a number"));
    }
    if value < 0.0 {
        return Err(format!("{option} must not be negative"));
    }
    Ok(())
}

fn take_value(args: &[String], index: usize, option: &str) -> Result<String, String> {
    args.get(index)
        .cloned()
        .ok_or_else(|| format!("{option} requires a value"))
}

/// Note the leading `\` and the absence of line continuations: a `\` at the end
/// of a line inside a Rust string literal eats the newline *and* the next
/// line's indentation, which silently flattens help text.
fn usage() -> String {
    "\
Usage: rc-reduce <input.subckt>... (-o <file> | --output-dir <dir>) [options]

Reduces parasitic RC networks in SPICE .subckt models while preserving
behaviour at ports, device terminals and supply nets.

Options:
  -o, --output <FILE>       Output file (single input only)
      --output-dir <DIR>    Output directory, one file per input
  -a, --algorithm <NAME>    ticer, merge, lump, or ideal-cell (default: ticer)
      --tau <VALUE>         TICER elimination threshold in seconds (default: 1e-14)
      --max-fill <N>        TICER max fill-in edges per elimination (default: 6)
      --r-threshold <R>     Merge: collapse resistors below this (default: 0, off)
      --short-device-resistors  Apply the merge threshold to device terminals too
      --power-ports <LIST>  auto or comma-separated port names (default: auto)
      --ground-ports <LIST> auto or comma-separated port names (default: auto)
      --subckt <NAME>       Reduce only the named subcircuit
      --short-body-to-rail  Tie recognized FET bodies to a unique local rail
      --body-max-resistance <R>  Maximum body-tap path in ohms (default: 2500)
      --fet-models <LIST>   Additional recognized four-terminal FET wrapper names
      --merge-devices       Combine compatible parallel FETs into m=N (default in lump and ideal-cell)
      --no-merge-devices    Disable parallel FET merging
      --merge-key-params <LIST>  Only these params must match to merge; other
                            numeric params are m-weighted averaged (default: all)
      --merge-bucket <N>    Merge at most N fingers per instance (default: no cap)
      --merge-sort-param <NAME>  Sort each group by this param before bucketing
      --approximate        Allow approximate TICER capacitance redistribution
      --explain            Emit one JSON report per subcircuit to stdout
  -j, --jobs <N>            Subcircuits reduced in parallel (default: CPUs)
  -v, --verbose             Print reduction statistics
  -h, --help                Show this message"
        .to_string()
}

/// Worker threads for subcircuit reduction. Each worker holds a whole graph, so
/// this bounds peak memory as well as parallelism.
fn parse_jobs(value: &str) -> Result<usize, String> {
    match value.parse::<usize>() {
        Ok(jobs) if jobs >= 1 => Ok(jobs),
        _ => Err("--jobs must be a positive integer".to_string()),
    }
}

/// `m` is the accumulated multiplicity, so it can never be a key.
fn parse_merge_keys(value: &str) -> Result<BTreeSet<String>, String> {
    let names = parse_names(value).map_err(|error| format!("--merge-key-params: {error}"))?;
    if names.iter().any(|name| name.eq_ignore_ascii_case("m")) {
        return Err("--merge-key-params cannot include m".to_string());
    }
    Ok(names)
}

fn parse_merge_bucket(value: &str) -> Result<usize, String> {
    match value.parse::<usize>() {
        Ok(bucket) if bucket >= 1 => Ok(bucket),
        _ => Err("--merge-bucket must be a positive integer".to_string()),
    }
}

fn parse_sort_param(value: &str) -> Result<String, String> {
    let name = value.trim();
    if name.is_empty() || name.contains(',') {
        return Err("--merge-sort-param takes one parameter name".to_string());
    }
    Ok(name.to_string())
}

fn parse_port_list(value: &str) -> Result<PortList, String> {
    if value.eq_ignore_ascii_case("auto") {
        return Ok(PortList::Auto);
    }

    Ok(PortList::Explicit(parse_names(value)?))
}

fn parse_names(value: &str) -> Result<BTreeSet<String>, String> {
    let names: BTreeSet<String> = value
        .split(',')
        .map(str::trim)
        .filter(|name| !name.is_empty())
        .map(str::to_string)
        .collect();
    if names.is_empty() {
        Err("expected comma-separated names".to_string())
    } else {
        Ok(names)
    }
}

fn parse_body_resistance(value: &str) -> Result<f64, String> {
    let resistance = value
        .parse::<f64>()
        .map_err(|_| "--body-max-resistance must be a finite number".to_string())?;
    if !resistance.is_finite() {
        return Err("--body-max-resistance must be a finite number".to_string());
    }
    check_threshold("--body-max-resistance", resistance)?;
    Ok(resistance)
}

fn join_ports(ports: &BTreeSet<String>) -> String {
    ports.iter().cloned().collect::<Vec<_>>().join(",")
}
