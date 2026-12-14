"""
Top-level conversion pipeline.

Each module is implemented in its own file so the agents can build them
independently. This file just glues them together and returns a single dict
that the frontend can consume.
"""
from __future__ import annotations

from typing import Dict, Any, Optional, Iterable

from .models import ParsedReport
from .parsers.oracle_xml import parse_oracle_xml
from .translators.plsql_to_tsql import translate_report
from .generators.rdl import generate_rdl
from .preview.html_mockup import render_mockup
from .preview.live_data import run_query
from .validators.tsql_check import validate_report
from .validators.rdl_check import validate_rdl
from .validators.preflight import preflight_audit
from .validators.sql_syntax import differential_issues as sql_differential_issues
from .validators.coverage import coverage_issues, unaccounted_fields
from .validators.layout_audit import audit_layout
from .deployment import build_checklist
from .audit import build_audit_trail
from .fidelity import build_fidelity_report
from .fidelity import ATTENTION_THRESHOLD as _FIDELITY_ATTENTION
from .bursting import detect_bursting
from .subreports import detect_subreport_links, is_drillthrough_only


def _dataset_command_texts(rdl_xml: str) -> dict:
    """``{dataset name: CommandText}`` read back out of the emitted RDL —
    the exact SQL that will run on the server, after every rewrite pass."""
    import xml.etree.ElementTree as _ET
    out: dict = {}
    try:
        root = _ET.fromstring(rdl_xml.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return out
    ns = root.tag.split("}")[0][1:] if "}" in root.tag else ""

    def q(tag):
        return f"{{{ns}}}{tag}" if ns else tag

    for ds in root.iter(q("DataSet")):
        qe = ds.find(q("Query"))
        if qe is None:
            continue
        out[ds.get("Name") or ""] = qe.findtext(q("CommandText")) or ""
    return out


def _fallback_rdl(parsed, error: str) -> str:
    """A minimal, well-formed, uploadable RDL used when generation hits an
    unexpected layout -- the user still gets a downloadable .rdl plus a clear
    note instead of a hard failure."""
    import html as _html
    name = _html.escape(getattr(parsed, "name", "") or "Report")
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<Report xmlns="http://schemas.microsoft.com/sqlserver/reporting/2008/01/reportdefinition">'
        '<Body><ReportItems>'
        '<Textbox Name="Tb_ConversionIncomplete"><Paragraphs><Paragraph><TextRuns><TextRun>'
        f'<Value>Automatic conversion of &quot;{name}&quot; was incomplete '
        '(an unfamiliar layout). Datasets and parameters may still be present; '
        'open this in Report Builder to finish the layout.</Value>'
        '</TextRun></TextRuns></Paragraph></Paragraphs>'
        '<Top>0.2in</Top><Left>0.2in</Left><Height>0.8in</Height><Width>6.5in</Width>'
        '</Textbox></ReportItems><Height>1.5in</Height></Body>'
        '<Width>7in</Width>'
        '<Page><PageHeight>11in</PageHeight><PageWidth>8.5in</PageWidth></Page>'
        '</Report>'
    )


def _fallback_preview(parsed, error: str) -> str:
    """A friendly 'preview unavailable' card used when the mockup renderer hits
    an unexpected layout. The RDL is still produced separately."""
    import html as _html
    name = _html.escape(getattr(parsed, "name", "") or "report")
    return (
        '<div style="padding:24px;font-family:system-ui,sans-serif;color:#334155;">'
        '<h3 style="color:#0a2540;margin:0 0 8px;">Preview unavailable</h3>'
        f'<p>The layout preview for <b>{name}</b> could not be rendered, but the '
        'RDL was still generated &mdash; open it in Report Builder to view the layout.</p>'
        '<pre style="background:#f8fafc;border:1px solid #e2e8f0;padding:8px 10px;'
        'border-radius:6px;font-size:12px;color:#64748b;overflow:auto;">'
        f'{_html.escape(error)}</pre></div>'
    )


def _merge_user_images(parsed: ParsedReport, images: Dict[str, Any]) -> None:
    """Fold user-uploaded images into the parsed report's embedded images.

    ``images`` maps a SLOT (the layout image placeholder name, or ``"*"``
    for "apply to every placeholder") to ``(mime_type, base64_data)``.
    Uploads REPLACE a same-named image parsed from the XML, so a user can
    swap a low-quality export asset for a clean one.
    """
    import base64 as _b64
    from .models import EmbeddedImage
    existing = {im.id.upper(): im for im in (parsed.embedded_images or [])}
    for slot, payload in (images or {}).items():
        try:
            mime, b64 = payload
            hex_data = _b64.b64decode(b64).hex()
        except Exception:  # noqa: BLE001 -- bad upload payloads are skipped
            continue
        if slot == "*":
            im = EmbeddedImage(id="USER_IMAGE_ALL", mime_type=mime,
                               hex_data=hex_data)
            im.wildcard = True
            parsed.embedded_images.append(im)
            continue
        key = slot.upper()
        if key in existing:
            existing[key].hex_data = hex_data
            existing[key].mime_type = mime
        else:
            parsed.embedded_images.append(
                EmbeddedImage(id=slot, mime_type=mime, hex_data=hex_data))


def _image_slots(parsed: ParsedReport) -> list:
    """Every image placeholder in the layout + whether bytes are available
    (from the XML export or an upload). Drives the 'Report images' UI."""
    have = {im.id.upper() for im in (parsed.embedded_images or [])
            if (im.hex_data or "").strip()}
    wildcard = any(getattr(im, "wildcard", False)
                   for im in (parsed.embedded_images or []))
    slots, seen = [], set()

    def walk(g):
        for f in (getattr(g, "fields", None) or []):
            if getattr(f, "kind", "") != "image":
                continue
            nm = getattr(f, "name", "") or getattr(f, "image_id", "")
            if not nm or nm.upper() in seen:
                continue
            seen.add(nm.upper())
            key = (getattr(f, "image_id", "") or nm).upper()
            slots.append({
                "name": nm,
                "width": round(float(getattr(f, "width", 0) or 0), 2),
                "height": round(float(getattr(f, "height", 0) or 0), 2),
                "has_data": key in have or wildcard,
            })
        for c in (getattr(g, "children", None) or []):
            walk(c)

    for lg in (parsed.layout or []):
        walk(lg)
    return slots


