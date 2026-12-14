"""Report-local PL/SQL program units -> SSRS custom code (VB.NET) and SQL.

Oracle Reports lets a report carry its own PL/SQL: packages (spec + body)
and stand-alone functions/procedures under <programUnits>.  Formulas call
them (``EBS.number_to_words(:amount, :cur, 2)``) and none of them exist in
the database, so neither the VB formula path nor the SQL path could use
them -- every such formula shipped as a stub.

This module parses those units into a small AST and translates each
subprogram two ways:

* **VB (default)** -- a ``Public Function`` in the report's ``<Code>``
  element.  Every value is carried as ``Object`` and every operation goes
  through a small ``Ora_*`` runtime (also emitted into ``<Code>``) that
  reproduces Oracle semantics: NULL propagation, ``'' IS NULL``,
  three-valued AND/OR, TO_CHAR number/date masks, SUBSTR/INSTR position
  rules, NUMBER(p,s) rounding on assignment.  Formulas then call
  ``Code.PKG_fn(...)``.
* **SQL (fallback)** -- a subprogram VB cannot run (it reads tables, opens
  cursors, references report columns) is reduced to ONE Oracle expression
  by the formula reducer and inlined, parameters substituted, wherever a
  formula translated to SQL calls it.

Public API:
    build_library(units, param_names) -> LocalLibrary
    activate(lib) / active()          -- the library formula translation sees
    code_for_calls(lib, text)         -- VB source for every Code.X(...) used
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------
_TOKEN_RE = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<c1>--[^\n]*)
    | (?P<c2>/\*.*?(?:\*/|\Z))
    | (?P<str>[nN]?'(?:''|[^'])*')
    | (?P<num>(?:\d+(?:\.(?!\.)\d*)?|\.\d+)(?:[eE][+-]?\d+)?)
    | (?P<bind>:[A-Za-z_][\w$#]*)
    | (?P<qid>"[^"]+")
    | (?P<op>:=|=>|\.\.|\|\||\*\*|<>|!=|\^=|~=|<=|>=|<<|>>|[-+*/=<>(),;.%@])
    | (?P<id>[A-Za-z_][\w$#]*)
    """,
    re.VERBOSE | re.DOTALL,
)

_Q_CLOSE = {"[": "]", "{": "}", "(": ")", "<": ">"}


@dataclass
class Tok:
    kind: str
    text: str
    pos: int
    end: int

    @property
    def up(self) -> str:
        return self.text.upper()


def tokenize(src: str) -> List[Tok]:
    out: List[Tok] = []
    i, n = 0, len(src)
    while i < n:
        # q-quoted literal: q'[ ... ]'
        if src[i] in "qQ" and i + 2 < n and src[i + 1] == "'":
            d = src[i + 2]
            close = _Q_CLOSE.get(d, d) + "'"
            j = src.find(close, i + 3)
            if j >= 0:
                body = src[i + 3:j]
                out.append(Tok("str", "'" + body.replace("'", "''") + "'",
                               i, j + 2))
                i = j + 2
                continue
        m = _TOKEN_RE.match(src, i)
        if not m:
            # Unknown character: keep it as an opaque operator so the parser
            # can fail locally instead of the whole unit.
            out.append(Tok("op", src[i], i, i + 1))
            i += 1
            continue
        k = m.lastgroup
        if k not in ("ws", "c1", "c2"):
            text = m.group()
            if k == "str" and text[0] in "nN":
                text = text[1:]
            if k == "qid":
                k, text = "id", text[1:-1]
            out.append(Tok(k, text, m.start(), m.end()))
        i = m.end()
    return out


# ---------------------------------------------------------------------------
# AST
# ---------------------------------------------------------------------------
class Unsupported(Exception):
    pass


@dataclass
class TypeSpec:
    kind: str            # num | str | date | bool | any | bad
    scale: Optional[int] = None
    raw: str = ""
    ref: Optional[str] = None    # x%TYPE target (resolved later)


@dataclass
class VarDecl:
    name: str
    type: TypeSpec
    init: object = None          # expression AST
    constant: bool = False
    is_exception: bool = False


@dataclass
class Param:
    name: str
    type: TypeSpec
    mode: str = "IN"             # IN | OUT | IN OUT
    default: object = None
    default_src: str = ""


@dataclass
class Subprogram:
    name: str
    kind: str                    # FUNCTION | PROCEDURE
    params: List[Param]
    ret: Optional[TypeSpec]
    decls: List[VarDecl] = field(default_factory=list)
    body: list = field(default_factory=list)
    handlers: Optional[list] = None
    package: Optional[str] = None
    source: str = ""
    problems: List[str] = field(default_factory=list)
    nested: List["Subprogram"] = field(default_factory=list)


@dataclass
class Package:
    name: str
    globals: List[VarDecl] = field(default_factory=list)
    subprograms: List[Subprogram] = field(default_factory=list)
    init: Optional[list] = None
    problems: List[str] = field(default_factory=list)


_NUM_TYPES = {"NUMBER", "INTEGER", "INT", "PLS_INTEGER", "BINARY_INTEGER",
              "NATURAL", "NATURALN", "POSITIVE", "POSITIVEN", "SIGNTYPE",
              "SIMPLE_INTEGER", "FLOAT", "REAL", "DECIMAL", "DEC", "NUMERIC",
              "DOUBLE", "BINARY_DOUBLE", "BINARY_FLOAT", "SMALLINT"}
_INT_TYPES = {"INTEGER", "INT", "PLS_INTEGER", "BINARY_INTEGER", "NATURAL",
              "NATURALN", "POSITIVE", "POSITIVEN", "SIGNTYPE",
              "SIMPLE_INTEGER", "SMALLINT"}
_STR_TYPES = {"VARCHAR2", "VARCHAR", "CHAR", "NCHAR", "NVARCHAR2", "LONG",
              "CLOB", "NCLOB", "STRING", "CHARACTER", "ROWID", "UROWID"}
_DATE_TYPES = {"DATE", "TIMESTAMP"}

_STMT_STOP = {"END", "ELSIF", "ELSE", "EXCEPTION", "WHEN"}
_DB_STMTS = {"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE", "COMMIT",
             "ROLLBACK", "SAVEPOINT", "OPEN", "FETCH", "CLOSE", "EXECUTE",
             "LOCK", "SET", "WITH", "FORALL", "PIPE"}


