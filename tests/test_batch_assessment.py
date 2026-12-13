"""Batch migration + Migration Assessment + licensing seam."""
from __future__ import annotations

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from converter.batch import (  # noqa: E402
    batch_convert, build_assessment_html, build_batch_zip)

FIXTURES = ROOT / "tests" / "fixtures"


def _items():
    out = []
    for p in [FIXTURES / "source_of_truth" / "letter" / "source.xml",
              FIXTURES / "subreports" / "SAMPLE_DRILLTHROUGH.xml"]:
        if p.exists():
            out.append((p.name, p.read_bytes()))
    if len(out) < 2:
        pytest.skip("fixtures missing")
    return out


def test_batch_converts_and_scores_each_report():
    batch = batch_convert(_items())
    rs = batch["results"]
    assert len(rs) == 2
    for r in rs:
        assert r["ok"], r.get("error")
        assert r["effort"] in ("automatic", "light-touch", "assisted", "manual")
        assert r["verdict"] == "READY"
        assert "<Report" in r["rdl_xml"]
        # the never-prompt invariant holds in batch mode too
        assert "<Value /></DefaultValue>" not in r["rdl_xml"]


def test_assessment_html_and_zip():
    batch = batch_convert(_items())
    html = build_assessment_html(batch)
    assert "Migration Assessment" in html
    for r in batch["results"]:
        assert r["name"] in html
    blob = build_batch_zip(batch)
    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = set(zf.namelist())
    assert "ASSESSMENT.html" in names
    assert "assessment.json" in names
    rdls = [n for n in names if n.startswith("rdl/") and n.endswith(".rdl")]
    assert len(rdls) == 2
    meta = json.loads(zf.read("assessment.json"))
    assert len(meta["results"]) == 2
    assert all("rdl_xml" not in r for r in meta["results"])


def test_batch_limit_locks_overflow(monkeypatch):
    monkeypatch.setenv("O2S_BATCH_LIMIT", "1")
    batch = batch_convert(_items())
    assert len(batch["results"]) == 1
    assert len(batch["locked"]) == 1
    html = build_assessment_html(batch)
    assert "batch limit" in html


def test_batch_endpoint_e2e(monkeypatch):
    monkeypatch.delenv("O2S_BATCH_LIMIT", raising=False)
    from app import app
    app.config["TESTING"] = True
    with app.test_client() as client:
        data = {"files": [(io.BytesIO(b), n) for n, b in _items()],
                "shared_ds_path": "/DS/Batch"}
        r = client.post("/api/batch", data=data,
                        content_type="multipart/form-data")
        assert r.status_code == 200, r.get_data(as_text=True)[:300]
        j = r.get_json()
        assert len(j["results"]) == 2
        assert all("rdl_xml" not in row for row in j["results"])
        d = client.get("/api/download/batch-pack")
        assert d.status_code == 200
        zf = zipfile.ZipFile(io.BytesIO(d.data))
        rdl_name = next(n for n in zf.namelist() if n.endswith(".rdl"))
        rdl = zf.read(rdl_name).decode("utf-8")
        # session data source binding applied to batch artifacts too
        assert "<DataSourceReference>/DS/Batch</DataSourceReference>" in rdl


def test_rdf_only_bundle_gets_rwconverter_hint():
    from converter.ingest import convert_bundle
    out = convert_bundle([("LEGACY.rdf", b"\x00\x01binarygarbage")])
    assert out.get("error") == "no_convertible_artifacts"
    assert "rwconverter" in (out.get("rdf_hint") or "")


def test_a_failed_blank_measure_is_named_not_shown_as_a_clean_render():
    """A measurement that FAILED must not read as a report with no blanks.

    ``_measure_pdf`` reports ``blank_pages: []`` when the shared strict
    measure raises -- the exact value a clean render produces -- so the
    assessment sheet used to print the same "rendered, N pages" line either
    way. The blank measure now raises loudly on a fault (see
    ``blank_measure.InkMeasurementError``), and this is the caller that has to
    say so rather than absorb it.
    """
    clean = {"results": [{"name": "A", "ok": True, "verdict": "READY",
                          "effort": "automatic", "render_ok": True,
                          "pages": 4, "blank_pages": []}],
             "rendered": True, "tier": "community"}
    broke = {"results": [{"name": "A", "ok": True, "verdict": "READY",
                          "effort": "automatic", "render_ok": True,
                          "pages": None, "blank_pages": [],
                          "measure_error": "InkMeasurementError: boom"}],
             "rendered": True, "tier": "community"}

    assert "BLANK MEASURE FAILED" not in build_assessment_html(clean)
    html = build_assessment_html(broke)
    assert "BLANK MEASURE FAILED" in html
    assert "InkMeasurementError" in html


def _engine_missing(monkeypatch):
    """No ReportViewer DLLs (a fresh pip install on Windows), and no real
    render."""
    sys.path.insert(0, str(ROOT / "tools" / "renderlab"))
    import render
    import converter.batch as batch_mod
    monkeypatch.setattr(render, "lib_ready", lambda: False)
    monkeypatch.setattr(render, "engine_host_available", lambda: True)
    monkeypatch.setattr(batch_mod, "_renderlab", lambda: (None, False))