def _classify_source_artifact(parsed) -> Optional[Dict[str, str]]:
    """Recognize PARTIAL Oracle Reports XML — files that are NOT a complete,
    convertible report. These are real exports people drop in (wild-corpus
    verified) and deserve a plain answer, not a near-blank RDL.

      * customization overlay: <customize> blocks / a handful of styling
        fields, no <data>. Patches an existing report on the server.
      * data-model-only: <data> with queries but ZERO layout. The query
        side of a report saved without its paper layout.

    A normal report (has both data and layout) returns None — unchanged."""
    raw = (getattr(parsed, "raw_xml", "") or "")
    n_queries = len(getattr(parsed, "queries", None) or [])

    def _count_fields(g) -> int:
        t = len(getattr(g, "fields", None) or [])
        for c in (getattr(g, "children", None) or []):
            t += _count_fields(c)
        return t

    layout = getattr(parsed, "layout", None) or []
    total_fields = sum(_count_fields(lg) for lg in layout)
    has_data = "<data>" in raw or "<data " in raw
    has_customize = "<customize" in raw

    if has_customize and not has_data:
        return {
            "kind": "customization_overlay",
            "message": (
                "This is an Oracle Reports CUSTOMIZATION overlay (<customize> "
                "blocks), not a complete report — it patches an existing "
                "report's objects at runtime. Convert the FULL report XML "
                "instead; apply these customizations as edits in Report "
                "Builder afterward."),
        }
    if has_data and n_queries and total_fields == 0 and not layout:
        return {
            "kind": "data_model_only",
            "message": (
                "This file has a data model (queries/groups) but NO paper "
                "layout — it's the data side of a report saved without its "
                "layout. The dataset(s) converted, but there's nothing to "
                "render. Re-export the report WITH its layout for a 1:1 "
                "conversion."),
        }
    if not has_data and total_fields and total_fields <= 4 and not n_queries:
        return {
            "kind": "layout_fragment",
            "message": (
                "This looks like a layout fragment / advanced-layout example "
                "(a few fields, no data model). Drop the complete report XML "
                "for a full conversion."),
        }
    return None


_SQL_AGG = {"sum": "SUM", "count": "COUNT", "avg": "AVG", "average": "AVG",
            "min": "MIN", "minimum": "MIN", "max": "MAX", "maximum": "MAX"}


def _child_summary_sql(parsed: ParsedReport, owner) -> Dict[str, str]:
    """``{SUMMARY_UPPER: sql}`` for every Oracle <summary> that resets at
    ``owner``'s group but totals a column of a query LINKED BELOW it
    (``<link parentGroup=.. childQuery=.. parentColumn=.. childColumn=..>``,
    possibly through intermediate queries).

    Oracle evaluates such a summary once per owner-group instance over the
    detail rows its links reach. The same rows are reached in SQL by joining
    the link chain and correlating its top to the owner row ``O``::

        (SELECT SUM(T2.c) FROM (<child1>) T1, (<child2>) T2
          WHERE T1.k1 = O.p1 AND T2.k2 = T1.p2 ...)

    A join (not EXISTS) keeps Oracle's per-parent-row duplication. Only
    exact ``eq`` column links between single-group queries translate: a
    child query that correlates through a bind of a parent column, a
    non-equality link, or a break-grouped query in the chain cannot be
    reproduced row-for-row and is declined.
    """
    import re as _re
    queries = list(parsed.queries or [])
    params = {(p.name or "").upper() for p in (parsed.parameters or [])}
    group_owner = {}
    for q in queries:
        for gn in (q.group_names or []):
            group_owner[gn.upper()] = q
    col_owner = {}
    for q in queries:
        for it in (q.items or []):
            if it.name:
                col_owner.setdefault(it.name.upper(), (q, it.name))
    owner_groups = {g.upper() for g in (owner.group_names or [])}
    if len(owner_groups) != 1:
        return {}

    def _chain(q):
        """[top child .. q] linked below ``owner``, or None."""
        chain = [q]
        for _ in range(8):
            cur = chain[0]
            pg = (cur.parent_group or "").upper()
            if not pg or (cur.link_condition or "eq").lower() != "eq" \
                    or not cur.link_pairs or len(cur.group_names or []) != 1:
                return None
            par = group_owner.get(pg)
            if par is None:
                return None
            if par is owner:
                return chain
            chain.insert(0, par)
        return None

    out: Dict[str, str] = {}
    for f in (parsed.formulas or []):
        fn = _SQL_AGG.get((getattr(f, "agg_function", "") or "").lower())
        src = (getattr(f, "agg_source", "") or "").strip()
        scope = (getattr(f, "agg_scope", "") or "").strip().upper()
        if not fn or not src or scope not in owner_groups:
            continue
        hit = col_owner.get(src.upper())
        if hit is None or hit[0] is owner:
            continue
        chain = _chain(hit[0])
        if not chain:
            continue
        froms, conds, ok = [], [], True
        for k, cq in enumerate(chain, start=1):
            sql = (cq.sql or "").strip().rstrip(";").strip()
            live = _re.sub(r"'(?:''|[^'])*'|--[^\n]*|/\*.*?\*/", " ", sql,
                           flags=_re.S)
            if not sql or any(b.upper() not in params for b in
                              _re.findall(r"(?<![\w:]):([A-Za-z_]\w*)", live)):
                ok = False
                break
            froms.append(f"({sql}) T{k}")
            par_alias = "O" if k == 1 else f"T{k - 1}"
            for pcol, ccol in cq.link_pairs:
                conds.append(f"T{k}.{ccol} = {par_alias}.{pcol}")
        if not ok:
            continue
        out[f.name.upper()] = (
            f"SELECT {fn}(T{len(chain)}.{hit[1]})\n   FROM "
            + ",\n        ".join(froms)
            + "\n  WHERE " + "\n    AND ".join(conds))
    return out


def _formula_print_group(parsed: ParsedReport, name: str) -> str:
    """Upper-cased group of the innermost repeating frame a layout field
    bound to ``name`` prints in ("" at report level / not printed)."""
    want = (name or "").upper()
    hit = [None]

    def walk(node, grp):
        if hit[0] is not None:
            return
        if "repeating" in (getattr(node, "kind", "") or "").lower():
            grp = (getattr(node, "source_query", "") or "").upper() or grp
        for f in (getattr(node, "fields", None) or []):
            if (getattr(f, "source", "") or "").upper() == want:
                hit[0] = grp
                return
        for c in (getattr(node, "children", None) or []):
            walk(c, grp)
    for s in (parsed.layout or []):
        walk(s, "")
    return hit[0] or ""


