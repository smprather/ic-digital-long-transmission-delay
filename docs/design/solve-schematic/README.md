# Solve tab schematic: design mockups

Static mockups (matplotlib, `mockups.py`; values from the 5000 um buf_4 demo solve), made
for the spec in the GitHub issue "Solve tab: symbolic schematic of the whole simulation".

- `mockup-a-all-pi.png`: every route drawn as a pi per stage, three stages shown, legend.
- `mockup-b-overview-zoom.png`: whole-route overview plus a one-stage zoom with every R and C
  annotated. Preferred for presenting.

Regenerate: `uv run python docs/design/solve-schematic/mockups.py docs/design/solve-schematic`.
