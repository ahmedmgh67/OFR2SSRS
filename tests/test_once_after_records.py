"""Content declared below the record's repeating frame prints ONCE.

Oracle's frame can hold the record repeating frame and, below it, lists
over queries the record does not link to, plus totals frames. That frame
prints once: every record, then everything below the records. The
per-record body used to repeat those lists inside every record, outside
their dataset's scope, so every value printed blank (=Nothing).
"""
from __future__ import annotations

import re
from pathlib import Path

from converter import convert

ROOT = Path(__file__).resolve().parents[1]


def _rdl():
    return convert((ROOT / "prueba_PRR0402G.xml").read_bytes())["rdl_xml"]


def test_unlinked_lists_become_their_own_regions_after_the_records():
    rdl = _rdl()
    names = re.findall(r'<Tablix Name="([^"]+)">', rdl)
    assert names[0] == "Tablix_Record"
    after = {n: re.search(rf'<Tablix Name="{n}">.*?<DataSetName>([^<]+)'
                          r"</DataSetName>", rdl, re.S).group(1)
             for n in names[1:]}
    assert sorted(after.values()) == ["Q_op_fl", "Q_op_ind"]


def test_after_lists_bind_their_own_columns():
    rdl = _rdl()
    for ds, col in (("Q_op_fl", "num_tramite3"), ("Q_op_ind", "num_tramite4")):
        tab = re.search(rf'<Tablix Name="Tablix_After_\d+">(?:(?!</Tablix>).)*?'
                        rf"<DataSetName>{ds}</DataSetName>", rdl, re.S)
        assert tab, ds
        assert f"=Fields!{col}.Value" in tab.group(0)


def test_record_holds_no_unlinked_list_and_no_blank_values():
    rdl = _rdl()
    rec = re.search(r'<Tablix Name="Tablix_Record">.*?</Tablix>', rdl,
                    re.S).group(0)
    assert "num_tramite3" not in rec and "num_tramite4" not in rec
    assert "<Value>=Nothing</Value>" not in rec


def test_records_followed_by_lists_are_not_one_per_page():
    rec = re.search(r'<Tablix Name="Tablix_Record">.*?</Tablix>', _rdl(),
                    re.S).group(0)
    det = re.search(r'<Group Name="Details_Record"\s*(/>|>.*?</Group>)', rec,
                    re.S).group(0)
    assert "<PageBreak>" not in det


def test_report_end_total_is_emitted_once():
    assert _rdl().count("Total Deuda Indirecta") == 1