def test_batch_render_fetches_the_engine_like_preview_does(monkeypatch):
    """Ticking "render each one" must download the engine when it is missing,
    exactly as the single-report Preview does -- not silently skip it."""
    monkeypatch.delenv("O2S_BATCH_LIMIT", raising=False)
    _engine_missing(monkeypatch)
    import app as app_mod
    calls = []
    monkeypatch.setattr(app_mod, "_autofetch_render_engine",
                        lambda: calls.append(1))
    with app_mod.app.test_client() as client:
        data = {"files": [(io.BytesIO(b), n) for n, b in _items()],
                "render": "1"}
        r = client.post("/api/batch", data=data,
                        content_type="multipart/form-data")
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert calls == [1]
    j = r.get_json()
    assert j["rendered"] is False
    assert j["render_note"], "a skipped render must say why"


def test_batch_render_never_fetches_where_the_engine_cannot_run(monkeypatch):
    """No PowerShell (macOS/Linux): the engine can never start, so a 30 MB
    download would be wasted -- skip it and still say why nothing rendered."""
    monkeypatch.delenv("O2S_BATCH_LIMIT", raising=False)
    _engine_missing(monkeypatch)
    import render
    monkeypatch.setattr(render, "engine_host_available", lambda: False)
    import app as app_mod
    calls = []
    monkeypatch.setattr(app_mod, "_autofetch_render_engine",
                        lambda: calls.append(1))
    with app_mod.app.test_client() as client:
        data = {"files": [(io.BytesIO(b), n) for n, b in _items()],
                "render": "1"}
        r = client.post("/api/batch", data=data,
                        content_type="multipart/form-data")
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert calls == []
    assert r.get_json()["render_note"]


def test_batch_without_render_does_not_fetch(monkeypatch):
    _engine_missing(monkeypatch)
    import app as app_mod
    calls = []
    monkeypatch.setattr(app_mod, "_autofetch_render_engine",
                        lambda: calls.append(1))
    with app_mod.app.test_client() as client:
        data = {"files": [(io.BytesIO(b), n) for n, b in _items()]}
        r = client.post("/api/batch", data=data,
                        content_type="multipart/form-data")
    assert r.status_code == 200
    assert calls == []
    assert not r.get_json().get("render_note")


def test_batch_convert_names_why_it_did_not_render(monkeypatch):
    _engine_missing(monkeypatch)
    out = batch_convert(_items(), render=True)
    assert out["rendered"] is False
    assert "engine" in out["render_note"].lower()
    assert batch_convert(_items(), render=False).get("render_note") is None


_FAKE_PDF = b"%PDF-1.4\n% fake engine output\n%%EOF\n"


def _engine_renders(monkeypatch):
    """A working engine: writes a PDF where render_rdl is told to."""
    import converter.batch as batch_mod

    def fake_render(rdl_path, out_pdf, rows=3):
        Path(out_pdf).write_bytes(_FAKE_PDF)
        return {"ok": True, "pdf": str(out_pdf), "log": "", "mode": "expression"}

    monkeypatch.setattr(batch_mod, "_renderlab", lambda: (fake_render, True))
    monkeypatch.setattr(batch_mod, "_measure_pdf",
                        lambda *a, **k: {"pages": 1, "blank_pages": []})


def test_batch_keeps_each_rendered_pdf_in_the_pack(monkeypatch):
    _engine_renders(monkeypatch)
    items = _items()
    items.append(("dup/" + items[0][0], items[0][1]))     # same stem twice
    batch = batch_convert(items, render=True)
    stems = [r["file_stem"] for r in batch["results"]]
    assert len(set(stems)) == len(stems), stems
    zf = zipfile.ZipFile(io.BytesIO(build_batch_zip(batch)))
    names = zf.namelist()
    for s in stems:
        assert f"pdf/{s}.pdf" in names, names
        assert f"rdl/{s}.rdl" in names, names
        assert zf.read(f"pdf/{s}.pdf") == _FAKE_PDF
    html = zf.read("ASSESSMENT.html").decode("utf-8")
    for s in stems:
        assert f'href="pdf/{s}.pdf"' in html
    meta = json.loads(zf.read("assessment.json"))
    assert all("pdf_bytes" not in r for r in meta["results"])


def test_batch_without_render_has_no_pdf_folder(monkeypatch):
    batch = batch_convert(_items(), render=False)
    names = zipfile.ZipFile(io.BytesIO(build_batch_zip(batch))).namelist()
    assert not any(n.startswith("pdf/") for n in names)
    assert "pdf/" not in build_assessment_html(batch)


def test_batch_endpoint_json_carries_no_pdf_bytes(monkeypatch):
    _engine_renders(monkeypatch)
    import app as app_mod
    monkeypatch.setattr(app_mod, "_autofetch_render_engine", lambda: None)
    with app_mod.app.test_client() as client:
        data = {"files": [(io.BytesIO(b), n) for n, b in _items()],
                "render": "1"}
        r = client.post("/api/batch", data=data,
                        content_type="multipart/form-data")
        assert r.status_code == 200, r.get_data(as_text=True)[:300]
        j = r.get_json()
        assert all("pdf_bytes" not in row for row in j["results"])
        assert all(row.get("has_pdf") for row in j["results"])
        pack = client.get("/api/download/batch-pack")
        names = zipfile.ZipFile(io.BytesIO(pack.data)).namelist()
        assert sum(n.startswith("pdf/") for n in names) == 2