def _same_query_summary_sql(parsed: ParsedReport, q, print_group: str
                            ) -> Dict[str, str]:
    """``{SUMMARY_UPPER: sql}`` for every Oracle <summary> over a column of
    ``q`` itself, as an analytic over ``q``'s current row ``O``.

    Oracle's value for a summary reset at group G is the total over G's
    instance -- every row sharing G's (and its ancestor groups') break
    columns -- so ``AGG(O.c) OVER (PARTITION BY <those columns>)``. Printed
    in a group BELOW G (a detail row), Oracle prints the RUNNING value up to
    that row instead: the same window ordered by the query's own row order,
    ``ORDER BY ROWNUM ROWS UNBOUNDED PRECEDING``. A report-level summary
    partitions by nothing."""
    tree = {}  # GROUP_UPPER -> (items, parent_upper)

    def walk(g, parent):
        tree[(g.name or "").upper()] = (
            [it.name for it in (g.items or []) if it.name], parent)
        for c in (g.children or []):
            walk(c, (g.name or "").upper())
    groups = list(getattr(q, "groups", None) or [])
    if len(groups) > 1 and not any(g.children for g in groups):
        # Oracle nests one query's groups in declared order (the first is
        # the outermost break); a flat list carries that chain implicitly.
        for i, g in enumerate(groups):
            tree[(g.name or "").upper()] = (
                [it.name for it in (g.items or []) if it.name],
                (groups[i - 1].name or "").upper() if i else "")
    else:
        for g in groups:
            walk(g, "")
    if not tree:
        for gn in (q.group_names or []):
            tree[gn.upper()] = ([it.name for it in (q.items or []) if it.name], "")
    cols = {(it.name or "").upper(): it.name for it in (q.items or []) if it.name}

    def chain(gu):
        out = []
        while gu and gu in tree:
            out.append(gu)
            gu = tree[gu][1]
        return out

    pg_chain = chain((print_group or "").upper())
    out: Dict[str, str] = {}
    for f in (parsed.formulas or []):
        fn = _SQL_AGG.get((getattr(f, "agg_function", "") or "").lower())
        src = (getattr(f, "agg_source", "") or "").strip()
        scope = (getattr(f, "agg_scope", "") or "").strip().upper()
        if not fn or src.upper() not in cols:
            continue
        if scope == "REPORT" or not scope:
            part_groups = []
        elif scope in tree:
            part_groups = chain(scope)
        else:
            continue
        part = [c for g in reversed(part_groups) for c in tree[g][0]]
        # printed in a group strictly below the reset group -> running value
        running = bool(pg_chain) and (
            (scope in pg_chain[1:]) if scope in tree else True)
        over = []
        if part:
            over.append("PARTITION BY " + ", ".join(f"O.{c}" for c in part))
        if running:
            over.append("ORDER BY ROWNUM ROWS UNBOUNDED PRECEDING")
        out[f.name.upper()] = (f"{fn}(O.{cols[src.upper()]}) OVER ("
                               + " ".join(over) + ")")
    return out


def _formula_vb_computable(f, formulas, known=None) -> bool:
    """True when a formula (or a placeholder another formula fills) reduces
    to a pure VB expression -- no database access, no unknown calls. Those
    stay VB textbox expressions (the generator compiles them in place);
    only what VB cannot compute is pushed into SQL.

    ``known``: the names a VB expression can actually reference (parameters
    + query columns). A reference to anything else -- another formula, a
    summary -- is not counted as VB-computable here, so a SQL translation
    is tried; the generator still compiles VB first wherever it can."""
    from .translators.plsql_formula import (
        translate_formula_to_vb, placeholder_oracle_expr, translate_expr)

    def _strict(nm):
        if known is not None and nm.upper() not in known:
            raise ValueError(nm)
        return f"Fields!{nm}.Value"

    body = getattr(f, "plsql_body", "") or ""
    if body:
        return bool(translate_formula_to_vb(body, _strict).get("ok"))
    for g in formulas:
        gb = getattr(g, "plsql_body", "") or ""
        if not gb or getattr(g, "agg_function", ""):
            continue
        ex = placeholder_oracle_expr(gb, f.name)
        if ex and translate_expr(ex, _strict).get("ok"):
            return True
    return False


def _wire_lookup_formulas(parsed: ParsedReport) -> None:
    """FORMULAS VB CANNOT COMPUTE -> SQL.

    A formula that reads the database (``SELECT .. INTO v FROM t WHERE ..``)
    or calls a database function (``F_Direccion(:p_x)``) has no VB
    equivalent. Its PL/SQL is translated to one Oracle scalar expression
    (``formula_to_sql`` / ``placeholder_to_sql``) and placed where it runs:

    * it reads columns of a query's current row -> a correlated column of
      THAT query (``SELECT O.*, (<expr>) AS CF_X FROM (<orig>) O``), so the
      textbox binds ``Fields!CF_X.Value`` in its own region;
    * it reads only report parameters -> one value per report, carried as
      real SQL in the single-row DS_REPORT_FORMULAS dataset
      (``FormulaColumn.sql_expr``) instead of a NULL stub.

    Pure-computation formulas are left alone: the generator compiles them to
    VB in the textbox. Anything that does not translate keeps the NULL stub.
    """
    import re as _re
    from .translators.plsql_formula import formula_to_sql, placeholder_to_sql
    from .models import DataItem as _DI
    formulas = list(parsed.formulas or [])
    pn = [p.name for p in (parsed.parameters or []) if p.name]
    bodied = [g for g in formulas
              if (getattr(g, "plsql_body", "") or "").strip()
              and not getattr(g, "agg_function", "")]
    have_cols = {(it.name or "").upper()
                 for q in (parsed.queries or []) for it in (q.items or [])}
    known = have_cols | {p.upper() for p in pn}
    # per owner query: its linked-child summaries as correlated SQL
    child_sums = {id(q): _child_summary_sql(parsed, q)
                  for q in (parsed.queries or [])}
    cands = []
    for f in formulas:
        name = (f.name or "").strip()
        if not name or getattr(f, "agg_function", "") or \
                getattr(f, "wired_as_column", False) or \
                name.upper() in have_cols:
            continue
        body = getattr(f, "plsql_body", "") or ""
        if body and not body.lstrip()[:12].upper().startswith(
                ("FUNCTION", "PROCEDURE", "BEGIN", "DECLARE")):
            continue  # not PL/SQL at all (stray query text in the slot)

        def _sql(cols, _f=f, _body=body, rb=None):
            if _body:
                return formula_to_sql(_body, cols, pn, row_binds=rb)
            for g in bodied:
                r = placeholder_to_sql(g.plsql_body, _f.name, cols, pn,
                                       row_binds=rb)
                if r:
                    return r
            return None

        cands.append((f, _sql, _formula_print_group(parsed, name)))

    # Parameter-only formulas first (one value per report -> real SQL in
    # DS_REPORT_FORMULAS), to a fixpoint so one can read another
    # (country_desc reads the site_country placeholder).
    const: Dict[str, str] = {}
    for _pass in range(8):
        progress = False
        for item in list(cands):
            f, _sql, _pg = item
            r = _sql([], rb=dict(const))
            if r and not r["row_dependent"]:
                f.sql_expr = r["sql"]
                const[f.name.upper()] = r["sql"]
                cands.remove(item)
                progress = True
        if not progress:
            break
    cands = [c for c in cands if not _formula_vb_computable(c[0], formulas, known)]

    # Wire to a fixpoint: a formula that reads ANOTHER wired formula (a
    # "_txt" formatter over a computed total) wires once that one has, one
    # wrapper level further out so it can read it as O.<name>.
    wired: Dict[int, Dict[str, int]] = {}
    byq: Dict[int, Any] = {}
    for _pass in range(8):
        progress = False
        for item in list(cands):
            f, _sql, pgrp = item
            for q in (parsed.queries or []):
                cols = [it.name for it in (q.items or []) if it.name]
                lv = wired.get(id(q), {})
                rb = dict(child_sums.get(id(q)) or {})
                rb.update(_same_query_summary_sql(parsed, q, pgrp))
                for nm_u, (nm, _l) in lv.items():
                    rb[nm_u] = f"O.{nm}"
                r = _sql(cols, rb=rb)
                if not (r and r["row_dependent"]):
                    continue
                deps = [l for nm_u, (nm, l) in lv.items()
                        if _re.search(rf"(?i)\bO\.{_re.escape(nm)}\b",
                                      r["sql"])]
                level = 1 + max(deps, default=0)
                safe = _re.sub(r"[^A-Za-z0-9_]", "_", f.name)
                wired.setdefault(id(q), {})[f.name.upper()] = (safe, level)
                byq.setdefault(id(q), (q, []))[1].append((f, r["sql"], level))
                cands.remove(item)
                progress = True
                break
        if not progress:
            break
    for q, triples in byq.values():
        sql = (q.sql or "").rstrip().rstrip(";")
        for level in range(1, max(t[2] for t in triples) + 1):
            sels = ",\n  ".join(
                f"{s} AS {_re.sub(r'[^A-Za-z0-9_]', '_', f.name)}"
                for f, s, l in triples if l == level)
            if sels:
                sql = "SELECT O.*,\n  " + sels + "\nFROM (\n" + sql + "\n) O"
        q.sql = sql
        for f, _s, _l in triples:
            q.items.append(_DI(name=f.name,
                               datatype=getattr(f, "return_type", "")
                               or "vchar2"))
            f.wired_as_column = True
        q.add_warning(
            f"{len(triples)} formula(s) VB cannot compute translated to SQL "
            f"columns of this query: "
            + ", ".join(f.name for f, _s, _l in triples) + ".")


