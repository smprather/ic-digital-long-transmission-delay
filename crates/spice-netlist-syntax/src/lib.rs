pub mod detect;
pub mod dialect;
pub mod highlight;
pub mod ir;
pub mod parser;
pub mod segments;
mod spectre;

pub use detect::{DialectScores, detect_dialect, score_dialect};
pub use dialect::{Dialect, DialectKind, get_dialect};
pub use highlight::{HighlightToken, TokenKind, highlight_tokens};
pub use ir::{Directive, File, Instance, Param, Stmt, Subckt, SubcktSyntax};
pub use parser::{parse_str, parse_str_spanned};

/// Case-insensitive ASCII prefix check without allocating an uppercased copy.
pub(crate) fn starts_with_ci(s: &str, prefix: &str) -> bool {
    s.as_bytes()
        .get(..prefix.len())
        .is_some_and(|head| head.eq_ignore_ascii_case(prefix.as_bytes()))
}