class Parser:
    def __init__(self, src: str):
        self.src = src
        self.t = tokenize(src)
        self.i = 0

    # -- helpers -----------------------------------------------------------
    def peek(self, k: int = 0) -> Optional[Tok]:
        j = self.i + k
        return self.t[j] if j < len(self.t) else None

    def at_kw(self, *words, k: int = 0) -> bool:
        tk = self.peek(k)
        return tk is not None and tk.kind == "id" and tk.up in words

    def at_op(self, *ops, k: int = 0) -> bool:
        tk = self.peek(k)
        return tk is not None and tk.kind == "op" and tk.text in ops

    def eat_kw(self, *words) -> Optional[str]:
        if self.at_kw(*words):
            self.i += 1
            return self.t[self.i - 1].up
        return None

    def eat_op(self, *ops) -> Optional[str]:
        if self.at_op(*ops):
            self.i += 1
            return self.t[self.i - 1].text
        return None

    def expect_kw(self, *words) -> str:
        w = self.eat_kw(*words)
        if w is None:
            raise Unsupported(f"expected {'/'.join(words)} near {self._near()}")
        return w

    def expect_op(self, *ops) -> str:
        o = self.eat_op(*ops)
        if o is None:
            raise Unsupported(f"expected {'/'.join(ops)} near {self._near()}")
        return o

    def ident(self) -> str:
        tk = self.peek()
        if tk is None or tk.kind != "id":
            raise Unsupported(f"expected a name near {self._near()}")
        self.i += 1
        return tk.text

    def _near(self) -> str:
        tk = self.peek()
        return repr(tk.text) if tk else "end of text"

    def skip_to_semicolon(self) -> None:
        depth = 0
        while self.peek() is not None:
            tk = self.t[self.i]
            self.i += 1
            if tk.kind == "op":
                if tk.text == "(":
                    depth += 1
                elif tk.text == ")":
                    depth -= 1
                elif tk.text == ";" and depth <= 0:
                    return

    # -- compilation units -------------------------------------------------
    def parse_units(self) -> List[object]:
        units: List[object] = []
        while self.peek() is not None:
            if self.eat_op(";", "/"):
                continue
            if self.at_kw("CREATE"):
                self.i += 1
                if self.eat_kw("OR"):
                    self.expect_kw("REPLACE")
                self.eat_kw("EDITIONABLE", "NONEDITIONABLE")
            if self.at_kw("PACKAGE"):
                units.append(self.parse_package())
            elif self.at_kw("FUNCTION", "PROCEDURE"):
                sp = self.parse_subprogram(None)
                if sp is not None:
                    units.append(sp)
            else:
                # not something we understand (a trigger fragment...)
                return units
        return units

    def parse_package(self) -> Package:
        self.expect_kw("PACKAGE")
        self.eat_kw("BODY")
        name = self.ident()
        while self.eat_op("."):
            name = self.ident()
        while not self.at_kw("IS", "AS") and self.peek() is not None:
            self.i += 1                       # AUTHID ... etc.
        self.expect_kw("IS", "AS")
        pkg = Package(name=name)
        decls, subs = self.parse_decls(pkg.name)
        pkg.globals = decls
        pkg.subprograms = subs
        if self.eat_kw("BEGIN"):
            try:
                pkg.init = self.parse_stmts()
            except Unsupported as e:
                pkg.problems.append(f"package initialisation: {e}")
                pkg.init = [("unsupported", str(e))]
        self.expect_kw("END")
        if self.peek() is not None and self.peek().kind == "id" \
                and self.peek().up == name.upper():
            self.i += 1
        self.eat_op(";")
        return pkg

    def parse_type(self) -> TypeSpec:
        start = self.i
        first = self.ident()
        name = first
        while self.at_op(".") and self.peek(1) is not None \
                and self.peek(1).kind == "id":
            self.i += 1
            name += "." + self.ident()
        if self.eat_op("%"):
            attr = self.ident().upper()
            raw = self._raw(start)
            if attr == "TYPE":
                return TypeSpec("any", raw=raw, ref=name)
            return TypeSpec("bad", raw=raw)
        up = name.upper()
        scale: Optional[int] = None
        if up == "DOUBLE":
            self.eat_kw("PRECISION")
        if up == "LONG":
            self.eat_kw("RAW")
        if self.eat_op("("):
            nums = []
            while not self.at_op(")") and self.peek() is not None:
                tk = self.t[self.i]
                if tk.kind == "num":
                    nums.append(tk.text)
                self.i += 1
            self.expect_op(")")
            if up in ("NUMBER", "DECIMAL", "DEC", "NUMERIC"):
                scale = int(nums[1]) if len(nums) > 1 else (0 if nums else None)
        if up == "TIMESTAMP":
            if self.eat_kw("WITH"):
                self.eat_kw("LOCAL")
                self.expect_kw("TIME")
                self.expect_kw("ZONE")
        raw = self._raw(start)
        if up in _INT_TYPES:
            return TypeSpec("num", 0, raw)
        if up in _NUM_TYPES:
            return TypeSpec("num", scale, raw)
        if up in _STR_TYPES:
            return TypeSpec("str", raw=raw)
        if up in _DATE_TYPES:
            return TypeSpec("date", raw=raw)
        if up == "BOOLEAN":
            return TypeSpec("bool", raw=raw)
        return TypeSpec("bad", raw=raw)

    def _raw(self, start: int) -> str:
        if start >= len(self.t):
            return ""
        end = self.t[self.i - 1].end if self.i > start else self.t[start].end
        return self.src[self.t[start].pos:end]

    def parse_decls(self, package: Optional[str]):
        decls: List[VarDecl] = []
        subs: List[Subprogram] = []
        while self.peek() is not None and not self.at_kw("BEGIN", "END"):
            if self.at_kw("FUNCTION", "PROCEDURE"):
                sp = self.parse_subprogram(package)
                if sp is not None:
                    subs.append(sp)
                continue
            if self.at_kw("CURSOR", "TYPE", "SUBTYPE", "PRAGMA"):
                kw = self.t[self.i].up
                name = self.peek(1).text if self.peek(1) else ""
                self.skip_to_semicolon()
                if kw != "PRAGMA":
                    decls.append(VarDecl(name, TypeSpec("bad", raw=kw)))
                continue
            name = self.ident()
            if self.eat_kw("EXCEPTION"):
                self.expect_op(";")
                decls.append(VarDecl(name, TypeSpec("any"), is_exception=True))
                continue
            constant = bool(self.eat_kw("CONSTANT"))
            try:
                ts = self.parse_type()
            except Unsupported:
                self.skip_to_semicolon()
                decls.append(VarDecl(name, TypeSpec("bad")))
                continue
            if self.eat_kw("NOT"):
                self.expect_kw("NULL")
            init = None
            if self.eat_op(":=") or self.eat_kw("DEFAULT"):
                init = self.expr_until({";"})
            if not self.eat_op(";"):
                self.skip_to_semicolon()
            decls.append(VarDecl(name, ts, init, constant))
        return decls, subs

    def parse_subprogram(self, package: Optional[str]) -> Optional[Subprogram]:
        start_tok = self.i
        kind = self.expect_kw("FUNCTION", "PROCEDURE")
        name = self.ident()
        params: List[Param] = []
        if self.eat_op("("):
            while True:
                pname = self.ident()
                mode = "IN"
                if self.eat_kw("IN"):
                    if self.eat_kw("OUT"):
                        mode = "IN OUT"
                elif self.eat_kw("OUT"):
                    mode = "OUT"
                self.eat_kw("NOCOPY")
                ts = self.parse_type()
                default, dsrc = None, ""
                if self.eat_op(":=") or self.eat_kw("DEFAULT"):
                    d0 = self.i
                    default = self.expr_until({",", ")"})
                    dsrc = self._raw(d0)
                params.append(Param(pname, ts, mode, default, dsrc))
                if self.eat_op(","):
                    continue
                self.expect_op(")")
                break
        ret = None
        if kind == "FUNCTION":
            self.expect_kw("RETURN")
            ret = self.parse_type()
        while self.at_kw("DETERMINISTIC", "PIPELINED", "PARALLEL_ENABLE",
                         "RESULT_CACHE", "AUTHID", "CURRENT_USER", "DEFINER"):
            self.i += 1
        if self.eat_op(";"):
            return None                       # forward declaration / spec
        self.expect_kw("IS", "AS")
        sp = Subprogram(name, kind, params, ret, package=package)
        if self.at_kw("LANGUAGE", "EXTERNAL"):
            self.skip_to_semicolon()
            sp.problems.append("external (LANGUAGE) implementation")
            return sp
        sp.decls, sp.nested = self.parse_decls(package)
        if sp.nested:
            sp.problems.append("nested subprograms")
        self.expect_kw("BEGIN")
        sp.body, sp.handlers = self.parse_block_tail()
        if self.peek() is not None and self.peek().kind == "id" \
                and self.peek().up == name.upper():
            self.i += 1
        self.eat_op(";")
        end = self.t[self.i - 1].end if self.i > start_tok else len(self.src)
        sp.source = self.src[self.t[start_tok].pos:end]
        return sp

    def parse_block_tail(self):
        """After BEGIN: statements [EXCEPTION handlers] END (name not eaten)."""
        body = self.parse_stmts()
        handlers = None
        if self.eat_kw("EXCEPTION"):
            handlers = []
            while self.eat_kw("WHEN"):
                names = [self.qualified_name()]
                while self.eat_kw("OR"):
                    names.append(self.qualified_name())
                self.expect_kw("THEN")
                handlers.append((names, self.parse_stmts()))
        self.expect_kw("END")
        return body, handlers

    def qualified_name(self) -> str:
        n = self.ident()
        while self.eat_op("."):
            n += "." + self.ident()
        return n

    # -- statements --------------------------------------------------------
    def parse_stmts(self) -> list:
        out = []
        while self.peek() is not None:
            tk = self.peek()
            if tk.kind == "id" and tk.up in _STMT_STOP:
                break
            out.append(self.parse_stmt())
        return out

    def parse_stmt(self):
        label = None
        while self.eat_op("<<"):
            label = self.ident().upper()
            self.expect_op(">>")
        tk = self.peek()
        if tk is None:
            raise Unsupported("unexpected end of text")
        up = tk.up if tk.kind == "id" else ""
        if up == "IF":
            return self.parse_if()
        if up == "CASE":
            return self.parse_case_stmt()
        if up == "LOOP":
            self.i += 1
            body = self.parse_stmts()
            self._end_loop()
            return ("loop", label, body)
        if up == "WHILE":
            self.i += 1
            cond = self.expr_until({"LOOP"})
            self.expect_kw("LOOP")
            body = self.parse_stmts()
            self._end_loop()
            return ("while", label, cond, body)
        if up == "FOR":
            self.i += 1
            var = self.ident()
            self.expect_kw("IN")
            rev = bool(self.eat_kw("REVERSE"))
            if self.at_op("(") or not self._range_ahead():
                # cursor FOR loop
                while not self.at_kw("LOOP") and self.peek() is not None:
                    self.i += 1
                self.expect_kw("LOOP")
                self.parse_stmts()
                self._end_loop()
                return ("db", "cursor FOR loop")
            lo = self.expr_until({".."})
            self.expect_op("..")
            hi = self.expr_until({"LOOP"})
            self.expect_kw("LOOP")
            body = self.parse_stmts()
            self._end_loop()
            return ("for", label, var, rev, lo, hi, body)
        if up in ("EXIT", "CONTINUE"):
            self.i += 1
            lab = None
            if self.peek() is not None and self.peek().kind == "id" \
                    and self.peek().up != "WHEN":
                lab = self.ident().upper()
            cond = None
            if self.eat_kw("WHEN"):
                cond = self.expr_until({";"})
            self.expect_op(";")
            return (up.lower(), lab, cond)
        if up == "RETURN":
            self.i += 1
            e = None if self.at_op(";") else self.expr_until({";"})
            self.expect_op(";")
            return ("return", e)
        if up == "NULL" and self.at_op(";", k=1):
            self.i += 2
            return ("null",)
        if up in ("DECLARE", "BEGIN"):
            decls = []
            if self.eat_kw("DECLARE"):
                decls, nested = self.parse_decls(None)
                if nested:
                    raise Unsupported("nested subprograms in a block")
            self.expect_kw("BEGIN")
            body, handlers = self.parse_block_tail()
            if self.peek() is not None and self.peek().kind == "id" \
                    and not self.at_op(";"):
                self.i += 1                    # END label
            self.expect_op(";")
            return ("block", decls, body, handlers)
        if up == "RAISE":
            self.i += 1
            name = None if self.at_op(";") else self.qualified_name()
            self.expect_op(";")
            return ("raise", name)
        if up == "GOTO":
            self.skip_to_semicolon()
            return ("unsupported", "GOTO")
        if up in _DB_STMTS:
            start = self.i
            self.skip_to_semicolon()
            return ("db", self._raw(start))
        # assignment or procedure call
        start = self.i
        target = self.expr_until({":=", ";"})
        if self.eat_op(":="):
            val = self.expr_until({";"})
            self.expect_op(";")
            return ("assign", target, val)
        if not self.eat_op(";"):
            self.i = start
            self.skip_to_semicolon()
            return ("unsupported", self._raw(start))
        return ("callstmt", target)

    def _range_ahead(self) -> bool:
        depth = 0
        j = self.i
        while j < len(self.t):
            tk = self.t[j]
            if tk.kind == "op":
                if tk.text == "(":
                    depth += 1
                elif tk.text == ")":
                    depth -= 1
                elif tk.text == ".." and depth == 0:
                    return True
            if tk.kind == "id" and tk.up == "LOOP" and depth == 0:
                return False
            j += 1
        return False

    def _end_loop(self):
        self.expect_kw("END")
        self.expect_kw("LOOP")
        if self.peek() is not None and self.peek().kind == "id":
            self.i += 1
        self.expect_op(";")

    def parse_if(self):
        self.expect_kw("IF")
        branches = []
        cond = self.expr_until({"THEN"})
        self.expect_kw("THEN")
        branches.append((cond, self.parse_stmts()))
        els = None
        while True:
            if self.eat_kw("ELSIF"):
                c = self.expr_until({"THEN"})
                self.expect_kw("THEN")
                branches.append((c, self.parse_stmts()))
                continue
            if self.eat_kw("ELSE"):
                els = self.parse_stmts()
            break
        self.expect_kw("END")
        self.expect_kw("IF")
        self.expect_op(";")
        return ("if", branches, els)

    def parse_case_stmt(self):
        self.expect_kw("CASE")
        sel = None if self.at_kw("WHEN") else self.expr_until({"WHEN"})
        whens = []
        while self.eat_kw("WHEN"):
            w = self.expr_until({"THEN"})
            self.expect_kw("THEN")
            whens.append((w, self.parse_stmts()))
        els = None
        if self.eat_kw("ELSE"):
            els = self.parse_stmts()
        self.expect_kw("END")
        self.expect_kw("CASE")
        if self.peek() is not None and self.peek().kind == "id":
            self.i += 1
        self.expect_op(";")
        return ("case", sel, whens, els)

    # -- expressions -------------------------------------------------------
    def expr_until(self, terms: Set[str]):
        """Parse one expression; on failure capture it as ('raw', ...) and
        resynchronise on the first terminator at paren depth 0 so the
        surrounding statement structure survives."""
        start = self.i
        try:
            e = self.p_or()
            tk = self.peek()
            if tk is None or (tk.text in terms or tk.up in terms):
                return e
            raise Unsupported(f"unexpected {tk.text!r}")
        except Unsupported as exc:
            self.i = start
            depth = 0
            while self.peek() is not None:
                tk = self.peek()
                if depth == 0 and (tk.text in terms or
                                   (tk.kind == "id" and tk.up in terms)):
                    break
                if tk.kind == "op" and tk.text == "(":
                    depth += 1
                elif tk.kind == "op" and tk.text == ")":
                    if depth == 0:
                        break
                    depth -= 1
                self.i += 1
            return ("raw", str(exc))

    def p_or(self):
        left = self.p_and()
        while self.eat_kw("OR"):
            left = ("or", left, self.p_and())
        return left

    def p_and(self):
        left = self.p_not()
        while self.eat_kw("AND"):
            left = ("and", left, self.p_not())
        return left

    def p_not(self):
        if self.eat_kw("NOT"):
            return ("not", self.p_not())
        return self.p_cmp()

    def p_cmp(self):
        left = self.p_add()
        if self.eat_kw("IS"):
            neg = bool(self.eat_kw("NOT"))
            self.expect_kw("NULL")
            return ("isnull", left, neg)
        neg = False
        if self.at_kw("NOT") and self.at_kw("LIKE", "BETWEEN", "IN", k=1):
            self.i += 1
            neg = True
        if self.eat_kw("LIKE"):
            pat = self.p_add()
            esc = self.p_add() if self.eat_kw("ESCAPE") else None
            return ("like", left, pat, esc, neg)
        if self.eat_kw("BETWEEN"):
            lo = self.p_add()
            self.expect_kw("AND")
            return ("between", left, lo, self.p_add(), neg)
        if self.eat_kw("IN"):
            self.expect_op("(")
            items = [self.p_or()]
            while self.eat_op(","):
                items.append(self.p_or())
            self.expect_op(")")
            return ("in", left, items, neg)
        op = self.eat_op("=", "<>", "!=", "^=", "~=", "<", ">", "<=", ">=")
        if op:
            op = "<>" if op in ("!=", "^=", "~=") else op
            return ("cmp", op, left, self.p_add())
        return left

    def p_add(self):
        left = self.p_mul()
        while True:
            op = self.eat_op("+", "-", "||")
            if not op:
                return left
            left = ("bin", op, left, self.p_mul())

    def p_mul(self):
        left = self.p_unary()
        while True:
            op = self.eat_op("*", "/")
            if not op and self.eat_kw("MOD"):
                op = "MOD"
            if not op:
                return left
            left = ("bin", op, left, self.p_unary())

    def p_unary(self):
        if self.eat_op("-"):
            return ("neg", self.p_unary())
        if self.eat_op("+"):
            return self.p_unary()
        return self.p_pow()

    def p_pow(self):
        base = self.p_primary()
        if self.eat_op("**"):
            return ("bin", "**", base, self.p_unary())
        return base

    def p_primary(self):
        tk = self.peek()
        if tk is None:
            raise Unsupported("unexpected end of expression")
        if tk.kind == "num":
            self.i += 1
            return ("num", tk.text)
        if tk.kind == "str":
            self.i += 1
            return ("str", tk.text[1:-1].replace("''", "'"))
        if tk.kind == "bind":
            self.i += 1
            return ("bind", tk.text[1:])
        if tk.kind == "op" and tk.text == "(":
            self.i += 1
            e = self.p_or()
            self.expect_op(")")
            return e
        if tk.kind != "id":
            raise Unsupported(f"unexpected {tk.text!r}")
        up = tk.up
        if up == "NULL":
            self.i += 1
            return ("null",)
        if up in ("TRUE", "FALSE"):
            self.i += 1
            return ("bool", up == "TRUE")
        if up == "CASE":
            return self.p_case()
        if up in ("DATE", "TIMESTAMP") and self.peek(1) is not None \
                and self.peek(1).kind == "str":
            self.i += 2
            return ("datelit", self.t[self.i - 1].text[1:-1])
        if up in ("SELECT", "EXISTS", "PRIOR", "SQL"):
            raise Unsupported(f"{up} in an expression")
        parts = [self.ident()]
        while self.at_op(".") and self.peek(1) is not None \
                and self.peek(1).kind == "id":
            self.i += 1
            parts.append(self.ident())
        if self.at_op("%"):
            raise Unsupported("cursor attribute")
        if self.eat_op("("):
            pu = parts[-1].upper()
            if pu == "TRIM" and len(parts) == 1:
                return self.p_trim()
            if pu == "EXTRACT" and len(parts) == 1:
                fld = self.ident().upper()
                self.expect_kw("FROM")
                e = self.p_or()
                self.expect_op(")")
                return ("extract", fld, e)
            if pu == "CAST" and len(parts) == 1:
                e = self.p_or()
                self.expect_kw("AS")
                ts = self.parse_type()
                self.expect_op(")")
                return ("cast", e, ts)
            args = []
            if not self.at_op(")"):
                while True:
                    nm = None
                    if self.peek() is not None and self.peek().kind == "id" \
                            and self.at_op("=>", k=1):
                        nm = self.ident()
                        self.i += 1
                    args.append((nm, self.p_or()))
                    if not self.eat_op(","):
                        break
            self.expect_op(")")
            return ("call", parts, args)
        return ("name", parts)

    def p_trim(self):
        mode = self.eat_kw("LEADING", "TRAILING", "BOTH") or "BOTH"
        chars = None
        if self.eat_kw("FROM"):
            src = self.p_or()
        else:
            first = self.p_or()
            if self.eat_kw("FROM"):
                chars, src = first, self.p_or()
            else:
                src = first
        self.expect_op(")")
        return ("trim", mode, chars, src)

    def p_case(self):
        self.expect_kw("CASE")
        sel = None if self.at_kw("WHEN") else self.p_or()
        whens = []
        while self.eat_kw("WHEN"):
            w = self.p_or()
            self.expect_kw("THEN")
            whens.append((w, self.p_or()))
        els = self.p_or() if self.eat_kw("ELSE") else ("null",)
        self.expect_kw("END")
        return ("casex", sel, whens, els)


