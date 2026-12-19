"""The README screenshots match the manifest scripts/readme_shots.py writes.

The manifest records the longhaul version and commit each set was taken
from; a PNG replaced by hand (or a manifest left behind by a partial
retake) fails here instead of silently claiming the wrong provenance.
"""

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
IMAGES = ROOT / "docs/images"


def _manifest() -> dict:
    return json.loads((IMAGES / "screenshots.json").read_text())


def test_every_readme_png_is_in_the_manifest_with_its_hash():
    referenced = set(re.findall(r"docs/images/([\w.-]+\.png)", (ROOT / "README.md").read_text()))
    images = _manifest()["images"]
    assert referenced, "the README shows no screenshots?"
    assert referenced <= set(images), f"not in screenshots.json: {referenced - set(images)}"
    for name, meta in images.items():
        digest = hashlib.sha256((IMAGES / name).read_bytes()).hexdigest()
        assert digest == meta["sha256"], (
            f"{name} changed since scripts/readme_shots.py wrote the manifest; retake the set")


def test_every_png_in_docs_images_is_listed():
    on_disk = {path.name for path in IMAGES.glob("*.png")}
    assert on_disk == set(_manifest()["images"])


def test_manifest_names_its_provenance():
    doc = _manifest()
    assert re.fullmatch(r"\d{4}\.\d+\.\d+", doc["longhaul_version"])
    assert re.fullmatch(r"[0-9a-f]{7,40}", doc["commit"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", doc["taken"])
