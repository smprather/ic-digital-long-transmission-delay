//! Dependency-only pass. Keep the normal parser's logical lines, statement
//! grammar and input digest, without retaining devices or source spans.
use super::references::{
    directive_references, instance_references, is_bare_endc, parse_control_pre_osdi,
};
use super::{Dialect, FileReference, convert_params, path_dialect};
use crate::{Error, input};
use spice_netlist_syntax::detect::detect_dialect;
use spice_netlist_syntax::dialect::get_dialect;
use spice_netlist_syntax::ir::Stmt;
use spice_netlist_syntax::parser::{dependency_candidate, logical_line_spans, parse_logical_line};
use spice_netlist_syntax::segments::segments;
use std::fs::File;
use std::path::Path;

/// One unresolved scan, reusable across search paths and library selections.
pub struct DependencyScan {
    pub dialect: Dialect,
    pub digest: Option<String>,
    pub references: Vec<FileReference>,
    /// Opening line, closing line (inclusive), and section name.
    pub sections: Vec<(usize, usize, String)>,
}

pub fn hash_bytes(bytes: &[u8]) -> String {
    input::format_digest(blake3::hash(bytes))
}

/// Stream opaque data, including compressed inputs, exactly as stored.
pub fn hash_file(path: &Path) -> Result<String, Error> {
    let mut hash = blake3::Hasher::new();
    hash.update_reader(File::open(path)?)?;
    Ok(input::format_digest(hash.finalize()))
}

pub fn scan_dependencies(
    path: &Path,
    dialect: Option<Dialect>,
    checksum: bool,
) -> Result<DependencyScan, Error> {
    let (bytes, digest) = input::read_bytes(path, checksum)?;
    let digest = digest.or_else(|| checksum.then(|| hash_bytes(&bytes)));
    let text = String::from_utf8(bytes)
        .unwrap_or_else(|err| err.into_bytes().into_iter().map(char::from).collect());
    let dialect =
        path_dialect(path, dialect).unwrap_or_else(|| Dialect::from_kind(detect_dialect(&text)));
    let mut scan = DependencyScan {
        dialect,
        digest,
        references: Vec::new(),
        sections: Vec::new(),
    };
    let mut open = Vec::new();
    let mut skip = None;
    for part in segments(&text, dialect.to_kind()) {
        let grammar = get_dialect(part.dialect);
        let active = Dialect::from_kind(part.dialect);
        for (start, _, code) in logical_line_spans(part.body, grammar.as_ref()) {
            let code = code.trim();
            if !dependency_candidate(code, grammar.as_ref()) {
                continue;
            }
            let line = part.line_offset + start + 1;
            if skip == Some("endc") {
                if is_bare_endc(code, grammar.as_ref()) {
                    skip = None;
                    continue;
                }
                if active == Dialect::Ngspice {
                    if let Some(args) = parse_control_pre_osdi(code, grammar.as_ref()) {
                        if args.is_empty() {
                            return Err(Error::Message(format!(
                                "missing pre_osdi path at line {line}"
                            )));
                        }
                        directive_references(
                            line,
                            active,
                            "pre_osdi",
                            &args,
                            &[],
                            &mut scan.references,
                        );
                        continue;
                    }
                }
            }
            match parse_logical_line(code, grammar.as_ref()) {
                Stmt::Directive(dir) => {
                    let name = dir.name.to_ascii_lowercase();
                    if let Some(closer) = skip {
                        if name == closer {
                            skip = None;
                        }
                        continue;
                    }
                    let args: Vec<_> = dir.args.iter().map(ToString::to_string).collect();
                    match name.as_str() {
                        "end" => return Ok(scan),
                        "control" => skip = Some("endc"),
                        "protect" => skip = Some("unprotect"),
                        "section" | "lib" if args.len() == 1 => {
                            open.push((line, args[0].trim_matches(['"', '\'']).to_owned()));
                        }
                        "endsection" | "endl" => {
                            if let Some((first, section)) = open.pop() {
                                scan.sections.push((first, line, section));
                            }
                        }
                        _ => {
                            if matches!(
                                name.as_str(),
                                "include"
                                    | "inc"
                                    | "ahdl_include"
                                    | "vlog_include"
                                    | "vec_include"
                                    | "dspf_include"
                                    | "vec"
                                    | "hdl"
                            ) && args.is_empty()
                            {
                                return Err(Error::Message(format!(
                                    "missing {name} path at line {line}"
                                )));
                            }
                            directive_references(
                                line,
                                active,
                                &name,
                                &args,
                                &convert_params(&dir.params),
                                &mut scan.references,
                            );
                        }
                    }
                }
                Stmt::Instance(inst) if skip.is_none() => {
                    instance_references(
                        line,
                        active,
                        inst.model_or_value.as_deref(),
                        &convert_params(&inst.params),
                        &mut scan.references,
                    );
                }
                _ => {}
            }
        }
    }
    if let Some(closer) = skip {
        return Err(Error::Message(format!("expected .{closer} before EOF")));
    }
    if let Some((line, name)) = open.last() {
        return Err(Error::Message(format!(
            "unterminated section {name} at line {line}"
        )));
    }
    Ok(scan)
}