def parse_units(src: str) -> List[object]:
    """Every package / subprogram in ``src``; never raises."""
    p = Parser(src or "")
    try:
        return p.parse_units()
    except Unsupported:
        return []
    except Exception:  # noqa: BLE001 -- a bad unit never sinks a build
        return []


# ---------------------------------------------------------------------------
# VB emission
# ---------------------------------------------------------------------------
_VB_RESERVED = {
    w.upper() for w in """
    AddHandler AddressOf Alias And AndAlso As Boolean ByRef Byte ByVal Call
    Case Catch CBool CByte CChar CDate CDbl CDec Char CInt Class CLng CObj
    Const Continue CSByte CShort CSng CStr CType CUInt CULng CUShort Date
    Decimal Declare Default Delegate Dim DirectCast Do Double Each Else
    ElseIf End EndIf Enum Erase Error Event Exit False Finally For Friend
    Function Get GetType GetXMLNamespace Global GoSub GoTo Handles If
    Implements Imports In Inherits Integer Interface Is IsNot Let Lib Like
    Long Loop Me Mod Module MustInherit MustOverride MyBase MyClass
    Namespace Narrowing New Next Not Nothing NotInheritable NotOverridable
    Object Of On Operator Option Optional Or OrElse Overloads Overridable
    Overrides ParamArray Partial Private Property Protected Public
    RaiseEvent ReadOnly ReDim REM RemoveHandler Resume Return SByte Select
    Set Shadows Shared Short Single Static Step Stop String Structure Sub
    SyncLock Then Throw To True Try TryCast TypeOf UInteger ULong UShort
    Using Variant Wend When While Widening With WithEvents WriteOnly Xor
    Report Parameters Fields Globals User Code Math Convert Microsoft
    System IIf Len Mid Left Right Now Today Format Asc Chr Val Str Int Fix
    """.split()
}

