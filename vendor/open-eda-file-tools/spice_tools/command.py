"""Parse simulator argument vectors without invoking a shell or a simulator."""

from __future__ import annotations

from collections.abc import Sequence
import os
import re
import shlex
from dataclasses import dataclass


@dataclass(frozen=True)
class Argument:
    """One ordered argument. Positional decks have no option spelling."""

    option: str | None
    value: str | None
    role: str


@dataclass(frozen=True)
class Command:
    """Original argv and its interpretation under a simulator-specific profile."""

    simulator: str
    profile: str
    argv: tuple[str, ...]
    arguments: tuple[Argument, ...]

    @property
    def netlists(self) -> tuple[str, ...]:
        return tuple(
            arg.value
            for arg in self.arguments
            if arg.role == "netlist" and arg.value is not None
        )


class UnknownFileOption(ValueError):
    """An unclassified switch might introduce a file dependency."""

    def __init__(self, option: str, value: str) -> None:
        self.option = option
        self.value = value
        super().__init__(f"unknown file option {option!r} with possible path {value!r}")


@dataclass(frozen=True)
class _Profile:
    revision: str
    flags: frozenset[str]
    values: dict[str, str]
    attached: tuple[str, ...] = ()
    optional_values: tuple[str, ...] = ()


# Keep the spelling, case and arity local to each simulator. Revision IDs
# describe our parser tables, independent of the installed simulator binary.
_PROFILES = {
    "ngspice": _Profile(
        "ngspice-1",
        frozenset(
            """
            -a --autorun -b --batch -i --interactive -n --no-spiceinit
            -p --pipe -s --server -h --help -v --version -f --version-full
            --version-small
        """.split()
        ),
        {
            "-c": "netlist",
            "--circuitfile": "netlist",
            "-D": "define",
            "--define": "define",
            "-t": "setting",
            "--term": "setting",
            "-o": "output",
            "--output": "output",
            "-r": "output",
            "--rawfile": "output",
            "--soa-log": "output",
        },
        attached=("-c", "-D", "-t", "-o", "-r"),
    ),
    "hspice": _Profile(
        "hspice-1",
        frozenset("-hpp -merge -dpgui -help -doc -v -S -d -I -K -h -x".split()),
        {
            "-C": "netlist",
            "-CC": "netlist",
            "-html": "output",
            "-top": "setting",
            "-vamodel": "setting",
            "-i": "netlist",
            "-o": "output",
            "-n": "setting",
            "-mt": "setting",
            "-dp": "setting",
            "-dpconfig": "leaf",
            "-hdl": "verilog",
            "-hdlpath": "search",
            "-restore": "leaf",
            "-meas": "leaf",
            "-L": "leaf",
        },
    ),
    "spectre": _Profile(
        "spectre-1",
        frozenset(
            """
            -64 -32 -V -W +escchars -escchars +spp -spp +aps ++aps
            +recover -recover +mt +multithread -multithread +liclog +diagnose +logstatus -config +ms
        """.split()
        ),
        {
            "-I": "search",
            "-D": "define",
            "-U": "undefine",
            "+config": "netlist",
            "=config": "netlist",
            "+pre_config": "netlist",
            "+paramdefault": "leaf",
            "+param": "leaf",
            "+log": "output",
            "=log": "output",
            "-outname": "output",
            "-raw": "output",
            "-r": "output",
            "+sensdata": "output",
            "-format": "setting",
            "-env": "setting",
            "-maxw": "setting",
            "-maxn": "setting",
            "+lqtimeout": "setting",
            "+mtmode": "setting",
            "+preset": "setting",
            "+top": "setting",
        },
        attached=("-I", "-D", "-U"),
        optional_values=("+recover", "+mt", "+multithread", "+aps", "++aps"),
    ),
}


def _looks_like_path(value: str) -> bool:
    # Keep the check independent of cwd and filesystem availability. A file
    # may be relative to a remote job directory or may not exist yet.
    return (
        "/" in value
        or "\\" in value
        or value.startswith(("~", "$", "./", ".."))
        or value in {".", ".."}
        or bool(re.search(r"\.[a-zA-Z][a-zA-Z0-9_+-]*$", value))
    )


