"""Formula PL/SQL lands where it can run, not in the DS_REPORT_FORMULAS stub.

* pure computation (incl. ``SELECT expr INTO v FROM dual`` and nested
  BEGIN/EXCEPTION blocks) -> a VB expression in the textbox;
* a database lookup / DB function call that reads the current row -> a
  correlated SQL column of the owning query (textbox binds Fields!X);
* a lookup that reads only parameters -> real SQL in DS_REPORT_FORMULAS
  (the fallback), instead of ``NULL AS X``;
* anything else (package state, OUT parameters) -> the honest NULL stub.
All names are invented; the rules are structural.
"""
from __future__ import annotations

import re

from pathlib import Path

from converter import convert
from converter.translators.plsql_formula import (
    formula_to_sql,
    placeholder_to_sql,
    translate_formula_to_vb,
)

ROOT_DIR = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# translator units
# ---------------------------------------------------------------------------
def test_nested_block_return_survives_inner_exception_handler():
    body = (
        "function F return varchar2 is v varchar2(10); begin "
        "begin v := :AMT || 'x'; exception when others then v := null; end; "
        "return v; end;")
    tr = translate_formula_to_vb(body, lambda n: f"Fields!{n}.Value")
    assert tr["ok"], tr
    assert tr["expr"] == '=(Fields!AMT.Value & "x")'


def test_select_from_dual_in_if_branches_is_vb():
    body = (
        "function F return char is fmt varchar2(20); begin "
        "if :CUR = 'A' then select to_char(:AMT,'9990') into fmt from dual; "
        "else select to_char(:AMT,'9990.00') into fmt from dual; end if; "
        "return trim(fmt); end;")
    tr = translate_formula_to_vb(body, lambda n: f"Fields!{n}.Value")
    assert tr["ok"], tr
    assert "Format(Fields!AMT.Value" in tr["expr"]
    assert "IIf(" in tr["expr"] and tr["expr"].startswith("=Trim(")


def test_table_lookup_never_becomes_vb():
    body = ("function F return char is v varchar2(9); begin "
            "select name into v from t where id = :ID; return v; end;")
    assert not translate_formula_to_vb(body)["ok"]


def test_reassignment_order_is_respected():
    # the later IF overrides only when its condition holds; otherwise the
    # value from the earlier IF stands
    body = (
        "function F return char is r varchar2(9); begin "
        "if :A = 1 then r := 'one'; else r := 'other'; end if; "
        "if :B = 'P' then r := 'pay'; end if; return r; end;")
    tr = translate_formula_to_vb(body, lambda n: f"Fields!{n}.Value")
    assert tr["ok"], tr
    e = tr["expr"]
    assert '"pay"' in e and '"one"' in e and '"other"' in e


def test_unfollowable_assignment_declines_instead_of_dropping_branches():
    # one branch does a table lookup -> VB cannot follow it -> decline
    body = (
        "function F return char is r varchar2(9); begin "
        "if :A = 1 then r := 'one'; else select x into r from t; end if; "
        "return r; end;")
    assert not translate_formula_to_vb(body)["ok"]


def test_lookup_reading_row_column_correlates_to_owner():
    body = (
        "function F return varchar2 is v varchar2(80); begin "
        "begin select descr into v from codes where code = :CODE "
        "and co = :P_CO; exception when no_data_found then v := 'none'; end; "
        "return upper(v); end;")
    r = formula_to_sql(body, ["CODE", "AMT"], ["P_CO"])
    assert r and r["row_dependent"]
    sql = r["sql"]
    assert "O.CODE" in sql and ":P_CO" in sql
    assert "ROWNUM = 1" in sql
    assert "NVL(" in sql and "'none'" in sql
    assert sql.lower().startswith("upper(")


def test_param_only_lookup_is_not_row_dependent():
    body = ("function F return varchar2 is v varchar2(80); begin "
            "select title into v from hdr where co = :p_co; return v; "
            "exception when others then raise; end;")
    r = formula_to_sql(body, [], ["P_CO"])
    assert r and not r["row_dependent"]
    assert ":P_CO" in r["sql"]  # spelled as the parameter is declared


def test_db_function_call_is_sql():
    body = "function F return char is begin return F_Addr(:P_CLIENT); end;"
    r = formula_to_sql(body, [], ["P_CLIENT"])
    assert r and r["sql"] == "F_Addr(:P_CLIENT)"


