"""Test-only executor for the VB the PL/SQL translator emits.

No VB compiler is available on every dev box, so the tests transpile the
(small, fixed) statement subset ``plsql_package`` generates into Python and
run it against a Python mirror of the ``Ora_*`` runtime.  This checks the
TRANSLATION (control flow, assignments, calls, Oracle semantics wiring);
the VB runtime itself mirrors the Python one below line for line.
"""
from __future__ import annotations

import datetime as _dt
import re
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, InvalidOperation


# ---------------------------------------------------------------------------
# Python mirror of the Oracle-semantics runtime
# ---------------------------------------------------------------------------
_MISSING = object()


def Ora_IsNull(v):
    return v is None or (isinstance(v, str) and v == "")


def Ora_T(v):
    return False if Ora_IsNull(v) else bool(v)


def Ora_Not(v):
    return None if Ora_IsNull(v) else (not bool(v))


def Ora_And(a, b):
    an, bn = Ora_IsNull(a), Ora_IsNull(b)
    if (not an and not a) or (not bn and not b):
        return False
    if an or bn:
        return None
    return True


def Ora_Or(a, b):
    an, bn = Ora_IsNull(a), Ora_IsNull(b)
    if (not an and a) or (not bn and b):
        return True
    if an or bn:
        return None
    return False


def Ora_Bool(v):
    return None if Ora_IsNull(v) else bool(v)


def Ora_Num(v):
    if Ora_IsNull(v):
        return None
    if isinstance(v, bool) or isinstance(v, _dt.datetime):
        raise TypeError("ORA-06502")
    if isinstance(v, Decimal):
        return v
    if isinstance(v, str):
        return Ora_ToNumber(v)
    return Decimal(str(v))


def Ora_NumScale(v, scale):
    n = Ora_Num(v)
    return None if n is None else Ora_Round(n, scale)


def Ora_Str(v):
    if Ora_IsNull(v):
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    return Ora_ToChar(v)


def Ora_Text(v):
    s = Ora_Str(v)
    return "" if s is None else s


def Ora_Date(v):
    if Ora_IsNull(v):
        return None
    if isinstance(v, _dt.datetime):
        return v
    return Ora_ToDate(v)


def Ora_NumToStr(d):
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s.startswith("0."):
        s = s[1:]
    if s.startswith("-0."):
        s = "-" + s[2:]
    if s in ("-0", ""):
        s = "0"
    return s


def Ora_Cmp(a, b):
    if Ora_IsNull(a) or Ora_IsNull(b):
        return None
    if isinstance(a, _dt.datetime) or isinstance(b, _dt.datetime):
        x, y = Ora_Date(a), Ora_Date(b)
        return (x > y) - (x < y)
    if isinstance(a, bool) or isinstance(b, bool):
        return (bool(a) > bool(b)) - (bool(a) < bool(b))
    if isinstance(a, str) and isinstance(b, str):
        return (a > b) - (a < b)
    x, y = Ora_Num(a), Ora_Num(b)
    return (x > y) - (x < y)


def _mk(op):
    def f(a, b):
        c = Ora_Cmp(a, b)
        return None if c is None else op(c)
    return f


Ora_Eq = _mk(lambda c: c == 0)
Ora_Ne = _mk(lambda c: c != 0)
Ora_Lt = _mk(lambda c: c < 0)
Ora_Le = _mk(lambda c: c <= 0)
Ora_Gt = _mk(lambda c: c > 0)
Ora_Ge = _mk(lambda c: c >= 0)


def Ora_Between(x, lo, hi):
    return Ora_And(Ora_Ge(x, lo), Ora_Le(x, hi))


def Ora_In(x, *items):
    if Ora_IsNull(x):
        return None
    saw = False
    for it in items:
        if Ora_IsNull(it):
            saw = True
        elif Ora_T(Ora_Eq(x, it)):
            return True
    return None if saw else False


def Ora_Like(s, pat, esc=None):
    if Ora_IsNull(s) or Ora_IsNull(pat):
        return None
    p, e = Ora_Text(pat), Ora_Text(esc)
    out, i = "^", 0
    while i < len(p):
        ch = p[i]
        if e and ch == e[0] and i + 1 < len(p):
            out += re.escape(p[i + 1])
            i += 2
            continue
        out += ".*" if ch == "%" else "." if ch == "_" else re.escape(ch)
        i += 1
    return re.match(out + "$", Ora_Text(s), re.S) is not None