# Oracle builtin -> (VB runtime helper, min args, max args, result kind)
_BUILTINS = {
    "NVL": ("Ora_Nvl", 2, 2, None), "NVL2": ("Ora_Nvl2", 3, 3, None),
    "COALESCE": ("Ora_Coalesce", 1, 99, None),
    "DECODE": ("Ora_Decode", 3, 255, None),
    "NULLIF": ("Ora_NullIf", 2, 2, None),
    "SUBSTR": ("Ora_Substr", 2, 3, "str"), "SUBSTRB": ("Ora_Substr", 2, 3, "str"),
    "INSTR": ("Ora_Instr", 2, 4, "num"), "INSTRB": ("Ora_Instr", 2, 4, "num"),
    "LENGTH": ("Ora_Length", 1, 1, "num"), "LENGTHB": ("Ora_Length", 1, 1, "num"),
    "UPPER": ("Ora_Upper", 1, 1, "str"), "LOWER": ("Ora_Lower", 1, 1, "str"),
    "INITCAP": ("Ora_InitCap", 1, 1, "str"),
    "LTRIM": ("Ora_LTrim", 1, 2, "str"), "RTRIM": ("Ora_RTrim", 1, 2, "str"),
    "REPLACE": ("Ora_Replace", 2, 3, "str"),
    "TRANSLATE": ("Ora_Translate", 3, 3, "str"),
    "LPAD": ("Ora_LPad", 2, 3, "str"), "RPAD": ("Ora_RPad", 2, 3, "str"),
    "CONCAT": ("Ora_Cat", 2, 2, "str"), "CHR": ("Ora_Chr", 1, 1, "str"),
    "ASCII": ("Ora_Ascii", 1, 1, "num"),
    "ROUND": ("Ora_Round", 1, 2, None), "TRUNC": ("Ora_Trunc", 1, 2, None),
    "FLOOR": ("Ora_Floor", 1, 1, "num"), "CEIL": ("Ora_Ceil", 1, 1, "num"),
    "ABS": ("Ora_Abs", 1, 1, "num"), "SIGN": ("Ora_Sign", 1, 1, "num"),
    "SQRT": ("Ora_Sqrt", 1, 1, "num"), "POWER": ("Ora_Power", 2, 2, "num"),
    "MOD": ("Ora_Mod", 2, 2, "num"), "EXP": ("Ora_Exp", 1, 1, "num"),
    "LN": ("Ora_Ln", 1, 1, "num"), "LOG": ("Ora_Log", 2, 2, "num"),
    "GREATEST": ("Ora_Greatest", 1, 99, None),
    "LEAST": ("Ora_Least", 1, 99, None),
    "TO_CHAR": ("Ora_ToChar", 1, 3, "str"), "TO_NCHAR": ("Ora_ToChar", 1, 3, "str"),
    "TO_NUMBER": ("Ora_ToNumber", 1, 3, "num"),
    "TO_DATE": ("Ora_ToDate", 1, 3, "date"),
    "TO_TIMESTAMP": ("Ora_ToDate", 1, 3, "date"),
    "ADD_MONTHS": ("Ora_AddMonths", 2, 2, "date"),
    "LAST_DAY": ("Ora_LastDay", 1, 1, "date"),
    "MONTHS_BETWEEN": ("Ora_MonthsBetween", 2, 2, "num"),
}
# Oracle accepts but ignores an NLS argument these helpers do not take.
_DROP_EXTRA = {"TO_CHAR": 2, "TO_NCHAR": 2, "TO_NUMBER": 2, "TO_DATE": 2,
               "TO_TIMESTAMP": 2}
_NOOP_CALLS = {"DBMS_OUTPUT", "SRW.MESSAGE", "SRW.REFERENCE",
               "SRW.SET_MAXROW", "SRW.TRACE_START", "SRW.TRACE_END"}
_HANDLER_TYPES = {
    "ZERO_DIVIDE": "TypeOf {e} Is DivideByZeroException",
    "VALUE_ERROR": ("TypeOf {e} Is InvalidCastException OrElse TypeOf {e} Is "
                    "FormatException OrElse TypeOf {e} Is OverflowException"),
    "INVALID_NUMBER": ("TypeOf {e} Is InvalidCastException OrElse TypeOf {e} "
                       "Is FormatException OrElse TypeOf {e} Is OverflowException"),
}
_DB_EXCEPTIONS = {"NO_DATA_FOUND", "TOO_MANY_ROWS", "DUP_VAL_ON_INDEX",
                  "CURSOR_ALREADY_OPEN", "INVALID_CURSOR", "LOGIN_DENIED",
                  "NOT_LOGGED_ON", "TIMEOUT_ON_RESOURCE", "STORAGE_ERROR",
                  "PROGRAM_ERROR", "ROWTYPE_MISMATCH", "SYS_INVALID_ROWID"}


def _vb_string(s: str) -> str:
    parts = re.split(r"(\r\n|\n|\r)", s)
    out = []
    for p in parts:
        if p == "\r\n":
            out.append("vbCrLf")
        elif p == "\n":
            out.append("vbLf")
        elif p == "\r":
            out.append("vbCr")
        elif p:
            out.append('"' + p.replace('"', '""') + '"')
    return " & ".join(out) if out else '""'


