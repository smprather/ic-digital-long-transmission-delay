"""Sheet and via resistances from a Magic extract tech file."""

import re
from dataclasses import dataclass
from pathlib import Path

from longhaul.errors import ConfigError


@dataclass(frozen=True)
class MagicRules:
    sheet_mohm: dict[tuple[str, str], float]
    contact_mohm: dict[tuple[str, str], float]

    def sheet(self, variant: str, magic_layer: str) -> float:
        """Sheet resistance in mOhm/sq."""
        try:
            return self.sheet_mohm[(variant, magic_layer)]
        except KeyError:
            raise ConfigError(
                f"no Magic sheet resistance for variant {variant!r}, layer {magic_layer!r}"
            ) from None

    def contact(self, variant: str, magic_via: str) -> float:
        """Contact resistance in mOhm per cut."""
        try:
            return self.contact_mohm[(variant, magic_via)]
        except KeyError:
            raise ConfigError(
                f"no Magic contact resistance for variant {variant!r}, via {magic_via!r}"
            ) from None


def _variant_set(text: str) -> list[str]:
    return [v.strip() for v in re.findall(r"\(([^)]*)\)", text)]


def _number(token: str) -> float | None:
    try:
        return float(token)
    except ValueError:
        return None


def read_magic_rules(path: Path, style: str) -> MagicRules:
    sheet: dict[tuple[str, str], float] = {}
    contact: dict[tuple[str, str], float] = {}
    all_variants: list[str] = []
    current: list[str] = []
    in_style = False
    found = False
    for raw in Path(path).read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        words = line.split()
        key = words[0]
        if key == "end":
            if in_style:
                break
            continue
        if key == "style":
            if in_style:
                break
            if len(words) >= 2 and words[1] == style:
                in_style = found = True
                all_variants = _variant_set(line)
                current = []
            continue
        if not in_style:
            continue
        if key == "variants":
            rest = line[len("variants"):].strip()
            current = all_variants if rest == "*" else _variant_set(rest)
        elif key == "resist" and len(words) >= 3 and "/" in words[1]:
            value = _number(words[2])
            if value is not None:
                layer = words[1].rsplit("/", 1)[1]
                for variant in current:
                    sheet[(variant, layer)] = value
        elif key == "contact" and len(words) >= 3:
            value = _number(words[2])
            if value is not None:
                for variant in current:
                    contact[(variant, words[1])] = value
    if not found:
        raise ConfigError(f"Magic extract style {style!r} not found in {path}")
    return MagicRules(sheet, contact)
