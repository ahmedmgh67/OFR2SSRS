"""Deterministic Oracle Reports formula (PL/SQL) -> SSRS VB.NET expression compiler.

This is the heart of the migration: an Oracle Reports CF_/CP_ formula is a small
PL/SQL function that returns a per-row value. SSRS computes per-row values with
VB.NET expressions (used in a calculated <Field> or directly in a textbox). The
two map cleanly for the constructs real reports use, so we TRANSLATE the formula
instead of leaving a placeholder.

Pipeline:
  1. strip comments, isolate the BEGIN..END body
  2. reduce the body to a single "effective return expression" -- handling
     IF/ELSIF/ELSE -> IIf(...) and simple `var := expr` local substitution
  3. translate that Oracle expression to VB.NET with a real tokenizer +
     precedence-climbing parser (|| -> &, NVL -> IIf(IsNothing..), DECODE ->
     nested IIf, SUBSTR -> Mid, :bind -> Fields!/Parameters! via a resolver...)

`translate_formula_to_vb(body, resolve)` returns {expr, ok, notes, unresolved}.
``ok`` is True only when the WHOLE thing translated with no unknown calls -- the
caller keeps its safe placeholder when ok is False, so a broken expression never
reaches SSRS. Generic: no per-report knowledge; the resolver supplies how a bind
name becomes a field/parameter reference.
"""
from __future__ import annotations

import re
from typing import Callable, Dict, List, Optional


# ---------------------------------------------------------------------------
# Default reference resolver (rdl.py passes its own, scope-aware one)
# ---------------------------------------------------------------------------
def _default_resolve(name: str) -> str:
    up = name.upper()
    if up.startswith(("P_", "PARM_")):
        return f"Parameters!{name}.Value"
    return f"Fields!{name}.Value"


# ---------------------------------------------------------------------------
# Comment / body extraction
# ---------------------------------------------------------------------------
def _strip_comments(s: str) -> str:
    s = re.sub(r"/\*.*?\*/", " ", s, flags=re.DOTALL)
    s = re.sub(r"--[^\n]*", " ", s)
    return s