def Ora_Add(a, b):
    if Ora_IsNull(a) or Ora_IsNull(b):
        return None
    return Ora_Num(a) + Ora_Num(b)


def Ora_Sub(a, b):
    if Ora_IsNull(a) or Ora_IsNull(b):
        return None
    return Ora_Num(a) - Ora_Num(b)


def Ora_Mul(a, b):
    if Ora_IsNull(a) or Ora_IsNull(b):
        return None
    return Ora_Num(a) * Ora_Num(b)


def Ora_Div(a, b):
    if Ora_IsNull(a) or Ora_IsNull(b):
        return None
    if Ora_Num(b) == 0:
        raise ZeroDivisionError("divide by zero")
    return Ora_Num(a) / Ora_Num(b)


def Ora_Neg(a):
    return None if Ora_IsNull(a) else -Ora_Num(a)


def Ora_Mod(a, b):
    if Ora_IsNull(a) or Ora_IsNull(b):
        return None
    x, y = Ora_Num(a), Ora_Num(b)
    return x if y == 0 else x % y          # Decimal % truncates like VB Mod


def Ora_Power(a, b):
    if Ora_IsNull(a) or Ora_IsNull(b):
        return None
    return Decimal(str(float(Ora_Num(a)) ** float(Ora_Num(b))))


def Ora_Round(v, places=0):
    if Ora_IsNull(v) or Ora_IsNull(places):
        return None
    d = Ora_Num(v)
    p = int(Ora_Num(places))
    if p >= 0:
        return d.quantize(Decimal(1).scaleb(-p), rounding=ROUND_HALF_UP)
    f = Decimal(10) ** (-p)
    return (d / f).quantize(Decimal(1), rounding=ROUND_HALF_UP) * f


def Ora_Trunc(v, places=0):
    if Ora_IsNull(v) or Ora_IsNull(places):
        return None
    d = Ora_Num(v)
    p = int(Ora_Num(places))
    f = Decimal(10) ** abs(p)
    if p >= 0:
        return (d * f).to_integral_value(rounding=ROUND_DOWN) / f
    return (d / f).to_integral_value(rounding=ROUND_DOWN) * f


def Ora_Abs(v):
    return None if Ora_IsNull(v) else abs(Ora_Num(v))


