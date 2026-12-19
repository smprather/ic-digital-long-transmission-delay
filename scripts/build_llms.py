"""Generate ``llms.txt`` and ``llms-full.txt`` for the docs site.

The Markdown files under ``docs/`` stay canonical for agents
working in the repo. This script additionally publishes an
index (``llms.txt``) and one concatenated text file
(``llms-full.txt``) beside the built HTML site, following the
llmstxt convention, so agents without repo access can consume
the same words. It runs as an MkDocs ``on_post_build`` hook and
also standalone: ``python scripts/build_llms.py``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

SITE_URL_DEFAULT = "https://smprather.github.io/open-eda-file-tools/"
SUMMARY = (
    "Rust-backed parsers and CLI tools for Liberty, LEF, DEF, SDC, "
    "SPEF/DSPF, SPICE, and nutmeg waveform files."
)

# Internal notes live outside the public site and the llms files.
EXCLUDED_PREFIXES = ("superpowers/", "pex/local/")

# Public pages in site order. Keep in sync with the nav in
# mkdocs.yml; tests/test_llms_build.py guards against drift.
PAGES = [
    "index.md",
    "ai-api.md",
    "cli.md",
    "installation.md",
    "liberty.md",
    "lef.md",
    "def.md",
    "def-performance.md",
    "pg-grid-cell-lef-api.md",
    "sdc.md",
    "pex.md",
    "pex/README.md",
    "pex/opentimer-parser-spef/README.md",
    "waveform.md",
    "waveform/README.md",
    "spice.md",
    "spice/README.md",
    "timing-data.md",
    "otd.md",
    "otd-overview.md",
    "otd-tools.md",
    "tools.md",
    "test-collateral.md",
]


def _title(text: str, rel: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return Path(rel).stem


def _description(text: str) -> str:
    paragraph: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("```"):
            if paragraph:
                break
            continue
        if not stripped:
            if paragraph:
                break
            continue
        paragraph.append(stripped)
    if not paragraph:
        return ""
    return " ".join(paragraph)[:200]


def _url(site_url: str, rel: str) -> str:
    base = site_url.rstrip("/")
    if rel == "index.md":
        return base + "/"
    return base + "/" + rel.removesuffix(".md") + "/"


def build_llms(docs_dir: Path, site_dir: Path, site_url: str) -> None:
    links: list[str] = []
    full_parts: list[str] = [
        "# open-eda-file-tools - full documentation text",
        "",
        f"> {SUMMARY}",
        "",
        "Generated from the Markdown sources in docs/. "
        "Start at llms.txt for the index.",
    ]
    for rel in PAGES:
        text = (docs_dir / rel).read_text(encoding="utf-8")
        description = _description(text)
        suffix = f": {description}" if description else ""
        links.append(f"- [{_title(text, rel)}]({_url(site_url, rel)}){suffix}")
        full_parts.append(f"\n---\nsource: docs/{rel}\n")
        full_parts.append(text.rstrip())
    site_dir.mkdir(parents=True, exist_ok=True)
    index_text = "\n".join(
        [
            "# open-eda-file-tools",
            "",
            f"> {SUMMARY}",
            "",
            "## Docs",
            "",
            *links,
            "",
        ]
    )
    (site_dir / "llms.txt").write_text(index_text, encoding="utf-8")
    (site_dir / "llms-full.txt").write_text(
        "\n".join(full_parts) + "\n", encoding="utf-8"
    )


def on_post_build(config) -> None:
    build_llms(
        Path(getattr(config, "docs_dir", "docs")),
        Path(getattr(config, "site_dir", "site")),
        getattr(config, "site_url", None) or SITE_URL_DEFAULT,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs-dir", default="docs")
    parser.add_argument("--site-dir", default="site")
    parser.add_argument("--site-url", default=SITE_URL_DEFAULT)
    args = parser.parse_args(argv)
    build_llms(Path(args.docs_dir), Path(args.site_dir), args.site_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
