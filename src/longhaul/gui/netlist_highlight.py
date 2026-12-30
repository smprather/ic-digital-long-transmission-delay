"""Token-based syntax highlighting for the SPICE Netlist viewer.

Tokens from `open-eda-file-tools` (`spice_tools`) are mapped onto the nine
semantic roles in `TOKEN_ROLES` and painted by `SpiceSyntaxHighlighter` using
theme-aware colours.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PyQt6.QtGui import (
    QColor,
    QFont,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextDocument,
)

from longhaul.gui.theme import Theme, current_theme, relative_luminance

TOKEN_ROLES: tuple[str, ...] = (
    "variable",
    "type",
    "function",
    "keyword",
    "property",
    "string",
    "number",
    "comment",
    "operator",
)


@dataclass(frozen=True)
class TokenSpan:
    """One highlighted span in character offsets into the full netlist text."""

    start: int
    length: int
    role: str


TokenizeFn = Callable[[str, str], Sequence[TokenSpan]]


@dataclass(frozen=True)
class SyntaxPalette:
    """Foreground colours for the nine semantic token roles."""

    variable: str
    type: str
    function: str
    keyword: str
    property: str
    string: str
    number: str
    comment: str
    operator: str

    def color_for(self, role: str) -> str | None:
        return getattr(self, role, None)


# Dark palette tuned to match Longhaul's report.css / dark surfaces (#101826, #080e1f)
# with WCAG AA (>= 4.5:1) contrast on every role.
DARK_SYNTAX_PALETTE = SyntaxPalette(
    variable="#93b8ff",
    type="#62d9f4",
    function="#73ead3",
    keyword="#c699ff",
    property="#f4c474",
    string="#b6d980",
    number="#ff9b79",
    comment="#8aa2bf",
    operator="#c2d0e2",
)

LIGHT_SYNTAX_PALETTE = SyntaxPalette(
    variable="#1e40af",
    type="#0e7490",
    function="#0b7a6b",
    keyword="#6b21a8",
    property="#9a3412",
    string="#3f6212",
    number="#b45309",
    comment="#475569",
    operator="#334155",
)


def palette_for_theme(theme: Theme | None = None) -> SyntaxPalette:
    """Dark or light token palette matching `theme`'s editor base surface."""
    active = theme if theme is not None else current_theme()
    is_dark = relative_luminance(active.base) < 0.2
    return DARK_SYNTAX_PALETTE if is_dark else LIGHT_SYNTAX_PALETTE


def build_char_formats(palette: SyntaxPalette) -> dict[str, QTextCharFormat]:
    """One QTextCharFormat per semantic token role."""
    formats: dict[str, QTextCharFormat] = {}
    for role in TOKEN_ROLES:
        color = palette.color_for(role)
        if not color:
            continue
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        if role == "keyword":
            fmt.setFontWeight(QFont.Weight.DemiBold)
        elif role == "comment":
            fmt.setFontItalic(True)
        formats[role] = fmt
    return formats


# Identity mapping for open-eda-file-tools `spice_tools.highlight_tokens`,
# whose `HighlightToken.kind` strings already use the nine `TOKEN_ROLES`.
OEFT_TOKEN_MAP: dict[str, str] = {role: role for role in TOKEN_ROLES}


def map_oeft_token(kind: str) -> str | None:
    """Map one `oeft` token kind onto one of `TOKEN_ROLES`, or None to leave plain."""
    role = OEFT_TOKEN_MAP.get(kind)
    if role is None:
        role = OEFT_TOKEN_MAP.get(kind.lower())
    return role if role in TOKEN_ROLES else None


def dialect_for_simulator(simulator_name: str | None) -> str:
    """Map a Longhaul simulator backend name onto a `spice_tools` dialect."""
    name = (simulator_name or "").strip().lower()
    if name in ("ngspice", "spectre", "hspice", "ltspice"):
        return name
    return "auto"


