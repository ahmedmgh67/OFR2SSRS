"""Arabic / Hebrew reports convert to right-to-left layouts.

Oracle takes text direction from the run-time language and its
justify="start"/"end" are logical (start = right edge in RTL). The export
carries no explicit direction, so an RTL report is recognised by its code
page or its predominantly Arabic/Hebrew labels. Coordinates are visual
already, so the layout itself is never mirrored.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from lxml import etree

from converter import convert
from converter.generators import rdl as R

ROOT = Path(__file__).resolve().parents[1]
I18N = ROOT / "tests" / "fixtures" / "i18n"
NS = "{http://schemas.microsoft.com/sqlserver/reporting/2008/01/reportdefinition}"


def _rdl(path):
    return convert(Path(path).read_bytes())["rdl_xml"]


def _textboxes(rdl):
    return list(etree.fromstring(rdl.encode()).iter(f"{NS}Textbox"))


def test_arabic_report_textboxes_read_right_to_left():
    tbs = _textboxes(_rdl(I18N / "I18N_ARABIC.xml"))
    assert tbs
    # every textbox states a direction; Arabic text and data values default
    # to RTL, a caption that starts in English keeps LTR (per object)
    dirs = {tb.get("Name"): tb.findtext(f"{NS}Style/{NS}Direction") for tb in tbs}
    assert all(d in ("RTL", "LTR", '=Code.O2S_TextDir(Me.Value, "RTL")')
               for d in dirs.values()), dirs
    assert sum(d == "RTL" for d in dirs.values()) >= len(dirs) // 2


@pytest.mark.parametrize("name", ["I18N_GREEK.xml", "I18N_CYRILLIC.xml",
                                  "I18N_CJK.xml"])
def test_left_to_right_scripts_stay_ltr(name):
    rdl = _rdl(I18N / name)
    assert "<Direction>RTL</Direction>" not in rdl


def test_english_report_stays_ltr():
    assert "<Direction>RTL</Direction>" not in _rdl(ROOT / "XXXARCSOA.xml")


def test_rtl_report_is_still_schema_valid():
    xsd = next(ROOT.rglob("ReportDefinition_2008.xsd"))
    schema = etree.XMLSchema(etree.parse(str(xsd)))
    doc = etree.fromstring(_rdl(I18N / "I18N_ARABIC.xml").encode())
    assert schema.validate(doc), schema.error_log.last_error


def _report(justify, text, encoding="UTF-8"):
    return (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        '<report name="RTL_T" DTDVersion="9.0.2.0.10"><data>'
        '<dataSource name="Q_1"><select><![CDATA[select a from t]]></select>'
        '<group name="G_1"><dataItem name="A" datatype="vchar2"/></group>'
        '</dataSource></data><layout>'
        '<section name="main" width="8.5" height="11"><body>'
        '<text name="B_T"><geometryInfo x="2" y="0.2" width="4" height="0.3"/>'
        '<textSegment><font face="Arial" size="14" bold="yes"/>'
        f'<string><![CDATA[{text} *]]></string></textSegment></text>'
        '<repeatingFrame name="R_1" source="G_1" printDirection="down">'
        '<geometryInfo x="0.5" y="1" width="7" height="0.3"/>'
        '<field name="F_A" source="A">'
        '<geometryInfo x="4.5" y="1.05" width="2" height="0.2"/></field>'
        '<text name="B_1"><textSettings justify="' + justify + '"/>'
        '<geometryInfo x="0.6" y="1.05" width="3" height="0.2"/>'
        '<textSegment><font face="Arial" size="9"/>'
        f'<string><![CDATA[{text}:]]></string></textSegment>'
        '</text></repeatingFrame></body></section></layout></report>')


def _align_of(rdl, literal):
    for tb in _textboxes(rdl):
        if literal + ":" in "".join(tb.itertext()):
            return tb.findtext(f".//{NS}TextAlign")
    raise AssertionError(f"{literal!r} not emitted")


@pytest.mark.parametrize("justify,expected", [
    ("start", "Right"), ("end", "Left"), ("right", "Right"),
    ("left", "Left"), ("center", "Center")])
def test_logical_justify_resolves_by_direction(justify, expected):
    rdl = convert(_report(justify, "عنوان التقرير").encode())["rdl_xml"]
    assert _align_of(rdl, "عنوان التقرير") == expected


@pytest.mark.parametrize("justify,expected", [("start", "Left"),
                                              ("end", "Right")])
def test_logical_justify_in_ltr_report_is_unchanged(justify, expected):
    rdl = convert(_report(justify, "Report Title").encode())["rdl_xml"]
    assert _align_of(rdl, "Report Title") == expected


def test_arabic_code_page_alone_marks_the_report_rtl():
    class _Rep:
        raw_xml = '<?xml version="1.0" encoding="WINDOWS-1256" ?><report/>'
        layout, parameters = [], []
    assert R._report_is_rtl(_Rep())


def test_preview_text_runs_follow_their_own_direction():
    out = convert((I18N / "I18N_ARABIC.xml").read_bytes())
    assert "unicode-bidi:plaintext" in out["mockup_html"]
    eng = convert((ROOT / "XXXARCSOA.xml").read_bytes())
    assert "unicode-bidi:plaintext" not in eng["mockup_html"]