def _option(token: str, profile: _Profile) -> tuple[str, str | None]:
    if token in profile.values or token in profile.flags:
        return token, None
    # Spectre uses a leading "=" as an option prefix, e.g. =log.
    split = token.find("=", 1)
    if split < 0:
        name, value = token, None
    else:
        name, value = token[:split], token[split + 1 :]
    if name in profile.values or name in profile.optional_values:
        return name, value
    for prefix in profile.attached:
        if token.startswith(prefix):
            return prefix, token[len(prefix) :]
    return name, value


def _unknown_operand(
    option: str, remaining: Sequence[str], have_deck: bool
) -> str | None:
    if not remaining or remaining[0].startswith(("-", "+", "=")):
        return None
    candidate = remaining[0]
    if option.lower().endswith(("file", "path", "dir")):
        return candidate
    # A flag before the first positional deck is common. A path joined
    # with "=" is always an operand, even if it has a deck extension.
    if not have_deck and candidate.lower().removesuffix(".gz").endswith(
        (".scs", ".cir", ".sp", ".spi", ".spice", ".net", ".ckt", ".cdl")
    ):
        if len(remaining) == 1 or remaining[1].startswith(("-", "+", "=")):
            return None
    if len(remaining) == 1 and not have_deck and not _looks_like_path(candidate):
        return None
    return candidate


def parse_command(argv: Sequence[str], *, simulator: str | None = None) -> Command:
    """Parse a full argv including the executable, or options with simulator=.

    Strings use POSIX shell quoting. Unknown scalar flags survive in order.
    An unrecognized option with a path-like operand raises UnknownFileOption.
    No expansion or I/O occurs.
    """
    if isinstance(argv, str):
        argv = shlex.split(argv)
    raw = tuple(argv)
    if simulator is None:
        if not raw:
            raise ValueError("expected a simulator executable")
        simulator = os.path.basename(raw[0]).removesuffix(".exe")
        tokens = raw[1:]
    else:
        tokens = raw
    simulator = simulator.lower()
    if simulator not in _PROFILES:
        raise ValueError(f"unsupported simulator {simulator!r}")
    profile = _PROFILES[simulator]
    result: list[Argument] = []
    have_deck = False
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if token == "--":
            result.extend(Argument(None, path, "netlist") for path in tokens[i:])
            break
        if token == "-" or not token.startswith(("-", "+", "=")):
            result.append(Argument(None, token, "netlist"))
            have_deck = True
            continue
        if (
            simulator == "ngspice"
            and token.startswith("-")
            and not token.startswith("--")
        ):
            # Only split a cluster when its tail is also recognized. Preserve
            # the spelling of new multi-letter engine switches.
            prefix = []
            original = token
            while len(token) > 2 and token[:2] in profile.flags:
                prefix.append(Argument(token[:2], None, "flag"))
                token = "-" + token[2:]
            if token in profile.flags or token[:2] in profile.attached:
                result.extend(prefix)
            else:
                token = original
        name, value = _option(token, profile)
        if name in profile.values:
            if value is None:
                if (
                    i == len(tokens)
                    or tokens[i] in profile.values
                    or tokens[i] in profile.flags
                ):
                    raise ValueError(f"missing argument for {name}")
                value = tokens[i]
                i += 1
            if not value:
                raise ValueError(f"empty argument for {name}")
            role = profile.values[name]
        elif name in profile.flags:
            if (
                name == "+mt"
                and value is None
                and i < len(tokens)
                and tokens[i].isdigit()
            ):
                value = tokens[i]
                i += 1
            if name == "+recover" and value:
                role = "leaf"
            else:
                role = "setting" if value is not None else "flag"
        else:
            role = "unknown"
            if value is None:
                value = _unknown_operand(name, tokens[i : i + 2], have_deck)
                if value is not None:
                    i += 1
            if value and (
                _looks_like_path(value)
                or name.lower().endswith(("file", "path", "dir"))
            ):
                raise UnknownFileOption(name, value)
            if value is None and ("/" in name or "\\" in name):
                raise UnknownFileOption(name, token)
        if role == "netlist":
            have_deck = True
        result.append(Argument(name, value, role))
    return Command(simulator, profile.revision, raw, tuple(result))