def test_package_state_and_out_params_decline():
    pkg = ("function F return number is begin Pkg.load(:P_X); "
           "return Pkg.total; end;")
    out = ("function F return number is v number; m varchar2(9); begin "
           "Utl.get_rate(1, :P_X, v, m); return v; end;")
    assert formula_to_sql(pkg, [], ["P_X"]) is None
    assert formula_to_sql(out, [], ["P_X"]) is None


def test_unknown_bind_declines():
    body = "function F return number is begin return F_X(:OTHER_FORMULA); end;"
    assert formula_to_sql(body, ["COL"], ["P_X"]) is None


def test_placeholder_filled_by_multi_target_select():
    body = (
        "function F return char is a1 varchar2(9); begin "
        "select l.addr1, l.city into a1, :PH_CITY from loc l "
        "where l.site = :SITE; return a1; end;")
    r = placeholder_to_sql(body, "PH_CITY", ["SITE"], [])
    assert r and r["row_dependent"]
    assert r["sql"].startswith("(SELECT l.city FROM loc l")
    assert "O.SITE" in r["sql"]


# ---------------------------------------------------------------------------
# end to end
# ---------------------------------------------------------------------------
def _report():
    def fn(name, body):
        return (f'<function name="{name}"><textSource><![CDATA[{body}]]>'
                f'</textSource></function>')
    return (
        '<?xml version="1.0"?><report name="LKP_T" DTDVersion="9.0.2.0.10">'
        '<data>'
        '<userParameter name="P_CO" datatype="character" width="10"/>'
        '<dataSource name="Q_MAIN"><select>'
        '<![CDATA[select code, amt from items where co = :P_CO]]></select>'
        '<group name="G_MAIN">'
        '<dataItem name="CODE" datatype="vchar2"/>'
        '<dataItem name="AMT" datatype="number"/>'
        '</group></dataSource>'
        '<formula name="CF_DESCR" source="cf_descr_f" datatype="character"/>'
        '<formula name="CF_TITLE" source="cf_title_f" datatype="character"/>'
        '<formula name="CF_LABEL" source="cf_label_f" datatype="character"/>'
        '<formula name="CF_OPAQUE" source="cf_opaque_f" datatype="number"/>'
        '</data>'
        '<programUnits>'
        + fn("cf_descr_f",
             "function cf_descr_f return varchar2 is v varchar2(80); begin "
             "begin select descr into v from codes where code = :CODE; "
             "exception when no_data_found then v := '?'; end; "
             "return v; end;")
        + fn("cf_title_f",
             "function cf_title_f return varchar2 is v varchar2(80); begin "
             "select title into v from hdr where co = :P_CO; "
             "return upper(v); end;")
        + fn("cf_label_f",
             "function cf_label_f return varchar2 is v varchar2(80); begin "
             "select :CODE || '-' || :AMT into v from dual; return v; end;")
        + fn("cf_opaque_f",
             "function cf_opaque_f return number is begin "
             "Pkg.load(:P_CO); return Pkg.total; end;")
        + '</programUnits>'
        '<layout><section name="main" width="8.5" height="11">'
        '<margin><field name="F_TITLE" source="CF_TITLE">'
        '<geometryInfo x="0.5" y="0.2" width="4" height="0.2"/></field>'
        '<field name="F_OPQ" source="CF_OPAQUE">'
        '<geometryInfo x="5" y="0.2" width="2" height="0.2"/></field>'
        '</margin>'
        '<body>'
        '<repeatingFrame name="R_MAIN" source="G_MAIN" printDirection="down">'
        '<geometryInfo x="0" y="0.5" width="7.5" height="0.25"/>'
        '<field name="F_CODE" source="CODE">'
        '<geometryInfo x="0" y="0.5" width="1" height="0.2"/></field>'
        '<field name="F_DESCR" source="CF_DESCR">'
        '<geometryInfo x="1.1" y="0.5" width="3" height="0.2"/></field>'
        '<field name="F_LABEL" source="CF_LABEL">'
        '<geometryInfo x="4.2" y="0.5" width="2" height="0.2"/></field>'
        '</repeatingFrame>'
        '</body></section></layout></report>'
    )