def Ora_Bound(v):
    if Ora_IsNull(v):
        raise ValueError("NULL loop bound")
    return int(Ora_Num(v).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def Ora_Nvl(a, b):
    return b if Ora_IsNull(a) else a


def Ora_Nvl2(a, b, c):
    return c if Ora_IsNull(a) else b


def Ora_Coalesce(*items):
    for it in items:
        if not Ora_IsNull(it):
            return it
    return None


def Ora_Decode(*a):
    i = 1
    while i + 1 < len(a):
        if (Ora_IsNull(a[0]) and Ora_IsNull(a[i])) or Ora_T(Ora_Eq(a[0], a[i])):
            return a[i + 1]
        i += 2
    return a[i] if i < len(a) else None


def Ora_Cat(*parts):
    s = "".join(Ora_Text(p) for p in parts if not Ora_IsNull(p))
    return s or None


def Ora_NullStr(s):
    return s or None


def Ora_Int(v):
    return int(Ora_Num(v).to_integral_value(rounding=ROUND_DOWN))


def Ora_Substr(s, pos, ln=_MISSING):
    if Ora_IsNull(s):
        return None
    if ln is _MISSING:
        ln = len(Ora_Text(s)) + 1
    if Ora_IsNull(pos) or Ora_IsNull(ln):
        return None
    t = Ora_Text(s)
    p, n = Ora_Int(pos), Ora_Int(ln)
    if n < 1:
        return None
    if p == 0:
        p = 1
    if p < 0:
        p = len(t) + p + 1
        if p < 1:
            return None
    if p > len(t):
        return None
    return Ora_NullStr(t[p - 1:p - 1 + min(len(t) - p + 1, n)])


def Ora_Instr(s, f, pos=1, occ=1):
    if Ora_IsNull(s) or Ora_IsNull(f) or Ora_IsNull(pos) or Ora_IsNull(occ):
        return None
    t, x = Ora_Text(s), Ora_Text(f)
    p, o = Ora_Int(pos), Ora_Int(occ)
    if p == 0 or o < 1:
        return Decimal(0)
    hits = 0
    rng = (range(p - 1, len(t) - len(x) + 1) if p > 0
           else range(min(len(t) + p, len(t) - len(x)), -1, -1))
    for i in rng:
        if t[i:i + len(x)] == x:
            hits += 1
            if hits == o:
                return Decimal(i + 1)
    return Decimal(0)


def Ora_Length(s):
    return None if Ora_IsNull(s) else Decimal(len(Ora_Text(s)))


def Ora_Upper(s):
    return None if Ora_IsNull(s) else Ora_Text(s).upper()


def Ora_Lower(s):
    return None if Ora_IsNull(s) else Ora_Text(s).lower()


def Ora_Trim(s):
    return None if Ora_IsNull(s) else Ora_NullStr(Ora_Text(s).strip(" "))


def Ora_LTrim(s, chars=" "):
    if Ora_IsNull(s) or Ora_IsNull(chars):
        return None
    return Ora_NullStr(Ora_Text(s).lstrip(Ora_Text(chars)))


def Ora_RTrim(s, chars=" "):
    if Ora_IsNull(s) or Ora_IsNull(chars):
        return None
    return Ora_NullStr(Ora_Text(s).rstrip(Ora_Text(chars)))


def Ora_Replace(s, f, r=None):
    if Ora_IsNull(s):
        return None
    if Ora_IsNull(f):
        return s
    return Ora_NullStr(Ora_Text(s).replace(Ora_Text(f), Ora_Text(r)))


def Ora_LPad(s, n, pad=" "):
    if Ora_IsNull(s) or Ora_IsNull(n) or Ora_IsNull(pad):
        return None
    t, w = Ora_Text(s), Ora_Int(n)
    if w < 1:
        return None
    if len(t) >= w:
        return t[:w]
    p = Ora_Text(pad)
    fill = (p * w)[:w - len(t)]
    return fill + t


def Ora_RPad(s, n, pad=" "):
    if Ora_IsNull(s) or Ora_IsNull(n) or Ora_IsNull(pad):
        return None
    t, w = Ora_Text(s), Ora_Int(n)
    if w < 1:
        return None
    if len(t) >= w:
        return t[:w]
    return (t + Ora_Text(pad) * w)[:w]


def Ora_ToNumber(v, fmt=None):
    if Ora_IsNull(v):
        return None
    if not isinstance(v, str):
        return Ora_Num(v)
    s = v.strip()
    neg = False
    if not Ora_IsNull(fmt):
        f = Ora_Text(fmt).upper()
        s = s.replace(",", "").replace("$", "")
        if f.endswith("MI") and s.endswith("-"):
            neg, s = True, s[:-1]
        if f.endswith("PR") and s.startswith("<") and s.endswith(">"):
            neg, s = True, s[1:-1]
        s = s.strip()
    if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s):
        raise ValueError("ORA-01722: invalid number")
    d = Decimal(s)
    return -d if neg else d


def Ora_ToChar(v, fmt=None):
    if Ora_IsNull(v):
        return None
    if isinstance(v, str) and Ora_IsNull(fmt):
        return v
    d = Ora_Num(v)
    if Ora_IsNull(fmt):
        return Ora_NumToStr(d)
    return Ora_NullStr(Ora_FmtNum(d, Ora_Text(fmt)))


def Ora_ToDate(v, fmt=None):
    if isinstance(v, _dt.datetime):
        return v
    return _dt.datetime.fromisoformat(Ora_Text(v))


