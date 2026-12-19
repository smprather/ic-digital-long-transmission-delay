//! LEF parsing in plain Rust: the shared streaming tokenizer and the cell-LEF
//! model in microns.

mod cell_lef;
mod layer;
mod lexer;
mod routing_rules;
mod via;

pub use cell_lef::{
    LefParseOptions, LibraryData, MacroData, MacroSize, ObsFilter, PinData, PinGeometryFilter,
    PolygonData, PortData, RectData, SiteData, macro_sizes, parse_cell_lef,
    parse_cell_lef_metadata, parse_lef_with_options,
};
pub use layer::{CutClassData, LayerData, LayerDirection, LayerKind};
pub use routing_rules::{MinimumCutDirection, MinimumCutRule, ParallelRunLengthSpacingTable};
pub use via::{ViaCutArray, ViaDef, ViaGeometry, ViaLayer, ViaRule};

// Used by the Python bindings for macro filtering and Python error mapping.
#[doc(hidden)]
pub use cell_lef::{LefError, parse_library, parse_library_with_technology};
#[doc(hidden)]
pub use lexer::open_input;
pub(crate) use lexer::{Lexer, Token};
