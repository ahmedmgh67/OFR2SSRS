"""Report-local PL/SQL (packages and program-unit functions) -> VB + SQL.

A report may carry its own PL/SQL package (spec + body) under
<programUnits>; formulas call it (``PKG.fn(:AMT, :CUR, 2)``). None of it
exists in the database, so:

* every translatable subprogram becomes a VB function in <Code>, run on an
  Oracle-semantics runtime, and the formula textbox calls ``Code.PKG_fn``;
* a subprogram VB cannot run (table reads) is inlined into the SQL of a
  formula that calls it;
* nothing ever emits a SQL call to a function the database does not have.

The fixture is a real-world shaped number-to-words package (Arabic and
English); expected strings are derived by hand from PL/SQL semantics
(NULL || ' ' = ' ', NUMBER(3) rounding, TO_CHAR '099..' masks).
"""
from __future__ import annotations

import re
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))   # vb_subset
import vb_subset  # noqa: E402
from converter import convert
from converter.text_repair import repair_arabic_mojibake, repair_xml_bytes
from converter.translators.plsql_formula import (
    formula_to_sql, translate_formula_to_vb)
from converter.translators.plsql_package import (
    activate, build_library, code_for_calls, parse_units)
from converter.translators.plsql_vb_runtime import H as RUNTIME

FIX = Path(__file__).parent / "fixtures" / "i18n" / "number_to_words_pkg.sql"
PKG = FIX.read_text(encoding="utf-8")
SPEC = ("PACKAGE PKG_NUMWORDS IS FUNCTION nmbtwrda(amount number, "
        "cur_nam varchar2, cur_dec varchar2) RETURN varchar2; END;")


def _mojibake(s: str) -> str:
    out = []
    for ch in s:
        try:
            b = ch.encode("cp1256")
        except UnicodeEncodeError:
            out.append(ch)
            continue
        out.append(b.decode("cp1252", errors="strict") if b[0] > 127 else ch)
    return "".join(out)


@pytest.fixture(autouse=True)
def _no_leak():
    yield
    activate(None)


# ---------------------------------------------------------------------------
# Arabic read through the wrong code page
# ---------------------------------------------------------------------------
def test_mojibake_round_trip_restores_the_arabic_literals():
    broken = _mojibake(PKG)
    assert "'ÝÞØ'" in broken and "فقط" not in broken
    fixed, n = repair_arabic_mojibake(broken)
    assert n > 20
    assert fixed == PKG


@pytest.mark.parametrize("text", [
    "Año de cálculo; Línea número 3; Descripción del artículo",
    "Le café à côté de l'hôtel; déjà vu; garçon",
    "Größe über Straße; Ærø; ø æ å",
])
def test_latin_text_is_never_rewritten(text):
    assert repair_arabic_mojibake(text) == (text, 0)


def test_legacy_bytes_under_a_latin_declaration_parse_as_arabic():
    xml = ('<?xml version="1.0" encoding="WINDOWS-1252"?><report name="R">'
           '<data><formula name="CF_A" source="f"/></data><programUnits>'
           '<function name="f"><textSource><![CDATA[function f return varchar2 '
           "is begin return 'فقط' || ' ' || 'مليون' || ' ' || 'ألف'; end;]]>"
           '</textSource></function></programUnits></report>')
    raw = xml.encode("cp1256")
    fixed, note = repair_xml_bytes(raw)
    assert note and b'encoding="UTF-8"' in fixed
    assert "'فقط'" in fixed.decode("utf-8")


# ---------------------------------------------------------------------------
# Parsing + VB translation
# ---------------------------------------------------------------------------
def test_package_body_parses_into_twelve_functions():
    (pkg,) = parse_units(PKG)
    assert pkg.name == "PKG_NUMWORDS"
    assert len(pkg.subprograms) == 12


def test_every_subprogram_translates_to_vb():
    lib = build_library([SPEC, PKG], [])
    assert lib.problems == {}
    assert len(lib.vb_code) == 12


def _ns():
    lib = build_library([PKG], [])
    return vb_subset.load("\n\n".join(lib.vb_code.values()))