def Ora_FmtNum(d, mask):
    f = mask.upper()
    fm = False
    if f.startswith("FM"):
        fm, f = True, f[2:]
    if f in ("TM", "TM9", "TME"):
        return Ora_NumToStr(d)
    sign = ""
    if f.endswith("MI"):
        sign, f = "MI", f[:-2]
    elif f.endswith("PR"):
        sign, f = "PR", f[:-2]
    elif f.startswith("S"):
        sign, f = "SL", f[1:]
    elif f.endswith("S"):
        sign, f = "ST", f[:-1]
    blank_zero = False
    if f.startswith("B"):
        blank_zero, f = True, f[1:]
    cur = ""
    if "$" in f:
        cur, f = "$", f.replace("$", "")
    if any(ch not in "90,.GD" for ch in f):
        return format(d, "f")
    dp = min([i for i in (f.find("."), f.find("D")) if i >= 0], default=-1)
    int_mask, frac_mask = (f[:dp], f[dp + 1:]) if dp >= 0 else (f, "")
    frac_digits = sum(ch in "90" for ch in frac_mask)
    int_slots = sum(ch in "90" for ch in int_mask)
    neg = d < 0
    a = abs(d).quantize(Decimal(1).scaleb(-frac_digits), rounding=ROUND_HALF_UP)
    if blank_zero and a == 0:
        return " " * (len(mask) + 1)
    scaled = str(int((a * (Decimal(10) ** frac_digits)).to_integral_value(rounding=ROUND_DOWN)))
    scaled = scaled.rjust(frac_digits + 1, "0")
    int_str = scaled[:len(scaled) - frac_digits].lstrip("0")
    frac_str = scaled[len(scaled) - frac_digits:]
    if len(int_str) > int_slots:
        return "#" * (len(mask) + 1)
    first_zero = int_mask.find("0")
    chars = []
    di = len(int_str) - 1
    for i in range(len(int_mask) - 1, -1, -1):
        c = int_mask[i]
        if c in "90":
            if di >= 0:
                chars.insert(0, int_str[di])
                di -= 1
            elif first_zero >= 0 and i >= first_zero:
                chars.insert(0, "0")
            else:
                chars.insert(0, " ")
        else:
            chars.insert(0, "," if (di >= 0 or (0 <= first_zero < i)) else " ")
    int_part = "".join(chars)
    if dp < 0 and int_part.strip() == "" and int_part:
        int_part = int_part[:-1] + "0"
    frac_part = ""
    if dp >= 0:
        j = 0
        frac_part = "."
        for ch in frac_mask:
            if ch in "90":
                frac_part += frac_str[j]
                j += 1
        if fm:
            k = len(frac_mask) - 1
            while k >= 0 and frac_mask[k] == "9" and frac_part.endswith("0"):
                frac_part = frac_part[:-1]
                k -= 1
    body = int_part + frac_part
    trimmed = body.lstrip(" ")
    lead = " " * (len(body) - len(trimmed))
    if sign == "SL":
        res = lead + ("-" if neg else "+") + cur + trimmed
    elif sign == "ST":
        res = lead + cur + trimmed + ("-" if neg else "+")
    elif sign == "MI":
        res = lead + cur + trimmed + ("-" if neg else " ")
    elif sign == "PR":
        res = (lead + "<" + cur + trimmed + ">") if neg else (lead + " " + cur + trimmed + " ")
    else:
        res = lead + ("-" if neg else " ") + cur + trimmed
    return res.strip(" ") if fm else res


# ---------------------------------------------------------------------------
# VB subset -> Python
# ---------------------------------------------------------------------------
_EXC = {"DivideByZeroException": "ZeroDivisionError",
        "InvalidCastException": "ValueError",
        "FormatException": "ValueError",
        "OverflowException": "OverflowError",
        "Exception": "Exception"}


def _expr(e: str) -> str:
    e = re.sub(r"Report\.Parameters!(\w+)\.Value", r'_params["\1"]', e)
    e = re.sub(r"TypeOf (\w+) Is (\w+)",
               lambda m: f"isinstance({m.group(1)}, {_EXC[m.group(2)]})", e)
    e = re.sub(r"(\w+)\.Message", r"str(\1)", e)
    out = []
    i = 0
    tok = re.compile(r'"(?:""|[^"])*"|\d+(?:\.\d+)?D?|:=|[A-Za-z_]\w*|\s+|.')
    for m in tok.finditer(e):
        t = m.group()
        if t.startswith('"'):
            out.append(repr(t[1:-1].replace('""', '"')))
        elif re.fullmatch(r"\d+(?:\.\d+)?D?", t):
            out.append(f'_D("{t.rstrip("D")}")')
        elif t == ":=":
            out.append("=")
        elif t == "&":
            out.append("+")
        elif t == "=":
            out.append("==")
        else:
            out.append({"Nothing": "None", "Not": "not", "OrElse": "or",
                        "AndAlso": "and", "Is": "is", "If": "_iif",
                        "CObj": "_id", "vbCrLf": "'\\r\\n'", "vbLf": "'\\n'",
                        "vbCr": "'\\r'", "Now": "_now()"}.get(t, t))
    return "".join(out)


def _split_sig(sig: str):
    params = []
    for p in [x.strip() for x in sig.split(",") if x.strip()]:
        m = re.match(r"(Optional\s+)?(ByVal|ByRef)\s+(\w+)\s+As\s+Object(?:\s*=\s*(.*))?$", p)
        name, default = m.group(3), m.group(4)
        params.append(f"{name}={_expr(default)}" if m.group(1) else name)
    return ", ".join(params)


