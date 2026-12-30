use crate::dialect::DialectKind;
use crate::parser::physical_lines;
use lsp_types::{
    SemanticToken, SemanticTokenType, SemanticTokens, SemanticTokensLegend, SemanticTokensOptions,
    SemanticTokensServerCapabilities,
};
use spice_netlist_syntax::highlight::{TokenKind, highlight_tokens};

/// Legend order defines token type indices for delta encoding and client mapping.
/// Must stay stable; clients cache by index.
pub const LEGEND_TYPES: &[SemanticTokenType] = &[
    SemanticTokenType::VARIABLE, // 0 nets, ports
    SemanticTokenType::TYPE,     // 1 subckt names, model names
    SemanticTokenType::FUNCTION, // 2 instance names (R1, XU1)
    SemanticTokenType::KEYWORD,  // 3 directives (.param, .subckt, .ends, simulator)
    SemanticTokenType::PROPERTY, // 4 param keys
    SemanticTokenType::STRING,   // 5 quoted / paths
    SemanticTokenType::NUMBER,   // 6 numeric values
    SemanticTokenType::COMMENT,  // 7 comments
    SemanticTokenType::OPERATOR, // 8 =, (, )
];

pub fn legend() -> SemanticTokensLegend {
    SemanticTokensLegend {
        token_types: LEGEND_TYPES.to_vec(),
        token_modifiers: vec![],
    }
}

pub fn server_capabilities() -> SemanticTokensServerCapabilities {
    SemanticTokensOptions {
        work_done_progress_options: Default::default(),
        legend: legend(),
        range: Some(true),
        full: Some(lsp_types::SemanticTokensFullOptions::Delta { delta: Some(true) }),
    }
    .into()
}

/// Full-document semantic tokens (delta-encoded, UTF-16 columns) for `text`.
pub fn semantic_tokens_full(text: &str, fallback: DialectKind) -> SemanticTokens {
    let raw = highlight_tokens(text, Some(fallback));
    let mut line_starts = Vec::new();
    let mut offset = 0usize;
    for line in physical_lines(text) {
        line_starts.push(offset);
        offset += line.len();
    }
    if line_starts.is_empty() {
        return SemanticTokens {
            result_id: None,
            data: Vec::new(),
        };
    }

    let mut data = Vec::with_capacity(raw.len());
    let mut prev_line: u32 = 0;
    let mut prev_col: u32 = 0;
    let mut line_idx = 0usize;

    for (i, tok) in raw.into_iter().enumerate() {
        while line_idx + 1 < line_starts.len() && line_starts[line_idx + 1] <= tok.start {
            line_idx += 1;
        }
        let line_start = line_starts[line_idx];
        let line = line_idx as u32;
        let col = text[line_start..tok.start].encode_utf16().count() as u32;
        let length = text[tok.start..tok.end].encode_utf16().count() as u32;
        let delta_line = if i == 0 { line } else { line - prev_line };
        let delta_start = if i == 0 || line != prev_line {
            col
        } else {
            col - prev_col
        };
        data.push(SemanticToken {
            delta_line,
            delta_start,
            length,
            token_type: tok.kind as u32,
            token_modifiers_bitset: 0,
        });
        prev_line = line;
        prev_col = col;
    }

    SemanticTokens {
        result_id: None,
        data,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn kinds(text: &str, kind: DialectKind) -> Vec<TokenKind> {
        highlight_tokens(text, Some(kind))
            .into_iter()
            .map(|t| t.kind)
            .collect()
    }

    #[test]
    fn nets_are_variable() {
        let t = kinds("R1 n1 n2 1k\n", DialectKind::Hspice);
        assert!(t.contains(&TokenKind::Function));
        assert_eq!(t.iter().filter(|&&k| k == TokenKind::Variable).count(), 2);
    }

    #[test]
    fn subckt_ports_variable_and_name_type() {
        let t = kinds(".subckt inv a b\n", DialectKind::Hspice);
        assert!(t.contains(&TokenKind::Keyword));
        assert!(t.contains(&TokenKind::Type));
        assert_eq!(t.iter().filter(|&&k| k == TokenKind::Variable).count(), 2);
    }

    #[test]
    fn params_property_and_number() {
        let t = kinds("M1 d g s b nch w=1u l=2u\n", DialectKind::Hspice);
        assert!(t.iter().filter(|&&k| k == TokenKind::Property).count() >= 2);
        assert!(t.iter().filter(|&&k| k == TokenKind::Number).count() >= 2);
    }

    #[test]
    fn comment_highlighted() {
        let t = kinds("* comment\n", DialectKind::Hspice);
        assert!(t.contains(&TokenKind::Comment));
    }

    #[test]
    fn spectre_paren_nets() {
        let t = kinds("R1 (a b) resistor r=1k\n", DialectKind::Spectre);
        assert!(t.iter().filter(|&&k| k == TokenKind::Variable).count() >= 2);
        assert!(t.contains(&TokenKind::Operator));
    }

    #[test]
    fn delta_encoding_simple() {
        let st = semantic_tokens_full("R1 a b 1k\n", DialectKind::Hspice);
        assert!(!st.data.is_empty());
        assert_eq!(st.data[0].delta_line, 0);
    }
}