@pytest.mark.parametrize("amount,dec,expected", [
    (D("1234.5"), "2", " One Thousand & Two Hundred  Thirty  Four & (50 /100) USD"),
    (D("0.75"), "3", " (750 /1000) USD"),
    (D("1000000000"), "2", " One Milliar USD"),
    (D("-5"), "2", "   Five USD"),
])
def test_english_words_match_oracle(amount, dec, expected):
    assert _ns()["PKG_NUMWORDS_nmbtwrde"](amount, "USD", dec) == expected


@pytest.mark.parametrize("amount,expected", [
    (D("2000000"), "(فقط إثنان مليون جنيه)"),
    (D("15"), "(فقط   خمسة عشر جنيه)"),
    (D("3000"), "(فقط   ثلاثة آلاف جنيه)"),
    (D("1234567.25"),
     "(فقط مليون و مائتان و أربعة و ثلاثون ألف و خمسمائة و سبعة و ستون "
     "و (25 /100) جنيه)"),
])
def test_arabic_words_match_oracle(amount, expected):
    assert _ns()["PKG_NUMWORDS_nmbtwrda"](amount, "جنيه", "2") == expected


def test_null_amount_follows_oracle_null_rules():
    # to_char(NULL) -> NULL, so every part is NULL and only cur_nam remains
    assert _ns()["PKG_NUMWORDS_nmbtwrde"](None, "USD", "2") == " USD"


def test_number_scale_rounds_on_assignment():
    src = ("FUNCTION f(x number) RETURN number IS n number(3); "
           "m number(5,2); BEGIN n := x; m := x; RETURN n * 1000 + m; END;")
    ns = vb_subset.load("\n".join(build_library([src], []).vb_code.values()))
    assert ns["f"](D("2.6")) == D("3002.60")


def test_loops_exit_and_handlers_translate():
    src = """
    FUNCTION f(n number) RETURN varchar2 IS
      acc varchar2(100); i pls_integer := 0;
    BEGIN
      FOR k IN 1 .. n LOOP
        CONTINUE WHEN mod(k, 2) = 0;
        acc := acc || k;
      END LOOP;
      WHILE i < 10 LOOP i := i + 3; END LOOP;
      LOOP i := i - 1; EXIT WHEN i <= 5; END LOOP;
      BEGIN
        i := 1 / 0;
      EXCEPTION WHEN ZERO_DIVIDE THEN acc := acc || '!';
      END;
      FOR k IN REVERSE 1 .. 2 LOOP acc := acc || '<' || k; END LOOP;
      RETURN acc || ':' || i;
    END;"""
    lib = build_library([src], [])
    assert lib.problems == {}, lib.problems
    ns = vb_subset.load("\n".join(lib.vb_code.values()))
    assert ns["f"](D(5)) == "135!<2<1:5"


def test_case_decode_and_named_arguments():
    src = """
    PACKAGE BODY P IS
      FUNCTION lbl(code varchar2, dflt varchar2 := 'none') RETURN varchar2 IS
      BEGIN
        RETURN CASE WHEN code IS NULL THEN dflt
                    ELSE decode(code, 'A', 'alpha', 'B', 'beta', 'other') END;
      END;
      FUNCTION go(c varchar2) RETURN varchar2 IS
      BEGIN RETURN lbl(dflt => 'x', code => c) || '/' || lbl(c); END;
    END P;"""
    lib = build_library([src], [])
    assert lib.problems == {}, lib.problems
    ns = vb_subset.load("\n".join(lib.vb_code.values()))
    assert ns["P_go"]("A") == "alpha/alpha"
    assert ns["P_go"](None) == "x/none"
    assert ns["P_go"]("Z") == "other/other"


def test_package_state_becomes_class_fields():
    src = """
    PACKAGE BODY CNT IS
      calls number := 0;
      FUNCTION nxt RETURN number IS BEGIN calls := calls + 1; RETURN calls; END;
    END;"""
    lib = build_library([src], [])
    assert "Private CNT_calls_g As Object = 0" in lib.code_for({"CNT_NXT"})
    ns = vb_subset.load("\n".join(lib.global_lines["CNT"])
                        + "\n" + lib.vb_code["CNT_NXT"])
    assert [ns["CNT_nxt"]() for _ in range(3)] == [1, 2, 3]


