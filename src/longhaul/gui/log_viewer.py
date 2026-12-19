"""Modeless tabbed log viewer with syntax highlighting, live tailing, and search."""

import codecs
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QKeySequence,
    QPalette,
    QShortcut,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from longhaul.gui.desktop import open_with_desktop_handler
from longhaul.gui.theme import (
    ACCENT,
    ERROR,
    MUTED,
    SELECTION,
    WARNING,
    mono_font,
)

MAX_BLOCKS = 20_000
MAX_TAIL_READ_BYTES = 16 * 1024 * 1024
MAX_HIGHLIGHTS = 2_000  # painted matches, centred on the current one
QUERY_DEBOUNCE_MS = 100
POLL_INTERVAL_MS = 250


def bind_log_links(label: QLabel, widget: QWidget) -> None:
    """Open clicked `file://` log links in the ancestor window's `open_log_viewer`."""
    label.setOpenExternalLinks(False)

    def _on_link(href: str) -> None:
        url = QUrl(href)
        target = Path(url.toLocalFile()) if url.isLocalFile() else Path(href)
        cur: object | None = widget
        seen: set[int] = set()
        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))
            opener: Callable[[Path], object] | None = getattr(cur, "open_log_viewer", None)
            if callable(opener):
                opener(target)
                return
            win = cur.window() if isinstance(cur, QWidget) else None
            if win is not None and id(win) not in seen:
                win_opener: Callable[[Path], object] | None = getattr(
                    win, "open_log_viewer", None)
                if callable(win_opener):
                    win_opener(target)
                    return
                seen.add(id(win))
            cur = cur.parent() if hasattr(cur, "parent") else None
        open_with_desktop_handler(target)

    label.linkActivated.connect(_on_link)


def _fmt(color: str, *, bold: bool = False, bg: str | None = None) -> QTextCharFormat:
    fmt = QTextCharFormat()
    fmt.setForeground(QColor(color))
    if bold:
        fmt.setFontWeight(700)
    if bg is not None:
        fmt.setBackground(QColor(bg))
    return fmt


def _palette_tokens(palette: QPalette) -> dict[str, str]:
    dark = palette.color(QPalette.ColorRole.Base).lightness() < 128
    if dark:
        return {
            "error": ERROR,
            "warning": WARNING,
            "accent": ACCENT,
            "muted": MUTED,
            "kv": "#8ec5ff",
            "match_bg": "#4d4018",
            "match_fg": "#f9e79f",
            "current_bg": "#d49b24",
            "current_fg": "#0c1421",
        }
    return {
        "error": "#b91c1c",
        "warning": "#b45309",
        "accent": "#0f766e",
        "muted": "#64748b",
        "kv": "#1d4ed8",
        "match_bg": "#fef08a",
        "match_fg": "#1e293b",
        "current_bg": "#f59e0b",
        "current_fg": "#111827",
    }


_LOGGER_LEVEL_RE = re.compile(
    r"^(?:(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+)?"
    r"(VERBOSE|DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL|FATAL)\b"
)
_ERROR_RE = re.compile(
    r"\b(?:ERROR|CRITICAL|FATAL)\b|^\s*Error(?:\s*:|\s+in\b)"
    r"|\b(?:singular matrix|no convergence|simulation failed|timestep too small|aborted)\b",
    re.IGNORECASE,
)
_WARN_RE = re.compile(
    r"\bWARNING\b|^\s*Warning\s*:|\bcannot meet\b",
    re.IGNORECASE,
)
_INFO_RE = re.compile(
    r"\bINFO\b|^\s*(?:Note|Circuit|CPU time|Reference value)\s*:"
)
_STATUS_MET_RE = re.compile(r"\bstatus=met\b")
_VERBOSE_RE = re.compile(r"\b(?:VERBOSE|DEBUG)\b")
_TIME_RE = re.compile(r"^(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b")
_KV_RE = re.compile(r"\b(?:status|phase|key|n_stages|drive|layer|route|answer)=([^\s,;]+)")


def _line_severity(line: str) -> str:
    m = _LOGGER_LEVEL_RE.match(line)
    if m is not None:
        level = m.group(1)
        if level in ("ERROR", "CRITICAL", "FATAL"):
            return "error"
        if level in ("WARNING", "WARN"):
            return "warning"
        if level == "INFO":
            return "info"
        return "other"
    if _ERROR_RE.search(line):
        return "error"
    if _WARN_RE.search(line):
        return "warning"
    if _INFO_RE.search(line):
        return "info"
    return "other"


