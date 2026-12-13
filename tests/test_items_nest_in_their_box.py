"""A report item drawn on a box is a CHILD of that box.

Oracle overlaps a field and the rectangle/frame under it on one canvas.
SSRS lays out overlapping siblings separately, so a field emitted as the
rectangle's SIBLING is pushed below the box (HTML / Report Builder) or
down with it when the box grows. The generator re-parents such items into
the rectangle's <ReportItems>, with coordinates relative to the box.
"""
from __future__ import annotations

from pathlib import Path
import xml.etree.ElementTree as ET

from converter import convert
from converter.generators.rdl import _nest_items_into_enclosing_rectangles

NS = "{http://schemas.microsoft.com/sqlserver/reporting/2008/01/reportdefinition}"
ROOT = Path(__file__).resolve().parents[1]


def _item(tag, name, left, top, w, h, extra=""):
    return (f'<{tag} Name="{name}"><Top>{top}in</Top><Left>{left}in</Left>'
            f'<Height>{h}in</Height><Width>{w}in</Width>{extra}</{tag}>')


def _body(items):
    xml = (f'<Report xmlns="{NS[1:-1]}"><Body><ReportItems>{items}'
           '</ReportItems></Body></Report>')
    return ET.fromstring(xml)


def _parent_name(root, name):
    parents = {c: p for p in root.iter() for c in p}
    el = next(e for e in root.iter() if e.get("Name") == name)
    owner = parents[parents[el]]
    return owner.get("Name") or owner.tag.split("}")[1]


def _f(el, tag):
    return float(el.findtext(f"{NS}{tag}").replace("in", ""))


def test_field_on_a_box_moves_inside_with_relative_geometry():
    root = _body(_item("Rectangle", "Box", 1, 2, 4, 1)
                 + _item("Textbox", "Tb", 1.5, 2.25, 1, 0.2))
    _nest_items_into_enclosing_rectangles(root)
    assert _parent_name(root, "Tb") == "Box"
    tb = next(e for e in root.iter() if e.get("Name") == "Tb")
    assert abs(_f(tb, "Left") - 0.5) < 1e-6 and abs(_f(tb, "Top") - 0.25) < 1e-6


def test_smallest_enclosing_box_wins_and_boxes_nest():
    root = _body(_item("Rectangle", "Outer", 0, 0, 8, 4)
                 + _item("Rectangle", "Inner", 1, 1, 3, 1)
                 + _item("Textbox", "Tb", 1.2, 1.2, 1, 0.2))
    _nest_items_into_enclosing_rectangles(root)
    assert _parent_name(root, "Inner") == "Outer"
    assert _parent_name(root, "Tb") == "Inner"


def test_item_only_partly_on_a_box_stays_a_sibling():
    root = _body(_item("Rectangle", "Box", 1, 2, 2, 1)
                 + _item("Textbox", "Tb", 2.5, 2.2, 2, 0.2))
    _nest_items_into_enclosing_rectangles(root)
    assert _parent_name(root, "Tb") == "Body"


def test_hidden_box_does_not_adopt_a_visible_item():
    vis = "<Visibility><Hidden>=True</Hidden></Visibility>"
    root = _body(_item("Rectangle", "Box", 1, 2, 4, 1, vis)
                 + _item("Textbox", "Tb", 1.5, 2.25, 1, 0.2))
    _nest_items_into_enclosing_rectangles(root)
    assert _parent_name(root, "Tb") == "Body"


def test_converted_report_has_no_item_overlapping_a_sibling_box():
    rdl = convert((ROOT / "prueba_PRR0402G.xml").read_bytes())["rdl_xml"]
    root = ET.fromstring(rdl)
    for ri in root.iter(f"{NS}ReportItems"):
        kids = [k for k in ri if k.find(f"{NS}Top") is not None]
        rects = [k for k in kids if k.tag == f"{NS}Rectangle"
                 and k.find(f"{NS}Visibility") is None]
        for r in rects:
            rx, ry = _f(r, "Left"), _f(r, "Top")
            rw, rh = _f(r, "Width"), _f(r, "Height")
            for k in kids:
                if k is r or k.tag != f"{NS}Textbox":
                    continue
                kx, ky = _f(k, "Left"), _f(k, "Top")
                inside = (kx >= rx and ky >= ry
                          and kx + _f(k, "Width") <= rx + rw
                          and ky + _f(k, "Height") <= ry + rh)
                assert not inside, (
                    f"{k.get('Name')} lies on box {r.get('Name')} but is "
                    "emitted as its sibling")