def _rdl(target_db="oracle"):
    out = convert(_report().encode(), target_db=target_db)
    return out["rdl_xml"] if isinstance(out, dict) else out.rdl_xml


def _dataset(rdl, name):
    m = re.search(rf'<DataSet Name="{name}">.*?</DataSet>', rdl, re.S)
    assert m, f"dataset {name} missing"
    return m.group(0)


def _values(rdl):
    return re.findall(r"<Value>([^<]*)</Value>", rdl)


def test_row_lookup_is_a_column_of_its_owning_query():
    rdl = _rdl()
    q = _dataset(rdl, "Q_MAIN")
    assert "AS CF_DESCR" in q and "O.CODE" in q
    assert '<Field Name="CF_DESCR">' in q
    assert not any("CF_DESCR" in v and "DS_REPORT_FORMULAS" in v
                   for v in _values(rdl))
    assert any(v == "=Fields!CF_DESCR.Value" for v in _values(rdl))


def test_param_only_lookup_falls_back_to_real_sql_in_formula_dataset():
    rdl = _rdl()
    ds = _dataset(rdl, "DS_REPORT_FORMULAS")
    cmd = re.search(r"<CommandText>(.*?)</CommandText>", ds, re.S).group(1)
    live = re.sub(r"/\*.*?\*/", "", cmd, flags=re.S)
    assert re.search(r"upper\(\(\(SELECT title FROM hdr WHERE .*:P_CO",
                     live, re.S), live
    assert "NULL AS CF_TITLE" not in live
    # the opaque one stays an honest stub
    assert "NULL AS CF_OPAQUE" in live


def test_pure_computation_stays_vb_in_the_textbox():
    rdl = _rdl()
    assert any("Fields!CODE.Value" in v and "Fields!AMT.Value" in v
               and "&amp;" in v for v in _values(rdl))
    assert "AS CF_LABEL" not in _dataset(rdl, "Q_MAIN")


def test_sqlserver_target_keeps_oracle_sql_out():
    rdl = _rdl("sqlserver")
    assert "AS CF_DESCR" not in _dataset(rdl, "Q_MAIN")


# ---------------------------------------------------------------------------
# a formula over subtotals of LINKED child queries
# ---------------------------------------------------------------------------
def _linked_report(child_sql="select pk_m, pk2_m, amt_m from mid",
                   link_cond="eq"):
    def fn(name, body):
        return (f'<function name="{name}"><textSource><![CDATA[{body}]]>'
                f'</textSource></function>')
    return (
        '<?xml version="1.0"?><report name="LNK_T" DTDVersion="9.0.2.0.10">'
        '<data>'
        '<dataSource name="Q_TOP"><select><![CDATA[select pk from top]]>'
        '</select><group name="G_TOP">'
        '<dataItem name="PK" datatype="vchar2"/>'
        '<summary name="CS_MID" source="AMT_M" function="sum" '
        'reset="G_TOP" compute="report"/>'
        '<summary name="CS_LEAF" source="AMT_L" function="sum" '
        'reset="G_TOP" compute="report"/>'
        '<formula name="CF_TOT" source="cf_tot_f" datatype="number"/>'
        '</group></dataSource>'
        f'<dataSource name="Q_MID"><select><![CDATA[{child_sql}]]></select>'
        '<group name="G_MID"><dataItem name="PK_M" datatype="vchar2"/>'
        '<dataItem name="PK2_M" datatype="vchar2"/>'
        '<dataItem name="AMT_M" datatype="number"/></group></dataSource>'
        '<dataSource name="Q_LEAF"><select>'
        '<![CDATA[select pk_l, pk2_l, amt_l from leaf]]></select>'
        '<group name="G_LEAF"><dataItem name="PK_L" datatype="vchar2"/>'
        '<dataItem name="PK2_L" datatype="vchar2"/>'
        '<dataItem name="AMT_L" datatype="number"/></group></dataSource>'
        f'<link name="L1" parentGroup="G_TOP" parentColumn="PK" '
        f'childQuery="Q_MID" childColumn="PK_M" condition="{link_cond}" '
        'sqlClause="where"/>'
        '<link name="L2" parentGroup="G_MID" parentColumn="PK_M" '
        'childQuery="Q_LEAF" childColumn="PK_L" condition="eq" '
        'sqlClause="where"/>'
        '<link name="L3" parentGroup="G_MID" parentColumn="PK2_M" '
        'childQuery="Q_LEAF" childColumn="PK2_L" condition="eq" '
        'sqlClause="where"/>'
        '</data><programUnits>'
        + fn("cf_tot_f", "function cf_tot_f return number is begin "
             "return nvl(:cs_mid, 0) + nvl(:cs_leaf, 0); end;")
        + '</programUnits>'
        '<layout><section name="main" width="8.5" height="11"><body>'
        '<repeatingFrame name="R_TOP" source="G_TOP" printDirection="down">'
        '<geometryInfo x="0" y="0.5" width="7.5" height="0.25"/>'
        '<field name="F_PK" source="PK">'
        '<geometryInfo x="0" y="0.5" width="1" height="0.2"/></field>'
        '<field name="F_TOT" source="CF_TOT">'
        '<geometryInfo x="1.1" y="0.5" width="2" height="0.2"/></field>'
        '</repeatingFrame></body></section></layout></report>')