class LogSyntaxHighlighter(QSyntaxHighlighter):
    """Highlights longhaul logger lines and ngspice/Spectre diagnostic lines."""

    def __init__(self, doc: QTextDocument, palette: QPalette) -> None:
        super().__init__(doc)
        self._tokens: dict[str, str] = {}
        self.set_palette(palette)

    def set_palette(self, palette: QPalette) -> None:
        self._tokens = _palette_tokens(palette)
        self._rules: list[tuple[re.Pattern[str], QTextCharFormat]] = [
            (_TIME_RE, _fmt(self._tokens["muted"])),
            (_VERBOSE_RE, _fmt(self._tokens["muted"])),
            (_KV_RE, _fmt(self._tokens["kv"])),
            (_INFO_RE, _fmt(self._tokens["accent"], bold=True)),
            (_STATUS_MET_RE, _fmt(self._tokens["accent"], bold=True)),
            (_WARN_RE, _fmt(self._tokens["warning"], bold=True)),
            (_ERROR_RE, _fmt(self._tokens["error"], bold=True)),
        ]
        self.rehighlight()

    def highlightBlock(self, text: str) -> None:
        for pattern, fmt in self._rules:
            for m in pattern.finditer(text):
                self.setFormat(m.start(), m.end() - m.start(), fmt)


def _compile_pattern(text: str, *, case_sensitive: bool,
                     use_regex: bool) -> tuple[re.Pattern[str] | None, str | None]:
    if not text:
        return None, None
    flags = 0 if case_sensitive else re.IGNORECASE
    raw = text if use_regex else re.escape(text)
    try:
        return re.compile(raw, flags), None
    except re.error as exc:
        return None, str(exc)


@dataclass(frozen=True)
class SearchQuery:
    search_text: str = ""
    filter_text: str = ""
    invert_filter: bool = False
    case_sensitive: bool = False
    use_regex: bool = False
    show_info: bool = True
    show_warn: bool = True
    show_error: bool = True
    show_other: bool = True

    def compile_search(self) -> tuple[re.Pattern[str] | None, str | None]:
        return _compile_pattern(
            self.search_text,
            case_sensitive=self.case_sensitive,
            use_regex=self.use_regex,
        )

    def compile_filter(self) -> tuple[re.Pattern[str] | None, str | None]:
        return _compile_pattern(
            self.filter_text,
            case_sensitive=self.case_sensitive,
            use_regex=self.use_regex,
        )


