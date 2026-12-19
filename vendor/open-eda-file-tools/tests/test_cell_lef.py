from __future__ import annotations

import gzip
import pathlib

import pytest

from lef_tools import parse_lef


def write_lef(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


REP = """\
VERSION 5.8 ;
MACRO BUF
  ORIGIN 0 0 ;
  SIZE 5.76 BY 3.33 ;
  PIN A
    DIRECTION INPUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0.125 1.35 1.43 1.78 ;
    END
  END A
  PIN X
    DIRECTION OUTPUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 1.96 0.35 2.13 0.96 ;
      RECT 1.96 0.96 5.145 1.13 ;
    END
  END X
  PIN VGND
    DIRECTION INOUT ;
    USE GROUND ;
    PORT
      LAYER met1 ;
      RECT 0 -0.245 5.76 0.245 ;
    END
  END VGND
  PIN VPWR
    DIRECTION INOUT ;
    USE POWER ;
    PORT
      LAYER met1 ;
      RECT 0 3.085 5.76 3.575 ;
    END
  END VPWR
END BUF
END LIBRARY
"""


def test_macro_name_size_negative_origin(tmp_path):
    path = write_lef(
        tmp_path,
        "pad.lef",
        """\
VERSION 5.8 ;
MACRO PAD
  ORIGIN -0.5 -1.25 ;
  SIZE 12.5 BY 7.25 ;
END PAD
MACRO BLK
  SIZE 2.0 BY 1.0 ;
END BLK
END LIBRARY
""",
    )
    lib = parse_lef(path)

    macro = lib.macro("PAD")
    assert macro.name == "PAD"
    assert macro.width_microns == pytest.approx(12.5)
    assert macro.height_microns == pytest.approx(7.25)
    assert macro.origin_x_microns == pytest.approx(-0.5)
    assert macro.origin_y_microns == pytest.approx(-1.25)
    assert isinstance(macro.width_microns, float)
    assert isinstance(macro.height_microns, float)
    assert isinstance(macro.origin_x_microns, float)
    assert isinstance(macro.origin_y_microns, float)

    blk = lib.macro("BLK")
    assert blk.origin_x_microns == pytest.approx(0.0)
    assert blk.origin_y_microns == pytest.approx(0.0)


def test_signal_and_power_ground_pin_metadata(tmp_path):
    path = write_lef(tmp_path, "cells.lef", REP)
    lib = parse_lef(path)
    macro = lib.macro("BUF")

    assert macro.pin_names() == ["A", "X", "VGND", "VPWR"]

    expected = {
        "A": ("input", "signal"),
        "X": ("output", "signal"),
        "VGND": ("inout", "ground"),
        "VPWR": ("inout", "power"),
    }
    for name, (direction, use) in expected.items():
        pin = macro.pin(name)
        assert pin.direction == direction
        assert pin.use == use


def test_multiple_rectangles_on_one_output_pin(tmp_path):
    path = write_lef(tmp_path, "cells.lef", REP)
    lib = parse_lef(path)
    macro = lib.macro("BUF")
    pin = macro.pin("X")

    ports = pin.ports()
    assert len(ports) == 1
    rects = ports[0].rects()
    assert len(rects) == 2

    r0 = rects[0]
    assert r0.layer == "li1"
    assert r0.x0_microns == pytest.approx(1.96)
    assert r0.y0_microns == pytest.approx(0.35)
    assert r0.x1_microns == pytest.approx(2.13)
    assert r0.y1_microns == pytest.approx(0.96)

    r1 = rects[1]
    assert r1.layer == "li1"
    assert r1.x0_microns == pytest.approx(1.96)
    assert r1.y0_microns == pytest.approx(0.96)
    assert r1.x1_microns == pytest.approx(5.145)
    assert r1.y1_microns == pytest.approx(1.13)


def test_multiple_layers_within_one_port(tmp_path):
    path = write_lef(
        tmp_path,
        "layers.lef",
        """\
VERSION 5.8 ;
MACRO M
  SIZE 10 BY 10 ;
  PIN P
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0 0 1 1 ;
      LAYER met1 ;
      RECT 2 2 3 3 ;
      RECT 4 4 5 5 ;
    END
  END P
END M
END LIBRARY
""",
    )
    lib = parse_lef(path)
    macro = lib.macro("M")
    port = macro.pin("P").ports()[0]
    rects = port.rects()
    assert len(rects) == 3
    assert [r.layer for r in rects] == ["li1", "met1", "met1"]
    assert (rects[0].x0_microns, rects[0].y0_microns, rects[0].x1_microns, rects[0].y1_microns) == (
        pytest.approx(0.0),
        pytest.approx(0.0),
        pytest.approx(1.0),
        pytest.approx(1.0),
    )
    assert (rects[1].x0_microns, rects[1].y0_microns, rects[1].x1_microns, rects[1].y1_microns) == (
        pytest.approx(2.0),
        pytest.approx(2.0),
        pytest.approx(3.0),
        pytest.approx(3.0),
    )
    assert (rects[2].x0_microns, rects[2].y0_microns, rects[2].x1_microns, rects[2].y1_microns) == (
        pytest.approx(4.0),
        pytest.approx(4.0),
        pytest.approx(5.0),
        pytest.approx(5.0),
    )


def test_multiple_ports_within_one_pin(tmp_path):
    path = write_lef(
        tmp_path,
        "ports.lef",
        """\
VERSION 5.8 ;
MACRO M
  SIZE 10 BY 10 ;
  PIN P
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0 0 1 1 ;
    END
    PORT
      LAYER met1 ;
      RECT 5 5 6 6 ;
    END
  END P
END M
END LIBRARY
""",
    )
    lib = parse_lef(path)
    ports = lib.macro("M").pin("P").ports()
    assert len(ports) == 2

    r0 = ports[0].rects()
    assert len(r0) == 1
    assert r0[0].layer == "li1"
    assert r0[0].x0_microns == pytest.approx(0.0)
    assert r0[0].y0_microns == pytest.approx(0.0)
    assert r0[0].x1_microns == pytest.approx(1.0)
    assert r0[0].y1_microns == pytest.approx(1.0)

    r1 = ports[1].rects()
    assert len(r1) == 1
    assert r1[0].layer == "met1"
    assert r1[0].x0_microns == pytest.approx(5.0)
    assert r1[0].y0_microns == pytest.approx(5.0)
    assert r1[0].x1_microns == pytest.approx(6.0)
    assert r1[0].y1_microns == pytest.approx(6.0)


def test_negative_power_rail_coordinates_preserved(tmp_path):
    path = write_lef(tmp_path, "cells.lef", REP)
    lib = parse_lef(path)
    macro = lib.macro("BUF")

    vgnd = macro.pin("VGND").ports()[0].rects()[0]
    assert vgnd.layer == "met1"
    assert vgnd.y0_microns < 0
    assert vgnd.y0_microns == pytest.approx(-0.245)
    assert vgnd.x0_microns == pytest.approx(0.0)
    assert vgnd.x1_microns == pytest.approx(5.76)
    assert vgnd.y1_microns == pytest.approx(0.245)

    vpwr = macro.pin("VPWR").ports()[0].rects()[0]
    assert vpwr.y1_microns == pytest.approx(3.575)
    assert vpwr.y1_microns > macro.height_microns


def test_reversed_rectangle_coordinates_normalized(tmp_path):
    path = write_lef(
        tmp_path,
        "rev.lef",
        """\
VERSION 5.8 ;
MACRO M
  SIZE 10 BY 10 ;
  PIN P
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 3.5 4.5 1.5 0.5 ;
    END
  END P
END M
END LIBRARY
""",
    )
    lib = parse_lef(path)
    rect = lib.macro("M").pin("P").ports()[0].rects()[0]
    assert rect.x0_microns == pytest.approx(1.5)
    assert rect.y0_microns == pytest.approx(0.5)
    assert rect.x1_microns == pytest.approx(3.5)
    assert rect.y1_microns == pytest.approx(4.5)


def test_unsupported_geometry_reported_without_dropping_supported_rects(tmp_path):
    path = write_lef(
        tmp_path,
        "unsup.lef",
        """\
VERSION 5.8 ;
MACRO M
  SIZE 10 BY 10 ;
  PIN POLY
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0 0 1 1 ;
      POLYGON 0 0 1 0 1 1 0 1 ;
    END
  END POLY
  PIN PTH
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0 0 1 1 ;
      PATH 0 0 1 1 ;
    END
  END PTH
  PIN V
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0 0 1 1 ;
      VIA 1.5 2.5 M1M2_VIA ;
    END
  END V
  PIN ONLY_UNSUP
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      POLYGON 0 0 1 0 1 1 0 1 ;
    END
  END ONLY_UNSUP
  PIN NO_PORT
    DIRECTION INOUT ;
    USE SIGNAL ;
  END NO_PORT
  PIN CLEAN
    DIRECTION INOUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 7 7 8 8 ;
    END
  END CLEAN
END M
END LIBRARY
""",
    )
    lib = parse_lef(path)
    macro = lib.macro("M")

    for name in ("PTH", "V"):
        port = macro.pin(name).ports()[0]
        assert port.has_unsupported_geometry is True
        rects = port.rects()
        assert len(rects) == 1
        assert rects[0].x0_microns == pytest.approx(0.0)
        assert rects[0].y0_microns == pytest.approx(0.0)
        assert rects[0].x1_microns == pytest.approx(1.0)
        assert rects[0].y1_microns == pytest.approx(1.0)

    poly_port = macro.pin("POLY").ports()[0]
    assert poly_port.has_unsupported_geometry is False
    assert len(poly_port.rects()) == 1
    assert len(poly_port.polygons()) == 1
    assert poly_port.polygons()[0].layer == "li1"
    assert poly_port.polygons()[0].bbox == (0.0, 0.0, 1.0, 1.0)
    assert poly_port.polygons()[0].points == [
        (0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0),
    ]
    assert poly_port.layers() == ["li1"]

    only_unsup = macro.pin("ONLY_UNSUP").ports()
    assert len(only_unsup) == 1
    assert only_unsup[0].has_unsupported_geometry is False
    assert only_unsup[0].rects() == []
    assert len(only_unsup[0].polygons()) == 1

    assert macro.pin("NO_PORT").ports() == []

    clean_port = macro.pin("CLEAN").ports()[0]
    assert clean_port.has_unsupported_geometry is False
    assert len(clean_port.rects()) == 1


def test_port_polygons_mask_paren_points_and_routing_filter(tmp_path):
    path = write_lef(
        tmp_path,
        "poly.lef",
        """\
VERSION 5.8 ;
LAYER M1 TYPE ROUTING ; END M1
LAYER Via1 TYPE CUT ; END Via1
MACRO M
  SIZE 5 BY 5 ;
  PIN A
    DIRECTION INPUT ;
    USE SIGNAL ;
    PORT
      LAYER M1 ;
      POLYGON MASK 3 ( 0 0 ) ( 2 0 ) ( 1 1 ) ;
      LAYER Via1 ;
      RECT 0.5 0.5 1 1 ;
      LAYER M1 ;
      RECT 0 0 2 1 ;
    END
  END A
END M
END LIBRARY
""",
    )
    library = parse_lef(path)
    port = library.macro("M").pin("A").ports()[0]
    polygons = port.polygons()
    assert len(polygons) == 1
    assert polygons[0].layer == "M1"
    assert polygons[0].mask == 3
    assert polygons[0].bbox == (0.0, 0.0, 2.0, 1.0)
    assert polygons[0].points == [(0.0, 0.0), (2.0, 0.0), (1.0, 1.0)]
    assert port.has_unsupported_geometry is False
    # Rect layers come first, then polygon layers, each listed once.
    assert port.layers() == ["Via1", "M1"]
    routing = [
        polygon
        for polygon in polygons
        if library.layer(polygon.layer).kind == "ROUTING"
    ]
    assert [polygon.layer for polygon in routing] == ["M1"]
    assert library.layer("Via1").kind == "CUT"


def test_lef58_cutclasses_and_multi_statement_type(tmp_path):
    path = write_lef(
        tmp_path,
        "cutclass.lef",
        """\
VERSION 5.8 ;
LAYER Via1
  TYPE CUT ;
  PROPERTY LEF58_CUTCLASS "CUTCLASS SMALL WIDTH 0.04 LENGTH 0.06 ; CUTCLASS LARGE WIDTH 0.08;" ;
END Via1
LAYER BackSide
  TYPE ROUTING ;
  PROPERTY LEF58_TYPE "TYPE BACKSIDE; SPACING 1 ;" ;
END BackSide
LAYER Bump
  TYPE ROUTING ;
  PROPERTY LEF58_TYPE "TYPE BUMP;" ;
END Bump
LAYER M1 TYPE ROUTING ; END M1
END LIBRARY
""",
    )
    library = parse_lef(path, macros=[])
    via = library.layer("Via1")
    assert [(item.name, item.width_um, item.length_um) for item in via.cut_classes] == [
        ("SMALL", pytest.approx(0.04), pytest.approx(0.06)),
        ("LARGE", pytest.approx(0.08), None),
    ]
    assert library.layer("BackSide").lef58_type == "BACKSIDE"
    assert library.layer("Bump").lef58_type == "BUMP"
    assert library.layer("M1").cut_classes == []


def test_gzipped_input(tmp_path):
    gz_path = tmp_path / "cells.lef.gz"
    with gzip.open(gz_path, "wt", encoding="utf-8") as f:
        f.write(REP)
    lib = parse_lef(gz_path)
    macro = lib.macro("BUF")
    assert macro.name == "BUF"
    assert macro.width_microns == pytest.approx(5.76)
    assert macro.height_microns == pytest.approx(3.33)


def test_multiple_files_in_input_order(tmp_path):
    a = write_lef(
        tmp_path,
        "a.lef",
        """\
VERSION 5.8 ;
MACRO AAA
  SIZE 1 BY 1 ;
END AAA
END LIBRARY
""",
    )
    b = write_lef(
        tmp_path,
        "b.lef",
        """\
VERSION 5.8 ;
MACRO BBB
  SIZE 1 BY 1 ;
END BBB
END LIBRARY
""",
    )

    assert parse_lef([a, b]).macro_names() == ["AAA", "BBB"]
    assert parse_lef([b, a]).macro_names() == ["BBB", "AAA"]

    assert parse_lef(a).macro_names() == ["AAA"]
    assert parse_lef(pathlib.Path(a)).macro_names() == ["AAA"]
    assert parse_lef(str(a)).macro_names() == ["AAA"]


def test_last_duplicate_macro_wins_and_reported_once(tmp_path):
    f1 = write_lef(
        tmp_path,
        "f1.lef",
        """\
VERSION 5.8 ;
MACRO DUP
  SIZE 1 BY 1 ;
END DUP
END LIBRARY
""",
    )
    f2 = write_lef(
        tmp_path,
        "f2.lef",
        """\
VERSION 5.8 ;
MACRO DUP
  SIZE 2 BY 2 ;
END DUP
END LIBRARY
""",
    )
    f3 = write_lef(
        tmp_path,
        "f3.lef",
        """\
VERSION 5.8 ;
MACRO DUP
  SIZE 3 BY 3 ;
END DUP
END LIBRARY
""",
    )
    lib = parse_lef([f1, f2, f3])

    assert lib.macro("DUP").width_microns == pytest.approx(3.0)
    assert lib.duplicate_macro_names() == ["DUP"]
    assert lib.macro_names().count("DUP") == 1


def test_macro_filtering(tmp_path):
    path = write_lef(
        tmp_path,
        "filter.lef",
        """\
VERSION 5.8 ;
MACRO KEEP
  SIZE 1 BY 1 ;
END KEEP
MACRO SKIP
  SIZE 2 BY 2 ;
  PIN S
    DIRECTION INPUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0 0 1 1 ;
    END
  END S
END SKIP
END LIBRARY
""",
    )

    assert parse_lef(path, macros=["KEEP"]).macro_names() == ["KEEP"]
    assert parse_lef(path, macros=["NOPE"]).macro_names() == []


@pytest.mark.parametrize("selection", [None, ["CELL"]])
def test_macro_discovery_skips_technology_and_extension_payloads(tmp_path, selection):
    path = write_lef(tmp_path, "section-boundaries.lef", """\
VERSION 5.8 ;
LAYER MACRO
  TYPE ROUTING ;
  DIRECTION HORIZONTAL ;
  PITCH 1 ;
  WIDTH 0.2 ;
END MACRO
BEGINEXT "producer"
  MACRO PHANTOM
    SIZE 2 BY 2 ;
  END PHANTOM
ENDEXT
MACRO CELL
  SIZE 2 BY 3 ;
  PIN A
    PORT
      LAYER MACRO ;
      RECT 0 0 1 1 ;
    END
  END A
END CELL
END LIBRARY
""")

    library = parse_lef(path, macros=selection)
    assert library.macro_names() == ["CELL"]
    assert library.macro("CELL").pin("A").ports()[0].rects()[0].layer == "MACRO"


def test_keyerror_for_unknown_names(tmp_path):
    path = write_lef(
        tmp_path,
        "ke.lef",
        """\
VERSION 5.8 ;
MACRO BUF
  SIZE 1 BY 1 ;
  PIN A
    DIRECTION INPUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0 0 1 1 ;
    END
  END A
END BUF
END LIBRARY
""",
    )
    lib = parse_lef(path)
    macro = lib.macro("BUF")

    with pytest.raises(KeyError):
        lib.macro("NOSUCH")
    with pytest.raises(KeyError):
        macro.pin("NOSUCH")


def test_macro_without_size_defaults_to_zero(tmp_path):
    path = write_lef(
        tmp_path,
        "nosize.lef",
        """\
VERSION 5.8 ;
MACRO BUF
  ORIGIN 0 0 ;
END BUF
MACRO SIZED
  SIZE 2 BY 3 ;
END SIZED
END LIBRARY
""",
    )
    library = parse_lef(path)
    buf = library.macro("BUF")
    assert buf.has_size is False
    assert buf.width_microns == 0.0
    assert buf.height_microns == 0.0
    sized = library.macro("SIZED")
    assert sized.has_size is True
    assert (sized.width_microns, sized.height_microns) == (2.0, 3.0)


def test_error_context_rect_before_layer(tmp_path):
    path = write_lef(
        tmp_path,
        "bad2.lef",
        """\
VERSION 5.8 ;
MACRO BUF
  SIZE 1 BY 1 ;
  PIN A
    DIRECTION INPUT ;
    USE SIGNAL ;
    PORT
      RECT 0 0 1 1 ;
    END
  END A
END BUF
END LIBRARY
""",
    )
    with pytest.raises(ValueError) as excinfo:
        parse_lef(path)
    msg = str(excinfo.value)
    assert str(path) in msg
    assert "MACRO BUF PIN A: RECT appears before LAYER" in msg


def test_error_context_malformed_rect_coordinate(tmp_path):
    path = write_lef(
        tmp_path,
        "bad3.lef",
        """\
VERSION 5.8 ;
MACRO BUF
  SIZE 1 BY 1 ;
  PIN A
    DIRECTION INPUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0.1 x 1.0 2.0 ;
    END
  END A
END BUF
END LIBRARY
""",
    )
    with pytest.raises(ValueError) as excinfo:
        parse_lef(path)
    msg = str(excinfo.value)
    assert str(path) in msg
    assert "MACRO BUF PIN A: malformed RECT coordinate 'x'" in msg


# The LEF lexer only merges a leading sign into a word when a digit or "." follows,
# because DEF needs a bare "-" as its record marker. So "-inf" arrives as the token "-"
# and that is what the error echoes; it is still rejected with full context.
@pytest.mark.parametrize(("literal", "reported"), [("inf", "inf"), ("nan", "nan"), ("-inf", "-")])
def test_error_context_non_finite_rect_coordinate(tmp_path, literal, reported):
    path = write_lef(
        tmp_path,
        "nonfinite.lef",
        f"""\
VERSION 5.8 ;
MACRO BUF
  SIZE 1 BY 1 ;
  PIN A
    DIRECTION INPUT ;
    USE SIGNAL ;
    PORT
      LAYER li1 ;
      RECT 0.1 {literal} 1.0 2.0 ;
    END
  END A
END BUF
END LIBRARY
""",
    )
    with pytest.raises(ValueError) as excinfo:
        parse_lef(path)
    msg = str(excinfo.value)
    assert str(path) in msg
    assert f"MACRO BUF PIN A: malformed RECT coordinate '{reported}'" in msg


def test_empty_path_list_raises_valueerror():
    with pytest.raises(ValueError):
        parse_lef([])


def test_missing_file_raises_oserror(tmp_path):
    with pytest.raises(FileNotFoundError) as excinfo:
        parse_lef(tmp_path / "does_not_exist.lef")
    assert "does_not_exist.lef" in str(excinfo.value)


def test_port_rect_accepts_parenthesized_points(tmp_path):
    path = write_lef(
        tmp_path,
        "paren.lef",
        """\
VERSION 5.8 ;
MACRO M
  SIZE 10 BY 10 ;
  PIN A
    DIRECTION INPUT ;
    PORT
      LAYER M1 ;
      RECT ( 0.1 0.2 ) ( 1.3 1.4 ) ;
      RECT MASK 2 ( -1 -2 ) ( 3 4 ) ;
      RECT MASK 3 ITERATE ( 5 6 ) ( 7 8 ) DO 1 BY 2 STEP 2 1 ;
    END
  END A
END M
END LIBRARY
""",
    )
    port = parse_lef(path).macro("M").pin("A").ports()[0]
    rects = port.rects()
    assert [(r.x0_microns, r.y0_microns, r.x1_microns, r.y1_microns) for r in rects] == [
        (0.1, 0.2, 1.3, 1.4),
        (-1.0, -2.0, 3.0, 4.0),
    ]
    assert port.has_unsupported_geometry is True


def test_property_definitions_are_not_macros(tmp_path):
    path = tmp_path / "props.lef"
    path.write_text(
        "VERSION 5.8 ;\n"
        "PROPERTYDEFINITIONS\n"
        "  MACRO CatenaDesignType STRING ;\n"
        "  PIN Foo STRING ;\n"
        "END PROPERTYDEFINITIONS\n"
        "MACRO BUF\n"
        "  SIZE 1 BY 1 ;\n"
        "END BUF\n",
        encoding="utf-8",
    )

    library = parse_lef(path)

    assert library.macro_names() == ["BUF"]


def test_technology_layers_keep_stack_order_with_macro_filter(tmp_path):
    tech = write_lef(tmp_path, "tech.lef", """\
LAYER Metal1
  TYPE ROUTING ;
  DIRECTION HORIZONTAL ;
  WIDTH 0.2 ;
  MINWIDTH 0.1 ;
  PITCH 0.5 ;
  OFFSET 0.1 0.2 ;
  SPACING 0.4 ENDOFLINE 0.1 WITHIN 0.2 ;
  SPACING 0.3 ;
  RESISTANCE RPERSQ 0.135 ;
  THICKNESS 0.4 ;
END Metal1
LAYER Via1
  TYPE CUT ;
  PROPERTY LEF58_TYPE "TYPE PASSIVATION ;" ;
  RESISTANCE 20 ;
END Via1
END LIBRARY
""")
    cells = write_lef(tmp_path, "cells.lef", """\
LAYER Metal1 TYPE ROUTING ; WIDTH 9 ; END Metal1
LAYER Metal2 TYPE ROUTING ; DIRECTION VERTICAL ; PITCH 0.6 0.7 ; END Metal2
LAYER Vendor TYPE CustomType ; END Vendor
MACRO KEEP SIZE 1 BY 2 ; END KEEP
MACRO SKIP SIZE 2 BY 3 ; END SKIP
END LIBRARY
""")

    library = parse_lef([tech, cells], macros=["KEEP"])
    layers = library.layers()
    assert [(item.name, item.stack_index) for item in layers] == [
        ("Metal1", 0), ("Via1", 1), ("Metal2", 2), ("Vendor", 3),
    ]
    assert [item.routing_order for item in layers] == [0, None, 1, None]
    assert [item.cut_order for item in layers] == [None, 0, None, None]
    assert [item.kind for item in layers] == ["ROUTING", "CUT", "ROUTING", "CustomType"]
    assert [item.direction for item in layers] == ["HORIZONTAL", None, "VERTICAL", None]
    assert library.macro_names() == ["KEEP"]
    assert library.macro("KEEP").width_microns == 1.0

    metal = library.layer("Metal1")
    assert (metal.width_um, metal.min_width_um) == (0.2, 0.1)
    assert (metal.pitch_x_um, metal.pitch_y_um) == (0.5, 0.5)
    assert (metal.offset_x_um, metal.offset_y_um) == (0.1, 0.2)
    assert (metal.spacing_um, metal.sheet_resistance, metal.thickness_um) == (0.3, 0.135, 0.4)
    assert metal.cut_resistance is None
    assert metal.lef58_type is None

    cut = library.layer("Via1")
    assert cut.lef58_type == "PASSIVATION"
    assert cut.cut_resistance == 20.0
    assert cut.sheet_resistance is None
    assert cut.width_um is None
    assert (layers[2].pitch_x_um, layers[2].pitch_y_um) == (0.6, 0.7)
    with pytest.raises(KeyError) as exc:
        library.layer("metal1")
    assert exc.value.args == ("metal1",)


def test_fixed_and_generated_via_metadata(tmp_path):
    vias = write_lef(tmp_path, "vias.lef", """\
VIA Fixed DEFAULT
  RESISTANCE 20 ;
  LAYER Metal2 ;
  POLYGON MASK 3 -1 0 0 -1 2 1 0 2 ;
  LAYER Cut1 ;
  RECT MASK 2 .2 .1 -.2 -.1 ;
  LAYER Metal1 ;
  RECT -1 -2 1 2 ;
END Fixed
VIA Generated
  VIARULE RuleName ;
  PATTERN CutPattern ;
  CUTSIZE 2 4 ;
  LAYERS Metal1 Cut1 Metal2 ;
  CUTSPACING 2 2 ;
  ENCLOSURE 1 2 3 4 ;
  ROWCOL 2 3 ;
  ORIGIN 10 20 ;
END Generated
VIA Duplicate
  RESISTANCE 1 ;
END Duplicate
END LIBRARY
""")
    stack = write_lef(tmp_path, "stack.lef", """\
LAYER Metal1 TYPE ROUTING ; END Metal1
LAYER Cut1 TYPE CUT ; END Cut1
LAYER Metal2 TYPE ROUTING ; END Metal2
VIA Duplicate
  RESISTANCE 4 ;
END Duplicate
END LIBRARY
""")

    library = parse_lef([vias, stack], macros=[])
    fixed, generated, duplicate = library.vias()
    assert [via.name for via in (fixed, generated, duplicate)] == ["Fixed", "Generated", "Duplicate"]
    assert duplicate.resistance == 4.0
    assert duplicate.bot_routing_layer is None
    assert fixed.is_default
    assert fixed.resistance == 20.0
    assert fixed.rule is None
    assert fixed.pattern is None
    assert fixed.cut_array is None
    assert (fixed.bot_routing_layer, fixed.cut_layer, fixed.top_routing_layer) == (
        "Metal1", "Cut1", "Metal2",
    )
    assert [layer.name for layer in fixed.layers] == ["Metal2", "Cut1", "Metal1"]
    polygon = fixed.layers[0].shapes[0]
    assert polygon.mask == 3
    assert polygon.bbox == (-1.0, -1.0, 2.0, 2.0)
    assert polygon.points == [(-1.0, 0.0), (0.0, -1.0), (2.0, 1.0), (0.0, 2.0)]
    rect = fixed.layers[1].shapes[0]
    assert rect.mask == 2
    assert rect.bbox == (-0.2, -0.1, 0.2, 0.1)
    assert rect.points == []

    assert not generated.is_default
    assert generated.rule == "RuleName"
    assert generated.pattern == "CutPattern"
    assert generated.resistance is None
    assert (generated.bot_routing_layer, generated.cut_layer, generated.top_routing_layer) == (
        "Metal1", "Cut1", "Metal2",
    )
    assert [len(layer.shapes) for layer in generated.layers] == [1, 1, 1]
    array = generated.cut_array
    assert array is not None
    assert array.cut_layer == "Cut1"
    assert (array.rows, array.cols) == (2, 3)
    assert (array.cut_w, array.cut_h, array.pitch_x, array.pitch_y) == (2.0, 4.0, 4.0, 6.0)
    assert (array.first_center_x, array.first_center_y) == (6.0, 17.0)


def test_macro_only_lef_has_empty_technology(tmp_path):
    library = parse_lef(write_lef(tmp_path, "cells.lef", REP))
    assert library.layers() == []
    assert library.vias() == []


def test_parallel_run_length_spacing_table(tmp_path):
    path = write_lef(tmp_path, "spacing.lef", """\
LAYER Metal4
  TYPE ROUTING ;
  SPACINGTABLE
    PARALLELRUNLENGTH 0.00 1.00 1.0e+1
    WIDTH 0.00 0.21 0.21 0.21
    WIDTH 0.39 0.21 0.24 0.24
    WIDTH 10.0 0.21 0.24 0.60 ;
  SPACINGTABLE INFLUENCE WIDTH 0.8 WITHIN 1.0 SPACING 0.25 ;
  WIDTH 0.20 ;
END Metal4
LAYER Other
  TYPE ROUTING ;
  SPACINGTABLE TWOWIDTHS WIDTH 0 0.30 ;
  SPACING 0.30 ;
END Other
LAYER NoSpacing TYPE ROUTING ; END NoSpacing
END LIBRARY
""")
    library = parse_lef(path, macros=[])
    metal = library.layer("Metal4")
    table = metal.spacing_table
    assert table is not None
    assert table.parallel_run_lengths_um == [0.0, 1.0, 10.0]
    assert table.widths_um == [0.0, 0.39, 10.0]
    assert table.spacings_um == [
        [0.21, 0.21, 0.21],
        [0.21, 0.24, 0.24],
        [0.21, 0.24, 0.60],
    ]
    assert metal.width_um == 0.20
    assert metal.spacing_um is None
    assert metal.min_spacing(0.38, 20.0) == 0.21
    assert metal.min_spacing(0.39, 0.99) == 0.21
    assert metal.min_spacing(width_um=0.39, parallel_run_um=1.0) == 0.24
    assert metal.min_spacing(10.0, 9.99) == 0.24
    assert metal.min_spacing(10.0, 10.0) == 0.60
    assert metal.min_spacing(12.0, 20.0) == 0.60
    assert metal.unsupported_spacing_tables == ["INFLUENCE"]

    other = library.layer("Other")
    assert other.spacing_table is None
    assert other.unsupported_spacing_tables == ["TWOWIDTHS"]
    assert other.min_spacing(0.4, 2.0) == 0.30
    no_spacing = library.layer("NoSpacing")
    assert no_spacing.unsupported_spacing_tables == []
    assert no_spacing.min_spacing(0.4, 2.0) is None


def test_minimum_cut_rules_and_width_lookup(tmp_path):
    path = write_lef(tmp_path, "minimum_cut.lef", """\
LAYER Metal4
  TYPE ROUTING ;
  MINIMUMCUT 4 WIDTH 2.0 WITHIN 0.8 FROMBELOW ;
  MINIMUMCUT 2 WIDTH 1.4 ;
  MINIMUMCUT 5 WIDTH 0.5 FROMABOVE LENGTH 10.0 WITHIN 1.0 ;
  MINIMUMCUT 3 WIDTH 2.5 FROMABOVE ;
END Metal4
END LIBRARY
""")
    layer = parse_lef(path).layer("Metal4")
    below, direct, length, above = layer.minimum_cut_rules
    assert (below.num_cuts, below.width_um, below.within_um, below.direction) == (
        4, 2.0, 0.8, "FROMBELOW",
    )
    assert (direct.num_cuts, direct.width_um, direct.direction, direct.within_um) == (
        2, 1.4, None, None,
    )
    assert (length.direction, length.length_um, length.length_within_um) == (
        "FROMABOVE", 10.0, 1.0,
    )
    assert (above.direction, above.length_um, above.length_within_um) == (
        "FROMABOVE", None, None,
    )
    assert layer.min_cuts(1.0) == 1
    assert layer.min_cuts(width_um=1.4) == 1
    assert layer.min_cuts(1.41) == 2
    assert layer.min_cuts(3.0) == 4


@pytest.mark.parametrize(("rule", "error"), [
    ("SPACINGTABLE PARALLELRUNLENGTH 0 1 WIDTH 0 0.2 ;", "expected 2 spacings"),
    ("SPACINGTABLE PARALLELRUNLENGTH 1 0 WIDTH 0 0.2 0.3 ;", "run lengths"),
    ("SPACINGTABLE PARALLELRUNLENGTH 0 WIDTH 1 0.2 WIDTH 0 0.3 ;", "widths"),
    ("SPACINGTABLE PARALLELRUNLENGTH 0 ;", "expected a WIDTH row"),
    ("MINIMUMCUT 0 WIDTH 1 ;", "invalid cut count"),
    ("MINIMUMCUT 2 WIDTH 1 LENGTH 3 ;", "expected WITHIN"),
])
def test_malformed_routing_rule_names_the_layer(tmp_path, rule, error):
    path = write_lef(tmp_path, "malformed.lef", f"LAYER Metal4 TYPE ROUTING ; {rule} END Metal4")
    with pytest.raises(ValueError, match=rf"malformed\.lef: LAYER Metal4 .*{error}"):
        parse_lef(path)



def test_digests_cover_each_path_and_ignore_macro_selection(tmp_path):
    tech = tmp_path / "tech.lef"
    cells = tmp_path / "cells.lef.gz"
    tech.write_bytes(b'VERSION 5.8 ;\nEND LIBRARY\n')
    cells.write_bytes(bytes.fromhex(
        "1f8b08000000000002ff0b730d0af6f4f75330d5b350b0e672f57351f0f1740a720c8ae4020070b042421a000000"
    ))
    expected = {
        tech: "blake3:56d086b66161a80a79f59dca034eb0c6d766add609be9c71abdd949dd4c99ce9",
        cells: "blake3:8ae17e93230de2e761f00f16202f7224d760422d455edac345fc38087f3ab118",
    }
    assert parse_lef([tech, cells]).digests == expected
    assert parse_lef([str(tech), str(cells)], macros=[]).digests == expected
