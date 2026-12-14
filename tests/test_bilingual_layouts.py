"""Bilingual (Arabic + English) reports: direction is decided per object.

* a static caption reads in the direction of its own first strong letter;
* a data value decides at run time (Code.O2S_TextDir(Me.Value, default));
* Oracle's logical justify start/end resolve per object;
* a caption laid out on the wrong side of its value for its reading
  direction (Arabic caption LEFT of its field, English caption RIGHT of it)
  is swapped with the field inside the pair's own span.
All names are invented; the rules are structural.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import xml.etree.ElementTree as ET

from lxml import etree

from converter import bidi, convert
from converter.parsers.oracle_xml import parse_oracle_xml

ROOT = Path(__file__).resolve().parents[1]
NS = "{http://schemas.microsoft.com/sqlserver/reporting/2008/01/reportdefinition}"


def _text(name, x, y, w, s, justify=None):
    js = f'<textSettings justify="{justify}"/>' if justify else ""
    return (f'<text name="{name}">{js}<geometryInfo x="{x}" y="{y}" '
            f'width="{w}" height="0.2"/><textSegment><font face="Arial" '
            f'size="9"/><string><![CDATA[{s}]]></string></textSegment></text>')


def _field(name, src, x, y, w, justify=None):
    js = f'<textSettings justify="{justify}"/>' if justify else ""
    return (f'<field name="{name}" source="{src}">{js}<geometryInfo x="{x}" '
            f'y="{y}" width="{w}" height="0.2"/></field>')


def _report(objs, cols=("A", "B", "C", "D"), body=()):
    items = "".join(f'<dataItem name="{c}" datatype="vchar2"/>' for c in cols)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<report name="BIDI_T" DTDVersion="9.0.2.0.10"><data>'
        '<dataSource name="Q_1"><select><![CDATA[select '
        + ", ".join(c.lower() for c in cols) + ' from t]]></select>'
        f'<group name="G_1">{items}</group></dataSource></data><layout>'
        '<section name="main" width="8.5" height="11"><body>'
        + _text("B_TITLE", 2, 0.1, 4, "Customer Statement / كشف حساب")
        + "".join(body)
        + '<repeatingFrame name="R_1" source="G_1" printDirection="down">'
        '<geometryInfo x="0" y="0.5" width="8" height="1"/>'
        + "".join(objs)
        + '</repeatingFrame></body></section></layout></report>')


def _geom(xml):
    rep = parse_oracle_xml(xml.encode("utf-8"))
    bidi.prepare(rep)
    out = {}
    for node in bidi._walk(rep):
        for f in node.fields:
            out[f.name] = f
    return rep, out


# ---------------------------------------------------------------------------
def test_strong_direction_skips_tokens_and_neutrals():
    assert bidi.strong_dir("الاسم:") == "rtl"
    assert bidi.strong_dir("Name:") == "ltr"
    assert bidi.strong_dir("12/05 - ") is None
    assert bidi.strong_dir("&P_NAME الاسم") == "rtl"


def test_arabic_caption_left_of_its_field_is_swapped():
    _r, g = _geom(_report([_text("B_N", 0.5, 0.6, 1.0, "الاسم:"),
                           _field("F_N", "A", 1.6, 0.6, 2.0)]))
    cap, val = g["B_N"], g["F_N"]
    assert cap.x > val.x
    # the pair keeps its footprint and its gap
    assert val.x == pytest.approx(0.5)
    assert cap.x + cap.width == pytest.approx(3.6)
    assert cap.x - (val.x + val.width) == pytest.approx(0.1)


def test_english_caption_right_of_its_field_is_swapped():
    _r, g = _geom(_report([_field("F_N", "A", 0.5, 0.6, 2.0),
                           _text("B_N", 2.6, 0.6, 1.0, "Name:")]))
    assert g["B_N"].x < g["F_N"].x


def test_correctly_ordered_pairs_are_untouched():
    _r, g = _geom(_report([_text("B_E", 0.2, 0.6, 1.0, "Name:"),
                           _field("F_E", "A", 1.3, 0.6, 2.0),
                           _field("F_A", "B", 4.0, 0.6, 2.0),
                           _text("B_A", 6.1, 0.6, 1.0, "الاسم:")]))
    assert (g["B_E"].x, g["F_E"].x, g["F_A"].x, g["B_A"].x) == (0.2, 1.3, 4.0, 6.1)


def test_alternating_row_of_rtl_captions_swaps_every_pair():
    objs = [_text("B_1", 0.0, 0.6, 1.0, "المحطة:"), _field("F_1", "A", 1.1, 0.6, 1.5),
            _text("B_2", 2.8, 0.6, 1.0, "التاريخ:"), _field("F_2", "B", 3.9, 0.6, 1.5)]
    rep, g = _geom(_report(objs))
    assert g["B_1"].x > g["F_1"].x and g["B_2"].x > g["F_2"].x
    # pairs stay in their own columns
    assert g["F_1"].x == pytest.approx(0.0) and g["F_2"].x == pytest.approx(2.8)
    assert any("swapped 2 caption/field" in w for w in rep.warnings)


def test_bilingual_double_caption_is_correct_and_reversed_one_is_mirrored():
    ok = [_text("B_E", 0.2, 0.6, 1.0, "Name:"), _field("F", "A", 1.3, 0.6, 2.0),
          _text("B_A", 3.4, 0.6, 1.0, "الاسم:")]
    _r, g = _geom(_report(ok))
    assert (g["B_E"].x, g["F"].x, g["B_A"].x) == (0.2, 1.3, 3.4)
    bad = [_text("B_A", 0.2, 0.6, 1.0, "الاسم:"), _field("F", "A", 1.3, 0.6, 2.0),
           _text("B_E", 3.4, 0.6, 1.0, "Name:")]
    _r, g = _geom(_report(bad))
    assert g["B_E"].x < g["F"].x < g["B_A"].x


def test_a_caption_far_away_or_blocked_is_not_paired():
    far = [_text("B", 0.2, 0.6, 1.0, "الاسم:"), _field("F", "A", 4.5, 0.6, 2.0)]
    _r, g = _geom(_report(far))
    assert g["B"].x == 0.2
    blocked = [_text("B", 0.2, 0.6, 1.0, "الاسم:"),
               _text("X", 1.3, 0.6, 0.6, "#"),
               _field("F", "A", 2.0, 0.6, 2.0)]
    _r, g = _geom(_report(blocked))
    assert g["B"].x == 0.2


def test_english_only_report_is_left_alone():
    objs = [_field("F", "A", 0.5, 0.6, 2.0), _text("B", 2.6, 0.6, 1.0, "Name:")]
    xml = _report(objs).replace("Customer Statement / كشف حساب", "Statement")
    _r, g = _geom(xml)
    assert g["B"].x == 2.6                       # no RTL content -> no pass
    assert "<Direction>" not in convert(xml.encode())["rdl_xml"]


def test_logical_justify_resolves_per_object():
    objs = [_text("B_E", 0.2, 0.6, 1.0, "Name:", "start"),
            _field("F_E", "A", 1.3, 0.6, 2.0, "start"),
            _field("F_A", "B", 4.0, 0.6, 2.0, "start"),
            _text("B_A", 6.1, 0.6, 1.0, "الاسم:", "start")]
    _r, g = _geom(_report(objs))
    assert g["B_E"].align == "left" and g["F_E"].align == "left"
    assert g["B_A"].align == "right" and g["F_A"].align == "right"


# ---------------------------------------------------------------------------
# RDL
# ---------------------------------------------------------------------------
def _textboxes(rdl):
    root = etree.fromstring(rdl.encode("utf-8"))
    out = {}
    for tb in root.iter(f"{NS}Textbox"):
        vals = [v.text or "" for v in tb.iter(f"{NS}Value")]
        out[" ".join(vals)] = tb
    return root, out


def _rdl_with(values, rtl_default=False):
    from converter.generators import rdl as g
    root = ET.Element(g._q("Report"))
    items = ET.SubElement(root, g._q("ReportItems"))
    for i, vs in enumerate(values):
        tb = ET.SubElement(items, g._q("Textbox"), Name=f"T{i}")
        runs = ET.SubElement(ET.SubElement(ET.SubElement(
            tb, g._q("Paragraphs")), g._q("Paragraph")), g._q("TextRuns"))
        for v in vs:
            ET.SubElement(ET.SubElement(runs, g._q("TextRun")),
                          g._q("Value")).text = v
    saved = g._RTL_ACTIVE[0]
    g._RTL_ACTIVE[0] = rtl_default
    try:
        g._apply_field_directions(root)
    finally:
        g._RTL_ACTIVE[0] = saved
    dirs = [tb.findtext(f"{g._q('Style')}/{g._q('Direction')}")
            for tb in root.iter(g._q("Textbox"))]
    return dirs, root.findtext(g._q("Code")) or ""


def test_rdl_direction_is_per_textbox_in_an_ltr_default_report():
    dirs, code = _rdl_with([["Name:"], ["الاسم:"], ["=Fields!NAME.Value"],
                            ['="الرصيد: " & Fields!BAL.Value'],
                            ['="Balance: " & Fields!BAL.Value'],
                            ["12/05"]])
    assert dirs == [None, "RTL", '=Code.O2S_TextDir(Me.Value, "LTR")',
                    "RTL", None, None]
    assert "Public Function O2S_TextDir(" in code


def test_rdl_direction_in_an_rtl_default_report():
    dirs, _ = _rdl_with([["Name:"], ["الاسم:"], ["=Fields!NAME.Value"],
                         ["12/05"], ['=Format(Fields!D.Value, "dd/MM/yyyy")']],
                        rtl_default=True)
    assert dirs == ["LTR", "RTL", '=Code.O2S_TextDir(Me.Value, "RTL")', "RTL",
                    '=Code.O2S_TextDir(Me.Value, "RTL")']


def test_arabic_fixture_is_schema_valid_with_per_field_direction():
    rdl = convert((ROOT / "tests" / "fixtures" / "i18n" / "I18N_ARABIC.xml")
                  .read_bytes())["rdl_xml"]
    xsd = etree.XMLSchema(etree.parse(str(
        ROOT / "tests" / "fixtures" / "schema" / "ReportDefinition_2008.xsd")))
    root = etree.fromstring(rdl.encode())
    assert xsd.validate(root), xsd.error_log
    d = {tb.get("Name"): tb.findtext(f"{NS}Style/{NS}Direction")
         for tb in root.iter(f"{NS}Textbox")}
    assert d["Tb_Band_Right"] == "LTR"           # "Total For ..." reads LTR
    assert d["Tb_Lbl_EVENT_DATE"] == "RTL"


def test_card_layout_puts_arabic_captions_right_of_their_values():
    rdl = convert((ROOT / "tests" / "fixtures" / "i18n" / "I18N_ARABIC.xml")
                  .read_bytes())["rdl_xml"]
    root = etree.fromstring(rdl.encode())
    left = {tb.get("Name"): float(tb.findtext(f"{NS}Left").rstrip("in"))
            for tb in root.iter(f"{NS}Textbox") if tb.findtext(f"{NS}Left")}
    assert left["Tb_Lbl_EVENT_DATE"] > left["Tb_Val_EVENT_DATE"]
    assert left["MChrome_H_B_RUN"] > left["MChrome_H_F_DATE1"]
