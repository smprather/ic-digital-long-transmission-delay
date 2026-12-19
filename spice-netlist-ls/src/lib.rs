pub mod cli;
pub mod config;
pub use spice_netlist_syntax::{detect, dialect, ir, parser, segments};
pub mod formatter;
mod fx;
pub mod linter;
pub mod rename;
pub mod semantic_tokens;

pub use formatter::{FormatOptions, format_file, format_str};
pub use spice_netlist_syntax::{
    Dialect, DialectKind, DialectScores, Directive, File, Instance, Param, Stmt, Subckt,
    detect_dialect, get_dialect, parse_str, score_dialect,
};