def _convert(xml):
    return convert(xml.encode())["rdl_xml"]


def test_child_subtotals_become_correlated_aggregates_over_the_link_chain():
    rdl = _convert(_linked_report())
    top = _dataset(rdl, "Q_TOP")
    sql = re.sub(r"\s+", " ", top)
    assert "AS CF_TOT" in sql
    # direct child: correlated to the owner row
    assert "SUM(T1.AMT_M)" in sql and "T1.PK_M = O.PK" in sql
    # grandchild: joined through every link key
    assert "SUM(T2.AMT_L)" in sql
    assert "T2.PK_L = T1.PK_M" in sql and "T2.PK2_L = T1.PK2_M" in sql
    assert not any("CF_TOT" in v and "DS_REPORT_FORMULAS" in v
                   for v in _values(rdl))


def test_bind_correlated_child_declines():
    # the child correlates through a bind of a parent column -- an inline
    # view cannot see the outer row, so no SQL is emitted
    rdl = _convert(_linked_report(
        child_sql="select pk_m, pk2_m, amt_m from mid where pk_m = :PK"))
    assert "AS CF_TOT" not in _dataset(rdl, "Q_TOP")


def test_non_equality_link_declines():
    rdl = _convert(_linked_report(link_cond="lt"))
    assert "AS CF_TOT" not in _dataset(rdl, "Q_TOP")


# ---------------------------------------------------------------------------
# a formula over subtotals of its OWN query's break groups
# ---------------------------------------------------------------------------
def test_own_query_group_subtotals_become_analytics():
    rdl = convert((ROOT_DIR / "XXXARCSOA.xml").read_bytes())["rdl_xml"]
    main = re.sub(r"\s+", " ", _dataset(rdl, "Q_MAIN"))
    # printed in its reset group -> the group's full total, partitioned by
    # the reset group AND its outer groups
    m = re.search(r"SUM\(O\.Inv_amt_orig\) OVER \(PARTITION BY ([^)]*)\)\),"
                  r"'9999999999990\.00'\)\) END\)\) AS sum_inv_amt_orig_txt",
                  main)
    assert m and "O.Customer_Name" in m.group(1) \
        and "O.Currency_Code1" in m.group(1) and "ROWNUM" not in m.group(1)
    # printed in the detail rows below its reset group -> running total
    run = re.search(r"AS sum_inv_amt_orig_txt,(.*?)AS cum_amount_txt", main)
    assert run and "ORDER BY ROWNUM ROWS UNBOUNDED PRECEDING" in run.group(1)
    vals = _values(rdl)
    for col in ("sum_inv_amt_orig_txt", "cum_amount_txt", "total_due_txt"):
        assert f"=Fields!{col}.Value" in vals, col


def test_parameter_only_formula_reads_another_parameter_only_formula():
    rdl = convert((ROOT_DIR / "XXXARCSOA.xml").read_bytes())["rdl_xml"]
    ds = re.sub(r"\s+", " ", _dataset(rdl, "DS_REPORT_FORMULAS"))
    assert "NULL AS country_desc" not in ds
    assert re.search(r"FROM PA_COUNTRY_V .*AS country_desc", ds)