def test_parameters_are_read_from_the_report():
    src = "FUNCTION f RETURN varchar2 IS BEGIN RETURN upper(:P_CO); END;"
    lib = build_library([src], ["P_CO"])
    code = lib.vb_code["F"]
    assert "Report.Parameters!P_CO.Value" in code
    assert vb_subset.load(code, {"P_CO": "acme"})["f"]() == "ACME"


@pytest.mark.parametrize("body,why", [
    ("SELECT n INTO v FROM t WHERE id = x; RETURN v;", "database"),
    ("RETURN :SOME_COLUMN;", "report column"),
    ("RETURN other_pkg.fn(x);", "calls"),
])
def test_what_vb_cannot_run_is_declined_with_a_reason(body, why):
    src = f"FUNCTION g(x number) RETURN number IS v number; BEGIN {body} END;"
    lib = build_library([src], [])
    assert "G" not in lib.vb_code
    assert any(why in p for p in lib.problems["G"])


def test_caller_of_an_untranslatable_function_is_declined_too():
    src = """PACKAGE BODY Q IS
      FUNCTION db(x number) RETURN number IS v number;
      BEGIN SELECT n INTO v FROM t WHERE id = x; RETURN v; END;
      FUNCTION top(x number) RETURN number IS BEGIN RETURN db(x) + 1; END;
    END;"""
    lib = build_library([src], [])
    assert "Q_TOP" not in lib.vb_code and "Q_DB" not in lib.vb_code


def test_runtime_is_complete_and_minimal():
    lib = build_library([PKG], [])
    code = code_for_calls(lib, ["=Code.PKG_NUMWORDS_nmbtwrde(Fields!A.Value, \"X\", 2)"])
    defined = set(re.findall(r"(?:Function|Sub) (\w+)\(", code))
    called = set(re.findall(r"\b(Ora_\w+)\(", code))
    assert called <= defined
    # the English entry point pulls only English helpers
    assert "PKG_NUMWORDS_nmbtwrda" not in defined
    assert "PKG_NUMWORDS_fnc_odds_e" in defined
    assert "Ora_FmtNum" in defined and "Ora_Like" not in defined
    assert set(RUNTIME) >= {n for n in defined if n.startswith("Ora_")}


# ---------------------------------------------------------------------------
# Formula wiring
# ---------------------------------------------------------------------------
def test_formula_call_becomes_a_code_call_with_named_args():
    activate(build_library([PKG], []))
    tr = translate_formula_to_vb(
        "function cf return varchar2 is begin return "
        "pkg_numwords.nmbtwrde(cur_nam => :CUR, amount => :AMT, cur_dec => '2'); end;",
        lambda n: f"Fields!{n}.Value")
    assert tr["ok"], tr
    assert tr["expr"] == ('=Code.PKG_NUMWORDS_nmbtwrde(cur_nam:=Fields!CUR.Value, '
                          'amount:=Fields!AMT.Value, cur_dec:="2")')


def test_table_reading_local_function_is_inlined_into_sql():
    src = """PACKAGE BODY LK IS
      FUNCTION descr(c varchar2) RETURN varchar2 IS v varchar2(80);
      BEGIN SELECT d INTO v FROM codes WHERE code = c; RETURN v; END;
    END;"""
    lib = build_library([src], [])
    assert "LK_DESCR" not in lib.vb_code
    activate(lib)
    body = "function cf return varchar2 is begin return lk.descr(:CODE); end;"
    assert not translate_formula_to_vb(body)["ok"]
    out = formula_to_sql(body, ["CODE"], [])
    assert out is not None
    sql = out["sql"]
    assert "lk.descr" not in sql.lower()
    assert re.search(r"SELECT d FROM codes WHERE \(code = \(O\.CODE\)\)", sql), sql