def _body_between_begin_end(src: str) -> str:
    """Return the statements between the OUTER BEGIN and its matching END.
    Falls back to the whole string if no BEGIN is found."""
    m = re.search(r"\bBEGIN\b", src, re.IGNORECASE)
    if not m:
        return src.strip()
    inner = src[m.end():]
    # drop a trailing EXCEPTION ... END handler and the final END;
    ex = re.search(r"\bEXCEPTION\b", inner, re.IGNORECASE)
    if ex:
        inner = inner[:ex.start()]
    # cut at the LAST 'END' token
    last = None
    for mm in re.finditer(r"\bEND\b\s*;?", inner, re.IGNORECASE):
        last = mm
    if last:
        inner = inner[:last.start()]
    return inner.strip()


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------
_TOKEN_RE = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<str>'(?:''|[^'])*')
    | (?P<num>\d+\.\d+|\.\d+|\d+)
    | (?P<bind>:[A-Za-z_]\w*)
    | (?P<op><=|>=|<>|!=|\|\||\*\*|[-+*/=<>(),.])
    | (?P<id>[A-Za-z_]\w*)
    """,
    re.VERBOSE,
)


def _tokenize(expr: str) -> List[tuple]:
    out = []
    i = 0
    while i < len(expr):
        m = _TOKEN_RE.match(expr, i)
        if not m:
            # unknown char -> stop; caller treats as untranslatable
            raise ValueError(f"cannot tokenize at {expr[i:i+20]!r}")
        i = m.end()
        if m.lastgroup == "ws":
            continue
        out.append((m.lastgroup, m.group()))
    return out


# ---------------------------------------------------------------------------
# Expression parser  (Oracle expression -> VB.NET string)
# ---------------------------------------------------------------------------
_KEYWORDS = {"AND", "OR", "NOT", "IS", "NULL", "LIKE", "BETWEEN", "IN",
            "MOD", "CASE", "WHEN", "THEN", "ELSE", "END", "TRUE", "FALSE"}


class _Parser:
    def __init__(self, tokens: List[tuple], resolve: Callable[[str], str]):
        self.toks = tokens
        self.i = 0
        self.resolve = resolve
        self.unresolved: List[str] = []

    # -- token helpers --
    def _peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def _next(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def _eat_op(self, *vals):
        k, v = self._peek()
        if k == "op" and v in vals:
            self.i += 1
            return v
        return None

    def _eat_kw(self, *words):
        k, v = self._peek()
        if k == "id" and v.upper() in words:
            self.i += 1
            return v.upper()
        return None

    # -- grammar (low -> high precedence) --
    def parse(self) -> str:
        e = self._or()
        if self.i != len(self.toks):
            raise ValueError(f"trailing tokens at {self.toks[self.i:]}")
        return e

    def _or(self) -> str:
        left = self._and()
        while self._eat_kw("OR"):
            left = f"({left} Or {self._and()})"
        return left

    def _and(self) -> str:
        left = self._not()
        while self._eat_kw("AND"):
            left = f"({left} And {self._not()})"
        return left

    def _not(self) -> str:
        if self._eat_kw("NOT"):
            return f"(Not {self._not()})"
        return self._cmp()

    def _cmp(self) -> str:
        left = self._add()
        # IS [NOT] NULL
        if self._eat_kw("IS"):
            neg = self._eat_kw("NOT")
            if not self._eat_kw("NULL"):
                raise ValueError("expected NULL after IS")
            return f"(Not IsNothing({left}))" if neg else f"IsNothing({left})"
        if self._eat_kw("LIKE"):
            pat = self._add()
            return f"({left} Like {self._like_pattern(pat)})"
        # Oracle's POSTFIX negation: ``expr NOT LIKE pattern``. (The prefix
        # ``NOT expr`` form is handled by _not(); without this branch the
        # dangling NOT was a trailing token and the whole trigger declined,
        # so a success-variant frame gated on "no error text anywhere" lost
        # its condition entirely.)
        if self._eat_kw("NOT"):
            if self._eat_kw("LIKE"):
                pat = self._add()
                return f"(Not ({left} Like {self._like_pattern(pat)}))"
            raise ValueError("only LIKE may follow a postfix NOT")
        op = self._eat_op("=", "<>", "!=", ">", "<", ">=", "<=")
        if op:
            vb = {"!=": "<>"}.get(op, op)
            return f"({left} {vb} {self._add()})"
        return left

    def _like_pattern(self, vb_literal: str) -> str:
        # translate Oracle wildcards % _ to VB Like * ? inside a string literal
        if vb_literal.startswith('"') and vb_literal.endswith('"'):
            inner = vb_literal[1:-1].replace("%", "*").replace("_", "?")
            return '"' + inner + '"'
        return vb_literal

    def _add(self) -> str:
        left = self._mul()
        while True:
            if self._eat_op("||"):
                left = f"({left} & {self._mul()})"
            elif self._eat_op("+"):
                left = f"({left} + {self._mul()})"
            elif self._eat_op("-"):
                left = f"({left} - {self._mul()})"
            else:
                break
        return left

    def _mul(self) -> str:
        left = self._unary()
        while True:
            if self._eat_op("*"):
                left = f"({left} * {self._unary()})"
            elif self._eat_op("/"):
                left = f"({left} / {self._unary()})"
            elif self._eat_kw("MOD"):
                left = f"({left} Mod {self._unary()})"
            else:
                break
        return left

    def _unary(self) -> str:
        if self._eat_op("-"):
            return f"(-{self._unary()})"
        if self._eat_op("+"):
            return self._unary()
        return self._primary()

    def _primary(self) -> str:
        k, v = self._peek()
        if k is None:
            raise ValueError("unexpected end of expression")
        if k == "op" and v == "(":
            self._next()
            e = self._or()
            if not self._eat_op(")"):
                raise ValueError("expected )")
            return f"({e})"
        if k == "num":
            self._next()
            return v
        if k == "str":
            self._next()
            # Oracle '' escape -> VB "" escape; wrap in double quotes
            inner = v[1:-1].replace("''", "\x00").replace('"', '""').replace("\x00", "'")
            return '"' + inner + '"'
        if k == "bind":
            self._next()
            return self.resolve(v[1:])
        if k == "id":
            up = v.upper()
            if up in ("NULL",):
                self._next()
                return "Nothing"
            if up in ("TRUE", "FALSE"):
                self._next()
                return up.capitalize()
            if up == "SYSDATE":
                self._next()
                return "Now()"
            if up == "CASE":
                return self._case()
            # function call?  NAME ( args )  -- possibly pkg.fn
            name = v
            self._next()
            # dotted name: Pkg.Fn
            while self._eat_op("."):
                k2, v2 = self._peek()
                if k2 == "id":
                    self._next()
                    name += "." + v2
                else:
                    break
            nk, nv = self._peek()
            if nk == "op" and nv == "(":
                self._next()
                args = self._arglist()
                if not self._eat_op(")"):
                    raise ValueError("expected ) in call")
                return self._func(name, args)
            # bare identifier (local var should have been substituted; column
            # without a colon is unusual) -> treat as a field reference but
            # flag it so the caller can decide.
            self.unresolved.append(name)
            return self.resolve(name)
        raise ValueError(f"unexpected token {v!r}")

    def _arglist(self) -> List[str]:
        args = []
        if self._peek() == ("op", ")"):
            return args
        args.append(self._named_or_pos())
        while self._eat_op(","):
            args.append(self._named_or_pos())
        return args

    def _named_or_pos(self) -> str:
        """One call argument, allowing Oracle named-parameter association
        ``name => value``. Named params appear ONLY in package/procedure
        calls (which have no VB equivalent and resolve to an unresolved
        placeholder anyway), so we consume the ``=>`` and keep just the
        value — without this the lone ``>`` crashed the whole formula
        parse, dropping otherwise-computable IF/CASE logic around the call
        (wild-corpus verified: CF_Permittees etc.)."""
        save = self.i
        k, v = self._peek()
        if k == "id":
            self._next()
            # Oracle named-param association is '=' immediately followed by
            # '>' (tokenized separately). Only treat as a name when both
            # appear back-to-back with the value following.
            if self._peek() == ("op", "=") and \
                    self.i + 1 < len(self.toks) and self.toks[self.i + 1] == ("op", ">"):
                self.i += 2  # consume '=' '>'
                # Keep the name (tagged) for report-local subprograms, whose
                # VB translation takes VB named arguments; _func strips it
                # for everything else.
                return _NAMED_TAG + v + _NAMED_TAG + self._or()
            self.i = save  # not a named arg -> reparse as a normal expression
        return self._or()

    def _case(self) -> str:
        # CASE WHEN c THEN r ... [ELSE e] END   (searched CASE)
        self._eat_kw("CASE")
        whens = []
        while self._eat_kw("WHEN"):
            cond = self._or()
            if not self._eat_kw("THEN"):
                raise ValueError("expected THEN")
            whens.append((cond, self._or()))
        els = "Nothing"
        if self._eat_kw("ELSE"):
            els = self._or()
        if not self._eat_kw("END"):
            raise ValueError("expected END")
        out = els
        for c, r in reversed(whens):
            out = f"IIf({c}, {r}, {out})"
        return out

    # -- function translation --
    def _func(self, name: str, args: List[str]) -> str:
        n = name.upper()
        lib = _local_lib()
        if lib is not None:
            vbname = lib.vb_callable(n)
            if vbname is not None:
                sp = lib.subprogram_for(n)
                out = []
                for x in args:
                    if x.startswith(_NAMED_TAG):
                        _e, pn, val = x.split(_NAMED_TAG, 2)
                        p = next((pp for pp in sp.params
                                  if pp.name.upper() == pn.upper()), None)
                        if p is None:
                            self.unresolved.append(name)
                            return f"{name}()"
                        out.append(f"{lib.param_vb(sp, p)}:={val}")
                    else:
                        out.append(x)
                return f"Code.{vbname}({', '.join(out)})"
        args = [x.split(_NAMED_TAG, 2)[2] if x.startswith(_NAMED_TAG) else x
                for x in args]
        a = args

        def need(k):
            if len(a) < k:
                raise ValueError(f"{n} needs {k} args")

        if n == "NVL":
            need(2); return f"IIf(IsNothing({a[0]}), {a[1]}, {a[0]})"
        if n == "NVL2":
            need(3); return f"IIf(IsNothing({a[0]}), {a[2]}, {a[1]})"
        if n == "COALESCE":
            need(1)
            out = a[-1]
            for x in reversed(a[:-1]):
                out = f"IIf(IsNothing({x}), {out}, {x})"
            return out
        if n == "DECODE":
            need(3)
            e = a[0]
            rest = a[1:]
            default = "Nothing"
            pairs = []
            j = 0
            while j + 1 < len(rest):
                pairs.append((rest[j], rest[j + 1])); j += 2
            if j < len(rest):
                default = rest[j]
            out = default
            for s, r in reversed(pairs):
                out = f"IIf({e} = {s}, {r}, {out})"
            return out
        if n in ("TO_CHAR", "TO_NCHAR"):
            if len(a) >= 2:
                return f"Format({a[0]}, {_oracle_fmt_to_net(a[1])})"
            return f"CStr({a[0]})"
        if n in ("TO_NUMBER",):
            need(1); return f"CDbl({a[0]})"
        if n in ("TO_DATE",):
            need(1); return f"CDate({a[0]})"
        if n == "SUBSTR":
            need(2)
            return f"Mid({a[0]}, {a[1]}, {a[2]})" if len(a) >= 3 else f"Mid({a[0]}, {a[1]})"
        if n == "INSTR":
            need(2); return f"InStr({a[0]}, {a[1]})"
        if n in ("LENGTH", "LENGTHB"):
            need(1); return f"Len({a[0]})"
        if n == "UPPER":
            need(1); return f"UCase({a[0]})"
        if n == "LOWER":
            need(1); return f"LCase({a[0]})"
        if n == "INITCAP":
            need(1); return f"StrConv({a[0]}, VbStrConv.ProperCase)"
        if n == "TRIM":
            need(1); return f"Trim({a[0]})"
        if n == "LTRIM":
            need(1); return f"LTrim({a[0]})" if len(a) == 1 else f"{a[0]}.TrimStart()"
        if n == "RTRIM":
            need(1); return f"RTrim({a[0]})" if len(a) == 1 else f"{a[0]}.TrimEnd()"
        if n == "REPLACE":
            need(2)
            return f"Replace({a[0]}, {a[1]}, {a[2]})" if len(a) >= 3 else f"Replace({a[0]}, {a[1]}, \"\")"
        if n == "LPAD":
            need(2); return f"{a[0]}.PadLeft({a[1]})"
        if n == "RPAD":
            need(2); return f"{a[0]}.PadRight({a[1]})"
        if n == "CONCAT":
            need(2); return f"({a[0]} & {a[1]})"
        if n == "CHR":
            need(1)
            lit = {"10": "vbLf", "13": "vbCr", "9": "vbTab", "32": "\" \""}
            return lit.get(a[0].strip(), f"Chr({a[0]})")
        if n == "ROUND":
            need(1); return f"Math.Round({a[0]}, {a[1]})" if len(a) >= 2 else f"Math.Round({a[0]})"
        if n == "TRUNC" and len(a) == 1:
            return f"Int({a[0]})"
        if n == "FLOOR":
            need(1); return f"Math.Floor({a[0]})"
        if n in ("CEIL", "CEILING"):
            need(1); return f"Math.Ceiling({a[0]})"
        if n == "ABS":
            need(1); return f"Math.Abs({a[0]})"
        if n in ("POWER",):
            need(2); return f"({a[0]} ^ {a[1]})"
        if n == "MOD":
            need(2); return f"({a[0]} Mod {a[1]})"
        if n == "SIGN":
            need(1); return f"Math.Sign({a[0]})"
        if n == "GREATEST":
            need(2)
            out = a[0]
            for x in a[1:]:
                out = f"IIf({x} > {out}, {x}, {out})"
            return out
        if n == "LEAST":
            need(2)
            out = a[0]
            for x in a[1:]:
                out = f"IIf({x} < {out}, {x}, {out})"
            return out
        # Unknown function (e.g. an external package fn Pkg_X.F_Y) -- cannot
        # compute deterministically. Record it; the caller will keep a
        # placeholder rather than ship a broken expression.
        self.unresolved.append(name)
        return f"{name}({', '.join(a)})"


_NAMED_TAG = "\x02"


def _local_lib():
    """The report-local PL/SQL library of the conversion in progress."""
    try:
        from .plsql_package import active
        return active()
    except Exception:  # noqa: BLE001
        return None


def _oracle_fmt_to_net(vb_str_literal: str) -> str:
    """Translate a TO_CHAR format-mask string literal (already a VB "..." literal)
    to a .NET Format() mask. Conservative -- common date + number masks."""
    if not (vb_str_literal.startswith('"') and vb_str_literal.endswith('"')):
        return vb_str_literal
    f = vb_str_literal[1:-1]
    up = f.upper()
    # dates
    if any(t in up for t in ("YYYY", "YY", "MON", "DD", "HH", "MI", "SS")):
        repl = [("YYYY", "yyyy"), ("YY", "yy"), ("MONTH", "MMMM"), ("MON", "MMM"),
                ("DAY", "dddd"), ("DY", "ddd"), ("DD", "dd"), ("HH24", "HH"),
                ("HH", "hh"), ("MI", "mm"), ("SS", "ss"), ("AM", "tt"), ("PM", "tt")]
        out = up
        for o, nrep in repl:
            out = out.replace(o, "\x00" + nrep + "\x01")
        out = out.replace("\x00", "").replace("\x01", "")
        # MM (month) -- only the leftover MM not already consumed
        out = re.sub(r"MM", "MM", out)
        return '"' + out + '"'
    # numbers: 9/0 -> #/0 ; keep , . $ %
    if re.search(r"[90]", f):
        net = f.replace("9", "#")
        return '"' + net + '"'
    return vb_str_literal


def translate_expr(oracle_expr: str, resolve: Optional[Callable[[str], str]] = None) -> dict:
    """Translate a single Oracle expression to a VB.NET expression string."""
    resolve = resolve or _default_resolve
    try:
        toks = _tokenize(oracle_expr)
        p = _Parser(toks, resolve)
        vb = p.parse()
        return {"vb": vb, "ok": not p.unresolved, "unresolved": p.unresolved}
    except Exception as e:  # noqa: BLE001
        return {"vb": None, "ok": False, "unresolved": [], "error": str(e)}


# ---------------------------------------------------------------------------
# Statement layer: reduce a formula body to ONE effective return expression
# ---------------------------------------------------------------------------
def _split_statements(body: str) -> List[str]:
    """Split on ';' that are NOT inside parentheses or string literals."""
    out, buf, depth, i = [], [], 0, 0
    while i < len(body):
        c = body[i]
        if c == "'":
            j = i + 1
            while j < len(body):
                if body[j] == "'":
                    if j + 1 < len(body) and body[j + 1] == "'":
                        j += 2; continue
                    break
                j += 1
            buf.append(body[i:j + 1]); i = j + 1; continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == ";" and depth == 0:
            out.append("".join(buf).strip()); buf = []; i += 1; continue
        buf.append(c); i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return [s for s in out if s]


def _split_top_level(body: str) -> List[str]:
    """Split into top-level statements at ';' where paren-depth==0 AND if-depth
    ==0, so a whole ``IF .. END IF`` (with its inner ';'s) is ONE statement.
    String literals are matched and skipped so a ';' inside them never splits."""
    out, start, pd, ifd = [], 0, 0, 0
    for m in re.finditer(r"'(?:''|[^'])*'|\bEND\s+IF\b|\bELSIF\b|\bIF\b|\(|\)|;",
                         body, re.IGNORECASE):
        g = m.group()
        if g.startswith("'"):
            continue
        if g == "(":
            pd += 1
        elif g == ")":
            pd = max(0, pd - 1)
        elif re.match(r"(?i)END\s+IF", g):
            ifd = max(0, ifd - 1)
        elif g.upper() == "IF":
            ifd += 1
        elif g == ";" and pd == 0 and ifd == 0:
            out.append(body[start:m.start()].strip())
            start = m.end()
    tail = body[start:].strip()
    if tail:
        out.append(tail)
    return [s for s in out if s]


_RETURN_RE = re.compile(r"^\s*RETURN\s*(.*)$", re.IGNORECASE | re.DOTALL)
_ASSIGN_RE = re.compile(r"^\s*([A-Za-z_]\w*)\s*:=\s*(.*)$", re.DOTALL)
_IFBLOCK_RE = re.compile(r"(?is)^\s*IF\b(.*)\bEND\s+IF\s*$")


_POISON = object()
_IDENT_RE = re.compile(r"(?<![\w:.])\b([A-Za-z_]\w*)\b")
_SELECT_TARGETS_RE = re.compile(r"(?is)\bINTO\s+(.*?)\s+FROM\b")


def _assigned_names(text: str) -> set:
    """Every local a statement list could assign: ``v :=`` targets and
    ``SELECT .. INTO v`` targets (binds excluded)."""
    names = {m.group(1).upper()
             for m in re.finditer(r"(?<![\w:])([A-Za-z_]\w*)\s*:=", text)}
    for m in _SELECT_TARGETS_RE.finditer(text):
        for t in _split_top_list(m.group(1)):
            t = t.strip()
            if re.match(r"^[A-Za-z_]\w*$", t):
                names.add(t.upper())
    return names


def _return_oracle_expr(body: str,
                        initial: Optional[Dict[str, str]] = None
                        ) -> Optional[str]:
    """Reduce the (comment-free) body to ONE Oracle return expression.

    Statements are followed IN ORDER: a local's value is whatever was last
    assigned to it (``v := e``, or an IF/ELSIF/ELSE that assigns it -> a CASE
    whose untouched branches keep the PRIOR value), and ``RETURN e`` reads
    the values current at that point. A guarded early ``RETURN`` (an IF
    whose branches return) wraps whatever the rest of the body returns.

    Anything that assigns a local in a way this reducer cannot follow (a
    nested IF, a table SELECT .. INTO, an OUT parameter of a procedure call)
    leaves the local UNRESOLVED -- the bare name survives into the
    expression, so the VB/SQL translators decline instead of shipping a
    value computed from the wrong branch. Returns None if no RETURN is
    reachable."""
    stmts = _split_top_level(body.strip())
    # ``initial``: declared initializers (``n number := 0``).
    env: Dict[str, object] = {k.upper(): v for k, v in (initial or {}).items()
                              if v is not None}
    guards: List[tuple] = []  # (cond, ret) early returns, in order

    def sub(e: str) -> str:
        def _r(m):
            v = env.get(m.group(1).upper())
            if v is None or v is _POISON:
                return m.group(0)
            return "(" + v + ")"
        parts = re.split(r"('(?:''|[^'])*')", e)
        for i in range(0, len(parts), 2):
            parts[i] = _IDENT_RE.sub(_r, parts[i])
        return "".join(parts)

    def poison(names) -> None:
        for n in names:
            env[n.upper()] = _POISON

    def finish(ret: str) -> str:
        out = ret
        for c, r in reversed(guards):
            out = f"CASE WHEN ({c}) THEN ({r}) ELSE ({out}) END"
        return out

    def branch_values(stmts_str: Optional[str]):
        """{VAR: expr} after running a flat branch on top of env, or None
        when the branch holds anything but plain local assignments."""
        if stmts_str is None:
            return {}
        if re.search(r"(?i)\bIF\b|\bRETURN\b", stmts_str):
            return None
        local_env: Dict[str, str] = {}
        for ss in _split_statements(stmts_str):
            if re.match(r"(?is)^\s*(NULL|SRW\.\w+.*)$", ss):
                continue
            if re.match(r"(?is)^\s*:", ss):
                continue  # placeholder side effect -- not a local
            am = _ASSIGN_RE.match(ss)
            if not am:
                return None
            val = am.group(2).strip()
            # earlier assignments in the same branch are visible
            for k, v in local_env.items():
                val = _sub_outside_strings(
                    val, rf"(?<![\w:.])\b{re.escape(k)}\b", "(" + v + ")")
            local_env[am.group(1).upper()] = sub(val)
        return local_env

    for s in stmts:
        ifm = _IFBLOCK_RE.match(s)
        if ifm:
            branches = _parse_if(ifm.group(1))
            inner_texts = ([st for _c, st in branches["cond"]]
                           + ([branches["else"]] if branches["else"] is not None
                              else [])) if branches else []
            if branches is None or any(
                    re.search(r"(?i)\bIF\b", t or "") for t in inner_texts):
                poison(_assigned_names(s))
                if re.search(r"(?i)\bRETURN\b", s):
                    return None
                continue
            rets = [(c, _ret_of(st)) for c, st in branches["cond"]]
            has_ret = [r is not None for _c, r in rets]
            else_ret = (_ret_of(branches["else"])
                        if branches["else"] is not None else None)
            if any(has_ret) or else_ret is not None:
                if not all(has_ret):
                    return None  # some branches return, others fall through
                conds = [(sub(c), sub(r)) for c, r in rets]
                if else_ret is not None:
                    return finish(_build_case(conds, sub(else_ret)))
                guards.extend(conds)
                continue
            vals = [branch_values(st) for _c, st in branches["cond"]]
            else_vals = branch_values(branches["else"])
            if any(v is None for v in vals) or else_vals is None:
                poison(_assigned_names(s))
                continue
            names = set().union(*vals, else_vals)
            new_env = {}
            for n in names:
                prior = env.get(n)
                if prior is _POISON:
                    new_env[n] = _POISON
                    continue
                prior_s = prior if prior is not None else "NULL"
                pairs = [(sub(c), bv.get(n, prior_s))
                         for (c, _st), bv in zip(branches["cond"], vals)]
                new_env[n] = _build_case(pairs, else_vals.get(n, prior_s))
            env.update(new_env)
            continue
        rm = _RETURN_RE.match(s)
        if rm:
            ret = _strip_outer_parens(rm.group(1).strip().rstrip(";").strip())
            return finish(sub(ret))
        if re.match(r"(?is)^\s*(NULL|SRW\.\w+.*)$", s):
            continue
        am = _ASSIGN_RE.match(s)
        if am:
            env[am.group(1).upper()] = sub(am.group(2).strip())
            continue
        if re.match(r"(?is)^\s*:[A-Za-z_]\w*\s*:=", s):
            continue  # placeholder side effect -- not a local
        # Unrecognised statement (table SELECT .. INTO in VB mode, a
        # procedure call that may fill OUT parameters): every local it names
        # becomes unknown.
        poison(_assigned_names(s))
        for m in _IDENT_RE.finditer(_sql_code_only(s)):
            if m.group(1).upper() in env:
                env[m.group(1).upper()] = _POISON
        if re.match(r"(?is)^\s*[A-Za-z_][\w.$#]*\s*\(", s):
            # a procedure call: OUT args are bare identifiers
            for m in _IDENT_RE.finditer(_sql_code_only(s)):
                env[m.group(1).upper()] = _POISON
    return None


def _parse_if(text: str):
    """Parse 'cond THEN stmts (ELSIF cond THEN stmts)* (ELSE stmts)?' (END IF
    already stripped). Returns {'cond': [(cond, stmts_str)...], 'else': str|None}."""
    parts = re.split(r"(?i)\bELSIF\b", text)
    cond_branches = []
    else_part = None
    first = parts[0]
    m = re.match(r"(?is)^\s*(.*?)\bTHEN\b(.*)$", first)
    if not m:
        return None
    head_cond = m.group(1).strip()
    rest = m.group(2)
    em = re.split(r"(?i)\bELSE\b", rest, maxsplit=1)
    cond_branches.append((head_cond, em[0].strip()))
    if len(em) > 1:
        else_part = em[1].strip()
    for pr in parts[1:]:
        mm = re.match(r"(?is)^\s*(.*?)\bTHEN\b(.*)$", pr)
        if not mm:
            return None
        c = mm.group(1).strip()
        body = mm.group(2)
        ee = re.split(r"(?i)\bELSE\b", body, maxsplit=1)
        cond_branches.append((c, ee[0].strip()))
        if len(ee) > 1:
            else_part = ee[1].strip()
    return {"cond": cond_branches, "else": else_part}


def _ret_of(stmts_str: str) -> Optional[str]:
    for s in _split_statements(stmts_str):
        rm = _RETURN_RE.match(s)
        if rm:
            return _strip_outer_parens(rm.group(1).strip().rstrip(";").strip())
    return None


def _assign_of(stmts_str: Optional[str], var: str) -> Optional[str]:
    if stmts_str is None:
        return None
    for s in _split_statements(stmts_str):
        am = _ASSIGN_RE.match(s)
        if am and am.group(1).upper() == var.upper():
            return am.group(2).strip()
    return None


def _trailing_return(trailing: str) -> Optional[str]:
    return _ret_of(trailing)


def _trailing_return_var(trailing: str) -> Optional[str]:
    r = _ret_of(trailing)
    if r and re.match(r"^[A-Za-z_]\w*$", r.strip()):
        return r.strip()
    return None


def _build_case(cond_rets, else_ret) -> str:
    """Build a nested Oracle CASE expression string from (cond, ret) pairs."""
    out = else_ret if else_ret is not None else "NULL"
    parts = "".join(f" WHEN ({c}) THEN ({r})" for c, r in cond_rets)
    return f"CASE{parts} ELSE ({out}) END"


def _strip_outer_parens(s: str) -> str:
    s = s.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        ok = True
        for idx, c in enumerate(s):
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0 and idx != len(s) - 1:
                    ok = False
                    break
        if ok:
            inner = s[1:-1].strip()
            # ``(SELECT ...)`` is a scalar subquery -- its parentheses are
            # syntax, not grouping.
            if re.match(r"(?i)^SELECT\b", inner):
                break
            s = inner
        else:
            break
    return s


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def extract_placeholder_assignments(plsql_body: str) -> Dict[str, str]:
    """Recover Oracle PLACEHOLDER-column outputs (``:CP_X := expr``) that a CF_
    formula computes as side-effects. One CF_ function often sets several CP_
    columns; those are referenced elsewhere in the layout but would otherwise
    stay blank. Returns ``{CP_NAME_UPPER: oracle_expr}``.

    Handles the build-up pattern ``:CP_X := :CP_X || '...'`` by folding the prior
    value in, and CONDITIONAL assignments inside an ``IF/ELSIF/ELSE`` by folding
    the branch values into a CASE (so e.g. ``IF :n=1 THEN :CP_U:='IS ...' ELSE
    :CP_U:='ARE ...'`` recovers as ``CASE WHEN :n=1 THEN 'IS ...' ELSE 'ARE ...'
    END``). Cross-references between placeholders (``:CP_L := LOWER(:CP_U)``) are
    folded transitively. The caller still translates + scope-checks every
    expression, so any value whose condition/refs don't fully resolve falls back
    to the placeholder -- a broken or out-of-scope expression never ships."""
    src = _strip_comments(plsql_body or "")
    body = _body_between_begin_end(src)
    out: Dict[str, str] = {}

    def _ph_assign_in(stmts_str, cpname):
        if stmts_str is None:
            return None
        for ss in _split_statements(stmts_str):
            m = re.match(r"(?is)^\s*:([A-Za-z_]\w*)\s*:=\s*(.*)$", ss)
            if m and m.group(1).upper() == cpname.upper():
                return m.group(2).strip().rstrip(";").strip()
        return None

    for s in _split_top_level(body):
        ifm = _IFBLOCK_RE.match(s)
        if ifm:
            branches = _parse_if(ifm.group(1))
            if not branches:
                continue
            parts = [st for _c, st in branches["cond"]]
            if branches["else"] is not None:
                parts.append(branches["else"])
            cpnames = set()
            for st in parts:
                for ss in _split_statements(st or ""):
                    m = re.match(r"(?is)^\s*:(CP_[A-Za-z0-9_]*)\s*:=", ss)
                    if m:
                        cpnames.add(m.group(1).upper())
            for cp in cpnames:
                cond_vals = [(c, _ph_assign_in(st, cp)) for c, st in branches["cond"]]
                else_val = _ph_assign_in(branches["else"], cp) if branches["else"] is not None else None
                # every conditional branch must set it, else the value is ambiguous
                if not all(v is not None for _, v in cond_vals):
                    continue
                vals = [v for _, v in cond_vals] + [else_val]
                if else_val is not None and len(set(vals)) == 1:
                    # set to the SAME value in every branch incl. ELSE -> the
                    # condition is irrelevant; emit it unconditionally.
                    out[cp] = else_val
                else:
                    # Genuinely conditional (different per branch, or no ELSE so
                    # it's blank when the condition is false). Build a CASE with
                    # an explicit ELSE NULL so a non-matching row shows blank --
                    # exactly Oracle's behaviour, never a wrong value.
                    out[cp] = _build_case(cond_vals,
                                          else_val if else_val is not None else "NULL")
            continue
        am = re.match(r"(?is)^\s*:([A-Za-z_]\w*)\s*:=\s*(.*)$", s)
        if not am:
            continue
        name = am.group(1)
        if not name.upper().startswith("CP_"):
            continue
        expr = am.group(2).strip().rstrip(";").strip()
        prior = out.get(name.upper())
        if prior is not None:  # build-up: :CP_X := :CP_X || ... -> fold prior in
            expr = re.sub(rf":{re.escape(name)}\b", "(" + prior + ")",
                          expr, flags=re.IGNORECASE)
        out[name.upper()] = expr

    # Fold cross-placeholder references (:CP_L := LOWER(:CP_U)) transitively so
    # every value stands on its own (references only real binds/fields/summaries).
    for _ in range(6):
        changed = False
        for k in list(out.keys()):
            def _sub(m, _k=k):
                ref = m.group(1).upper()
                if ref in out and ref != _k:
                    return "(" + out[ref] + ")"
                return m.group(0)
            new = re.sub(r":([A-Za-z_]\w*)", _sub, out[k])
            if new != out[k]:
                out[k] = new
                changed = True
        if not changed:
            break
    return out


def translate_formula_to_vb(plsql_body: str,
                            resolve: Optional[Callable[[str], str]] = None) -> dict:
    """Translate a full Oracle formula function body to an SSRS VB.NET expression.

    Returns {expr, ok, notes, unresolved}:
      expr        -- '=...' VB expression (or None)
      ok          -- True only if fully translated with no unknown calls; the
                     caller keeps its placeholder otherwise (never ships broken)
      notes       -- human-readable explanation
      unresolved  -- external functions / names that blocked a clean translate
    """
    resolve = resolve or _default_resolve
    notes: List[str] = []
    if not plsql_body or not plsql_body.strip():
        return {"expr": None, "ok": False, "notes": ["empty body"], "unresolved": []}

    # Nested BEGIN/EXCEPTION/END blocks are inlined and FROM-DUAL selects
    # become assignments; table lookups stay as-is (VB cannot query a
    # database -- formula_to_sql handles those).
    body, _locals, _defaults = _prepared_body(plsql_body, sql_mode=False)
    oracle_expr = _return_oracle_expr(body, _locals)
    if not oracle_expr:
        return {"expr": None, "ok": False,
                "notes": ["return logic not reducible (loops/cursors/multi-output)"],
                "unresolved": []}

    res = translate_expr(oracle_expr, resolve)
    if res.get("vb") is None:
        return {"expr": None, "ok": False,
                "notes": ["expression did not parse: " + str(res.get("error", ""))],
                "unresolved": res.get("unresolved", [])}

    vb = res["vb"]
    vb = _strip_redundant_outer(vb)
    ok = res["ok"]
    if not ok:
        notes.append("contains an external/unknown call that cannot be computed: "
                     + ", ".join(sorted(set(res["unresolved"]))))
    return {"expr": "=" + vb, "ok": ok, "notes": notes,
            "unresolved": res.get("unresolved", [])}


def _strip_redundant_outer(vb: str) -> str:
    if vb.startswith("(") and vb.endswith(")"):
        depth = 0
        for idx, c in enumerate(vb):
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0 and idx != len(vb) - 1:
                    return vb
        return vb[1:-1]
    return vb


def translate_format_trigger(body: str,
                             resolve: Optional[Callable[[str], str]] = None
                             ) -> Optional[str]:
    """Reduce an Oracle FORMAT TRIGGER (a boolean show/hide function) to an
    SSRS ``<Hidden>`` VB expression, or None when the body is beyond the
    supported patterns (the caller keeps today's behavior + an honest note).

    Truth table: Oracle ``RETURN TRUE`` = PRINT the object, ``FALSE`` =
    suppress it; SSRS ``Hidden=True`` = suppress. So Hidden = NOT(result).
    Supported shapes (the overwhelming wild-corpus majority):
      RETURN <boolean-expr>;
      IF <cond> THEN RETURN FALSE|TRUE; [ELSE RETURN ...;] END IF;
      [RETURN TRUE|FALSE;]
    """
    if not (body or "").strip():
        return None
    # LOCAL BOOLEAN CONSTANTS fold before matching. A debug switch is the
    # classic shape: `cbDEBUG CONSTANT BOOLEAN := FALSE;` then
    # `ELSIF cbDEBUG THEN RETURN TRUE` — after substitution the branch is a
    # literal and the chain collapses like any other (wild-corpus: an
    # invoice's debug frame otherwise printed unconditionally over the
    # letter, because its trigger declined and got no Hidden at all).
    consts = {}
    for cm in re.finditer(
            r"(?is)\b([A-Za-z_]\w*)\s+CONSTANT\s+BOOLEAN\s*:=\s*"
            r"(TRUE|FALSE)\s*;", body):
        consts[cm.group(1).upper()] = cm.group(2).upper()
    src = _strip_comments(_body_between_begin_end(body))
    up = re.sub(r"\s+", " ", src).strip().rstrip(";").strip()
    if consts:
        for cname, cval in consts.items():
            up = re.sub(rf"(?i)\b{re.escape(cname)}\b", cval, up)

    # IF/ELSIF/ELSE chains where every branch is RETURN TRUE|FALSE reduce
    # to nested IIfs. The single-IF pattern below misses them, and a
    # declined multi-branch trigger means NO Hidden — the conditional
    # email-header variant then prints straight over the print-letter
    # title (engine-render verified on a production invoice).
    chain = re.fullmatch(
        r"(?is)IF\s+(.+?)\s+THEN\s+RETURN\s*\(?\s*(TRUE|FALSE)\s*\)?\s*;"
        r"((?:\s*ELSIF\s+.+?\s+THEN\s+RETURN\s*\(?\s*(?:TRUE|FALSE)\s*\)?\s*;)+)"
        r"(?:\s*ELSE\s+RETURN\s*\(?\s*(TRUE|FALSE)\s*\)?\s*;?)?\s*END\s*IF"
        r"\s*;?(?:\s*RETURN\s*\(?\s*(TRUE|FALSE)\s*\)?)?", up)
    if chain:
        branches = [(chain.group(1), chain.group(2).upper())]
        for bm in re.finditer(
                r"(?is)ELSIF\s+(.+?)\s+THEN\s+RETURN\s*\(?\s*(TRUE|FALSE)"
                r"\s*\)?\s*;", chain.group(3)):
            branches.append((bm.group(1), bm.group(2).upper()))
        default = (chain.group(4) or chain.group(5) or "FALSE").upper()
        # fold literal-TRUE/FALSE conditions (post constant substitution)
        vb = "True" if default == "TRUE" else "False"
        ok = True
        for cond, ret in reversed(branches):
            cu = cond.strip().upper()
            if cu in ("TRUE", "(TRUE)"):
                vb = "True" if ret == "TRUE" else "False"
                continue
            if cu in ("FALSE", "(FALSE)"):
                continue
            r = translate_expr(cond, resolve)
            if not r.get("ok") or not r.get("vb"):
                ok = False
                break
            ret_vb = "True" if ret == "TRUE" else "False"
            vb = f"IIf({r['vb']}, {ret_vb}, {vb})"
        if ok:
            if vb == "True":
                return None       # unconditionally shown
            if vb == "False":
                return "=True"    # unconditionally suppressed
            return f"=Not({vb})"
        return None
    m = re.fullmatch(
        r"(?is)IF\s+(.+?)\s+THEN\s+RETURN\s*\(?\s*(TRUE|FALSE)\s*\)?\s*;?"
        r"(?:\s*ELSE\s+RETURN\s*\(?\s*(TRUE|FALSE)\s*\)?\s*;?)?\s*END\s*IF"
        r"\s*;?(?:\s*RETURN\s*\(?\s*(TRUE|FALSE)\s*\)?)?", up)
    if m:
        cond = m.group(1)
        then_v = m.group(2).upper()
        other = (m.group(3) or m.group(4) or
                 ("TRUE" if then_v == "FALSE" else "FALSE")).upper()
        if then_v == other:
            return None if then_v == "TRUE" else "=True"
        r = translate_expr(cond, resolve)
        if not r.get("ok") or not r.get("vb"):
            return None
        return (f"=({r['vb']})" if then_v == "FALSE"
                else f"=Not({r['vb']})")
    m2 = re.fullmatch(r"(?is)RETURN\s+(.+)", up)
    if m2:
        val = m2.group(1).strip().rstrip(";").strip()
        if val.upper() in ("TRUE", "(TRUE)"):
            return None            # unconditionally shown: no Hidden needed
        if val.upper() in ("FALSE", "(FALSE)"):
            return "=True"
        r = translate_expr(val, resolve)
        if r.get("ok") and r.get("vb"):
            return f"=Not({r['vb']})"
    return None


# --------------------------------------------------------------------------
# ROW-ALTERNATION (banded record) conditional fill
# --------------------------------------------------------------------------
#
# Oracle bands a repeating record frame by counting records into a summary
# column and testing its parity in the frame's format trigger.  The SHAPE is
# what identifies it -- a ``MOD 2`` comparison guarding SRW fill calls -- so
# the detector below matches structure only and never a counter, column or
# report name.  Everything outside the shape declines, which keeps a report
# that declares no such trigger completely unbanded.

# ``<counter> MOD 2 <op> <0|1>``.  The counter may be a bind (``:X``), a
# plain identifier, or a qualified one; only its PARITY test matters.
_MOD2_COND_RE = re.compile(
    r"(?is)^\(?\s*:?([A-Za-z_][\w.$#]*)\s+MOD\s+2\s*(=|<>|!=)\s*([01])\s*\)?$")

_SRW_FILL_CALLS = ("set_foreground_fill_color", "set_background_fill_color",
                   "set_fill_pattern")

_TRANSPARENT_PATTERNS = ("transparent", "no_fill", "nofill", "none")


class _NotAFillBranch(Exception):
    """The branch does something other than set a fill."""


def _alternation_branch_fill(calls_src: str):
    """One IF branch's SRW calls -> the colour token that branch paints.

    ``""`` = explicitly transparent, ``None`` = the branch declares no
    fill decision at all.  Raises when the branch contains anything that
    is not a fill call, so a trigger that also hides/bolds never turns
    into a band.
    """
    fg = bg = None
    pattern = None
    seen = 0
    for cm in re.finditer(r"(?is)srw\s*\.\s*(\w+)\s*\(\s*([^)]*)\s*\)\s*;?",
                          calls_src):
        fn = cm.group(1).lower()
        arg = cm.group(2).strip().strip("'\"").strip()
        if fn not in _SRW_FILL_CALLS:
            raise _NotAFillBranch(fn)
        seen += 1
        if fn == "set_fill_pattern":
            pattern = arg.lower()
        elif fn == "set_foreground_fill_color":
            fg = arg
        else:
            bg = arg
    residue = re.sub(r"(?is)srw\s*\.\s*\w+\s*\([^)]*\)\s*;?", "", calls_src)
    if residue.strip():
        raise _NotAFillBranch("non-call residue")
    if not seen:
        return None
    if pattern in _TRANSPARENT_PATTERNS:
        return ""
    if pattern != "solid":
        # DIALECT: the fill pattern is what gates the paint.  With no solid
        # pattern declared in the branch there is no paint decision to make.
        return None
    # DIALECT: under a SOLID pattern the FOREGROUND fill colour is the ink
    # that covers the object (the background colour only shows through a
    # patterned fill).
    return fg if fg is not None else bg


def translate_row_alternation_fill(body: str) -> Optional[dict]:
    """Oracle's banded-record format trigger -> its two alternating fills.

    Recognised STRUCTURALLY::

        IF <counter> MOD 2 = 0 THEN
          SRW.SET_FOREGROUND_FILL_COLOR('<tint>');
          SRW.SET_FILL_PATTERN('solid');
        ELSE
          SRW.SET_FOREGROUND_FILL_COLOR('<base>');
          SRW.SET_FILL_PATTERN('solid');
        END IF;
        RETURN(TRUE);

    Returns ``{"even": <token>, "odd": <token>}`` -- ``even`` is the fill
    for a counter whose value satisfies ``MOD 2 = 0`` (Oracle's counters
    are 1-based running counts, so ``even`` bands the SECOND record and
    every other one after it).  Each value is an Oracle colour token,
    ``""`` for an explicitly transparent branch, or None where that branch
    declares no fill.  Returns None for every other trigger body.
    """
    if not (body or "").strip():
        return None
    src = _strip_comments(_body_between_begin_end(body))
    up = re.sub(r"\s+", " ", src).strip()
    tail = r"\s*END\s*IF\s*;?\s*RETURN\s*\(?\s*TRUE\s*\)?\s*;?"
    m = re.fullmatch(
        r"(?is)IF\s+(.+?)\s+THEN\s+(.*?)\s*ELSE\s+(.*?)" + tail, up)
    if m:
        cond, then_src, else_src = m.group(1), m.group(2), m.group(3)
    else:
        m = re.fullmatch(r"(?is)IF\s+(.+?)\s+THEN\s+(.*?)" + tail, up)
        if not m:
            return None
        cond, then_src, else_src = m.group(1), m.group(2), ""
    cm = _MOD2_COND_RE.match(cond.strip())
    if not cm:
        return None
    op, rhs = cm.group(2), cm.group(3)
    # THEN fires on the EVEN parity when the test is "= 0" or "<> 1".
    then_is_even = ((op == "=" and rhs == "0")
                    or (op in ("<>", "!=") and rhs == "1"))
    try:
        then_fill = _alternation_branch_fill(then_src)
        else_fill = _alternation_branch_fill(else_src) if else_src else None
    except _NotAFillBranch:
        return None
    if then_fill is None and else_fill is None:
        return None
    if then_is_even:
        return {"even": then_fill, "odd": else_fill}
    return {"even": else_fill, "odd": then_fill}


_SRW_STYLE_MAP = {
    "set_font_face": ("FontFamily", lambda a: a.strip("'\" ")),
    "set_font_size": ("FontSize", lambda a: f"{a.strip()}pt"),
    "set_font_weight": ("FontWeight",
                        lambda a: "Bold" if "BOLD" in a.upper() else "Normal"),
    # RECOGNIZED, NO SSRS MAPPING. srw.set_font_style('ITALIC') asks for an
    # oblique face the Oracle export dialect never paints: 16 truth PDFs /
    # 142,831 spans carry ZERO italic-flagged spans and no *-Oblique font
    # resource, while bold IS honoured (see models.ORACLE_RENDERS_ITALIC).
    # Emitting FontStyle here would make the SSRS render diverge from the
    # truth exactly where a trigger fires. 'PLAIN' is a no-op for the same
    # reason. Other srw style calls in the same trigger still translate.
    "set_font_style": (None, None),
    "set_text_color": ("Color", lambda a: a.strip("'\" ").title()),
    "set_foreground_fill_color": ("BackgroundColor",
                                  lambda a: a.strip("'\" ").title()),
    "set_fill_pattern": (None, None),        # recognized, no SSRS mapping
    "set_charmode_text": (None, None),
}


def translate_format_trigger_style(body: str,
                                   resolve: Optional[
                                       Callable[[str], str]] = None
                                   ) -> Optional[tuple]:
    """Reduce a conditional-STYLING format trigger — the dominant wild
    pattern ``if (<cond>) then srw.set_font_weight(...); ... end if;
    return (true);`` — to ``(cond_vb, {ssrs_style_prop: value})``.
    Returns None for anything else (incl. visibility triggers, which
    translate_format_trigger handles)."""
    if not (body or "").strip():
        return None
    src = _strip_comments(_body_between_begin_end(body))
    up = re.sub(r"\s+", " ", src).strip()
    m = re.fullmatch(
        r"(?is)IF\s*\(?\s*(.+?)\s*\)?\s*THEN\s+(.*?)\s*END\s*IF\s*;?"
        r"\s*RETURN\s*\(?\s*TRUE\s*\)?\s*;?", up)
    if not m:
        return None
    cond, calls_src = m.group(1), m.group(2)
    styles = {}
    ok_calls = 0
    for cm in re.finditer(r"(?is)srw\s*\.\s*(\w+)\s*\(\s*([^)]*)\s*\)\s*;?",
                          calls_src):
        fn, arg = cm.group(1).lower(), cm.group(2)
        if fn not in _SRW_STYLE_MAP:
            return None            # unknown srw call: stay conservative
        prop, conv = _SRW_STYLE_MAP[fn]
        ok_calls += 1
        if prop:
            try:
                styles[prop] = conv(arg)
            except Exception:  # noqa: BLE001
                return None
    # The THEN block must be srw calls ONLY (no assignments/returns hiding).
    residue = re.sub(r"(?is)srw\s*\.\s*\w+\s*\([^)]*\)\s*;?", "", calls_src)
    if residue.strip() or not ok_calls or not styles:
        return None
    r = translate_expr(cond, resolve)
    if not r.get("ok") or not r.get("vb"):
        return None
    return (r["vb"], styles)


def cursor_formula_to_subquery(body: str, outer_cols, param_names
                               ) -> Optional[str]:
    """Translate a SINGLE-FETCH cursor formula (the dominant Oracle CF_
    pattern: CURSOR c IS SELECT ...; OPEN c; FETCH c INTO rec; RETURN ...)
    into a scalar correlated subquery against the wrapper alias ``O``:

        (SELECT MAX(<expr>) [KEEP (DENSE_RANK FIRST ORDER BY <order>)]
           FROM <from> WHERE <where, :col -> O.col>)

    ``MAX(...) KEEP (DENSE_RANK FIRST ...)`` reproduces first-row-by-order
    at correlation depth 1 (a nested ROWNUM=1 subquery cannot see O).
    Conservative: multi-column cursors decline unless RETURN names the
    column; LOOP/concat bodies decline (kept as honest NULL stubs)."""
    src = _strip_comments(body or "")
    if re.search(r"(?i)\b(LOOP|WHILE|FOR\s+\w+\s+IN)\b", src):
        return None
    m = re.search(r"(?is)\bCURSOR\s+(\w+)\s+IS\s+(SELECT\b.*?);", src)
    if not m:
        return None
    if len(re.findall(r"(?i)\bCURSOR\b", src)) != 1:
        return None
    sel = m.group(2).strip()
    if not re.search(r"(?i)\bFETCH\b", src):
        return None
    # Split the cursor SELECT: list / FROM / WHERE / ORDER BY (top level).
    ms = re.match(r"(?is)SELECT\s+(.*?)\s+FROM\s+(.*)$", sel)
    if not ms:
        return None
    sel_list, rest = ms.group(1), ms.group(2)
    mo = re.search(r"(?is)\bORDER\s+BY\s+(.*)$", rest)
    order = mo.group(1).strip().rstrip(";") if mo else ""
    if mo:
        rest = rest[:mo.start()].strip()
    # Multiple select items? Need RETURN rec.<col> to pick one; otherwise
    # decline. (Top-level comma split.)
    depth = 0
    items = []
    cur = []
    for ch in sel_list:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    items.append("".join(cur))
    expr = items[0].strip()
    if len(items) > 1:
        mr = re.search(r"(?is)\bRETURN\s+\w+\.(\w+)", src)
        if not mr:
            return None
        want = mr.group(1).upper()
        pick = None
        for it in items:
            it = it.strip()
            alias = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", it)
            base = re.search(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*$",
                             it.split(".")[-1])
            if (alias and alias.group(1).upper() == want) or \
                    (base and base.group(1).upper() == want):
                pick = it
                break
        if pick is None:
            return None
        expr = pick
    # Strip a trailing alias from the picked expression (invalid inside MAX).
    expr = re.sub(r"\s+[A-Za-z_][A-Za-z0-9_]*\s*$",
                  "", expr) if re.search(
        r"(?:\)|'|[A-Za-z0-9_])\s+[A-Za-z_][A-Za-z0-9_]*\s*$", expr) \
        and not re.search(r"(?i)\b(END|NULL)\s*$", expr) else expr
    # Rewrite :BIND -> O.BIND when BIND is an outer column; parameter binds
    # stay binds; any OTHER bind (unknown local) -> decline.
    ocols = {c.upper() for c in (outer_cols or [])}
    pnames = {p.upper() for p in (param_names or [])}
    bad = []

    def _bind(mm):
        nm = mm.group(1)
        if nm.upper() in ocols:
            return f"O.{nm}"
        if nm.upper() in pnames:
            return mm.group(0)
        bad.append(nm)
        return mm.group(0)
    rest2 = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", _bind, rest)
    if bad:
        return None
    agg = (f"MAX({expr}) KEEP (DENSE_RANK FIRST ORDER BY {order})"
           if order else f"MAX({expr})")
    return f"(SELECT {agg}\n   FROM {rest2})"


# ---------------------------------------------------------------------------
# Block flattening + SELECT ... INTO normalisation
# ---------------------------------------------------------------------------
# Real Oracle Reports formulas wrap every lookup in its own guarded block:
#
#     begin
#        begin
#           select x into v from t where ...;
#        exception when no_data_found then v := 'A';
#        end;
#        return v;
#     end;
#
# ``_body_between_begin_end`` cut at the FIRST ``EXCEPTION`` it saw, which
# for that shape threw away the RETURN, so the formula was "not reducible"
# and fell back to the DS_REPORT_FORMULAS stub. The flattener below walks
# BEGIN / EXCEPTION / END (and CASE ... END, END IF, END LOOP) properly,
# inlines every nested block's statements, drops the handlers, and records
# the simple ``v := <expr>`` defaults a NO_DATA_FOUND / OTHERS handler
# assigns, so the SQL path can keep them (NVL).

_BLOCK_TOKEN_RE = re.compile(
    r"'(?:''|[^'])*'"
    r"|\bEND\s+(?:IF|LOOP|CASE)\b"
    r"|\bBEGIN\b|\bEXCEPTION\b|\bCASE\b|\bEND\b",
    re.IGNORECASE,
)

_DECL_SKIP = {"CURSOR", "TYPE", "PRAGMA", "SUBTYPE", "FUNCTION",
              "PROCEDURE"}


def _declared_locals(src: str) -> Dict[str, Optional[str]]:
    """``{LOCAL_UPPER: default_expr_or_None}`` for the declaration section of
    a FUNCTION ... IS|AS <decls> BEGIN wrapper (empty for anonymous bodies)."""
    m = re.search(r"\bBEGIN\b", src, re.IGNORECASE)
    if not m:
        return {}
    head = src[:m.start()]
    hm = re.search(r"(?is)\bRETURN\b\s+[\w.%]+(?:\s*\([^)]*\))?\s*\b(?:IS|AS)\b",
                   head)
    if not hm:
        hm = re.search(r"(?is)\b(?:IS|AS|DECLARE)\b", head)
        if not hm:
            return {}
    decls = head[hm.end():]
    out: Dict[str, Optional[str]] = {}
    for d in _split_statements(decls):
        dm = re.match(r"(?is)^\s*([A-Za-z_]\w*)\s+(.*)$", d)
        if not dm or dm.group(1).upper() in _DECL_SKIP:
            continue
        default = None
        am = re.search(r"(?is)(?::=|\bDEFAULT\b)\s*(.*)$", dm.group(2))
        if am:
            default = am.group(1).strip()
        out[dm.group(1).upper()] = default
    return out


def _handler_defaults(handler: str) -> Dict[str, str]:
    """``v := expr`` assignments made by a NO_DATA_FOUND / OTHERS handler
    whose statements are ONLY assignments (plus NULL / SRW.MESSAGE noise)."""
    out: Dict[str, str] = {}
    for wm in re.finditer(r"(?is)\bWHEN\b(.*?)\bTHEN\b(.*?)(?=\bWHEN\b|$)",
                          handler):
        names = {n.strip().upper().split(".")[-1]
                 for n in re.split(r"(?i)\bOR\b", wm.group(1))}
        if not names & {"NO_DATA_FOUND", "OTHERS"}:
            continue
        assigns: Dict[str, str] = {}
        for st in _split_statements(wm.group(2)):
            if re.match(r"(?is)^\s*(NULL|SRW\.MESSAGE\b.*)$", st):
                continue
            am = _ASSIGN_RE.match(st)
            if not am:
                assigns = {}
                break
            val = am.group(2).strip()
            if val.upper() != "NULL":  # NVL(v, NULL) is a no-op
                assigns[am.group(1).upper()] = val
        out.update(assigns)
    return out


def _flatten_blocks(src: str):
    """Return ``(flat_statements, handler_defaults)`` for a comment-free
    formula source. Nested anonymous blocks are inlined, every EXCEPTION
    section is removed. Falls back to the whole string when there is no
    BEGIN."""
    m = re.search(r"\bBEGIN\b", src, re.IGNORECASE)
    if not m:
        return src.strip(), {}
    out: List[str] = []
    defaults: Dict[str, str] = {}
    # stack frames: ["block", in_handler, handler_start, out_index] | ["case"]
    stack: List[list] = [["block", False, 0, 0]]
    pos = m.end()

    def _emitting() -> bool:
        return not any(fr[0] == "block" and fr[1] for fr in stack)

    for tm in _BLOCK_TOKEN_RE.finditer(src, pos):
        tok = tm.group().upper()
        if tok.startswith("'"):
            continue
        if _emitting():
            out.append(src[pos:tm.start()])
        pos = tm.end()
        if tok.startswith("END") and tok != "END":
            if re.match(r"(?i)END\s+CASE", tok) and stack and \
                    stack[-1][0] == "case":
                stack.pop()
            if _emitting():
                out.append(tm.group())
            continue
        if tok == "CASE":
            stack.append(["case"])
            if _emitting():
                out.append(tm.group())
            continue
        if tok == "BEGIN":
            stack.append(["block", False, 0, len(out)])
            continue
        if tok == "EXCEPTION":
            for fr in reversed(stack):
                if fr[0] == "block":
                    if not fr[1]:
                        fr[1], fr[2] = True, tm.end()
                    break
            continue
        # plain END
        if stack and stack[-1][0] == "case":
            stack.pop()
            if _emitting():
                out.append(tm.group())
            continue
        fr = stack.pop() if stack else None
        # swallow an optional label and the terminating ';'
        lm = re.match(r"\s*(?:[A-Za-z_]\w*)?\s*;?", src[pos:])
        if lm:
            pos += lm.end()
        if not stack:
            break
        if _emitting():
            out.append(";")
            if fr and fr[1]:
                # A NO_DATA_FOUND / OTHERS handler that just assigns a
                # fallback to a variable THIS block selects INTO keeps that
                # fallback: ``v := NVL(v, fallback)`` right after the block.
                targets = _assigned_names("".join(out[fr[3]:]))
                for var, dflt in _handler_defaults(
                        src[fr[2]:tm.start()]).items():
                    if var in targets:
                        defaults[var] = dflt
                        out.append(f"\n{var} := NVL({var}, {dflt});")
    else:
        if _emitting():
            out.append(src[pos:])
    return "".join(out).strip(), defaults


def _split_top_list(s: str) -> List[str]:
    """Split on top-level commas (parens + string literals respected)."""
    out, buf, depth, i = [], [], 0, 0
    while i < len(s):
        c = s[i]
        if c == "'":
            j = i + 1
            while j < len(s):
                if s[j] == "'":
                    if j + 1 < len(s) and s[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            buf.append(s[i:j + 1])
            i = j + 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        if c == "," and depth == 0:
            out.append("".join(buf).strip())
            buf = []
        else:
            buf.append(c)
        i += 1
    out.append("".join(buf).strip())
    return out


_SELECT_INTO_RE = re.compile(
    r"(?is)^\s*SELECT\s+(.*?)\s+INTO\s+(.*?)\s+FROM\s+(.*)$")
_STMT_START_RE = re.compile(r"(?is)(^|;|\bTHEN\b|\bELSE\b)(\s*)(?=SELECT\b)")
_AGG_FN_RE = re.compile(r"(?i)\b(SUM|COUNT|AVG|MIN|MAX|LISTAGG|STDDEV|VARIANCE)\s*\(")


def _select_into_parts(stmt: str):
    """``(exprs, targets, from_rest)`` for a ``SELECT .. INTO .. FROM ..``
    statement, or None."""
    m = _SELECT_INTO_RE.match(stmt)
    if not m:
        return None
    exprs = _split_top_list(m.group(1))
    targets = [t.strip() for t in _split_top_list(m.group(2))]
    if len(exprs) != len(targets) or not all(
            re.match(r"^:?[A-Za-z_]\w*$", t) for t in targets):
        return None
    return exprs, targets, m.group(3).strip().rstrip(";").strip()


def _lookup_subquery(expr: str, from_rest: str) -> Optional[str]:
    """Scalar subquery reproducing ``SELECT expr INTO v FROM from_rest``.
    A non-aggregate lookup is pinned to one row (``ROWNUM = 1``, as
    SELECT INTO yields at most one); an aggregate select already returns
    exactly one row. Declines GROUP BY / UNION / ORDER BY shapes."""
    if re.search(r"(?i)\b(GROUP\s+BY|UNION|INTERSECT|MINUS|ORDER\s+BY|"
                 r"CONNECT\s+BY|FOR\s+UPDATE)\b", from_rest):
        return None
    if _AGG_FN_RE.search(expr):
        return f"(SELECT {expr} FROM {from_rest})"
    wm = re.search(r"(?i)\bWHERE\b", from_rest)
    if wm:
        cond = from_rest[wm.end():].strip()
        return (f"(SELECT {expr} FROM {from_rest[:wm.start()].strip()} "
                f"WHERE ({cond}) AND ROWNUM = 1)")
    return f"(SELECT {expr} FROM {from_rest} WHERE ROWNUM = 1)"


def _normalize_select_into(body: str, sql_mode: bool,
                           defaults: Optional[Dict[str, str]] = None) -> str:
    """Rewrite every ``SELECT e1[, e2] INTO v1[, v2] FROM ...;`` statement
    into plain ``v := ...;`` assignments.

    ``FROM DUAL`` selects are pure computation (``v := e``) in both modes.
    Table lookups become ``v := (SELECT e FROM ... AND ROWNUM = 1)`` only in
    ``sql_mode``; otherwise they are left untouched, so the VB translator
    sees an unassigned local and declines (VB cannot query a database)."""
    defaults = defaults or {}
    stmts = []
    for s in _split_statements(body):
        stmts.append(s)
    out: List[str] = []
    for s in stmts:
        out.append(_rewrite_select_stmt(s, sql_mode, defaults))
    return ";\n".join(out) + (";" if out else "")


def _rewrite_select_stmt(stmt: str, sql_mode: bool,
                         defaults: Dict[str, str]) -> str:
    # A statement may carry a prefix (``IF c THEN select ...``): rewrite the
    # SELECT at the last statement-start boundary.
    starts = list(_STMT_START_RE.finditer(stmt))
    if not starts:
        return stmt
    st = starts[-1]
    prefix, core = stmt[:st.end()], stmt[st.end():]
    parts = _select_into_parts(core)
    if parts is None:
        return stmt
    exprs, targets, rest = parts
    is_dual = rest.strip().upper() == "DUAL"
    if not is_dual and not sql_mode:
        return stmt
    assigns = []
    for e, t in zip(exprs, targets):
        if is_dual:
            val = e
        else:
            val = _lookup_subquery(e, rest)
            if val is None:
                return stmt
        assigns.append(f"{t} := {val}")
    return prefix + ";\n".join(assigns)


def _prepared_body(plsql_body: str, sql_mode: bool):
    """(reducible statement text, declared locals, handler defaults)."""
    src = _strip_comments(plsql_body or "")
    locals_ = _declared_locals(src)
    flat, defaults = _flatten_blocks(src)
    return _normalize_select_into(flat, sql_mode, defaults), locals_, defaults


# ---------------------------------------------------------------------------
# PL/SQL formula -> Oracle SQL scalar expression
# ---------------------------------------------------------------------------
_SQL_DECLINE_RE = re.compile(
    r"(?i)\b(LOOP|WHILE|CURSOR|FETCH|OPEN|EXECUTE\s+IMMEDIATE|RAISE)\b")


def _has_procedure_call(body: str) -> bool:
    """A bare procedure-call statement (``pkg.load(:x);``) fills package
    state or OUT parameters SQL cannot see. SRW.* calls are report-engine
    noise and are ignored."""
    for s in _split_statements(body):
        for part in re.split(r"(?i)\bTHEN\b|\bELSE\b", s):
            p = part.strip()
            if not p or re.match(r"(?i)^SRW\.", p):
                continue
            if re.match(r"(?is)^(?:END\s+IF|NULL)$", p):
                continue
            if re.match(r"(?is)^[A-Za-z_][\w.$#]*\s*(\(.*\))?$", p) and \
                    not re.match(r"(?i)^(RETURN|NULL|END|ELSIF|IF)\b", p):
                return True
    return False


def formula_to_sql(plsql_body: str,
                   outer_cols=None,
                   param_names=None,
                   outer_alias: str = "O",
                   row_binds: Optional[Dict[str, str]] = None
                   ) -> Optional[dict]:
    """Translate a formula body to ONE Oracle SQL scalar expression.

    The VB path covers pure computation; this path covers what VB cannot:
    table lookups (``SELECT .. INTO v FROM t WHERE ..`` -> scalar
    subquery) and calls to database functions (``F_Direccion(:p_x)``).

    Binds are rewritten so the expression can be evaluated as a select-list
    item: a bind naming an ``outer_cols`` column becomes
    ``<outer_alias>.col`` (correlated to the owning query's current row); a
    bind naming a report parameter stays a bind (spelled as declared). Any
    other bind (another formula, a summary, a local), any surviving local
    variable, or any procedure-call statement -> None, so nothing that
    cannot run is ever emitted.

    Returns ``{"sql": expr, "row_dependent": bool, "uses_db": bool}``.
    """
    if not plsql_body or not plsql_body.strip():
        return None
    body, locals_, _defaults = _prepared_body(plsql_body, sql_mode=True)
    if _SQL_DECLINE_RE.search(_sql_code_only(body)) or \
            re.search(r"(?i)\bCURSOR\b", _strip_comments(plsql_body)):
        return None
    if _has_procedure_call(body):
        return None
    expr = _return_oracle_expr(body, locals_)
    if not expr:
        return None
    return _finish_sql(expr, locals_, outer_cols, param_names, outer_alias,
                       row_binds)


def _finish_sql(expr, locals_, outer_cols, param_names, outer_alias,
                row_binds=None):
    """Validate + bind-rewrite a reduced Oracle expression for use as a
    select-list item (see ``formula_to_sql``). ``row_binds`` maps a bind
    name (e.g. an Oracle <summary> over a linked child query) to a SQL
    expression already correlated to ``outer_alias``'s current row."""
    rb = {k.upper(): v for k, v in (row_binds or {}).items() if v}
    # Report-local functions do not exist in the database: inline them
    # (or give up -- never emit a call the database cannot resolve).
    lib = _local_lib()
    if lib is not None and not lib.is_empty():
        from .plsql_package import inline_sql_calls
        expr = inline_sql_calls(expr, lib)
        if expr is None:
            return None
    code = _sql_code_only(expr)
    for var in locals_:
        if re.search(rf"(?<![\w:.])\b{re.escape(var)}\b(?![\w(])", code,
                     re.IGNORECASE):
            return None
    if re.search(r"(?i)\b(TRUE|FALSE)\b", code):
        return None
    ocols = {c.upper(): c for c in (outer_cols or []) if c}
    pnames = {p.upper(): p for p in (param_names or []) if p}
    bad: List[str] = []
    row_dep = [False]

    def _bind(mm):
        nm = mm.group(1)
        if nm.upper() in ocols:
            row_dep[0] = True
            return f"{outer_alias}.{ocols[nm.upper()]}"
        if nm.upper() in pnames:
            return ":" + pnames[nm.upper()]
        if nm.upper() in rb:
            if re.search(rf"\b{re.escape(outer_alias)}\.", rb[nm.upper()]):
                row_dep[0] = True
            return "(" + rb[nm.upper()] + ")"
        bad.append(nm)
        return mm.group(0)

    sql = _sub_outside_strings(expr, r"(?<![\w:]):([A-Za-z_]\w*)", _bind)
    if bad:
        return None
    uses_db = bool(re.search(r"(?i)\bSELECT\b", _sql_code_only(sql)))
    return {"sql": sql, "row_dependent": row_dep[0], "uses_db": uses_db}


def _sql_code_only(s: str) -> str:
    """``s`` with string literals blanked (so a word inside quotes never
    reads as code)."""
    return re.sub(r"'(?:''|[^'])*'", "''", s)


def _sub_outside_strings(s: str, pattern: str, repl) -> str:
    """``re.sub`` applied only to the parts of ``s`` outside string
    literals."""
    parts = re.split(r"('(?:''|[^'])*')", s)
    rx = re.compile(pattern, re.IGNORECASE)
    for i in range(0, len(parts), 2):
        parts[i] = rx.sub(repl, parts[i])
    return "".join(parts)


def placeholder_return_body(plsql_body: str, placeholder: str,
                            sql_mode: bool = False) -> Optional[str]:
    """A synthetic ``... RETURN <value>`` body computing the value a formula
    assigns to the placeholder column ``:placeholder`` (``:X := e`` or
    ``SELECT .. INTO .., :X``) as a side effect.

    The formula's statements up to the LAST top-level assignment are kept
    (so locals hold the values they had at that point) and the assignment
    becomes the RETURN. Declines (None) when the placeholder is also
    assigned inside an IF (its value would depend on a branch this cut
    does not see) or not assigned at top level at all."""
    if not plsql_body or not placeholder:
        return None
    body, _l, _d = _prepared_body(plsql_body, sql_mode=sql_mode)
    stmts = _split_top_level(body)
    rx = re.compile(rf"(?is)^\s*:{re.escape(placeholder)}\s*:=\s*(.*)$")
    hit = None
    for i, st in enumerate(stmts):
        if _IFBLOCK_RE.match(st):
            if re.search(rf"(?i):{re.escape(placeholder)}\s*:=", st) or \
                    re.search(rf"(?is)\bINTO\b[^;]*:{re.escape(placeholder)}\b", st):
                return None
            continue
        if rx.match(st):
            hit = i
    if hit is None:
        return None
    val = rx.match(stmts[hit]).group(1).strip()
    return ";\n".join(stmts[:hit] + [f"RETURN {val}"]) + ";"


def placeholder_to_sql(plsql_body: str, placeholder: str, outer_cols=None,
                       param_names=None, outer_alias: str = "O",
                       row_binds: Optional[Dict[str, str]] = None
                       ) -> Optional[dict]:
    """``formula_to_sql`` for a placeholder a formula fills as a side
    effect (see ``placeholder_return_body``)."""
    src = _strip_comments(plsql_body or "")
    if re.search(r"(?i)\bCURSOR\b", src):
        return None
    synth = placeholder_return_body(plsql_body, placeholder, sql_mode=True)
    if not synth:
        return None
    if _SQL_DECLINE_RE.search(_sql_code_only(synth)) or \
            _has_procedure_call(synth):
        return None
    expr = _return_oracle_expr(synth, _declared_locals(src))
    if not expr:
        return None
    return _finish_sql(expr, _declared_locals(src), outer_cols, param_names,
                       outer_alias, row_binds)


def placeholder_oracle_expr(plsql_body: str, placeholder: str
                            ) -> Optional[str]:
    """The Oracle expression (pure computation, VB-translatable shape) a
    formula assigns to placeholder ``:placeholder``, with locals resolved;
    None when not recoverable. Table lookups are NOT folded in (VB cannot
    query a database) -- ``placeholder_to_sql`` covers those."""
    synth = placeholder_return_body(plsql_body, placeholder, sql_mode=False)
    if not synth:
        return None
    return _return_oracle_expr(
        synth, _declared_locals(_strip_comments(plsql_body or "")))