class LogTab(QWidget):
    """One opened log file with live byte-offset tailing, filtering, and search."""

    stats_changed = pyqtSignal()
    tail_toggled_by_scroll = pyqtSignal(bool)

    def __init__(self, path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.path = Path(path)
        self._offset = 0
        self._file_id: tuple[int, int] | None = None
        self._placeholder = False
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._lines: list[str] = []
        self._trailing_partial = ""
        self._shown_count = 0
        self._follow_tail = True
        self._programmatic_scroll = False
        self._query = SearchQuery()
        self._active_filter: re.Pattern[str] | None = None
        self._active_invert = False
        self._matches: list[tuple[int, int]] = []
        self._match_idx = -1
        self._search_regex_error: str | None = None
        self._filter_regex_error: str | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.editor = QPlainTextEdit(self)
        self.editor.setReadOnly(True)
        self.editor.setFont(mono_font(self.font().pointSizeF()))
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setMaximumBlockCount(MAX_BLOCKS)
        layout.addWidget(self.editor, 1)

        self.highlighter = LogSyntaxHighlighter(self.editor.document(), self.editor.palette())
        vbar = self.editor.verticalScrollBar()
        assert vbar is not None
        vbar.valueChanged.connect(self._on_scroll)
        self.reload()

    def _on_scroll(self, value: int) -> None:
        if self._programmatic_scroll:
            return
        vbar = self.editor.verticalScrollBar()
        assert vbar is not None
        at_bottom = value >= vbar.maximum() - 2
        if self._follow_tail and not at_bottom:
            self._follow_tail = False
            self.tail_toggled_by_scroll.emit(False)

    def follow_tail(self) -> bool:
        return self._follow_tail

    def set_follow_tail(self, follow: bool) -> None:
        self._follow_tail = follow
        if follow:
            self.scroll_to_bottom()

    def scroll_to_bottom(self) -> None:
        vbar = self.editor.verticalScrollBar()
        if vbar is None:
            return
        self._programmatic_scroll = True
        try:
            vbar.setValue(vbar.maximum())
        finally:
            self._programmatic_scroll = False

    def _accepts_line(self, line: str, compiled_filter: re.Pattern[str] | None) -> bool:
        sev = _line_severity(line)
        if sev == "error" and not self._query.show_error:
            return False
        if sev == "warning" and not self._query.show_warn:
            return False
        if sev == "info" and not self._query.show_info:
            return False
        if sev == "other" and not self._query.show_other:
            return False
        if compiled_filter is not None:
            matched = compiled_filter.search(line) is not None
            return (not matched) if self._active_invert else matched
        return True

    def _ingest_text(self, chunk: str, *, reset: bool) -> None:
        if reset:
            self._lines.clear()
            self._trailing_partial = ""
        had_partial = bool(self._trailing_partial)
        text = (self._trailing_partial + chunk).replace("\r\n", "\n")
        if text.endswith("\r"):
            partial_cr = "\r"
            text = text[:-1]
        else:
            partial_cr = ""
        parts = text.split("\n")
        complete = [p.rstrip("\r") for p in parts[:-1]]
        partial = parts[-1] + partial_cr
        self._trailing_partial = partial
        if reset:
            self._lines = complete[-MAX_BLOCKS:]
            lines_to_show = self._lines + ([partial] if partial else [])
            self._rebuild_editor(lines_to_show)
            return
        if not complete and not partial:
            return
        total_after = len(self._lines) + len(complete)
        evicted = total_after > MAX_BLOCKS
        self._lines.extend(complete)
        if evicted:
            self._lines = self._lines[-MAX_BLOCKS:]
        is_filtered = bool(
            self._active_filter is not None
            or not (
                self._query.show_info
                and self._query.show_warn
                and self._query.show_error
                and self._query.show_other
            )
        )
        if had_partial or partial or len(complete) > 200 or (evicted and is_filtered):
            self._rebuild_editor(self._lines + ([partial] if partial else []))
            return
        to_append = [ln for ln in complete if self._accepts_line(ln, self._active_filter)]
        if to_append:
            self._append_lines(to_append)
        self._update_search_highlights(jump_to_first=False)
        if self._follow_tail:
            self.scroll_to_bottom()
        self.stats_changed.emit()

    def _append_lines(self, lines: list[str]) -> None:
        self._programmatic_scroll = True
        try:
            self.editor.appendPlainText("\n".join(lines))
        finally:
            self._programmatic_scroll = False
        self._shown_count = min(MAX_BLOCKS, self._shown_count + len(lines))

    def _rebuild_editor(self, source_lines: list[str]) -> None:
        shown = [ln for ln in source_lines if self._accepts_line(ln, self._active_filter)]
        self._shown_count = len(shown)
        self._programmatic_scroll = True
        try:
            self.editor.setPlainText("\n".join(shown))
        finally:
            self._programmatic_scroll = False
        self._update_search_highlights(jump_to_first=False)
        if self._follow_tail:
            self.scroll_to_bottom()
        self.stats_changed.emit()

    def _set_placeholder(self, message: str) -> None:
        self._offset = 0
        self._file_id = None
        self._placeholder = True
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._lines = []
        self._trailing_partial = ""
        self._shown_count = 0
        self._programmatic_scroll = True
        try:
            self.editor.setPlainText(message)
        finally:
            self._programmatic_scroll = False
        self._update_search_highlights(jump_to_first=False)
        self.stats_changed.emit()

    def reload(self) -> None:
        """Read the log file cleanly from the beginning (bounded to recent tail for huge files)."""
        self._offset = 0
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        if not self.path.is_file():
            self._set_placeholder(f"(log file not found yet: {self.path})")
            return
        try:
            with open(self.path, "rb") as handle:
                st = os.fstat(handle.fileno())
                if st.st_size > MAX_TAIL_READ_BYTES:
                    handle.seek(st.st_size - MAX_TAIL_READ_BYTES)
                    raw = handle.read()
                    nl = raw.find(b"\n")
                    raw = raw[nl + 1:] if nl >= 0 else b""
                else:
                    raw = handle.read()
                offset = handle.tell()
        except OSError as exc:
            self._set_placeholder(f"(cannot read {self.path}: {exc})")
            return
        self._placeholder = False
        self._file_id = (st.st_dev, st.st_ino)
        self._offset = offset
        self._ingest_text(self._decoder.decode(raw, final=False), reset=True)

    def poll(self) -> bool:
        """Read newly appended bytes since the last poll; return True if changed."""
        if not self.path.is_file():
            if not self._placeholder or self._offset != 0:
                self.reload()
                return True
            return False
        if self._placeholder:
            self.reload()
            return True
        try:
            st = self.path.stat()
        except OSError:
            return False
        file_id = (st.st_dev, st.st_ino)
        size = st.st_size
        if file_id != self._file_id or size < self._offset:
            self.reload()
            return True
        if size == self._offset:
            return False
        if size - self._offset > MAX_TAIL_READ_BYTES:
            # More arrived than the view could keep: re-read the bounded tail
            # rather than decode the whole delta on the GUI thread.
            self.reload()
            return True
        try:
            with open(self.path, "rb") as handle:
                handle.seek(self._offset)
                delta = handle.read()
        except OSError:
            return False
        if not delta:
            return False
        self._offset += len(delta)
        self._ingest_text(self._decoder.decode(delta, final=False), reset=False)
        return True

    def set_query(self, query: SearchQuery, *, jump: bool = True) -> None:
        prev = self._query
        self._query = query
        compiled_filter, filter_err = query.compile_filter()
        self._filter_regex_error = filter_err
        filter_text_active_change = (
            filter_err is None and (
                compiled_filter != self._active_filter
                or query.invert_filter != self._active_invert
            )
        )
        if filter_err is None:
            self._active_filter = compiled_filter
            self._active_invert = query.invert_filter
        severity_changed = (
            query.show_info != prev.show_info
            or query.show_warn != prev.show_warn
            or query.show_error != prev.show_error
            or query.show_other != prev.show_other
        )
        if filter_text_active_change or severity_changed:
            extra = [self._trailing_partial] if self._trailing_partial else []
            self._rebuild_editor(self._lines + extra)
            if jump and self._matches:
                self._select_match(0)
        else:
            self._update_search_highlights(jump_to_first=jump)

    def _update_search_highlights(self, *, jump_to_first: bool) -> None:
        compiled, self._search_regex_error = self._query.compile_search()
        self._matches = []
        if compiled is None:
            self._match_idx = -1
            self.editor.setExtraSelections([])
            return
        doc_text = self.editor.toPlainText()
        for m in compiled.finditer(doc_text):
            if m.end() > m.start():
                self._matches.append((m.start(), m.end() - m.start()))
        if not self._matches:
            self._match_idx = -1
        elif jump_to_first or not (0 <= self._match_idx < len(self._matches)):
            self._match_idx = 0
        self._paint_selections()
        if jump_to_first and self._match_idx >= 0:
            self._scroll_to_match(self._match_idx)

    def _paint_selections(self) -> None:
        tokens = _palette_tokens(self.editor.palette())
        all_fmt = _fmt(tokens["match_fg"], bg=tokens["match_bg"])
        cur_fmt = _fmt(tokens["current_fg"], bold=True, bg=tokens["current_bg"])
        doc = self.editor.document()
        sels: list[QTextEdit.ExtraSelection] = []
        # Thousands of selections stall every keystroke and poll; paint the
        # ones around the current match (navigation still sees them all).
        first = max(0, min(self._match_idx - MAX_HIGHLIGHTS // 2,
                           len(self._matches) - MAX_HIGHLIGHTS))
        for idx in range(first, min(len(self._matches), first + MAX_HIGHLIGHTS)):
            start, length = self._matches[idx]
            sel = QTextEdit.ExtraSelection()
            cur = QTextCursor(doc)
            cur.setPosition(start)
            cur.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
            sel.cursor = cur
            sel.format = cur_fmt if idx == self._match_idx else all_fmt
            sels.append(sel)
        self.editor.setExtraSelections(sels)

    def _scroll_to_match(self, index: int) -> None:
        start, length = self._matches[index]
        cur = self.editor.textCursor()
        cur.setPosition(start)
        cur.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
        self._programmatic_scroll = True
        try:
            self.editor.setTextCursor(cur)
            self.editor.centerCursor()
        finally:
            self._programmatic_scroll = False
        if self._follow_tail:
            self._follow_tail = False
            self.tail_toggled_by_scroll.emit(False)

    def _select_match(self, index: int) -> None:
        if not self._matches:
            self._match_idx = -1
            return
        self._match_idx = index % len(self._matches)
        self._paint_selections()
        self._scroll_to_match(self._match_idx)

    def next_match(self) -> None:
        if self._matches:
            self._select_match(self._match_idx + 1)

    def prev_match(self) -> None:
        if self._matches:
            self._select_match(self._match_idx - 1)

    def match_status(self) -> str:
        if self._search_regex_error is not None:
            return "invalid regex"
        if not self._query.search_text:
            return ""
        if not self._matches:
            return "0 / 0"
        return f"{self._match_idx + 1} / {len(self._matches)}"

    def filter_status(self) -> str:
        if self._filter_regex_error is not None:
            return "invalid regex"
        return ""

    def stats_text(self) -> str:
        total = len(self._lines) + (1 if self._trailing_partial else 0)
        shown = self._shown_count
        if self._offset >= 1024 * 1024:
            size_str = f"{self._offset / (1024 * 1024):.1f} MiB"
        elif self._offset >= 1024:
            size_str = f"{self._offset / 1024:.1f} KiB"
        else:
            size_str = f"{self._offset} B"
        line_part = (f"{shown:,} / {total:,} lines"
                     if shown != total else f"{total:,} lines")
        tail_part = "tailing" if self._follow_tail else "paused"
        return f"{line_part} · {size_str} · {tail_part}"


class LogViewerWindow(QWidget):
    """Tabbed modeless log viewer with live tailing, color highlighting, and search."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.setObjectName("logViewerWindow")
        self.setWindowTitle("Log viewer")
        self.resize(1040, 680)
        self._tabs_by_path: dict[Path, LogTab] = {}

        # Row 1: Search controls (with Aa / .* right beside Prev / Next)
        search_row = QHBoxLayout()
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search log (Ctrl+F)…")
        self.search_edit.setClearButtonEnabled(True)
        self.case_check = QCheckBox("Aa", self)
        self.case_check.setToolTip("Case sensitive (Search and Filter)")
        self.regex_check = QCheckBox(".*", self)
        self.regex_check.setToolTip("Regular expression (Search and Filter)")
        self.prev_button = QPushButton("Prev", self)
        self.next_button = QPushButton("Next", self)
        self.match_label = QLabel("", self)
        self.match_label.setMinimumWidth(64)
        self.follow_check = QCheckBox("Follow tail", self)
        self.follow_check.setChecked(True)
        self.follow_check.setToolTip("Auto-scroll to bottom as new lines arrive")

        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.case_check)
        search_row.addWidget(self.regex_check)
        search_row.addWidget(self.prev_button)
        search_row.addWidget(self.next_button)
        search_row.addWidget(self.match_label)
        search_row.addWidget(self.follow_check)

        # Row 2: Filter log bar + Invert + severity checkboxes
        filter_row = QHBoxLayout()
        self.filter_edit = QLineEdit(self)
        self.filter_edit.setPlaceholderText("Filter log…")
        self.filter_edit.setClearButtonEnabled(True)
        self.invert_check = QCheckBox("Invert", self)
        self.invert_check.setToolTip("Keep lines that do NOT match Filter log")
        self.filter_status_label = QLabel("", self)
        self.filter_status_label.setProperty("role", "warning")
        self.other_check = QCheckBox("Verbose/Other", self)
        self.other_check.setChecked(True)
        self.other_check.setToolTip("Show VERBOSE, DEBUG, and simulator lines")
        self.info_check = QCheckBox("Info", self)
        self.info_check.setChecked(True)
        self.warn_check = QCheckBox("Warn", self)
        self.warn_check.setChecked(True)
        self.error_check = QCheckBox("Error", self)
        self.error_check.setChecked(True)

        filter_row.addWidget(self.filter_edit, 1)
        filter_row.addWidget(self.invert_check)
        filter_row.addWidget(self.filter_status_label)
        filter_row.addWidget(self.other_check)
        filter_row.addWidget(self.info_check)
        filter_row.addWidget(self.warn_check)
        filter_row.addWidget(self.error_check)

        # Open tabs
        self.tabs = QTabWidget(self)
        self.tabs.setTabsClosable(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.currentChanged.connect(self._on_tab_changed)

        # Footer path/stats + file actions
        self.path_label = QLabel("No log open", self)
        self.path_label.setWordWrap(True)
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.stats_label = QLabel("", self)
        self.open_button = QPushButton("Open log…", self)
        self.reload_button = QPushButton("Reload", self)
        self.external_button = QPushButton("Open externally", self)
        self.close_button = QPushButton("Close", self)
        for btn in (self.reload_button, self.external_button):
            btn.setEnabled(False)

        footer = QHBoxLayout()
        footer.addWidget(self.path_label, 1)
        footer.addWidget(self.stats_label)
        footer.addWidget(self.open_button)
        footer.addWidget(self.reload_button)
        footer.addWidget(self.external_button)
        footer.addWidget(self.close_button)

        root = QVBoxLayout(self)
        root.addLayout(search_row)
        root.addLayout(filter_row)
        root.addWidget(self.tabs, 1)
        root.addLayout(footer)

        # Poll timer for tail -f updates
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll_all)

        # Wire signals & keyboard shortcuts
        # Typing is debounced: each query rescans and repaints the whole view.
        self._query_timer = QTimer(self)
        self._query_timer.setSingleShot(True)
        self._query_timer.setInterval(QUERY_DEBOUNCE_MS)
        self._query_timer.timeout.connect(self._flush_query)
        self._query_jump = False
        self.search_edit.textChanged.connect(lambda *_: self._queue_query(jump=True))
        self.search_edit.returnPressed.connect(self._find_next)
        self.case_check.toggled.connect(lambda *_: self._apply_query(jump=True))
        self.regex_check.toggled.connect(lambda *_: self._apply_query(jump=True))
        self.prev_button.clicked.connect(self._find_prev)
        self.next_button.clicked.connect(self._find_next)
        self.filter_edit.textChanged.connect(lambda *_: self._queue_query(jump=False))
        self.invert_check.toggled.connect(lambda *_: self._apply_query(jump=False))
        self.other_check.toggled.connect(lambda *_: self._apply_query(jump=False))
        self.info_check.toggled.connect(lambda *_: self._apply_query(jump=False))
        self.warn_check.toggled.connect(lambda *_: self._apply_query(jump=False))
        self.error_check.toggled.connect(lambda *_: self._apply_query(jump=False))
        self.follow_check.toggled.connect(self._on_follow_toggled)
        self.open_button.clicked.connect(self._open_dialog)
        self.reload_button.clicked.connect(self._reload_current)
        self.external_button.clicked.connect(self._open_external)
        self.close_button.clicked.connect(self.close)

        QShortcut(QKeySequence.StandardKey.Find, self, self._focus_search)
        QShortcut(QKeySequence("F3"), self, self._find_next)
        QShortcut(QKeySequence("Shift+F3"), self, self._find_prev)

        # Style highlight hint on invalid selection contrast
        self.setProperty("selectionColor", SELECTION)

    def _focus_search(self) -> None:
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def _current_query(self) -> SearchQuery:
        return SearchQuery(
            search_text=self.search_edit.text(),
            filter_text=self.filter_edit.text(),
            invert_filter=self.invert_check.isChecked(),
            case_sensitive=self.case_check.isChecked(),
            use_regex=self.regex_check.isChecked(),
            show_info=self.info_check.isChecked(),
            show_warn=self.warn_check.isChecked(),
            show_error=self.error_check.isChecked(),
            show_other=self.other_check.isChecked(),
        )

    def _current_tab(self) -> LogTab | None:
        w = self.tabs.currentWidget()
        return w if isinstance(w, LogTab) else None

    def open_log(self, path: Path) -> LogTab:
        """Open `path` in a tab (reusing any existing tab for the same path)."""
        resolved = Path(path).resolve()
        existing = self._tabs_by_path.get(resolved)
        if existing is not None:
            self.tabs.setCurrentWidget(existing)
            existing.poll()
            self._sync_header()
            self._ensure_timer()
            return existing
        tab = LogTab(resolved, self)
        tab.set_query(self._current_query(), jump=False)
        tab.stats_changed.connect(self._sync_header)
        tab.tail_toggled_by_scroll.connect(self._on_tab_tail_changed)
        self._tabs_by_path[resolved] = tab
        idx = self.tabs.addTab(tab, resolved.name)
        self.tabs.setTabToolTip(idx, str(resolved))
        self.tabs.setCurrentIndex(idx)
        self._sync_header()
        self._ensure_timer()
        return tab

    def _close_tab(self, index: int) -> None:
        widget = self.tabs.widget(index)
        if isinstance(widget, LogTab):
            self._tabs_by_path.pop(widget.path, None)
        self.tabs.removeTab(index)
        if widget is not None:
            widget.deleteLater()
        self._sync_header()
        self._ensure_timer()

    def _on_tab_changed(self, _index: int) -> None:
        tab = self._current_tab()
        if tab is not None:
            tab.set_query(self._current_query(), jump=False)
            self.follow_check.blockSignals(True)
            self.follow_check.setChecked(tab.follow_tail())
            self.follow_check.blockSignals(False)
        self._sync_header()

    def _on_tab_tail_changed(self, follow: bool) -> None:
        if self.sender() is self._current_tab():
            self.follow_check.blockSignals(True)
            self.follow_check.setChecked(follow)
            self.follow_check.blockSignals(False)
            self._sync_header()

    def _on_follow_toggled(self, checked: bool) -> None:
        tab = self._current_tab()
        if tab is not None:
            tab.set_follow_tail(bool(checked))
            self._sync_header()

    def _queue_query(self, *, jump: bool) -> None:
        self._query_jump = self._query_jump or jump
        self._query_timer.start()

    def _flush_query(self) -> None:
        """Apply a typed query now, if one is still waiting for its debounce."""
        if self._query_timer.isActive() or self._query_jump:
            self._query_timer.stop()
            jump, self._query_jump = self._query_jump, False
            self._apply_query(jump=jump)

    def _apply_query(self, *, jump: bool) -> None:
        self._query_timer.stop()
        self._query_jump = False
        tab = self._current_tab()
        if tab is not None:
            tab.set_query(self._current_query(), jump=jump)
        self._sync_header()

    def _find_next(self) -> None:
        self._flush_query()
        tab = self._current_tab()
        if tab is not None:
            tab.next_match()
            self._sync_header()

    def _find_prev(self) -> None:
        self._flush_query()
        tab = self._current_tab()
        if tab is not None:
            tab.prev_match()
            self._sync_header()

    def _reload_current(self) -> None:
        tab = self._current_tab()
        if tab is not None:
            tab.reload()
            self._sync_header()

    def _open_external(self) -> None:
        tab = self._current_tab()
        if tab is not None:
            open_with_desktop_handler(tab.path)

    def _open_dialog(self) -> None:
        cur = self._current_tab()
        start = str(cur.path.parent) if cur is not None else "."
        chosen, _filter = QFileDialog.getOpenFileName(
            self, "Open log file", start, "Log files (*.log *.txt *.out);;All files (*)")
        if chosen:
            self.open_log(Path(chosen))

    def _poll_all(self) -> None:
        for tab in list(self._tabs_by_path.values()):
            tab.poll()

    def _sync_header(self) -> None:
        tab = self._current_tab()
        has_tab = tab is not None
        self.reload_button.setEnabled(has_tab)
        self.external_button.setEnabled(has_tab)
        if tab is None:
            self.path_label.setText("No log open")
            self.stats_label.setText("")
            self.match_label.setText("")
            self.filter_status_label.setText("")
            return
        self.path_label.setText(str(tab.path))
        self.stats_label.setText(tab.stats_text())
        self.match_label.setText(tab.match_status())
        self.filter_status_label.setText(tab.filter_status())

    def _ensure_timer(self) -> None:
        if self.isVisible() and self.tabs.count() > 0:
            if not self._poll_timer.isActive():
                self._poll_timer.start()
        else:
            self._poll_timer.stop()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._poll_all()
        self._ensure_timer()

    def hideEvent(self, event) -> None:
        self._poll_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._poll_timer.stop()
        super().closeEvent(event)


__all__ = [
    "LogSyntaxHighlighter",
    "LogTab",
    "LogViewerWindow",
    "SearchQuery",
    "bind_log_links",
]
