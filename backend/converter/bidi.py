"""Per-object text direction for bilingual (Arabic/Hebrew + Latin) reports.

A report is not "RTL" or "LTR" as a whole: a bilingual form prints Arabic
captions beside English ones, and a data field prints whatever the row
holds.  So direction is decided per object:

* a static caption takes the direction of its own first strong letter;
* a data field takes the direction of the caption that labels it (for
  alignment), and its run-time value decides its reading order in the RDL;
* objects with no strong letter (numbers, punctuation) follow the report's
  predominant direction.

Oracle's justify="start"/"end" are LOGICAL, so they resolve per object:
start is the right edge of a right-to-left object.

LABEL / FIELD ORDER.  A caption precedes its value in reading order: an
English caption sits LEFT of its field, an Arabic caption RIGHT of it.  A
pair laid out the other way round (an Arabic caption on the left of its
field, typically after a layout was copied from the English version) is
mirrored inside its own horizontal span, so the pair keeps its footprint
and its gap.  A field captioned on both sides in both scripts
(``Name: [____] :الاسم``) is already correct and never touched.

Public API:
    strong_dir(text) -> "rtl" | "ltr" | None
    prepare(report)  -- idempotent: annotate directions, fix pair order
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

RTL_CHAR = re.compile(
    "[֐-׿؀-ۿ܀-ݏݐ-ݿࢠ-ࣿ"
    "יִ-﷿ﹰ-﻿]")
LTR_CHAR = re.compile("[A-Za-zÀ-ɏͰ-ϿЀ-ӿ]")
_TOKEN = re.compile(r"&<?[A-Za-z_][\w$#]*>?")
RTL_CODEPAGES = ("windows-1256", "iso-8859-6", "windows-1255", "iso-8859-8",
                 "iso-8859-8-i", "cp1256", "cp1255", "x-mac-arabic",
                 "x-mac-hebrew")

# geometry tolerances (inches)
_MAX_GAP = 2.0
_MAX_LINE_H = 0.8
_MAX_CAPTION_LEN = 60


def strong_dir(text) -> Optional[str]:
    """Direction of the first strong letter (``&TOKEN`` references skipped);
    None when the text has none."""
    for ch in _TOKEN.sub(" ", text or ""):
        if RTL_CHAR.match(ch):
            return "rtl"
        if LTR_CHAR.match(ch):
            return "ltr"
    return None


def _walk(report):
    def rec(node, depth=0):
        yield node
        for c in (getattr(node, "children", None) or []):
            yield from rec(c, depth + 1)
    for s in (getattr(report, "layout", None) or []):
        yield from rec(s)


def _caption_texts(report):
    for node in _walk(report):
        for f in (getattr(node, "fields", None) or []):
            if (getattr(f, "kind", "") or "") == "text":
                yield getattr(f, "text", "") or ""
    for p in (getattr(report, "parameters", None) or []):
        yield getattr(p, "label", "") or ""


def _declared_codepage(report) -> str:
    raw = (getattr(report, "raw_xml", "") or "")[:300]
    m = re.search(r'encoding\s*=\s*["\']([^"\']+)', raw)
    return m.group(1).strip().lower() if m else ""


def report_default_rtl(report) -> bool:
    """The report's PREDOMINANT direction: an Arabic/Hebrew code page, or
    captions that are mostly right-to-left."""
    if _declared_codepage(report) in RTL_CODEPAGES:
        return True
    rtl = ltr = 0
    for t in _caption_texts(report):
        d = strong_dir(t)
        if d == "rtl":
            rtl += 1
        elif d == "ltr":
            ltr += 1
    return rtl > 0 and rtl >= ltr


def report_has_rtl(report) -> bool:
    """Any right-to-left content at all (an RTL or a bilingual report)."""
    if _declared_codepage(report) in RTL_CODEPAGES:
        return True
    return any(RTL_CHAR.search(t or "") for t in _caption_texts(report))


# ---------------------------------------------------------------------------
# label / field pairing
# ---------------------------------------------------------------------------
def _is_caption(f) -> bool:
    if (getattr(f, "kind", "") or "") != "text" or not getattr(f, "visible", True):
        return False
    t = (getattr(f, "text", "") or "").strip()
    if not t or "\n" in t or len(t) > _MAX_CAPTION_LEN or "&" in t:
        return False
    return strong_dir(t) is not None and _line_sized(f)


def _is_value(f) -> bool:
    return ((getattr(f, "kind", "") or "") == "field"
            and getattr(f, "visible", True) and _line_sized(f))


def _line_sized(f) -> bool:
    h = float(getattr(f, "height", 0) or 0)
    w = float(getattr(f, "width", 0) or 0)
    return 0 < h <= _MAX_LINE_H and w > 0


def _same_line(a, b) -> bool:
    ay, ah = float(a.y), float(a.height)
    by, bh = float(b.y), float(b.height)
    overlap = min(ay + ah, by + bh) - max(ay, by)
    return overlap >= 0.5 * min(ah, bh)


def _blocked(a, b, others) -> bool:
    """Another object sits in the horizontal gap between a and b."""
    lo = min(a.x + a.width, b.x + b.width)
    hi = max(a.x, b.x)
    for o in others:
        if o is a or o is b or not getattr(o, "visible", True):
            continue
        if (getattr(o, "kind", "") or "") not in ("text", "field", "image"):
            continue
        if float(o.width or 0) <= 0 or float(o.height or 0) <= 0:
            continue
        if not _same_line(o, a):
            continue
        if o.x < hi - 1e-6 and o.x + o.width > lo + 1e-6:
            return True
    return False


def _mirror(objs) -> None:
    """Flip objects left-right inside their own combined span (footprint
    and gaps are kept)."""
    left = min(o.x for o in objs)
    right = max(o.x + o.width for o in objs)
    for o in objs:
        o.x = round(left + right - (o.x + o.width), 6)


def _segments(fields):
    """Caption/value objects grouped into lines, each line split into
    segments of horizontally consecutive objects (no gap wider than
    _MAX_GAP, nothing else in between)."""
    items = [f for f in fields if _is_caption(f) or _is_value(f)]
    items.sort(key=lambda f: (float(f.y), float(f.x)))
    lines: List[List[object]] = []
    for f in items:
        for ln in lines:
            if _same_line(ln[0], f):
                ln.append(f)
                break
        else:
            lines.append([f])
    out = []
    for ln in lines:
        ln.sort(key=lambda f: float(f.x))
        seg = [ln[0]]
        for a, b in zip(ln, ln[1:]):
            gap = b.x - (a.x + a.width)
            if -0.02 <= gap <= _MAX_GAP and not _blocked(a, b, fields):
                seg.append(b)
            else:
                out.append(seg)
                seg = [b]
        out.append(seg)
    return out


def _fix_segment(seg, swaps, pairing) -> None:
    kinds = "".join("C" if _is_caption(f) else "V" for f in seg)
    dirs = [strong_dir(f.text) if k == "C" else None
            for f, k in zip(seg, kinds)]
    n = len(seg)
    if kinds == "CVC":
        # a field captioned on both sides: correct when the left caption
        # reads LTR and the right one RTL; fully reversed -> mirror all three
        c1, v, c2 = seg
        if dirs[0] == "ltr" and dirs[2] == "rtl":
            pairing[id(v)] = c1
        elif dirs[0] == "rtl" and dirs[2] == "ltr":
            _mirror(seg)
            swaps.append((c1.name + "+" + c2.name, v.name))
            pairing[id(v)] = c2
        return
    # (caption, value, caption-is-left-of-value)
    pairs = []
    if n % 2 == 0 and kinds == "CV" * (n // 2):
        pairs = [(seg[i], seg[i + 1], True) for i in range(0, n, 2)]
    elif n % 2 == 0 and kinds == "VC" * (n // 2):
        pairs = [(seg[i + 1], seg[i], False) for i in range(0, n, 2)]
    else:
        # mixed row (e.g. "Name: [___]   [___] :الاسم"): pair greedily,
        # a both-sides-captioned field first
        i = 0
        while i < n:
            if kinds[i:i + 3] == "CVC" and {dirs[i], dirs[i + 2]} == {"ltr", "rtl"}:
                _fix_segment(seg[i:i + 3], swaps, pairing)
                i += 3
            elif kinds[i:i + 2] == "CV":
                pairs.append((seg[i], seg[i + 1], True))
                i += 2
            elif kinds[i:i + 2] == "VC":
                pairs.append((seg[i + 1], seg[i], False))
                i += 2
            else:
                i += 1
    for cap, val, cap_left in pairs:
        pairing[id(val)] = cap
        d = strong_dir(cap.text)
        if (d == "rtl" and cap_left) or (d == "ltr" and not cap_left):
            _mirror([cap, val])
            swaps.append((cap.name, val.name))


def _fix_container(fields, swaps: List[Tuple[str, str]]):
    pairing: Dict[int, object] = {}
    for seg in _segments(fields):
        if len(seg) >= 2:
            _fix_segment(seg, swaps, pairing)
    return pairing


def prepare(report) -> None:
    """Annotate every layout object with its direction and fix misordered
    caption/value pairs.  Idempotent; a no-op for left-to-right reports."""
    if getattr(report, "_bidi_prepared", False):
        return
    try:
        report._bidi_prepared = True
    except Exception:  # noqa: BLE001
        return
    if not report_has_rtl(report):
        return
    default = "rtl" if report_default_rtl(report) else "ltr"
    swaps: List[Tuple[str, str]] = []
    for node in _walk(report):
        fields = list(getattr(node, "fields", None) or [])
        pairing = _fix_container(fields, swaps)
        for f in fields:
            if (getattr(f, "kind", "") or "") == "text":
                d = strong_dir(getattr(f, "text", "") or "") or default
            elif id(f) in pairing:
                d = strong_dir(pairing[id(f)].text) or default
            else:
                d = default
            try:
                f.text_dir = d
            except Exception:  # noqa: BLE001
                continue
            # Oracle's logical justification, resolved for THIS object
            a = (getattr(f, "align", "") or "").strip().lower()
            if a in ("start", "end"):
                f.align = ("right" if (a == "start") == (d == "rtl")
                           else "left")
    if swaps:
        try:
            report.warnings.append(
                "right-to-left: swapped %d caption/field pair(s) laid out in "
                "the wrong reading order (%s)" % (
                    len(swaps), ", ".join(f"{a}<->{b}" for a, b in swaps[:8])))
        except Exception:  # noqa: BLE001
            pass


VB_TEXTDIR = """Public Function O2S_TextDir(ByVal v As Object, ByVal dflt As String) As String
  ' Reading direction of a value: its first strong letter decides.
  If v Is Nothing OrElse TypeOf v Is System.DBNull Then Return dflt
  For Each ch As Char In CStr(v)
    Dim c As Integer = AscW(ch)
    If (c >= &H590 AndAlso c <= &H8FF) OrElse (c >= &HFB1D AndAlso c <= &HFDFF) _
        OrElse (c >= &HFE70 AndAlso c <= &HFEFF) Then Return "RTL"
    If Char.IsLetter(ch) Then Return "LTR"
  Next
  Return dflt
End Function"""
