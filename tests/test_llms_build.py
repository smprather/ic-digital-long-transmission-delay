"""Tests for the llms.txt generator behind the MkDocs hook."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "build_llms", REPO / "scripts" / "build_llms.py"
)
assert _spec is not None and _spec.loader is not None
build_llms = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_llms)


def test_build_llms_writes_index_and_full_text(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    (docs / "a").mkdir(parents=True)
    (docs / "index.md").write_text("# Home\n\nWelcome home.\n", encoding="utf-8")
    (docs / "a" / "b.md").write_text(
        "# Bee\n\nBee paragraph here.\n\n```\ncode\n```\n", encoding="utf-8"
    )
    monkeypatch.setattr(build_llms, "PAGES", ["index.md", "a/b.md"])
    site = tmp_path / "site"
    build_llms.build_llms(docs, site, "https://example.test/docs")
    index_text = (site / "llms.txt").read_text(encoding="utf-8")
    assert index_text.startswith("# open-eda-file-tools")
    assert "- [Home](https://example.test/docs/)" in index_text
    assert "- [Bee](https://example.test/docs/a/b/): Bee paragraph here." in index_text
    full_text = (site / "llms-full.txt").read_text(encoding="utf-8")
    assert "source: docs/index.md" in full_text
    assert "source: docs/a/b.md" in full_text
    assert full_text.index("Welcome home.") < full_text.index("Bee paragraph here.")


def test_pages_cover_every_public_docs_file():
    discovered = {
        path.relative_to(REPO / "docs").as_posix()
        for path in (REPO / "docs").rglob("*.md")
        if not path.relative_to(REPO / "docs").as_posix().startswith(
            build_llms.EXCLUDED_PREFIXES
        )
    }
    assert set(build_llms.PAGES) == discovered


def test_missing_page_fails_loudly(tmp_path, monkeypatch):
    docs = tmp_path / "docs"
    docs.mkdir()
    monkeypatch.setattr(build_llms, "PAGES", ["missing.md"])
    with pytest.raises(FileNotFoundError):
        build_llms.build_llms(docs, tmp_path / "site", "https://example.test/")