def _sanitize(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if not re.match(r"[A-Za-z]", s):
        s = "x" + s
    return s


@dataclass
class _Sym:
    vb: str
    kind: str                 # num/str/date/bool/any/exception
    scale: Optional[int] = None
    sub: Optional[Subprogram] = None


class _Emit:
    """Translate one subprogram to VB source."""

    def __init__(self, lib: "LocalLibrary", sp: Subprogram):
        self.lib = lib
        self.sp = sp
        self.lines: List[str] = []
        self.ind = 1
        self.problems: List[str] = []
        self.deps: Set[str] = set()
        self.scopes: List[Dict[str, _Sym]] = []
        self.used: Set[str] = set()
        self.loops: List[Tuple[Optional[str], str]] = []
        self.catch: List[str] = []
        self.counter = 0

    # -- naming ------------------------------------------------------------
    def fresh(self, base: str) -> str:
        b = _sanitize(base)
        cand, n = b, 1
        while (cand.upper() in self.used or cand.upper() in _VB_RESERVED
               or cand.upper() in self.lib.reserved_upper
               or cand.upper().startswith("ORA_")):
            n += 1
            cand = f"{b}_{n}"
        self.used.add(cand.upper())
        return cand

    def declare(self, name: str, ts: TypeSpec, is_exc=False) -> _Sym:
        kind = "exception" if is_exc else self.resolve_kind(ts)
        sym = _Sym(self.fresh(name), kind, ts.scale if ts.kind == "num" else None)
        if is_exc:
            sym.vb = name.upper()
        self.scopes[-1][name.upper()] = sym
        return sym

    def resolve_kind(self, ts: TypeSpec) -> str:
        if ts.kind == "bad":
            self.problems.append(f"unsupported type {ts.raw or '?'}")
            return "any"
        if ts.ref:
            parts = ts.ref.upper().split(".")
            if len(parts) == 1:
                s = self.lookup(parts[0])
                if s is not None:
                    return s.kind
            return "any"
        return ts.kind

    def lookup(self, up: str) -> Optional[_Sym]:
        for sc in reversed(self.scopes):
            if up in sc:
                return sc[up]
        return None

    def line(self, s: str) -> None:
        self.lines.append("  " * self.ind + s)

    # -- entry -------------------------------------------------------------
    def run(self) -> Optional[str]:
        sp = self.sp
        if sp.problems:
            self.problems.extend(sp.problems)
            return None
        self.scopes.append({})
        pkg_scope: Dict[str, _Sym] = {}
        if sp.package:
            for up, g in self.lib.globals.get(sp.package.upper(), {}).items():
                pkg_scope[up] = g
        self.scopes.append(pkg_scope)
        self.scopes.append({})
        # parameters
        sig = []
        optional = False
        entry: List[str] = []
        for p in sp.params:
            pvb = self.lib.param_vb(sp, p)
            self.used.add(pvb.upper())
            sym = _Sym(pvb, self.resolve_kind(p.type),
                       p.type.scale if p.type.kind == "num" else None)
            self.scopes[-1][p.name.upper()] = sym
            byref = p.mode != "IN"
            pfx = "ByRef" if byref else "ByVal"
            if p.default is not None or optional:
                # VB only accepts Nothing as an Object parameter's default;
                # the PL/SQL default is applied on entry instead.
                optional = True
                if p.default is not None:
                    code, kind = self.expr(p.default)
                    if kind != "null":
                        entry.append(f"If {sym.vb} Is Nothing Then {sym.vb} = {code}")
                sig.append(f"Optional {pfx} {sym.vb} As Object = Nothing")
            else:
                sig.append(f"{pfx} {sym.vb} As Object")
            if p.mode == "OUT":
                entry.append(f"{sym.vb} = Nothing")
            elif not byref and sym.kind in ("num", "str", "date", "bool"):
                entry.append(f"{sym.vb} = {self.conv(sym.vb, None, sym)}")
        vbname = self.lib.vb_name(sp)
        self.ret_sym = None
        if sp.kind == "FUNCTION":
            rk = self.resolve_kind(sp.ret) if sp.ret else "any"
            self.ret_sym = _Sym("", rk, sp.ret.scale if sp.ret and sp.ret.kind == "num" else None)
            head = f"Public Function {vbname}({', '.join(sig)}) As Object"
            tail = "End Function"
        else:
            head = f"Public Sub {vbname}({', '.join(sig)})"
            tail = "End Sub"
        for e in entry:
            self.line(e)
        if sp.package and self.lib.packages[sp.package.upper()].init:
            self.line(f"{self.lib.init_name(sp.package)}()")
            self.deps.add(self.lib.init_name(sp.package).upper())
        self.block(sp.decls, sp.body, sp.handlers)
        if self.problems:
            return None
        what = (f"{sp.package}.{sp.name}" if sp.package else sp.name)
        out = [f"' PL/SQL {sp.kind.lower()} {what} (report program unit)",
               head] + self.lines + [tail]
        return "\n".join(out)

    # -- blocks / statements ----------------------------------------------
    def block(self, decls, body, handlers) -> None:
        self.scopes.append({})
        try_open = handlers is not None and any(
            self._handler_live(h) for h in handlers)
        if try_open:
            self.line("Try")
            self.ind += 1
        for d in decls:
            if d.is_exception:
                self.declare(d.name, d.type, is_exc=True)
                continue
            sym = self.declare(d.name, d.type)
            init = "Nothing"
            if d.init is not None:
                init = self.assign_value(d.init, sym)
            self.line(f"Dim {sym.vb} As Object = {init}")
        self.stmts(body)
        if try_open:
            self.ind -= 1
            self.handlers(handlers)
            self.line("End Try")
        self.scopes.pop()

    def _handler_live(self, h) -> bool:
        names = [n.upper().split(".")[-1] for n in h[0]]
        return any(n not in _DB_EXCEPTIONS for n in names)

    def handlers(self, handlers) -> None:
        self.counter += 1
        ex = f"oraEx{self.counter}"
        for names, stmts in handlers:
            conds = []
            catch_all = False
            for n in names:
                nu = n.upper().split(".")[-1]
                if nu == "OTHERS":
                    catch_all = True
                elif nu in _HANDLER_TYPES:
                    conds.append(_HANDLER_TYPES[nu].format(e=ex))
                elif nu in _DB_EXCEPTIONS:
                    continue
                else:
                    sym = self.lookup(nu)
                    if sym is None or sym.kind != "exception":
                        self.problems.append(f"unknown exception {n}")
                        return
                    conds.append(f'{ex}.Message = "PLSQL-USER:{nu}"')
            if catch_all:
                self.line(f"Catch {ex} As Exception")
            elif conds:
                self.line(f"Catch {ex} As Exception When {' OrElse '.join(conds)}")
            else:
                continue
            self.ind += 1
            self.catch.append(ex)
            self.stmts(stmts)
            self.catch.pop()
            self.ind -= 1

    def stmts(self, stmts) -> None:
        for s in stmts:
            self.stmt(s)

    def stmt(self, s) -> None:
        k = s[0]
        if k == "null":
            return
        if k == "assign":
            self.assign(s[1], s[2])
        elif k == "if":
            for i, (c, body) in enumerate(s[1]):
                kw = "If" if i == 0 else "ElseIf"
                self.line(f"{kw} {self.cond(c)} Then")
                self.ind += 1
                self.stmts(body)
                self.ind -= 1
            if s[2] is not None:
                self.line("Else")
                self.ind += 1
                self.stmts(s[2])
                self.ind -= 1
            self.line("End If")
        elif k == "case":
            _k, sel, whens, els = s
            selv = None
            if sel is not None:
                self.counter += 1
                selv = f"oraCase{self.counter}"
                self.line(f"Dim {selv} As Object = {self.expr(sel)[0]}")
            for i, (w, body) in enumerate(whens):
                c = (f"Ora_T(Ora_Eq({selv}, {self.expr(w)[0]}))" if selv
                     else self.cond(w))
                self.line(f"{'If' if i == 0 else 'ElseIf'} {c} Then")
                self.ind += 1
                self.stmts(body)
                self.ind -= 1
            self.line("Else")
            self.ind += 1
            if els is not None:
                self.stmts(els)
            else:
                self.line('Throw New Exception("ORA-06592: CASE not found")')
            self.ind -= 1
            self.line("End If")
        elif k == "loop":
            self.loops.append((s[1], "Do"))
            self.line("Do")
            self.ind += 1
            self.stmts(s[2])
            self.ind -= 1
            self.line("Loop")
            self.loops.pop()
        elif k == "while":
            self.loops.append((s[1], "Do"))
            self.line(f"Do While {self.cond(s[2])}")
            self.ind += 1
            self.stmts(s[3])
            self.ind -= 1
            self.line("Loop")
            self.loops.pop()
        elif k == "for":
            _k, label, var, rev, lo, hi, body = s
            lo_c, hi_c = self.expr(lo)[0], self.expr(hi)[0]
            self.scopes.append({})
            sym = _Sym(self.fresh(var), "num", 0)
            self.scopes[-1][var.upper()] = sym
            if rev:
                self.line(f"For {sym.vb} As Long = Ora_Bound({hi_c}) To "
                          f"Ora_Bound({lo_c}) Step -1")
            else:
                self.line(f"For {sym.vb} As Long = Ora_Bound({lo_c}) To "
                          f"Ora_Bound({hi_c})")
            self.loops.append((label, "For"))
            self.ind += 1
            self.stmts(body)
            self.ind -= 1
            self.loops.pop()
            self.line("Next")
            self.scopes.pop()
        elif k in ("exit", "continue"):
            _k, label, cond = s
            if not self.loops:
                self.problems.append(f"{k.upper()} outside a loop")
                return
            if label is not None and label != self.loops[-1][0]:
                self.problems.append(f"{k.upper()} {label} (outer-loop jump)")
                return
            verb = "Exit" if k == "exit" else "Continue"
            act = f"{verb} {self.loops[-1][1]}"
            if cond is not None:
                self.line(f"If {self.cond(cond)} Then {act}")
            else:
                self.line(act)
        elif k == "return":
            if self.sp.kind == "PROCEDURE" or s[1] is None:
                self.line("Return Nothing" if self.sp.kind == "FUNCTION"
                          else "Return")
            else:
                self.line(f"Return {self.assign_value(s[1], self.ret_sym)}")
        elif k == "block":
            self.block(s[1], s[2], s[3])
        elif k == "raise":
            name = s[1]
            if name is None:
                if not self.catch:
                    self.problems.append("RAISE outside a handler")
                    return
                self.line("Throw")
                return
            nu = name.upper().split(".")[-1]
            if nu == "ZERO_DIVIDE":
                self.line("Throw New DivideByZeroException()")
            elif nu in ("VALUE_ERROR", "INVALID_NUMBER"):
                self.line(f'Throw New InvalidCastException("{nu}")')
            else:
                sym = self.lookup(nu)
                if sym is None or sym.kind != "exception":
                    self.problems.append(f"RAISE {name}")
                    return
                self.line(f'Throw New Exception("PLSQL-USER:{nu}")')
        elif k == "callstmt":
            self.call_stmt(s[1])
        elif k == "db":
            self.problems.append("reads or writes the database")
        else:
            self.problems.append(f"unsupported statement: {str(s[1])[:60]}")

    def assign(self, target, value) -> None:
        if target[0] == "bind":
            self.problems.append(f"assigns report item :{target[1]}")
            return
        if target[0] != "name" or len(target[1]) > 2:
            self.problems.append("assignment to a record/collection element")
            return
        sym = self.name_sym(target[1])
        if sym is None or sym.kind == "exception" or sym.sub is not None:
            self.problems.append(f"assignment to {'.'.join(target[1])}")
            return
        self.line(f"{sym.vb} = {self.assign_value(value, sym)}")

    def assign_value(self, value, sym: Optional[_Sym]) -> str:
        code, kind = self.expr(value)
        if sym is None:
            return code
        return self.conv(code, kind, sym)

    def conv(self, code: str, kind: Optional[str], sym: _Sym) -> str:
        if kind == "null":
            return "Nothing"
        tk = sym.kind
        if tk == "num":
            if sym.scale is not None:
                if kind == "int" and sym.scale >= 0:
                    return code
                return f"Ora_NumScale({code}, {sym.scale})"
            return code if kind in ("num", "int") else f"Ora_Num({code})"
        if tk == "str":
            return code if kind == "str" else f"Ora_Str({code})"
        if tk == "date":
            return code if kind == "date" else f"Ora_Date({code})"
        if tk == "bool":
            return code if kind == "bool" else f"Ora_Bool({code})"
        return code

    def call_stmt(self, e) -> None:
        if e[0] == "name":
            parts, args = e[1], []
        elif e[0] == "call":
            parts, args = e[1], e[2]
        else:
            self.problems.append("unsupported call statement")
            return
        dotted = ".".join(parts).upper()
        if dotted in _NOOP_CALLS or parts[0].upper() in _NOOP_CALLS:
            self.line(f"' {'.'.join(parts)}(...) has no SSRS equivalent")
            return
        if dotted == "RAISE_APPLICATION_ERROR" and len(args) >= 2:
            msg = self.expr(args[1][1])[0]
            self.line(f"Throw New Exception(Ora_Text({msg}))")
            return
        target = self.lib.resolve_call(parts, self.sp.package)
        if target is None or target.kind != "PROCEDURE":
            self.problems.append(f"calls {'.'.join(parts)}")
            return
        self.line(self.local_call(target, args))

    # -- expressions -------------------------------------------------------
    def cond(self, e) -> str:
        code, kind = self.expr(e)
        if kind == "boolv":
            return code
        return f"Ora_T({code})"

    def literal(self, e) -> Optional[str]:
        if e[0] == "num":
            return self.expr(e)[0]
        if e[0] == "str":
            return _vb_string(e[1]) if e[1] else "Nothing"
        if e[0] == "null":
            return "Nothing"
        if e[0] == "bool":
            return "True" if e[1] else "False"
        return None

    def name_sym(self, parts) -> Optional[_Sym]:
        up = [p.upper() for p in parts]
        if len(up) == 1:
            return self.lookup(up[0])
        if len(up) == 2:
            g = self.lib.globals.get(up[0], {}).get(up[1])
            if g is not None:
                return g
        return None

    def local_call(self, sp: Subprogram, args) -> str:
        vbname = self.lib.vb_name(sp)
        self.deps.add(vbname.upper())
        pmap = {p.name.upper(): p for p in sp.params}
        out = []
        pos_params = [p for p in sp.params]
        for idx, (nm, a) in enumerate(args):
            code = self.expr(a)[0]
            if nm is not None:
                p = pmap.get(nm.upper())
                if p is None:
                    self.problems.append(f"unknown parameter {nm}")
                    return "Nothing"
                out.append(f"{self.lib.param_vb(sp, p)}:={code}")
            else:
                if idx >= len(pos_params):
                    self.problems.append(f"too many arguments to {sp.name}")
                    return "Nothing"
                out.append(code)
        return f"{vbname}({', '.join(out)})"

    def expr(self, e) -> Tuple[str, Optional[str]]:
        k = e[0]
        if k == "num":
            t = e[1]
            if re.fullmatch(r"\d+", t):
                return (t if len(t) < 10 else t + "D"), "int"
            v = t if not t.startswith(".") else "0" + t
            if "e" in v.lower():
                return f"CDec({v})", "num"
            return v + "D", "num"
        if k == "str":
            return (_vb_string(e[1]), "str") if e[1] else ("Nothing", "null")
        if k == "null":
            return "Nothing", "null"
        if k == "bool":
            return ("True" if e[1] else "False"), "boolv"
        if k == "raw":
            self.problems.append(f"expression not understood ({e[1]})")
            return "Nothing", None
        if k == "bind":
            pn = self.lib.params.get(e[1].upper())
            if pn is None:
                self.problems.append(f"reads report column :{e[1]}")
                return "Nothing", None
            return f"Report.Parameters!{pn}.Value", None
        if k == "datelit":
            return f'Ora_ToDate({_vb_string(e[1])}, "YYYY-MM-DD HH24:MI:SS")', "date"
        if k == "name":
            return self.name_expr(e[1])
        if k == "call":
            return self.call_expr(e[1], e[2])
        if k == "neg":
            return f"Ora_Neg({self.expr(e[1])[0]})", "num"
        if k == "not":
            return f"Ora_Not({self.expr(e[1])[0]})", "bool"
        if k in ("and", "or"):
            fn = "Ora_And" if k == "and" else "Ora_Or"
            return f"{fn}({self.expr(e[1])[0]}, {self.expr(e[2])[0]})", "bool"
        if k == "cmp":
            fn = {"=": "Ora_Eq", "<>": "Ora_Ne", "<": "Ora_Lt", ">": "Ora_Gt",
                  "<=": "Ora_Le", ">=": "Ora_Ge"}[e[1]]
            return f"{fn}({self.expr(e[2])[0]}, {self.expr(e[3])[0]})", "bool"
        if k == "isnull":
            c = f"Ora_IsNull({self.expr(e[1])[0]})"
            return (f"(Not {c})" if e[2] else c), "boolv"
        if k == "like":
            args = [self.expr(e[1])[0], self.expr(e[2])[0]]
            if e[3] is not None:
                args.append(self.expr(e[3])[0])
            c = f"Ora_Like({', '.join(args)})"
            return (f"Ora_Not({c})" if e[4] else c), "bool"
        if k == "between":
            c = (f"Ora_Between({self.expr(e[1])[0]}, {self.expr(e[2])[0]}, "
                 f"{self.expr(e[3])[0]})")
            return (f"Ora_Not({c})" if e[4] else c), "bool"
        if k == "in":
            items = ", ".join(self.expr(x)[0] for x in e[2])
            c = f"Ora_In({self.expr(e[1])[0]}, {items})"
            return (f"Ora_Not({c})" if e[3] else c), "bool"
        if k == "bin":
            op = e[1]
            if op == "||":
                parts = []

                def flat(x):
                    if x[0] == "bin" and x[1] == "||":
                        flat(x[2])
                        flat(x[3])
                    else:
                        parts.append(self.expr(x)[0])
                flat(e)
                return f"Ora_Cat({', '.join(parts)})", "str"
            fn = {"+": "Ora_Add", "-": "Ora_Sub", "*": "Ora_Mul",
                  "/": "Ora_Div", "**": "Ora_Power", "MOD": "Ora_Mod"}[op]
            l, lk = self.expr(e[2])
            r, rk = self.expr(e[3])
            kind = "num" if (lk in ("num", "int") and rk in ("num", "int")) else None
            return f"{fn}({l}, {r})", kind
        if k == "casex":
            _k, sel, whens, els = e
            out = self.expr(els)[0]
            for w, t in reversed(whens):
                c = (f"Ora_T(Ora_Eq({self.expr(sel)[0]}, {self.expr(w)[0]}))"
                     if sel is not None else self.cond(w))
                out = f"If({c}, CObj({self.expr(t)[0]}), CObj({out}))"
            return out, None
        if k == "trim":
            _k, mode, chars, src = e
            s = self.expr(src)[0]
            if chars is None and mode == "BOTH":
                return f"Ora_Trim({s})", "str"
            ch = self.expr(chars)[0] if chars is not None else '" "'
            fn = {"BOTH": "Ora_Trim", "LEADING": "Ora_LTrim",
                  "TRAILING": "Ora_RTrim"}[mode]
            if fn == "Ora_Trim":
                return f"Ora_RTrim(Ora_LTrim({s}, {ch}), {ch})", "str"
            return f"{fn}({s}, {ch})", "str"
        if k == "extract":
            return f'Ora_Extract("{e[1]}", {self.expr(e[2])[0]})', "num"
        if k == "cast":
            ts = e[2]
            code = self.expr(e[1])[0]
            fn = {"num": "Ora_Num", "str": "Ora_Str", "date": "Ora_Date",
                  "bool": "Ora_Bool"}.get(ts.kind)
            if fn is None:
                self.problems.append(f"CAST AS {ts.raw}")
                return "Nothing", None
            return f"{fn}({code})", ts.kind
        self.problems.append(f"expression {k}")
        return "Nothing", None

    def name_expr(self, parts) -> Tuple[str, Optional[str]]:
        up = [p.upper() for p in parts]
        sym = self.name_sym(parts)
        if sym is not None and sym.kind != "exception":
            if sym.sub is None:
                return sym.vb, (sym.kind if sym.kind != "any" else None)
        if len(up) == 1:
            if up[0] in ("SYSDATE", "SYSTIMESTAMP", "CURRENT_DATE",
                         "LOCALTIMESTAMP", "CURRENT_TIMESTAMP"):
                return "Now", "date"
            if up[0] == "SQLERRM" and self.catch:
                return f"{self.catch[-1]}.Message", "str"
            if up[0] == "SQLCODE" and self.catch:
                return "-1", "int"
        target = self.lib.resolve_call(parts, self.sp.package)
        if target is not None and target.kind == "FUNCTION":
            return self.local_call(target, []), self.lib.ret_kind(target)
        self.problems.append(f"unknown name {'.'.join(parts)}")
        return "Nothing", None

    def call_expr(self, parts, args) -> Tuple[str, Optional[str]]:
        target = self.lib.resolve_call(parts, self.sp.package)
        if target is not None:
            if target.kind != "FUNCTION":
                self.problems.append(f"procedure {target.name} used as a value")
                return "Nothing", None
            return self.local_call(target, args), self.lib.ret_kind(target)
        name = parts[-1].upper()
        if len(parts) == 2 and parts[0].upper() != "STANDARD":
            name = ""
        if len(parts) > 2:
            name = ""
        if name in ("SYSDATE",):
            return "Now", "date"
        spec = _BUILTINS.get(name)
        if spec is None:
            self.problems.append(f"calls {'.'.join(parts)}")
            return "Nothing", None
        helper, lo, hi, kind = spec
        if any(nm is not None for nm, _a in args):
            self.problems.append(f"named arguments to {name}")
            return "Nothing", None
        if not lo <= len(args) <= hi:
            self.problems.append(f"{name} with {len(args)} arguments")
            return "Nothing", None
        codes = [self.expr(a)[0] for _n, a in args]
        if name in _DROP_EXTRA:
            codes = codes[:_DROP_EXTRA[name]]
        return f"{helper}({', '.join(codes)})", kind


# ---------------------------------------------------------------------------
# Library
# ---------------------------------------------------------------------------
@dataclass
class LocalLibrary:
    packages: Dict[str, Package] = field(default_factory=dict)
    subprograms: List[Subprogram] = field(default_factory=list)
    params: Dict[str, str] = field(default_factory=dict)
    globals: Dict[str, Dict[str, _Sym]] = field(default_factory=dict)
    global_lines: Dict[str, List[str]] = field(default_factory=dict)
    vb_code: Dict[str, str] = field(default_factory=dict)       # VBNAME_UP -> src
    vb_deps: Dict[str, Set[str]] = field(default_factory=dict)
    vb_pkg: Dict[str, Optional[str]] = field(default_factory=dict)
    problems: Dict[str, List[str]] = field(default_factory=dict)
    sql_templates: Dict[int, Tuple[List[str], str]] = field(default_factory=dict)
    reserved_upper: Set[str] = field(default_factory=set)
    _names: Dict[int, str] = field(default_factory=dict)
    _pnames: Dict[Tuple[int, str], str] = field(default_factory=dict)

    # -- naming ------------------------------------------------------------
    def vb_name(self, sp: Subprogram) -> str:
        return self._names[id(sp)]

    def init_name(self, pkg: str) -> str:
        return f"{_sanitize(self.packages[pkg.upper()].name)}__Init"

    def param_vb(self, sp: Subprogram, p: Param) -> str:
        return self._pnames.get((id(sp), p.name.upper()), _sanitize(p.name))

    def ret_kind(self, sp: Subprogram) -> Optional[str]:
        if sp.ret is None or sp.ret.kind in ("bad", "any"):
            return None
        return sp.ret.kind

    def is_empty(self) -> bool:
        return not self.subprograms

    # -- resolution --------------------------------------------------------
    def resolve_call(self, parts, package: Optional[str]) -> Optional[Subprogram]:
        up = [p.upper() for p in parts]
        if len(up) == 2 and up[0] in self.packages:
            for sp in self.packages[up[0]].subprograms:
                if sp.name.upper() == up[1]:
                    return sp
            return None
        if len(up) == 1:
            if package and package.upper() in self.packages:
                for sp in self.packages[package.upper()].subprograms:
                    if sp.name.upper() == up[0]:
                        return sp
            for sp in self.subprograms:
                if sp.package is None and sp.name.upper() == up[0]:
                    return sp
        return None

    def local_names(self) -> Set[str]:
        out = set()
        for sp in self.subprograms:
            if sp.package:
                out.add(f"{sp.package.upper()}.{sp.name.upper()}")
            else:
                out.add(sp.name.upper())
        return out

    def vb_callable(self, dotted_upper: str) -> Optional[str]:
        """VB function name for a formula-level call (``PKG.FN`` or ``FN``)
        when that subprogram translated to VB."""
        parts = dotted_upper.split(".")
        sp = self.resolve_call(parts, None)
        if sp is None or sp.kind != "FUNCTION":
            return None
        vb = self.vb_name(sp)
        return vb if vb.upper() in self.vb_code else None

    def subprogram_for(self, dotted_upper: str) -> Optional[Subprogram]:
        return self.resolve_call(dotted_upper.split("."), None)

    # -- code --------------------------------------------------------------
    def code_for(self, vb_names: Set[str]) -> str:
        """VB source for the named functions plus everything they need."""
        need: List[str] = []
        seen: Set[str] = set()
        stack = [n.upper() for n in vb_names if n.upper() in self.vb_code]
        while stack:
            n = stack.pop()
            if n in seen:
                continue
            seen.add(n)
            need.append(n)
            for d in self.vb_deps.get(n, ()):
                stack.extend(k for k in self.vb_code if k.split("#")[0] == d)
        if not need:
            return ""
        order = [n for n in self.vb_code if n in seen]
        pkgs = []
        for n in order:
            p = self.vb_pkg.get(n)
            if p and p not in pkgs:
                pkgs.append(p)
        chunks = []
        for p in pkgs:
            if self.global_lines.get(p):
                chunks.append("\n".join(self.global_lines[p]))
        chunks.extend(self.vb_code[n] for n in order)
        body = "\n\n".join(chunks)
        return body + "\n\n" + runtime_for(body)


def _collect_units(texts: List[str]) -> List[object]:
    units: List[object] = []
    for t in texts:
        if not t or not re.search(r"(?i)\b(PACKAGE|FUNCTION|PROCEDURE)\b", t):
            continue
        units.extend(parse_units(t))
    return units


def build_library(unit_texts: List[str], param_names=None,
                  skip_names: Optional[Set[str]] = None) -> LocalLibrary:
    """Parse every program-unit text and translate what can be translated.

    ``skip_names``: stand-alone function names that are report formula /
    trigger bodies (they are not callable helpers)."""
    lib = LocalLibrary()
    lib.params = {p.upper(): p for p in (param_names or []) if p}
    skip = {s.upper() for s in (skip_names or set())}
    units = _collect_units(unit_texts)
    # merge spec + body of the same package
    for u in units:
        if isinstance(u, Package):
            key = u.name.upper()
            have = lib.packages.get(key)
            if have is None:
                lib.packages[key] = u
            else:
                names = {g.name.upper() for g in have.globals}
                have.globals.extend(g for g in u.globals
                                    if g.name.upper() not in names)
                have.subprograms.extend(u.subprograms)
                if u.init is not None:
                    have.init = u.init
                have.problems.extend(u.problems)
        elif isinstance(u, Subprogram) and u.name.upper() not in skip:
            lib.subprograms.append(u)
    for pkg in lib.packages.values():
        lib.subprograms.extend(pkg.subprograms)
    # VB names
    taken: Dict[Tuple[str, int], str] = {}
    for sp in lib.subprograms:
        base = (f"{_sanitize(sp.package)}_{_sanitize(sp.name)}" if sp.package
                else _sanitize(sp.name))
        if base.upper() in _VB_RESERVED or base.upper().startswith("ORA_"):
            base += "_fn"
        key = (base.upper(), len(sp.params))
        if key in taken:
            sp.problems.append("duplicate overload")
        taken[key] = base
        lib._names[id(sp)] = base
        lib.reserved_upper.add(base.upper())
    for sp in lib.subprograms:
        for p in sp.params:
            pv = _sanitize(p.name)
            while (pv.upper() in _VB_RESERVED or pv.upper() in lib.reserved_upper
                   or pv.upper().startswith("ORA_")):
                pv += "_p"
            lib._pnames[(id(sp), p.name.upper())] = pv
    for pkg in lib.packages.values():
        lib.reserved_upper.add(f"{_sanitize(pkg.name)}__INIT".upper())
    _emit_globals(lib)
    # translate; drop functions whose dependencies failed (fixpoint)
    for sp in lib.subprograms:
        em = _Emit(lib, sp)
        try:
            src = em.run()
        except Exception as exc:  # noqa: BLE001
            src, em.problems = None, [f"internal: {exc}"]
        name = lib.vb_name(sp).upper()
        key = name if (name not in lib.vb_code and name not in lib.problems) \
            else f"{name}#{len(sp.params)}"
        if src is None:
            lib.problems[key] = em.problems or ["not translatable"]
            continue
        lib.vb_code[key] = src
        lib.vb_deps[key] = em.deps
        lib.vb_pkg[key] = sp.package.upper() if sp.package else None
    for pkg in lib.packages.values():
        if pkg.init:
            _emit_init(lib, pkg)
    changed = True
    while changed:
        changed = False
        for n in list(lib.vb_code):
            missing = [d for d in lib.vb_deps.get(n, ())
                       if d.split("#")[0] not in {k.split("#")[0] for k in lib.vb_code}]
            if missing:
                lib.problems[n] = [f"depends on untranslatable {', '.join(sorted(missing))}"]
                del lib.vb_code[n]
                changed = True
    _build_sql_templates(lib)
    return lib


def _emit_globals(lib: LocalLibrary) -> None:
    for up, pkg in lib.packages.items():
        syms: Dict[str, _Sym] = {}
        lines: List[str] = []
        pseudo = Subprogram(name="__globals__", kind="PROCEDURE", params=[],
                            ret=None, package=pkg.name)
        lib._names[id(pseudo)] = "__globals__"
        em = _Emit(lib, pseudo)
        em.scopes = [{}]
        for g in pkg.globals:
            if g.is_exception:
                syms[g.name.upper()] = _Sym(g.name.upper(), "exception")
                continue
            vb = f"{_sanitize(pkg.name)}_{_sanitize(g.name)}_g"
            kind = em.resolve_kind(g.type)
            sym = _Sym(vb, kind, g.type.scale if g.type.kind == "num" else None)
            init = "Nothing"
            if g.init is not None:
                em.scopes = [syms]
                init = em.assign_value(g.init, sym)
            if em.problems:
                kind = "bad"
                em.problems = []
                continue
            syms[g.name.upper()] = sym
            lines.append(f"Private {vb} As Object = {init}")
        if lines:
            lines.insert(0, f"' package {pkg.name} state")
        lib.globals[up] = syms
        lib.global_lines[up] = lines


def _emit_init(lib: LocalLibrary, pkg: Package) -> None:
    pseudo = Subprogram(name="__init__", kind="PROCEDURE", params=[], ret=None,
                        package=pkg.name, body=pkg.init)
    name = lib.init_name(pkg.name)
    lib._names[id(pseudo)] = name
    em = _Emit(lib, pseudo)
    em.scopes = [{}, dict(lib.globals.get(pkg.name.upper(), {})), {}]
    flag = f"{_sanitize(pkg.name)}__done"
    em.line(f"If {flag} Then Return")
    em.line(f"{flag} = True")
    em.stmts(pkg.init)
    if em.problems:
        lib.problems[name.upper()] = em.problems
        return
    lib.vb_code[name.upper()] = "\n".join(
        [f"Private {flag} As Boolean = False",
         f"Private Sub {name}()"] + em.lines + ["End Sub"])
    lib.vb_deps[name.upper()] = em.deps
    lib.vb_pkg[name.upper()] = pkg.name.upper()


def _build_sql_templates(lib: LocalLibrary) -> None:
    """Single-expression Oracle templates for FUNCTIONS the SQL path can
    inline (parameters left as bare names)."""
    from . import plsql_formula as pf
    for sp in lib.subprograms:
        if sp.kind != "FUNCTION" or not sp.source or sp.problems:
            continue
        if any(p.mode != "IN" for p in sp.params):
            continue
        try:
            body, locals_, _d = pf._prepared_body(sp.source, sql_mode=True)
            code = pf._sql_code_only(body)
            if pf._SQL_DECLINE_RE.search(code) or pf._has_procedure_call(body):
                continue
            expr = pf._return_oracle_expr(body, locals_)
        except Exception:  # noqa: BLE001
            continue
        if not expr or len(expr) > 8000:
            continue
        pnames = [p.name.upper() for p in sp.params]
        leftover = set(locals_) - set(pnames)
        ecode = pf._sql_code_only(expr)
        if any(re.search(rf"(?<![\w:.])\b{re.escape(v)}\b(?![\w(])", ecode,
                         re.IGNORECASE) for v in leftover):
            continue
        if re.search(r"(?i)\b(TRUE|FALSE)\b", ecode):
            continue
        lib.sql_templates[id(sp)] = (pnames, expr)


# ---------------------------------------------------------------------------
# SQL inlining of local function calls (used by plsql_formula._finish_sql)
# ---------------------------------------------------------------------------
_CALL_HEAD_RE = re.compile(r"(?<![\w$#.:])([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*(\()?")


def _split_args(s: str) -> List[str]:
    out, depth, cur, i = [], 0, [], 0
    while i < len(s):
        ch = s[i]
        if ch == "'":
            j = i + 1
            while j < len(s):
                if s[j] == "'" and j + 1 < len(s) and s[j + 1] == "'":
                    j += 2
                    continue
                if s[j] == "'":
                    break
                j += 1
            cur.append(s[i:j + 1])
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def inline_sql_calls(expr: str, lib: Optional[LocalLibrary], depth: int = 0
                     ) -> Optional[str]:
    """Replace every call of a report-local function in an Oracle
    expression by its inlined template; None when a local call remains that
    cannot be inlined (the database has no such function)."""
    if lib is None or lib.is_empty() or not expr:
        return expr
    if depth > 6:
        return None
    code = re.sub(r"'(?:''|[^'])*'", lambda mm: "'" + " " * (len(mm.group()) - 2) + "'",
                  expr)
    out = []
    last = 0
    changed = False
    for m in _CALL_HEAD_RE.finditer(code):
        if m.start() < last:
            continue
        name = m.group(1).upper()
        sp = lib.subprogram_for(name)
        if sp is None:
            continue
        if sp.kind != "FUNCTION" or id(sp) not in lib.sql_templates:
            return None
        pnames, tmpl = lib.sql_templates[id(sp)]
        args: List[str] = []
        end = m.end()
        if m.group(2):
            depth_p = 1
            j = m.end()
            while j < len(code) and depth_p:
                if code[j] == "(":
                    depth_p += 1
                elif code[j] == ")":
                    depth_p -= 1
                j += 1
            if depth_p:
                return None
            args = _split_args(expr[m.end():j - 1])
            end = j
        binds: Dict[str, str] = {}
        pos = 0
        for a in args:
            nm = re.match(r"^([A-Za-z_][\w$#]*)\s*=>\s*(.*)$", a, re.S)
            if nm:
                binds[nm.group(1).upper()] = nm.group(2)
            elif pos < len(pnames):
                binds[pnames[pos]] = a
                pos += 1
            else:
                return None
        for p in sp.params:
            if p.name.upper() not in binds:
                binds[p.name.upper()] = p.default_src or "NULL"
        body = tmpl
        parts = re.split(r"('(?:''|[^'])*')", body)
        for i in range(0, len(parts), 2):
            parts[i] = re.sub(
                r"(?<![\w$#.:])([A-Za-z_][\w$#]*)\b(?!\s*\.)",
                lambda mm: ("(" + binds[mm.group(1).upper()] + ")")
                if mm.group(1).upper() in binds else mm.group(0),
                parts[i])
        out.append(expr[last:m.start()])
        out.append("(" + "".join(parts) + ")")
        last = end
        changed = True
    if not changed:
        return expr
    out.append(expr[last:])
    return inline_sql_calls("".join(out), lib, depth + 1)


# ---------------------------------------------------------------------------
# Active library (set per conversion)
# ---------------------------------------------------------------------------
_ACTIVE: List[Optional[LocalLibrary]] = [None]


def activate(lib: Optional[LocalLibrary]) -> None:
    _ACTIVE[0] = lib


def active() -> Optional[LocalLibrary]:
    return _ACTIVE[0]


def library_for_report(report) -> LocalLibrary:
    """Build (once) and cache the library of a ParsedReport."""
    lib = getattr(report, "_local_library", None)
    if lib is not None:
        return lib
    texts = [getattr(t, "body", "") or "" for t in (getattr(report, "triggers", None) or [])]
    skip = set()
    for f in (getattr(report, "formulas", None) or []):
        if getattr(f, "name", ""):
            skip.add(f.name.upper())
    params = [p.name for p in (getattr(report, "parameters", None) or [])
              if getattr(p, "name", "")]
    lib = build_library(texts, params, skip)
    try:
        report._local_library = lib
    except Exception:  # noqa: BLE001
        pass
    return lib


_CODE_CALL_RE = re.compile(r"\bCode\.([A-Za-z_]\w*)\s*\(")


def code_for_calls(lib: Optional[LocalLibrary], texts) -> str:
    """VB for every ``Code.X(`` in ``texts`` that names a translated unit."""
    if lib is None or lib.is_empty():
        return ""
    names: Set[str] = set()
    for t in texts:
        if t and "Code." in t:
            names.update(m.group(1).upper() for m in _CODE_CALL_RE.finditer(t))
    keys = {k for k in lib.vb_code if k.split("#")[0] in names}
    if not keys:
        return ""
    return lib.code_for(keys)


# ---------------------------------------------------------------------------
# Oracle-semantics VB runtime
# ---------------------------------------------------------------------------
from .plsql_vb_runtime import runtime_for  # noqa: E402
