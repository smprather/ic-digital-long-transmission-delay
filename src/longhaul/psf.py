"""Read and write PSF ASCII transient waveforms.

The grammar `read_psf_ascii` accepts is the one public PSF ASCII parsers
accept: HEADER, TYPE, SWEEP, TRACE and VALUE sections in order, grouped
traces, optional PROP blocks, and plain or typed trace entries. It has not
yet been confirmed against the output of a real Spectre installation; see
`docs/spectre-bringup.md` for the first-run checklist. Trace names match
case-insensitively (Spectre lower-cases them), and the sweep becomes `time`.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from longhaul.errors import SimulationFailed
from longhaul.measure import Signal


@dataclass(frozen=True)
class Waveforms:
    """One transient result: the sweep (`time`) and every trace by lower name."""

    time: tuple[float, ...]
    traces: dict[str, tuple[float, ...]]

    def signal(self, wanted: Signal) -> tuple[float, ...]:
        """A signal's samples.

        Plain trace names are tried first (node for `v`, `<name>:p` for `i`),
        then the written probed names (`v(<node>)`, `i(<name>)`), because
        Spectre may name a `.probe` trace either way. Compared in lower case.
        """
        if wanted.kind == "v":
            keys = (wanted.name.lower(), f"v({wanted.name})".lower())
        else:
            keys = (f"{wanted.name.lower()}:p", f"i({wanted.name})".lower())
        for key in keys:
            if key in self.traces:
                return self.traces[key]
        shown = f"v({wanted.name})" if wanted.kind == "v" else f"i({wanted.name.lower()})"
        raise SimulationFailed(f"waveform has no trace for signal {shown}")


# Tokens are (kind, value): "str" (unescaped string), "num" (float), "word"
# (bare keyword) or one of "(", ")", "*".
_Token = tuple[str, str | float]


def _tokenize(text: str, path: Path) -> list[_Token]:
    tokens: list[_Token] = []
    i = 0
    while i < len(text):
        char = text[i]
        if char.isspace():
            i += 1
        elif char == '"':
            i += 1
            chars: list[str] = []
            while i < len(text) and text[i] != '"':
                if text[i] == "\\" and i + 1 < len(text):
                    i += 1
                chars.append(text[i])
                i += 1
            if i >= len(text):
                raise SimulationFailed(f"{path}: unterminated string in PSF file")
            i += 1
            tokens.append(("str", "".join(chars)))
        elif char in "()*":
            tokens.append((char, char))
            i += 1
        else:
            start = i
            while i < len(text) and not text[i].isspace() and text[i] not in '"()*':
                i += 1
            raw = text[start:i]
            try:
                tokens.append(("num", float(raw)))
            except ValueError:
                tokens.append(("word", raw))
    return tokens


class _Cursor:
    def __init__(self, tokens: list[_Token], path: Path) -> None:
        self._tokens = tokens
        self._path = path
        self._at = 0

    def peek(self) -> _Token | None:
        return self._tokens[self._at] if self._at < len(self._tokens) else None

    def next(self) -> _Token:
        token = self.peek()
        if token is None:
            raise SimulationFailed(f"{self._path}: unexpected end of PSF file")
        self._at += 1
        return token

    def at_string(self) -> bool:
        token = self.peek()
        return token is not None and token[0] == "str"

    def at_word(self, word: str) -> bool:
        token = self.peek()
        return token is not None and token[0] == "word" and str(token[1]).upper() == word

    def fail(self, what: str) -> SimulationFailed:
        return SimulationFailed(f"{self._path}: {what}")

    def expect_word(self, word: str) -> None:
        if not self.at_word(word):
            raise self.fail(f"missing or out-of-order section {word}")
        self.next()

    def expect_string(self, what: str) -> str:
        token = self.next()
        if token[0] != "str":
            raise self.fail(f"expected {what}, got {token[1]!r}")
        return str(token[1])

    def expect_number(self, what: str) -> float:
        token = self.next()
        if token[0] != "num":
            raise self.fail(f"expected a number for {what}, got {token[1]!r}")
        return float(token[1])

    def skip_block(self) -> None:
        """Consume one `( ... )` block, balancing parentheses."""
        if self.next()[0] != "(":
            raise self.fail("expected ( to open a block")
        depth = 1
        while depth:
            token = self.next()
            if token[0] == "(":
                depth += 1
            elif token[0] == ")":
                depth -= 1

    def skip_prop(self) -> None:
        if self.at_word("PROP"):
            self.next()
            self.skip_block()


def _skip_type(cursor: _Cursor) -> None:
    """Skip one TYPE entry body: kind keywords and any PROP/STRUCT/ARRAY block."""
    while True:
        token = cursor.peek()
        if token is None or token[0] == "str" or cursor.at_word("SWEEP"):
            return
        if token[0] == "word" and str(token[1]).upper() in ("PROP", "STRUCT", "ARRAY"):
            cursor.next()
            cursor.skip_block()
        elif token[0] in ("word", "*"):  # a kind keyword, or `*` as in `STRING *`
            cursor.next()
        else:
            raise cursor.fail(f"unexpected token {token[1]!r} in TYPE section")


def read_psf_ascii(path: Path) -> Waveforms:
    """Parse a PSF ASCII transient file. Any structural flaw names the file."""
    path = Path(path)
    cursor = _Cursor(_tokenize(path.read_text(errors="replace"), path), path)

    cursor.expect_word("HEADER")
    while not cursor.at_word("TYPE"):
        if cursor.peek() is None:
            raise cursor.fail("missing or out-of-order section TYPE")
        cursor.expect_string("a HEADER name")
        cursor.next()  # its value: a string, number or word
        cursor.skip_prop()

    cursor.expect_word("TYPE")
    while not cursor.at_word("SWEEP"):
        if cursor.peek() is None:
            raise cursor.fail("missing or out-of-order section SWEEP")
        cursor.expect_string("a TYPE name")
        _skip_type(cursor)

    cursor.expect_word("SWEEP")
    sweep = cursor.expect_string("the sweep name")
    if sweep.lower() != "time":
        raise cursor.fail(f"sweep {sweep!r} is not time")
    if cursor.at_string():
        cursor.next()  # the sweep's type string
    cursor.skip_prop()

    cursor.expect_word("TRACE")
    # Each entry is ("trace", key) or ("group", key, [member keys]).
    entries: list[tuple[str, str, list[str]]] = []
    seen: set[str] = set()

    def trace_spec() -> str:
        name = cursor.expect_string("a trace name")
        if cursor.at_string():
            cursor.next()  # its type string
        cursor.skip_prop()
        return name

    while not cursor.at_word("VALUE"):
        if cursor.peek() is None:
            raise cursor.fail("missing or out-of-order section VALUE")
        name = cursor.expect_string("a TRACE name")
        if cursor.at_word("GROUP"):
            cursor.next()
            count = cursor.expect_number(f"the size of group {name}")
            if count != int(count) or count < 0:
                raise cursor.fail(f"group {name} has a bad size {count}")
            members = [trace_spec() for _ in range(int(count))]
            keys = [member.lower() for member in members]
            entries.append(("group", name.lower(), keys))
            seen.update(keys)
        else:
            if cursor.at_string():
                cursor.next()
            cursor.skip_prop()
            entries.append(("trace", name.lower(), [name.lower()]))
            seen.add(name.lower())
    if len(seen) != sum(len(keys) for _, _, keys in entries):
        raise cursor.fail("a trace name is defined more than once")

    cursor.expect_word("VALUE")
    times: list[float] = []
    traces: dict[str, list[float]] = {key: [] for key in seen}

    def finite(value: float, what: str) -> float:
        if not math.isfinite(value):
            raise cursor.fail(f"{what} is not a finite number ({value!r})")
        return value
    while not cursor.at_word("END"):
        if cursor.peek() is None:
            raise cursor.fail("missing or out-of-order section END")
        point = cursor.expect_string("a VALUE point name")
        if point.lower() != sweep.lower():
            raise cursor.fail(f"VALUE point {point!r} does not give every trace")
        at = finite(cursor.expect_number("the sweep value"), "the sweep value")
        if times and at < times[-1]:
            raise cursor.fail(f"the time axis goes backwards ({at!r} after {times[-1]!r})")
        times.append(at)
        cursor.skip_prop()  # any value, the sweep's included, may carry one
        for kind, key, members in entries:
            entry = cursor.expect_string(f"the value of {key}")
            if entry.lower() != key:
                raise cursor.fail(f"VALUE point does not give {key} (found {entry})")
            if kind == "trace":
                if cursor.at_string():
                    cursor.next()  # a typed entry's type string
                traces[key].append(finite(cursor.expect_number(key), key))
            else:
                if cursor.next()[0] != "(":
                    raise cursor.fail(f"group {key} entry does not open with (")
                values: list[float] = []
                while True:
                    token = cursor.next()
                    if token[0] == ")":
                        break
                    if token[0] != "num":
                        raise cursor.fail(f"non-numeric value {token[1]!r} in group {key}")
                    values.append(finite(float(token[1]), f"a value in group {key}"))
                if len(values) != len(members):
                    raise cursor.fail(
                        f"group {key} gives {len(values)} values for "
                        f"{len(members)} traces")
                for member, value in zip(members, values):
                    traces[member].append(value)
            cursor.skip_prop()
    cursor.expect_word("END")
    if cursor.peek() is not None:
        raise cursor.fail("trailing content after the END section")
    return Waveforms(tuple(times), {key: tuple(vals) for key, vals in traces.items()})


def write_psf_ascii(path: Path, time: Sequence[float],
                    traces: Mapping[str, Sequence[float]]) -> None:
    """Write plain (ungrouped) PSF ASCII at %.12g, for the fake Spectre in tests."""
    names = list(traces)
    for name in names:
        if len(traces[name]) != len(time):
            raise ValueError(f"trace {name} has {len(traces[name])} values for "
                             f"{len(time)} time points")

    def quoted(text: str) -> str:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def number(value: float) -> str:
        return f"{value:.12g}"

    lines = ["HEADER", '"PSFversion" "1.00"', '"simulator" "spectre"',
             "TYPE", '"V" FLOAT DOUBLE', '"I" FLOAT DOUBLE',
             "SWEEP", '"time" "sweep"', "TRACE"]
    for name in names:
        lines.append(f"{quoted(name)} \"{'I' if name.endswith(':p') else 'V'}\"")
    lines.append("VALUE")
    for i, at in enumerate(time):
        lines.append(f'"time" {number(at)}')
        for name in names:
            lines.append(f"{quoted(name)} {number(traces[name][i])}")
    lines.append("END")
    Path(path).write_text("\n".join(lines) + "\n")