def test_untranslatable_local_call_never_reaches_sql():
    src = """PACKAGE BODY ST IS
      FUNCTION f(x number) RETURN number IS
      BEGIN FOR r IN (SELECT 1 FROM dual) LOOP NULL; END LOOP; RETURN x; END;
    END;"""
    activate(build_library([src], []))
    assert formula_to_sql(
        "function cf return number is begin return st.f(:A); end;",
        ["A"], []) is None


def _report_xml(encoding="UTF-8"):
    def unit(tag, name, body):
        return f'<{tag} name="{name}"><textSource><![CDATA[{body}]]></textSource></{tag}>'
    return (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        '<report name="PKG_T" DTDVersion="9.0.2.0.10"><data>'
        '<userParameter name="P_CO" datatype="character" width="10"/>'
        '<dataSource name="Q_MAIN"><select><![CDATA[select code, amt, cur '
        'from items where co = :P_CO]]></select><group name="G_MAIN">'
        '<dataItem name="CODE" datatype="vchar2"/>'
        '<dataItem name="AMT" datatype="number"/>'
        '<dataItem name="CUR" datatype="vchar2"/></group></dataSource>'
        '<formula name="CF_WORDS" source="cf_words_f" datatype="character"/>'
        '</data><programUnits>'
        + unit("packageSpec", "PKG_NUMWORDS", SPEC)
        + unit("packageBody", "PKG_NUMWORDS", PKG)
        + unit("function", "cf_words_f",
               "function cf_words_f return varchar2 is begin return "
               "PKG_NUMWORDS.nmbtwrda(:AMT, :CUR, 2); end;")
        + '</programUnits><layout><section name="main" width="8.5" height="11">'
        '<body><repeatingFrame name="R_MAIN" source="G_MAIN" printDirection="down">'
        '<geometryInfo x="0" y="0.5" width="7.5" height="0.25"/>'
        '<field name="F_CODE" source="CODE"><geometryInfo x="0" y="0.5" '
        'width="1" height="0.2"/></field>'
        '<field name="F_W" source="CF_WORDS"><geometryInfo x="1.1" y="0.5" '
        'width="6" height="0.2"/></field>'
        '</repeatingFrame></body></section></layout></report>')


def test_end_to_end_rdl_calls_the_translated_package():
    rdl = convert(_report_xml().encode("utf-8"))["rdl_xml"]
    assert re.search(r"=\(?Code\.PKG_NUMWORDS_nmbtwrda\(Fields!AMT\.Value, "
                     r"Fields!CUR\.Value, 2\)", rdl)
    code = re.search(r"<Code>(.*?)</Code>", rdl, re.S).group(1)
    assert "Public Function PKG_NUMWORDS_nmbtwrda(" in code
    assert "Public Function Ora_FmtNum(" in code
    assert "مليار" in code
    ds = re.search(r'DS_REPORT_FORMULAS.*?</CommandText>', rdl, re.S).group()
    assert "REPLACE the ``NULL AS CF_WORDS``" not in ds
    from lxml import etree
    xsd = etree.XMLSchema(etree.parse(str(
        Path(__file__).parent / "fixtures" / "schema" / "ReportDefinition_2008.xsd")))
    assert xsd.validate(etree.fromstring(rdl.encode("utf-8"))), xsd.error_log


def test_optional_parameters_default_to_nothing_and_apply_on_entry():
    src = "FUNCTION f(a varchar2, b varchar2 DEFAULT 'z') RETURN varchar2 IS BEGIN RETURN a || b; END;"
    code = build_library([src], []).vb_code["F"]
    assert "Optional ByVal b As Object = Nothing" in code
    assert 'If b Is Nothing Then b = "z"' in code


def test_end_to_end_with_a_mojibake_source():
    xml = _mojibake(_report_xml("WINDOWS-1252")).encode("utf-8")
    rdl = convert(xml)["rdl_xml"]
    code = re.search(r"<Code>(.*?)</Code>", rdl, re.S).group(1)
    assert "مليار" in code and "ãáíÇÑ" not in code