def convert(xml_bytes: bytes, target_db: str = "oracle",
            images: Optional[Dict[str, Any]] = None,
            extra_param_names: Optional[Iterable[str]] = None,
            deep_verify: bool = False,
            label_overrides: Optional[Dict[str, str]] = None
            ) -> Dict[str, Any]:
    """End-to-end conversion. Returns a dict ready to ship to the frontend.

    Parameters
    ----------
    xml_bytes:
        The Oracle Reports XML payload.
    target_db:
        Which RDL backend variant to emit. ``"oracle"`` (default) preserves
        the original Oracle SQL inside <CommandText> with ``:P_PARAM`` bind
        vars and emits an ``OracleClient`` DataProvider so the user can host
        the report in SSRS but still query their Oracle backend. ``"sqlserver"``
        emits the translated T-SQL with ``@P_PARAM`` bind vars and a ``SQL``
        DataProvider, which is the legacy behavior.
    images:
        Optional user-uploaded images: {slot_name_or_*: (mime, base64)}.
        Merged with any images embedded in the Oracle export itself; both
        end up as RDL <EmbeddedImages> AND in the HTML mockup.
    """
    target_db = (target_db or "oracle").lower()
    if target_db not in ("oracle", "sqlserver"):
        target_db = "oracle"

    parsed: ParsedReport = parse_oracle_xml(xml_bytes)
    # EMPTY-PARSE GATE (wild-corpus): a document that parses but yields no
    # data model, no layout, and no parameters is not a convertible report
    # — without this, every crash-safety fallback compounds into a
    # confident empty RDL with a vacuous fidelity of 1.0. NEVER raise
    # (crash-safety contract) — the verdict/fidelity are forced honest
    # after the pipeline runs (see _unsupported_note below).
    _unsupported_note = ""
    if (not (parsed.queries or []) and not (parsed.layout or [])
            and not (parsed.parameters or [])):
        _unsupported_note = (
            "The XML parsed but contains no data model, layout, or "
            "parameters — it is not a convertible Oracle Reports "
            "definition."
            + (f" Parser notes: {'; '.join(parsed.warnings[:3])}"
               if parsed.warnings else ""))
    if images:
        _merge_user_images(parsed, images)

    # Bilingual / RTL layouts: per-object direction, logical start/end
    # resolved per object, caption/field pairs put in reading order. Before
    # the RDL and the preview read the geometry.
    try:
        from .bidi import prepare as _bidi_prepare
        _bidi_prepare(parsed)
    except Exception:  # noqa: BLE001
        pass

    # Report-local PL/SQL packages / functions: parsed and translated once,
    # then visible to every formula translation (VB: Code.X(...), SQL:
    # inlined) for the rest of this conversion.
    try:
        from .translators.plsql_package import activate, library_for_report
        activate(library_for_report(parsed))
    except Exception:  # noqa: BLE001
        pass

    # CURSOR FORMULAS -> REAL COLUMNS: a single-fetch CF_ cursor keyed on
    # current-row binds translates to a scalar correlated subquery appended
    # to its owning query (wrapped as SELECT O.*, (...) AS CF_X FROM (orig)
    # O — the alias makes outer correlation unambiguous). The formula then
    # COMPUTES from the real dataset instead of shipping a NULL stub.
    try:
        import re as _re
        from .translators.plsql_formula import cursor_formula_to_subquery
        from .models import DataItem as _DI
        _pn = [p.name for p in (parsed.parameters or []) if p.name]
        _byq: Dict[int, Any] = {}
        for _f in (parsed.formulas or []):
            if getattr(_f, "agg_function", "") or \
                    getattr(_f, "wired_as_column", False):
                continue
            _b = getattr(_f, "plsql_body", "") or ""
            if "cursor" not in _b.lower() or not (_f.name or "").strip():
                continue
            for _q in (parsed.queries or []):
                _cols = [it.name for it in (_q.items or []) if it.name]
                _sub = cursor_formula_to_subquery(_b, _cols, _pn)
                if _sub and "O." in _sub:
                    _byq.setdefault(id(_q), (_q, []))[1].append((_f, _sub))
                    break
        for _q, _pairs in _byq.values():
            _sels = ",\n  ".join(
                f"{s} AS {_re.sub(r'[^A-Za-z0-9_]', '_', f.name)}"
                for f, s in _pairs)
            _q.sql = ("SELECT O.*,\n  " + _sels + "\nFROM (\n"
                      + (_q.sql or "").rstrip().rstrip(";") + "\n) O")
            for _f, _s in _pairs:
                _q.items.append(_DI(name=_f.name))
                _f.wired_as_column = True
            _q.add_warning(
                f"{len(_pairs)} cursor formula(s) translated to correlated "
                f"subquery columns (first-fetch semantics preserved via "
                f"KEEP DENSE_RANK FIRST).")
    except Exception:  # noqa: BLE001 -- cursor wiring must never sink convert
        pass

    if target_db == "oracle":
        try:
            _wire_lookup_formulas(parsed)
        except Exception:  # noqa: BLE001 -- formula wiring must never sink convert
            pass

    # Drill-through TARGET parameters the caller (e.g. a parent report linking
    # to this one as a sub-report) forwards. Declare each as a HIDDEN parameter
    # if the report doesn't already -- an undeclared target parameter is a hard
    # SSRS error the instant the parent's <Drillthrough> link is clicked.
    if extra_param_names:
        from .models import ReportParameter
        _have = {(p.name or "").upper() for p in (parsed.parameters or [])}
        for _p in extra_param_names:
            if _p and _p.upper() not in _have:
                parsed.parameters.append(
                    ReportParameter(name=_p, label=_p, display=False))
                _have.add(_p.upper())

    # Translation (Oracle SQL/PLSQL -> T-SQL) is an enhancement; a failure must
    # not sink the conversion -- the original Oracle SQL still passes through.
    try:
        translate_report(parsed)
    except Exception:  # noqa: BLE001
        pass

    # RDL generation + preview render are wrapped so an unfamiliar layout
    # degrades to a clear note + minimal-but-valid output instead of crashing.
    conversion_error = None
    try:
        rdl_xml = generate_rdl(parsed, target_db=target_db)
    except Exception as e:  # noqa: BLE001
        conversion_error = f"RDL generation: {type(e).__name__}: {e}"
        rdl_xml = _fallback_rdl(parsed, conversion_error)

    # Bursting (Oracle distribution) is decided HERE, before any audit,
    # because a bursting report's RDL gains one hidden parameter and one
    # dataset filter (burst_pack.inject_burst_key_filter) -- the per-key
    # switch the Burst Pack driver sets. Injecting first means every rail
    # below (preflight, publish, no-prompt, bind contract) judges the RDL
    # that is actually downloaded. The SQL is never touched.
    bursting_info = {"is_bursting": False}
    _burst_meta = {}
    if conversion_error is None:
        try:
            bursting_info = detect_bursting(parsed)
            # A drill-through-only report (hyperlink to a child report,
            # no distribution markers) is NOT bursting -- it is a sub-report
            # link. Suppress the flag so the user gets the Sub-Reports tab.
            if bursting_info.get("is_bursting") and is_drillthrough_only(parsed):
                bursting_info = {
                    "is_bursting": False,
                    "evidence": bursting_info.get("evidence", []) + [
                        "reclassified as drill-through (hyperlink to child report, no distribution markers)",
                    ],
                    "reclassified_as": "drillthrough",
                }
            if bursting_info.get("is_bursting"):
                from .burst_pack import inject_burst_key_filter
                rdl_xml, _burst_meta = inject_burst_key_filter(rdl_xml, bursting_info)
                bursting_info["bind_parameter"] = _burst_meta.get("bind_parameter")
                bursting_info["filter_injected"] = bool(_burst_meta.get("injected"))
                bursting_info["filter_reason"] = _burst_meta.get("reason", "")
        except Exception as e:  # noqa: BLE001 -- never sink a convert
            bursting_info = {"is_bursting": False, "error": f"{type(e).__name__}: {e}"}
    # Declared tokens that resolved to nothing renderable. Captured HERE,
    # immediately after the build that produced them, because later passes
    # (mockup, sub-report) resolve against the same report object. Skipped
    # when generation RAISED: the findings are confirmed against the
    # finished document, and a build that never finished has none to
    # confirm against -- reporting the raw candidates would be a guess.
    _blank_tokens = []
    if conversion_error is None:
        try:
            from .generators.rdl import blank_token_findings
            _blank_tokens = blank_token_findings(parsed)
        except Exception:  # noqa: BLE001 -- an audit must never sink convert
            _blank_tokens = []
    # Render BOTH preview modes so the UI can toggle between
    # frontend (filled with sample data) and backend (Report
    # Builder skeleton with field-name placeholders).
    try:
        mockup_html = render_mockup(parsed, mode="frontend")
    except Exception as e:  # noqa: BLE001
        mockup_html = _fallback_preview(parsed, f"{type(e).__name__}: {e}")
    try:
        mockup_backend_html = render_mockup(parsed, mode="backend")
    except Exception as e:  # noqa: BLE001
        mockup_backend_html = _fallback_preview(parsed, f"{type(e).__name__}: {e}")

    # Validation: T-SQL static + RDL structural
    validation_issues = validate_report(parsed, target_db=target_db)
    rdl_issues = []
    try:
        rdl_issues = validate_rdl(rdl_xml, target_db=target_db)
    except Exception as e:  # noqa: BLE001
        rdl_issues = [{"severity": "warning", "rule": "rdl.check_failed",
                       "message": f"RDL validator raised {type(e).__name__}: {e}",
                       "element": None}]

    # Deployment checklist
    deployment_checklist = build_checklist(parsed, rdl_xml, validation_issues + rdl_issues)

    # Audit trail (every translation decision)
    audit_trail = []
    try:
        audit_trail = build_audit_trail(parsed)
    except Exception as e:  # noqa: BLE001
        audit_trail = [{"step": 0, "stage": "audit", "scope": "audit",
                        "rule": "audit.failed",
                        "before": "", "after": "",
                        "rationale": f"audit raised {type(e).__name__}: {e}"}]

    # Fidelity report -- source->RDL coverage so the user knows EXACTLY what
    # was preserved vs what still needs manual wiring (the faithfulness
    # counterpart to the upload-safety preflight).
    try:
        fidelity_report = build_fidelity_report(parsed, rdl_xml)
    except Exception as e:  # noqa: BLE001
        fidelity_report = {"score": None, "summary": "",
                           "categories": {}, "needs_attention": [],
                           "error": f"{type(e).__name__}: {e}"}

    # Sub-report (drill-through) detection. Surface to the frontend
    # so the Sub-Reports tab can list each detected link with a
    # per-link artifact drop zone.
    subreport_links = []
    try:
        subreport_links = detect_subreport_links(parsed)
    except Exception as e:  # noqa: BLE001
        subreport_links = []

    # Bursting artifacts for the UI (detection + the RDL injection already
    # happened right after generation, see above).
    try:
        if bursting_info.get("is_bursting"):
            from .burst_pack import prepare as _prepare_burst_pack
            try:
                setattr(parsed, "_o2s_rdl_xml", rdl_xml)
            except Exception:  # noqa: BLE001
                pass
            _pack = _prepare_burst_pack(parsed.name or "report", rdl_xml, bursting_info)
            bursting_info["burst_query"] = _pack["burst_list_sql"]
            bursting_info["email_burst_query"] = _pack["burst_list_sql"]
            bursting_info["burst_list_rdl"] = _pack["burst_list_rdl"] or ""
            bursting_info["burst_list_columns"] = _pack["columns"]
            bursting_info["filename_pattern_normalized"] = _pack["meta"].get("pattern")
            bursting_info["powershell_script"] = _pack["driver"]
            bursting_info["email_powershell_script"] = _pack["driver"]
            bursting_info["email_config_template"] = _pack["config_json"]
            bursting_info["service_account_checklist"] = _pack["checklist"]
            bursting_info["readme"] = _pack["readme"]
    except Exception as e:  # noqa: BLE001
        bursting_info["artifact_error"] = f"{type(e).__name__}: {e}"

    preflight = preflight_audit(rdl_xml, target_db=target_db)
    # PUBLISH-TIME SEMANTICS. The rules Report Server enforces when it
    # COMPILES the definition at upload, which neither the XSD nor a local
    # render can see: the XSD encodes shape ("a Tablix MAY carry a
    # DataSetName"), never meaning ("...but a nested one is ignored, so the
    # fields inside it must belong to the CONTAINER's dataset"), and
    # ReportViewer is strictly MORE FORGIVING than the server -- it ignores
    # a nested region's DataSetName, evaluates an undeclared field as
    # Nothing, and evaluates a Lookup nested inside another Lookup. All
    # three are refused at publish.
    #
    # The repo's own gate runs this rule engine over every corpus source,
    # but a gate only protects the repo. The person who uploads the RDL is
    # running THIS function on a report no gate has ever seen, so the
    # verdict they read before downloading has to carry the same finding --
    # a report that bounces at upload is project-fatal error #1, and it
    # bounced once already because the pre-download verdict said READY.
    # BLOCKER: the server will refuse the file outright.
    try:
        from .validators.publish_semantics import audit_publish_semantics
        _pv = (audit_publish_semantics(rdl_xml) or {}).get("violations") or []
        # The file the operator DOWNLOADS is not rdl_xml: every download
        # route runs the deploy transforms first (each sub-report
        # drill-through becomes a URL <Hyperlink> that inlines the
        # drill-through's row expressions -- with or without a server URL).
        # Audit THAT form too, so a violation that only exists once the
        # link is a hyperlink reaches this verdict. Measured: a customer's
        # sub-report read clean here and bounced at the server on exactly
        # such a hyperlink ("The Hyperlink expression for the text box ...
        # refers to the field ...").
        try:
            from .rdl_postprocess import deploy_transforms
            _pv_deployed = (audit_publish_semantics(deploy_transforms(rdl_xml))
                            or {}).get("violations") or []
        except Exception:  # noqa: BLE001 - the raw audit above still stands
            _pv_deployed = []
        _pv_seen = {(str(v.get("rule")), str(v.get("where"))) for v in _pv}
        _pv = list(_pv) + [v for v in _pv_deployed
                           if (str(v.get("rule")), str(v.get("where")))
                           not in _pv_seen]
        if _pv:
            preflight = dict(preflight)
            _iss = list(preflight.get("issues") or [])
            for _v in _pv[:50]:
                _iss.append({
                    "severity": "BLOCKER",
                    "rule": "rdl." + str(_v.get("rule") or "publish"),
                    "message": (
                        f"<{_v.get('where')}> {_v.get('message')} "
                        f"— Report Server REJECTS this at upload. It is not "
                        f"visible to a local render: the engine evaluates it "
                        f"and paints a page."),
                })
            preflight["issues"] = _iss
            preflight["verdict"] = "BLOCKER"
    except Exception:  # noqa: BLE001 - a validator must never sink convert()
        pass
    # REAL-GRAMMAR SQL validation. Every other check reasons about the
    # RDL; none of them ever asked whether the SQL we emit is SQL Oracle
    # would accept — and the render harness cannot tell, because it feeds
    # synthetic rows in by field name. Four classes of un-runnable SQL
    # reached production that way. Judged DIFFERENTIALLY (generated fails
    # to parse while the ORIGINAL parsed cleanly) so Oracle constructs the
    # grammar can't model never masquerade as findings. Degrades to "no
    # opinion" when the optional grammar backend is absent.
    try:
        _ds_sql = _dataset_command_texts(rdl_xml)
        _sql_issues = sql_differential_issues(parsed, _ds_sql,
                                              dialect=("tsql" if target_db
                                                       == "sqlserver"
                                                       else "oracle"))
        if _sql_issues:
            preflight = dict(preflight)
            preflight["issues"] = list(preflight.get("issues") or []) \
                + _sql_issues
            preflight["verdict"] = "BLOCKER"
    except Exception:  # noqa: BLE001 - a validator must never sink convert()
        pass
    # CONTENT-COVERAGE CONTRACT: name every visible source field whose
    # data did not reach the RDL. Content has vanished quietly before (a
    # title segment, a subtitle line, 21 margin fields, an entire header
    # frame); a field either lands in the artifact or the user is told it
    # did not. AMBER — a fidelity gap to disclose, not a reason to block
    # a report that otherwise deploys and runs.
    try:
        _cov = coverage_issues(parsed, rdl_xml)
        if _cov:
            preflight = dict(preflight)
            preflight["issues"] = list(preflight.get("issues") or []) + _cov
    except Exception:  # noqa: BLE001 - disclosure must never sink convert()
        pass
    # CHART/GRAPH DISCLOSURE. A declared <graph>/<rw:graph> is translated to a
    # real SSRS <Chart> from its own declaration (type, category/series/value
    # bindings, titles, legend, colours, box). Two things still have to be
    # said out loud, because a chart must never be silently dropped NOR
    # silently redrawn as something else:
    #   * a graph whose bindings resolve to nothing in any query is NOT built;
    #   * a DECLARED graph feature with no faithful RDL analog is DECLINED by
    #     name (the parser/generator record these on the chart record).
    try:
        _src_txt = xml_bytes.decode("utf-8", errors="replace")             if isinstance(xml_bytes, (bytes, bytearray)) else str(xml_bytes)
        import re as _re
        _chart_hits = _re.findall(
            r'<\s*(?:rw:)?(?:graph|chart)\b|fileFormat="ogd"|'
            r"oracle\.graphics", _src_txt, _re.I)
        if _chart_hits:
            _charts = list(getattr(parsed, "charts", None) or [])
            _built = [c for c in _charts if c.get("built")]
            _unbuilt = [c for c in _charts if not c.get("built")]
            _declined = []
            for _c in _charts:
                for _d in (_c.get("declined") or []):
                    if _d not in _declined:
                        _declined.append(_d)
            if not _charts:
                _msg = ("The source contains graph/chart markup that declares "
                        "no chart bindings — nothing was built from it. "
                        "Everything else converts normally.")
            elif _unbuilt:
                _msg = ("%d of %d declared graph/chart object(s) could NOT be "
                        "built: their category/value bindings do not resolve "
                        "to a column or summary of any query, so the chart "
                        "will not appear in the RDL. Everything else "
                        "converts normally."
                        % (len(_unbuilt), len(_charts)))
            else:
                _msg = ("%d declared graph/chart object(s) translated to SSRS "
                        "Chart(s) from the declared bindings — verify against "
                        "the source graph in Report Builder."
                        % len(_built))
            if _declined:
                _msg += (" Declared graph feature(s) with no faithful RDL "
                         "equivalent, NOT reproduced: " + "; ".join(_declined)
                         + ".")
            preflight = dict(preflight)
            preflight["issues"] = list(preflight.get("issues") or []) + [{
                "severity": "AMBER" if (_unbuilt or _declined) else "INFO",
                "rule": "source.chart_element",
                "message": _msg,
            }]
    except Exception:  # noqa: BLE001 - disclosure must never sink convert()
        pass

    # CROSS-TAB: an Oracle cross-tab behaviour the RDL Tablix construct
    # genuinely cannot express is DISCLOSED, never dropped in silence. The
    # generator measured the limit against the real report engine; see
    # declared_matrix_limits(). Informational only — the pivot itself is
    # emitted and uploads fine, so the verdict is untouched.
    try:
        from .generators.rdl import declared_matrix_limits
        _mx_limits = declared_matrix_limits(parsed)
        if _mx_limits:
            preflight = dict(preflight)
            preflight["issues"] = list(preflight.get("issues") or []) + [
                {"severity": "INFO", "rule": _l["rule"],
                 "message": _l["message"]} for _l in _mx_limits]
    except Exception:  # noqa: BLE001 - disclosure must never sink convert()
        pass

    # Honest verdict for PARTIAL Oracle artifacts (wild-corpus verified):
    # a customization overlay or a data-model-only export is not a full
    # report. Tell the user plainly instead of shipping a near-blank RDL
    # under a scary RED.
    source_kind = _classify_source_artifact(parsed)
    if source_kind:
        preflight = dict(preflight)
        preflight["source_kind"] = source_kind["kind"]
        preflight["source_kind_message"] = source_kind["message"]

    # UNRESOLVABLE DECLARED TOKENS. A boilerplate caption like "TOTAL &P_X"
    # whose token no parameter/column/translatable formula satisfies is
    # emitted as =Nothing so the page never shows raw "&P_X" ink -- but a
    # blanked caption and a caption that was never declared look identical
    # in the PDF, so without this the operator is never told a declaration
    # was dropped. AMBER on the established scale: the RDL opens, publishes
    # and renders, and no query or section fails at run time -- only
    # declared text is missing from the page (same class as a layout clip).
    try:
        if _blank_tokens:
            preflight = dict(preflight)
            _issues = list(preflight.get("issues", []))
            for _bt in _blank_tokens:
                _obj = _bt.get("object") or "report item"
                # name the Oracle-side object too when it differs, so the
                # operator can find the declaration as well as the textbox
                _src_obj = _bt.get("declared_object") or ""
                if _src_obj and _src_obj != _obj:
                    _obj = f"{_obj}, declared as {_src_obj}"
                _decl = _bt.get("declared_text") or ""
                _issues.append({
                    "severity": "AMBER",
                    "rule": "rdl.unresolved_token_blank",
                    "message": (
                        f"Token &{_bt.get('token')} in <{_obj}> could not be "
                        f"resolved to a parameter, dataset column or "
                        f"translatable formula; it renders BLANK (never as "
                        f"raw text). Supply the value at deploy time"
                        + (f' -- declared text: "{_decl}"' if _decl else "")
                        + (f". {_bt.get('note')}" if _bt.get("note") else ".")
                    ),
                })
            preflight["issues"] = _issues
            _sev = {"BLOCKER": 3, "RED": 2, "AMBER": 1}
            _worst = max((_sev.get(i.get("severity"), 0) for i in _issues),
                         default=0)
            preflight["verdict"] = {3: "BLOCKER", 2: "RED", 1: "AMBER",
                                    0: "READY"}[_worst]
    except Exception:  # noqa: BLE001 -- must never break a convert
        pass

    # Static layout audit: flag CanGrow=false textboxes whose declared content
    # can't fit (clip risk) -- the class the placeholder-data render is blind to.
    # Purely structural + data-independent. Surfaced as NON-BLOCKING AMBER notes
    # in the same pre-download verdict, never a BLOCKER (a clip is a fidelity nit,
    # not an upload/runtime failure). Wrapped so it can never sink a convert().
    try:
        _layout_flags = audit_layout(rdl_xml)
        if _layout_flags:
            preflight = dict(preflight)
            _issues = list(preflight.get("issues", []))
            for _lf in _layout_flags:
                _issues.append({
                    "severity": "AMBER",  # frontend only buckets BLOCKER/RED/AMBER
                    "rule": _lf.get("rule", "layout.height_overflow"),
                    "message": _lf.get("message", ""),
                })
            preflight["issues"] = _issues
            # Re-derive the worst verdict; AMBER lifts READY->AMBER but never
            # lowers an existing BLOCKER/RED.
            _sev = {"BLOCKER": 3, "RED": 2, "AMBER": 1}
            _worst = max((_sev.get(i.get("severity"), 0) for i in _issues), default=0)
            preflight["verdict"] = {3: "BLOCKER", 2: "RED", 1: "AMBER",
                                    0: "READY"}[_worst]
    except Exception:  # layout audit must never break a convert
        pass

    # Deep expression verification (opt-in via deep_verify). Compiles every
    # generated VB.NET expression -- and the report's own <Code> block --
    # through the real System.CodeDom VB compiler, the same compilation SSRS
    # performs at publish time. This catches the class of bug the static
    # preflight and the layout renderer are both blind to: an expression that
    # is syntactically invalid VB (bad IIf arity, trailing comma, unbalanced
    # parens, an undefined function, a leaked Oracle ||) renders as #Error in
    # real SSRS but passes a Fields!-reference check. Availability-gated and
    # wrapped so it can NEVER break a conversion: on a host without the
    # compiler (e.g. Linux CI) it is simply reported as not-run.
    if deep_verify:
        try:
            from .validators.vb_expr_check import check_rdl_expressions
            ev = check_rdl_expressions(rdl_xml, timeout=120)
            preflight = dict(preflight)
            preflight["expr_verify"] = {
                "available": bool(ev.get("available")),
                "summary": ev.get("summary", {}),
                "bad": [
                    {"location": b.get("location"), "expr": b.get("expr", "")[:160],
                     "error": (b.get("errors") or [""])[0][:200]}
                    for b in ev.get("bad", [])[:25]
                ],
            }
            # A non-compiling expression IS an upload-time blocker; merge each
            # into the issue list and re-derive the worst verdict. (No-op when
            # everything compiles, so existing clean reports are unaffected.)
            if ev.get("available") and ev.get("bad"):
                issues = list(preflight.get("issues", []))
                for b in ev["bad"][:25]:
                    err = (b.get("errors") or [""])[0]
                    issues.append({
                        "severity": "BLOCKER", "rule": "rdl.expr_compile",
                        "message": (
                            f"<{b.get('location')}> expression does not compile in "
                            f"VB.NET (SSRS renders #Error at run time): "
                            f"{b.get('expr', '')[:80]} -> {err[:140]}"),
                    })
                preflight["issues"] = issues
                _sev = {"BLOCKER": 3, "RED": 2, "AMBER": 1}
                _worst = max((_sev.get(i.get("severity"), 0) for i in issues), default=0)
                preflight["verdict"] = {3: "BLOCKER", 2: "RED", 1: "AMBER",
                                        0: "READY"}[_worst]
        except Exception:  # noqa: BLE001 -- deep verify must never sink a convert
            pass

    # UNEXPRESSIBLE-CORRELATION HONESTY. Some cross-dataset values have NO
    # legal SSRS expression (a linked chain more than one hop from the bound
    # dataset; an Oracle <summary> whose source column belongs to a deeper
    # child than its declared query). The generator leaves those BLANK
    # rather than shipping the two expressions that "work" locally and are
    # REFUSED by Report Server at publish — a nested Lookup ([AGGREF] "Only
    # one level of lookup is supported") or an aggregate scoped to a dataset
    # that does not declare the column ([SCOPE]). Neither is visible to any
    # local rail: ReportViewer renders both. So the decline is DISCLOSED
    # here — an operator who is not told a cell is blank on purpose has been
    # misled just as badly as one whose report bounced at upload.
    try:
        import re as _re2
        from .generators.rdl import correlation_declines
        for _d in (correlation_declines(parsed) or []):
            if not isinstance(preflight, dict):
                break
            preflight.setdefault("issues", []).append({
                "severity": "AMBER",
                "rule": "rdl.correlation_declined."
                        + _re2.sub(r"[^A-Za-z0-9_]", "_",
                                   _d.get("token", "")),
                "message": (
                    f"'{_d.get('token')}' (from {_d.get('wanted_dataset')}, "
                    f"referenced in the {_d.get('bound_dataset')} scope) is "
                    f"left BLANK on purpose: {_d.get('reason')}. To print it, "
                    f"add the correlating key column to "
                    f"{_d.get('wanted_dataset')}'s query so a single "
                    f"Lookup() can join it to {_d.get('bound_dataset')}, or "
                    f"render it in a subreport bound to its own dataset."),
            })
            if preflight.get("verdict") in (None, "READY"):
                preflight["verdict"] = "AMBER"
    except Exception:  # noqa: BLE001 -- disclosure must never sink a convert
        pass

    # LINKED-DETAIL HONESTY (wild-corpus: 5-link chains and parallel
    # sibling details silently lost rows — the child datasets existed but
    # nothing rendered them). A <link> child query whose dataset the RDL
    # never binds OR scopes is a RED verdict, not a footnote.
    try:
        import re as _re
        for _q in (parsed.queries or []):
            if not getattr(_q, "parent_group", "") or not (_q.items or []):
                continue
            _nm = _re.sub(r"[^A-Za-z0-9_]", "_", _q.name or "")
            if (_nm and rdl_xml
                    and f"<DataSetName>{_nm}</DataSetName>" not in rdl_xml
                    and f'"{_nm}")' not in rdl_xml):
                if isinstance(preflight, dict):
                    # AMBER, not RED: truth-verified reports legitimately
                    # carry linked aux queries whose rows Oracle's own
                    # output never printed — but the loss must be VISIBLE
                    # so a silently-dropped detail section (5-link chains)
                    # is never a surprise.
                    preflight.setdefault("issues", []).append({
                        "severity": "AMBER",
                        "rule": f"rdl.linked_detail_not_rendered.{_nm}",
                        "message": (
                            f"Linked detail query '{_q.name}' (child of "
                            f"{_q.parent_group}) is never bound to any data "
                            f"region — its detail rows will NOT render. "
                            f"Add a nested region or subreport for it, or "
                            f"confirm the data is intentionally unused."),
                    })
                    if preflight.get("verdict") in (None, "READY"):
                        preflight["verdict"] = "AMBER"
    except Exception:  # noqa: BLE001
        pass

    if _unsupported_note:
        # Force the verdict + fidelity honest on an unsupported/empty
        # source: everything downstream ran on crash-safety fallbacks and
        # the output is a shell, not a report.
        if isinstance(preflight, dict):
            preflight.setdefault("issues", []).insert(0, {
                "severity": "BLOCKER",
                "rule": "source.unsupported_kind",
                "message": _unsupported_note,
            })
            preflight["verdict"] = "BLOCKER"
        if isinstance(fidelity_report, dict):
            fidelity_report["score"] = 0.0
            fidelity_report.setdefault("needs_attention", []).append(
                _unsupported_note)

    # FIDELITY <-> PREFLIGHT CONSISTENCY (one story across surfaces): the
    # fidelity headline the UI presents is the WORST of the binding score
    # and the display-coverage axis. A report can be upload-READY with a
    # sub-1.0 headline (e.g. layout columns that never display) — without
    # this disclosure the verdict banner/badge said "0 findings" while the
    # fidelity card said 67%. Emit an INFO finding that names the measured
    # numbers whenever either axis is below the fidelity module's OWN
    # needs-attention threshold. Purely informational: the verdict is
    # NEVER changed by this block, and a full-coverage report gets nothing.
    try:
        if isinstance(preflight, dict) and isinstance(fidelity_report, dict):
            _fscore = fidelity_report.get("score")
            _fdisp = ((fidelity_report.get("categories") or {})
                      .get("layout_fields") or {}).get("display_coverage")
            _axes = [_v for _v in (_fscore, _fdisp)
                     if isinstance(_v, (int, float))]
            if _axes and min(_axes) < _FIDELITY_ATTENTION:
                _parts = []
                if isinstance(_fscore, (int, float)) \
                        and _fscore < _FIDELITY_ATTENTION:
                    _parts.append(f"source binding {round(_fscore * 100)}%")
                if isinstance(_fdisp, (int, float)) \
                        and _fdisp < _FIDELITY_ATTENTION:
                    _parts.append(
                        f"layout display coverage {round(_fdisp * 100)}%")
                preflight = dict(preflight)
                preflight["issues"] = list(preflight.get("issues") or []) + [{
                    "severity": "INFO",
                    "rule": "fidelity.needs_attention",
                    "message": (
                        f"Conversion fidelity headline is "
                        f"{round(min(_axes) * 100)}% "
                        f"({'; '.join(_parts)}) — below full coverage. The "
                        f"report still uploads and runs, but part of the "
                        f"source did not reach the output 1:1. The "
                        f"Conversion fidelity card (Extras tab) lists the "
                        f"exact items."),
                }]
    except Exception:  # noqa: BLE001 - disclosure must never sink convert()
        pass

    # GENERIC LABEL OVERRIDES: any literal label the generator produced
    # (report/band titles, cover-hyperlink text, bundle titles a bare-SQL
    # source can't know) is overridable by textbox name — or 'title'. The
    # inventory ships in the result so any UI can offer a generic editor;
    # nothing here is scenario-specific.
    overridable_labels = []
    try:
        from .generators.rdl import (collect_overridable_labels,
                                     apply_label_overrides)
        if label_overrides:
            rdl_xml, _applied = apply_label_overrides(rdl_xml,
                                                      label_overrides)
            for _nm, _old, _new in _applied:
                if _old and mockup_html:
                    mockup_html = mockup_html.replace(
                        f">{_old}<", f">{_new}<")
        overridable_labels = collect_overridable_labels(rdl_xml)
    except Exception:  # noqa: BLE001
        pass

    return {
        "report": parsed.to_dict(),
        "rdl_xml": rdl_xml,
        "conversion_error": conversion_error,
        "oracle_xml": parsed.raw_xml,
        "mockup_html": mockup_html,
        "overridable_labels": overridable_labels,
        "mockup_backend_html": mockup_backend_html,
        "validation_issues": validation_issues,
        "rdl_issues": rdl_issues,
        "deployment_checklist": deployment_checklist,
        "audit_trail": audit_trail,
        "fidelity_report": fidelity_report,
        "preflight": preflight,
        "bursting": bursting_info,
        "target_db": target_db,
        "subreport_links": subreport_links,
        "image_slots": _image_slots(parsed),
    }


__all__ = ["convert", "run_query"]
