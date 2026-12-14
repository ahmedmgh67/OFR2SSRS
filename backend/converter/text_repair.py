"""Repair Arabic text that was read through the wrong code page.

Oracle Reports exports routinely declare ``encoding="WINDOWS-1252"`` while
the bytes were written by an Arabic client in WINDOWS-1256.  Read with the
declared code page every Arabic letter becomes an accented Latin character
(``فقط`` prints as ``ÝÞØ``), and the damage survives any later re-save as
UTF-8.  Both shapes -- legacy bytes under a wrong declaration and an
already-mojibaked UTF-8 file -- decode to the same characters, so one
text-level repair covers both.

The repair is word-level and evidence-gated so genuine Latin-script text is
never touched:

* a candidate is a maximal run of non-ASCII characters that does not touch
  an ASCII letter (``Año`` / ``café`` are left alone -- the accented letter
  sits inside a Latin word);
* every character must map back to a single legacy byte and the bytes must
  decode under WINDOWS-1256 to Arabic script only, with at least one Arabic
  letter (cp1256 keeps ``à â ç è é ê ë î ï ô ù û ü`` as Latin letters, so a
  French ``à`` fails here);
* the document must carry real evidence: at least three multi-letter Arabic
  candidates, outnumbering isolated Latin-looking words two to one.  Only
  then are the candidates (single-letter ones like the conjunction ``و``
  included) rewritten.
"""
from __future__ import annotations

import re
from typing import Tuple

_RUN_RE = re.compile(r"[^\x00-\x7f]+")
_ASCII_LETTER = re.compile(r"[A-Za-z]")
_CP = "cp1256"


def _source_byte(ch: str):
    try:
        b = ch.encode("cp1252")
        return b[0] if len(b) == 1 else None
    except UnicodeEncodeError:
        cp = ord(ch)
        return cp if 0x80 <= cp < 0x100 else None


def _is_arabic_char(ch: str) -> bool:
    cp = ord(ch)
    return (0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F
            or 0xFB50 <= cp <= 0xFEFF or cp in (0x200C, 0x200D, 0x200E,
                                                0x200F, 0xA0))


def _is_arabic_letter(ch: str) -> bool:
    cp = ord(ch)
    return (0x0621 <= cp <= 0x064A or 0x0671 <= cp <= 0x06D3
            or 0x06FA <= cp <= 0x06FF or 0xFB50 <= cp <= 0xFEFC)


def _decode_run(run: str):
    """The WINDOWS-1256 reading of ``run`` when it is Arabic, else None."""
    bs = []
    for ch in run:
        b = _source_byte(ch)
        if b is None:
            return None
        bs.append(b)
    try:
        text = bytes(bs).decode(_CP)
    except UnicodeDecodeError:
        return None
    if not all(_is_arabic_char(c) for c in text):
        return None
    if not any(_is_arabic_letter(c) for c in text):
        return None
    return text


def repair_arabic_mojibake(text: str) -> Tuple[str, int]:
    """Return ``(repaired_text, words_repaired)``; the text is returned
    unchanged (count 0) when the evidence gate is not met."""
    if not text or not _RUN_RE.search(text):
        return text, 0
    candidates = []
    arabic_words = 0
    latin_words = 0
    for m in _RUN_RE.finditer(text):
        s, e = m.start(), m.end()
        before = text[s - 1] if s else ""
        after = text[e] if e < len(text) else ""
        if _ASCII_LETTER.match(before or " ") or _ASCII_LETTER.match(after or " "):
            continue
        fixed = _decode_run(m.group())
        if fixed is None:
            if any(_source_byte(c) is not None and c.isalpha() for c in m.group()):
                latin_words += 1
            continue
        candidates.append((s, e, fixed))
        if sum(1 for c in fixed if _is_arabic_letter(c)) >= 2:
            arabic_words += 1
    if arabic_words < 3 or arabic_words < 2 * latin_words:
        return text, 0
    out = []
    last = 0
    for s, e, fixed in candidates:
        out.append(text[last:s])
        out.append(fixed)
        last = e
    out.append(text[last:])
    return "".join(out), len(candidates)


_DECL_RE = re.compile(
    rb'(<\?xml[^>]{0,120}?encoding=["\'])([A-Za-z][A-Za-z0-9._-]*)(["\'])')


def repair_xml_bytes(xml_bytes: bytes):
    """Byte-level entry point for the parser: ``(bytes, note-or-None)``.

    Decodes with the declared encoding (UTF-8 when undeclared, falling back
    to Latin-1 for bytes no codec accepts), repairs Arabic mojibake, and --
    only when something was repaired -- returns UTF-8 bytes with the
    declaration rewritten to match."""
    if not any(b > 127 for b in xml_bytes[:4_000_000]):
        return xml_bytes, None
    m = _DECL_RE.search(xml_bytes[:2048])
    declared = m.group(2).decode("ascii").lower() if m else "utf-8"
    text = None
    for enc in (declared, "utf-8", "latin-1"):
        try:
            text = xml_bytes.decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if text is None:
        return xml_bytes, None
    fixed, n = repair_arabic_mojibake(text)
    if not n:
        return xml_bytes, None
    out = fixed.encode("utf-8")
    m2 = _DECL_RE.search(out[:2048])
    if m2:
        out = out[:m2.start(2)] + b"UTF-8" + out[m2.end(2):]
    note = (f"repaired {n} Arabic word(s) stored as WINDOWS-1256 but read as "
            f"{declared.upper()} (mojibake such as 'ÝÞØ' -> 'فقط')")
    return out, note