def spans_from_line_tokens(
    text: str,
    line_tokens: Sequence[tuple[int, int, int, str]],
) -> list[TokenSpan]:
    """Convert 1-based `(line, col, length, role)` tuples to character-offset spans."""
    if not line_tokens:
        return []
    line_starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            line_starts.append(idx + 1)
    spans: list[TokenSpan] = []
    for line_no, col_no, length, role in line_tokens:
        if role not in TOKEN_ROLES or length <= 0:
            continue
        if 1 <= line_no <= len(line_starts):
            start = line_starts[line_no - 1] + max(0, col_no - 1)
            spans.append(TokenSpan(start=start, length=length, role=role))
    return spans


def tokenize_spice_netlist(text: str, dialect: str = "auto") -> list[TokenSpan]:
    """Tokenize a SPICE/Spectre netlist via `spice_tools.highlight_tokens`.

    Falls back cleanly to an empty list when running against an older
    `open-eda-file-tools` build that predates `highlight_tokens`.
    """
    if not text:
        return []
    try:
        import spice_tools
    except ImportError:
        return []
    highlight = getattr(spice_tools, "highlight_tokens", None)
    if highlight is None:
        return []
    spans: list[TokenSpan] = []
    for tok in highlight(text, dialect=dialect):
        role = map_oeft_token(tok.kind)
        length = tok.end - tok.start
        if role is not None and length > 0:
            spans.append(TokenSpan(start=tok.start, length=length, role=role))
    return spans


def _index_spans_by_line(
    text: str,
    spans: Sequence[TokenSpan],
) -> dict[int, list[tuple[int, int, str]]]:
    """Slice document-offset `TokenSpan`s onto 0-based QTextBlock line numbers."""
    if not spans or not text:
        return {}
    line_starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            line_starts.append(idx + 1)
    line_ends: list[int] = []
    for i, start in enumerate(line_starts):
        if i + 1 < len(line_starts):
            # Exclude the trailing '\n' (QTextBlock text omits '\n').
            line_ends.append(line_starts[i + 1] - 1)
        else:
            line_ends.append(len(text))

    by_line: dict[int, list[tuple[int, int, str]]] = {}
    n_lines = len(line_starts)
    line_idx = 0
    for span in sorted(spans, key=lambda s: s.start):
        if span.length <= 0 or span.role not in TOKEN_ROLES:
            continue
        s0 = max(0, span.start)
        s1 = min(len(text), span.start + span.length)
        if s0 >= s1:
            continue
        while line_idx + 1 < n_lines and line_starts[line_idx + 1] <= s0:
            line_idx += 1
        cur = line_idx
        while cur < n_lines and line_starts[cur] < s1:
            seg_start = max(s0, line_starts[cur])
            seg_end = min(s1, line_ends[cur])
            if seg_end > seg_start:
                col = seg_start - line_starts[cur]
                by_line.setdefault(cur, []).append((col, seg_end - seg_start, span.role))
            cur += 1
    return by_line


class SpiceSyntaxHighlighter(QSyntaxHighlighter):
    """Paints pre-tokenized SPICE spans onto a QPlainTextEdit document."""

    def __init__(self, document: QTextDocument, *, theme: Theme | None = None) -> None:
        super().__init__(document)
        self._formats = build_char_formats(palette_for_theme(theme))
        self._by_line: dict[int, list[tuple[int, int, str]]] = {}

    def set_tokens(self, text: str, spans: Sequence[TokenSpan]) -> None:
        """Install pre-computed document-offset token spans and rehighlight."""
        self._by_line = _index_spans_by_line(text, spans)
        self.rehighlight()

    def set_source(
        self,
        text: str,
        *,
        dialect: str = "auto",
        tokenizer: TokenizeFn | None = None,
    ) -> None:
        """Tokenize `text` with `tokenizer` (default: `tokenize_spice_netlist`)."""
        fn = tokenizer if tokenizer is not None else tokenize_spice_netlist
        self.set_tokens(text, fn(text, dialect))

    def refresh_theme(self, theme: Theme | None = None) -> None:
        """Recompute character formats for the current theme and rehighlight."""
        self._formats = build_char_formats(palette_for_theme(theme))
        self.rehighlight()

    def highlightBlock(self, text: str | None) -> None:
        if not text:
            return
        block_no = self.currentBlock().blockNumber()
        entries = self._by_line.get(block_no)
        if not entries:
            return
        for col, length, role in entries:
            fmt = self._formats.get(role)
            if fmt is not None:
                self.setFormat(col, length, fmt)