def transpile(vb: str) -> str:
    py = []
    ind = 0
    globals_: list = []
    stack: list = []          # block kinds
    for raw in vb.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("'"):
            continue
        pad = "    " * ind

        def emit(s, extra=0):
            py.append("    " * (ind + extra) + s)
        m = re.match(r"(?:Public|Private) (?:Function|Sub) (\w+)\((.*)\)(?: As Object)?$", ln)
        if m:
            emit(f"def {m.group(1)}({_split_sig(m.group(2))}):")
            ind += 1
            if globals_:
                emit("global " + ", ".join(globals_))
            emit("pass")
            stack.append("def")
            continue
        m = re.match(r"Private (\w+) As (?:Object|Boolean) = (.*)$", ln)
        if m:
            globals_.append(m.group(1))
            emit(f"{m.group(1)} = {_expr(m.group(2))}")
            continue
        if ln in ("End Function", "End Sub", "End If", "Loop", "Next"):
            ind -= 1
            stack.pop()
            continue
        if ln == "Try":
            emit("try:")
            ind += 1
            emit("pass")
            stack.append(["try", False, False])
            continue
        m = re.match(r"Catch (\w+) As Exception(?: When (.*))?$", ln)
        if m:
            st = stack[-1]
            cond = _expr(m.group(2)) if m.group(2) else "True"
            if not st[1]:
                ind -= 1
                emit(f"except Exception as {m.group(1)}:")
                ind += 1
                emit(f"if {cond}:")
                st[1] = True
            else:
                ind -= 1
                emit(f"elif {cond}:")
            ind += 1
            emit("pass")
            if m.group(2) is None:
                st[2] = True
            continue
        if ln == "End Try":
            st = stack.pop()
            if st[1]:
                ind -= 1
                if not st[2]:
                    emit("else:")
                    emit("raise", 1)
                ind -= 1
            else:
                ind -= 1
            continue
        m = re.match(r"If (.*) Then$", ln)
        if m:
            emit(f"if {_expr(m.group(1))}:")
            ind += 1
            emit("pass")
            stack.append("if")
            continue
        m = re.match(r"ElseIf (.*) Then$", ln)
        if m:
            emit(f"elif {_expr(m.group(1))}:", -1)
            emit("pass")
            continue
        if ln == "Else":
            emit("else:", -1)
            emit("pass")
            continue
        m = re.match(r"If (.*) Then (.*)$", ln)
        if m:
            emit(f"if {_expr(m.group(1))}: {_stmt(m.group(2))}")
            continue
        if ln == "Do":
            emit("while True:")
            ind += 1
            emit("pass")
            stack.append("do")
            continue
        m = re.match(r"Do While (.*)$", ln)
        if m:
            emit(f"while {_expr(m.group(1))}:")
            ind += 1
            emit("pass")
            stack.append("do")
            continue
        m = re.match(r"For (\w+) As Long = (.*) To (.*?)( Step -1)?$", ln)
        if m:
            lo, hi = _expr(m.group(2)), _expr(m.group(3))
            rng = (f"range({lo}, {hi} - 1, -1)" if m.group(4)
                   else f"range({lo}, {hi} + 1)")
            emit(f"for {m.group(1)} in {rng}:")
            ind += 1
            emit("pass")
            stack.append("for")
            continue
        emit(_stmt(ln))
    return "\n".join(py)


def _stmt(ln: str) -> str:
    if ln in ("Exit Do", "Exit For"):
        return "break"
    if ln in ("Continue Do", "Continue For"):
        return "continue"
    if ln == "Return":
        return "return"
    if ln.startswith("Return "):
        return "return " + _expr(ln[7:])
    if ln == "Throw":
        return "raise"
    m = re.match(r"Throw New (\w+)\((.*)\)$", ln)
    if m:
        return f"raise {_EXC[m.group(1)]}({_expr(m.group(2))})"
    m = re.match(r"Dim (\w+) As Object = (.*)$", ln)
    if m:
        return f"{m.group(1)} = {_expr(m.group(2))}"
    m = re.match(r"(\w+) = (.*)$", ln)
    if m:
        return f"{m.group(1)} = {_expr(m.group(2))}"
    return _expr(ln)


def load(vb: str, params=None):
    """Execute translated VB; returns the namespace of callable functions."""
    ns = {k: v for k, v in globals().items() if k.startswith("Ora_")}
    ns.update(_D=Decimal, _iif=lambda c, a, b: a if c else b, _id=lambda x: x,
              _params=dict(params or {}),
              _now=lambda: _dt.datetime.now())
    src = transpile(vb)
    exec(compile(src, "<vb>", "exec"), ns)
    return ns
