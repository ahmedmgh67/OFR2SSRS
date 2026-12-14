"""Oracle-semantics runtime for translated PL/SQL, as SSRS custom code.

Every helper takes and returns ``Object`` so NULL (``Nothing``) flows the
way it does in PL/SQL: arithmetic and string functions return NULL for a
NULL input, ``''`` is NULL, comparisons with NULL are unknown and an
unknown condition is not true.  Only the helpers a report actually uses are
emitted (``runtime_for``), each pulled in with the helpers it calls.

Written for the VB compiler SSRS uses for <Code> (Option Strict Off, .NET
Framework): no lambdas, no nullable value types, no string interpolation.
"""
from __future__ import annotations

import re
from typing import Dict, List, Set

_IC = "System.Globalization.CultureInfo.InvariantCulture"

H: Dict[str, str] = {}

H["Ora_IsNull"] = """
Public Function Ora_IsNull(ByVal v As Object) As Boolean
  If v Is Nothing OrElse TypeOf v Is System.DBNull Then Return True
  If TypeOf v Is String Then Return CStr(v).Length = 0
  Return False
End Function"""

H["Ora_T"] = """
Public Function Ora_T(ByVal v As Object) As Boolean
  If Ora_IsNull(v) Then Return False
  Return CBool(v)
End Function"""

H["Ora_Not"] = """
Public Function Ora_Not(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return Not CBool(v)
End Function"""

H["Ora_And"] = """
Public Function Ora_And(ByVal a As Object, ByVal b As Object) As Object
  Dim an As Boolean = Ora_IsNull(a)
  Dim bn As Boolean = Ora_IsNull(b)
  If (Not an AndAlso Not CBool(a)) OrElse (Not bn AndAlso Not CBool(b)) Then Return False
  If an OrElse bn Then Return Nothing
  Return True
End Function"""

H["Ora_Or"] = """
Public Function Ora_Or(ByVal a As Object, ByVal b As Object) As Object
  Dim an As Boolean = Ora_IsNull(a)
  Dim bn As Boolean = Ora_IsNull(b)
  If (Not an AndAlso CBool(a)) OrElse (Not bn AndAlso CBool(b)) Then Return True
  If an OrElse bn Then Return Nothing
  Return False
End Function"""

H["Ora_Bool"] = """
Public Function Ora_Bool(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return CBool(v)
End Function"""

H["Ora_Num"] = f"""
Public Function Ora_Num(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  If TypeOf v Is Decimal Then Return v
  If TypeOf v Is String Then Return Ora_ToNumber(v)
  If TypeOf v Is Boolean OrElse TypeOf v Is Date Then
    Throw New InvalidCastException("ORA-06502: numeric or value error")
  End If
  Return Convert.ToDecimal(v, {_IC})
End Function"""

H["Ora_NumScale"] = """
Public Function Ora_NumScale(ByVal v As Object, ByVal scale As Integer) As Object
  Dim n As Object = Ora_Num(v)
  If n Is Nothing Then Return Nothing
  Return Ora_Round(n, scale)
End Function"""

H["Ora_Str"] = """
Public Function Ora_Str(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  If TypeOf v Is String Then Return v
  If TypeOf v Is Boolean Then
    If CBool(v) Then Return "TRUE"
    Return "FALSE"
  End If
  Return Ora_ToChar(v)
End Function"""

H["Ora_Text"] = """
Public Function Ora_Text(ByVal v As Object) As String
  Dim s As Object = Ora_Str(v)
  If s Is Nothing Then Return ""
  Return CStr(s)
End Function"""

H["Ora_Date"] = """
Public Function Ora_Date(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  If TypeOf v Is Date Then Return v
  If TypeOf v Is String Then Return Ora_ToDate(v)
  Return CDate(v)
End Function"""

H["Ora_NumToStr"] = f"""
Public Function Ora_NumToStr(ByVal d As Decimal) As String
  Dim s As String = d.ToString({_IC})
  If s.IndexOf("."c) >= 0 Then s = s.TrimEnd("0"c).TrimEnd("."c)
  If s.StartsWith("0.") Then s = s.Substring(1)
  If s.StartsWith("-0.") Then s = "-" & s.Substring(2)
  If s = "-0" OrElse s.Length = 0 Then s = "0"
  Return s
End Function"""

# ---- comparison -------------------------------------------------------------
H["Ora_Cmp"] = """
Public Function Ora_Cmp(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  If TypeOf a Is Date OrElse TypeOf b Is Date Then
    Return Date.Compare(CDate(Ora_Date(a)), CDate(Ora_Date(b)))
  End If
  If TypeOf a Is Boolean OrElse TypeOf b Is Boolean Then
    Return CBool(a).CompareTo(CBool(b))
  End If
  If TypeOf a Is String AndAlso TypeOf b Is String Then
    Return Math.Sign(String.CompareOrdinal(CStr(a), CStr(b)))
  End If
  Return Decimal.Compare(CDec(Ora_Num(a)), CDec(Ora_Num(b)))
End Function"""

for _n, _op in (("Eq", "= 0"), ("Ne", "<> 0"), ("Lt", "< 0"), ("Le", "<= 0"),
                ("Gt", "> 0"), ("Ge", ">= 0")):
    H[f"Ora_{_n}"] = f"""
Public Function Ora_{_n}(ByVal a As Object, ByVal b As Object) As Object
  Dim c As Object = Ora_Cmp(a, b)
  If c Is Nothing Then Return Nothing
  Return CInt(c) {_op}
End Function"""

H["Ora_Between"] = """
Public Function Ora_Between(ByVal x As Object, ByVal lo As Object, ByVal hi As Object) As Object
  Return Ora_And(Ora_Ge(x, lo), Ora_Le(x, hi))
End Function"""

H["Ora_In"] = """
Public Function Ora_In(ByVal x As Object, ByVal ParamArray items() As Object) As Object
  If Ora_IsNull(x) OrElse items Is Nothing Then Return Nothing
  Dim sawNull As Boolean = False
  For Each it As Object In items
    If Ora_IsNull(it) Then
      sawNull = True
    ElseIf Ora_T(Ora_Eq(x, it)) Then
      Return True
    End If
  Next
  If sawNull Then Return Nothing
  Return False
End Function"""

H["Ora_Like"] = """
Public Function Ora_Like(ByVal s As Object, ByVal pat As Object) As Object
  Return Ora_Like(s, pat, Nothing)
End Function
Public Function Ora_Like(ByVal s As Object, ByVal pat As Object, ByVal esc As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(pat) Then Return Nothing
  Dim p As String = Ora_Text(pat)
  Dim e As String = Ora_Text(esc)
  Dim sb As New System.Text.StringBuilder("^")
  Dim i As Integer = 0
  While i < p.Length
    Dim ch As Char = p.Chars(i)
    If e.Length > 0 AndAlso ch = e.Chars(0) AndAlso i + 1 < p.Length Then
      sb.Append(System.Text.RegularExpressions.Regex.Escape(p.Chars(i + 1).ToString()))
      i += 2
      Continue While
    End If
    If ch = "%"c Then
      sb.Append(".*")
    ElseIf ch = "_"c Then
      sb.Append(".")
    Else
      sb.Append(System.Text.RegularExpressions.Regex.Escape(ch.ToString()))
    End If
    i += 1
  End While
  sb.Append("$")
  Return System.Text.RegularExpressions.Regex.IsMatch(Ora_Text(s), sb.ToString(), _
    System.Text.RegularExpressions.RegexOptions.Singleline)
End Function"""

# ---- arithmetic -------------------------------------------------------------
H["Ora_Add"] = """
Public Function Ora_Add(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  If TypeOf a Is Date Then Return CDate(a).AddDays(CDbl(CDec(Ora_Num(b))))
  If TypeOf b Is Date Then Return CDate(b).AddDays(CDbl(CDec(Ora_Num(a))))
  Return CDec(Ora_Num(a)) + CDec(Ora_Num(b))
End Function"""

H["Ora_Sub"] = """
Public Function Ora_Sub(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  If TypeOf a Is Date AndAlso TypeOf b Is Date Then
    Return CDec(CDate(a).Subtract(CDate(b)).TotalDays)
  End If
  If TypeOf a Is Date Then Return CDate(a).AddDays(-CDbl(CDec(Ora_Num(b))))
  Return CDec(Ora_Num(a)) - CDec(Ora_Num(b))
End Function"""

H["Ora_Mul"] = """
Public Function Ora_Mul(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  Return CDec(Ora_Num(a)) * CDec(Ora_Num(b))
End Function"""

H["Ora_Div"] = """
Public Function Ora_Div(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  Return CDec(Ora_Num(a)) / CDec(Ora_Num(b))
End Function"""

H["Ora_Neg"] = """
Public Function Ora_Neg(ByVal a As Object) As Object
  If Ora_IsNull(a) Then Return Nothing
  Return -CDec(Ora_Num(a))
End Function"""

H["Ora_Mod"] = """
Public Function Ora_Mod(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  Dim x As Decimal = CDec(Ora_Num(a))
  Dim y As Decimal = CDec(Ora_Num(b))
  If y = 0 Then Return x
  Return x Mod y
End Function"""

H["Ora_Power"] = """
Public Function Ora_Power(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  Return CDec(Math.Pow(CDbl(CDec(Ora_Num(a))), CDbl(CDec(Ora_Num(b)))))
End Function"""

H["Ora_Round"] = """
Public Function Ora_Round(ByVal v As Object) As Object
  Return Ora_Round(v, 0)
End Function
Public Function Ora_Round(ByVal v As Object, ByVal places As Object) As Object
  If Ora_IsNull(v) OrElse Ora_IsNull(places) Then Return Nothing
  If TypeOf v Is Date Then
    Dim dt As Date = CDate(v)
    If dt.Hour >= 12 Then Return dt.Date.AddDays(1)
    Return dt.Date
  End If
  Dim d As Decimal = CDec(Ora_Num(v))
  Dim p As Integer = CInt(Decimal.Truncate(CDec(Ora_Num(places))))
  If p >= 0 Then Return Math.Round(d, Math.Min(p, 28), MidpointRounding.AwayFromZero)
  Dim f As Decimal = CDec(Math.Pow(10, -p))
  Return Math.Round(d / f, 0, MidpointRounding.AwayFromZero) * f
End Function"""

H["Ora_Trunc"] = """
Public Function Ora_Trunc(ByVal v As Object) As Object
  If TypeOf v Is Date Then Return CDate(v).Date
  Return Ora_Trunc(v, 0)
End Function
Public Function Ora_Trunc(ByVal v As Object, ByVal places As Object) As Object
  If Ora_IsNull(v) OrElse Ora_IsNull(places) Then Return Nothing
  If TypeOf v Is Date Then
    Dim dt As Date = CDate(v)
    Select Case Ora_Text(places).ToUpperInvariant()
      Case "YYYY", "YEAR", "YY", "Y", "RRRR", "RR", "SYYYY"
        Return New Date(dt.Year, 1, 1)
      Case "MM", "MON", "MONTH", "RM"
        Return New Date(dt.Year, dt.Month, 1)
      Case "Q"
        Return New Date(dt.Year, ((dt.Month - 1) \\ 3) * 3 + 1, 1)
      Case "HH", "HH12", "HH24"
        Return dt.Date.AddHours(dt.Hour)
      Case "MI"
        Return dt.Date.AddHours(dt.Hour).AddMinutes(dt.Minute)
      Case Else
        Return dt.Date
    End Select
  End If
  Dim d As Decimal = CDec(Ora_Num(v))
  Dim p As Integer = CInt(Decimal.Truncate(CDec(Ora_Num(places))))
  Dim f As Decimal = CDec(Math.Pow(10, Math.Abs(p)))
  If p >= 0 Then Return Decimal.Truncate(d * f) / f
  Return Decimal.Truncate(d / f) * f
End Function"""

H["Ora_Floor"] = """
Public Function Ora_Floor(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return Decimal.Floor(CDec(Ora_Num(v)))
End Function"""

H["Ora_Ceil"] = """
Public Function Ora_Ceil(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return Decimal.Ceiling(CDec(Ora_Num(v)))
End Function"""

H["Ora_Abs"] = """
Public Function Ora_Abs(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return Math.Abs(CDec(Ora_Num(v)))
End Function"""

H["Ora_Sign"] = """
Public Function Ora_Sign(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return CDec(Math.Sign(CDec(Ora_Num(v))))
End Function"""

H["Ora_Sqrt"] = """
Public Function Ora_Sqrt(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return CDec(Math.Sqrt(CDbl(CDec(Ora_Num(v)))))
End Function"""

H["Ora_Exp"] = """
Public Function Ora_Exp(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return CDec(Math.Exp(CDbl(CDec(Ora_Num(v)))))
End Function"""

H["Ora_Ln"] = """
Public Function Ora_Ln(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Return CDec(Math.Log(CDbl(CDec(Ora_Num(v)))))
End Function"""

H["Ora_Log"] = """
Public Function Ora_Log(ByVal b As Object, ByVal v As Object) As Object
  If Ora_IsNull(b) OrElse Ora_IsNull(v) Then Return Nothing
  Return CDec(Math.Log(CDbl(CDec(Ora_Num(v)))) / Math.Log(CDbl(CDec(Ora_Num(b)))))
End Function"""

H["Ora_Bound"] = """
Public Function Ora_Bound(ByVal v As Object) As Long
  If Ora_IsNull(v) Then Throw New InvalidCastException("ORA-06502: NULL FOR loop bound")
  Return CLng(Math.Round(CDec(Ora_Num(v)), 0, MidpointRounding.AwayFromZero))
End Function"""

# ---- NULL functions -----------------------------------------------------------
H["Ora_Nvl"] = """
Public Function Ora_Nvl(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) Then Return b
  Return a
End Function"""

H["Ora_Nvl2"] = """
Public Function Ora_Nvl2(ByVal a As Object, ByVal b As Object, ByVal c As Object) As Object
  If Ora_IsNull(a) Then Return c
  Return b
End Function"""

H["Ora_Coalesce"] = """
Public Function Ora_Coalesce(ByVal ParamArray items() As Object) As Object
  If items Is Nothing Then Return Nothing
  For Each it As Object In items
    If Not Ora_IsNull(it) Then Return it
  Next
  Return Nothing
End Function"""

H["Ora_NullIf"] = """
Public Function Ora_NullIf(ByVal a As Object, ByVal b As Object) As Object
  If Ora_T(Ora_Eq(a, b)) Then Return Nothing
  Return a
End Function"""

H["Ora_Decode"] = """
Public Function Ora_Decode(ByVal ParamArray a() As Object) As Object
  If a Is Nothing Then Return Nothing
  Dim i As Integer = 1
  While i + 1 < a.Length
    If (Ora_IsNull(a(0)) AndAlso Ora_IsNull(a(i))) OrElse Ora_T(Ora_Eq(a(0), a(i))) Then
      Return a(i + 1)
    End If
    i += 2
  End While
  If i < a.Length Then Return a(i)
  Return Nothing
End Function"""

H["Ora_Greatest"] = """
Public Function Ora_Greatest(ByVal ParamArray a() As Object) As Object
  If a Is Nothing Then Return Nothing
  Dim best As Object = Nothing
  For Each it As Object In a
    If Ora_IsNull(it) Then Return Nothing
    If best Is Nothing OrElse CInt(Ora_Cmp(it, best)) > 0 Then best = it
  Next
  Return best
End Function"""

H["Ora_Least"] = """
Public Function Ora_Least(ByVal ParamArray a() As Object) As Object
  If a Is Nothing Then Return Nothing
  Dim best As Object = Nothing
  For Each it As Object In a
    If Ora_IsNull(it) Then Return Nothing
    If best Is Nothing OrElse CInt(Ora_Cmp(it, best)) < 0 Then best = it
  Next
  Return best
End Function"""

# ---- strings ----------------------------------------------------------------
H["Ora_Cat"] = """
Public Function Ora_Cat(ByVal ParamArray parts() As Object) As Object
  If parts Is Nothing Then Return Nothing
  Dim sb As New System.Text.StringBuilder()
  For Each p As Object In parts
    If Not Ora_IsNull(p) Then sb.Append(Ora_Text(p))
  Next
  If sb.Length = 0 Then Return Nothing
  Return sb.ToString()
End Function"""

H["Ora_NullStr"] = """
Public Function Ora_NullStr(ByVal s As String) As Object
  If s Is Nothing OrElse s.Length = 0 Then Return Nothing
  Return s
End Function"""

H["Ora_Int"] = """
Public Function Ora_Int(ByVal v As Object) As Long
  Return CLng(Decimal.Truncate(CDec(Ora_Num(v))))
End Function"""

H["Ora_Substr"] = """
Public Function Ora_Substr(ByVal s As Object, ByVal pos As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  Return Ora_Substr(s, pos, Ora_Text(s).Length + 1)
End Function
Public Function Ora_Substr(ByVal s As Object, ByVal pos As Object, ByVal ln As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(pos) OrElse Ora_IsNull(ln) Then Return Nothing
  Dim t As String = Ora_Text(s)
  Dim p As Long = Ora_Int(pos)
  Dim n As Long = Ora_Int(ln)
  If n < 1 Then Return Nothing
  If p = 0 Then p = 1
  If p < 0 Then
    p = t.Length + p + 1
    If p < 1 Then Return Nothing
  End If
  If p > t.Length Then Return Nothing
  Dim take As Long = Math.Min(CLng(t.Length) - p + 1, n)
  Return Ora_NullStr(t.Substring(CInt(p - 1), CInt(take)))
End Function"""

H["Ora_Instr"] = """
Public Function Ora_Instr(ByVal s As Object, ByVal f As Object) As Object
  Return Ora_Instr(s, f, 1, 1)
End Function
Public Function Ora_Instr(ByVal s As Object, ByVal f As Object, ByVal pos As Object) As Object
  Return Ora_Instr(s, f, pos, 1)
End Function
Public Function Ora_Instr(ByVal s As Object, ByVal f As Object, ByVal pos As Object, ByVal occ As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(f) OrElse Ora_IsNull(pos) OrElse Ora_IsNull(occ) Then Return Nothing
  Dim t As String = Ora_Text(s)
  Dim x As String = Ora_Text(f)
  Dim p As Long = Ora_Int(pos)
  Dim o As Long = Ora_Int(occ)
  If p = 0 OrElse o < 1 Then Return CDec(0)
  Dim hits As Long = 0
  If p > 0 Then
    For i As Long = p - 1 To CLng(t.Length) - x.Length
      If String.CompareOrdinal(t, CInt(i), x, 0, x.Length) = 0 Then
        hits += 1
        If hits = o Then Return CDec(i + 1)
      End If
    Next
  Else
    For i As Long = Math.Min(CLng(t.Length) + p, CLng(t.Length) - x.Length) To 0 Step -1
      If String.CompareOrdinal(t, CInt(i), x, 0, x.Length) = 0 Then
        hits += 1
        If hits = o Then Return CDec(i + 1)
      End If
    Next
  End If
  Return CDec(0)
End Function"""

H["Ora_Length"] = """
Public Function Ora_Length(ByVal s As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  Return CDec(Ora_Text(s).Length)
End Function"""

H["Ora_Upper"] = """
Public Function Ora_Upper(ByVal s As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  Return Ora_Text(s).ToUpperInvariant()
End Function"""

H["Ora_Lower"] = """
Public Function Ora_Lower(ByVal s As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  Return Ora_Text(s).ToLowerInvariant()
End Function"""

H["Ora_InitCap"] = """
Public Function Ora_InitCap(ByVal s As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  Dim t As String = Ora_Text(s)
  Dim sb As New System.Text.StringBuilder(t.Length)
  Dim startWord As Boolean = True
  For Each ch As Char In t
    If Char.IsLetterOrDigit(ch) Then
      If startWord Then sb.Append(Char.ToUpperInvariant(ch)) Else sb.Append(Char.ToLowerInvariant(ch))
      startWord = False
    Else
      sb.Append(ch)
      startWord = True
    End If
  Next
  Return sb.ToString()
End Function"""

H["Ora_Trim"] = """
Public Function Ora_Trim(ByVal s As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  Return Ora_NullStr(Ora_Text(s).Trim(" "c))
End Function"""

H["Ora_LTrim"] = """
Public Function Ora_LTrim(ByVal s As Object) As Object
  Return Ora_LTrim(s, " ")
End Function
Public Function Ora_LTrim(ByVal s As Object, ByVal chars As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(chars) Then Return Nothing
  Return Ora_NullStr(Ora_Text(s).TrimStart(Ora_Text(chars).ToCharArray()))
End Function"""

H["Ora_RTrim"] = """
Public Function Ora_RTrim(ByVal s As Object) As Object
  Return Ora_RTrim(s, " ")
End Function
Public Function Ora_RTrim(ByVal s As Object, ByVal chars As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(chars) Then Return Nothing
  Return Ora_NullStr(Ora_Text(s).TrimEnd(Ora_Text(chars).ToCharArray()))
End Function"""

H["Ora_Replace"] = """
Public Function Ora_Replace(ByVal s As Object, ByVal f As Object) As Object
  Return Ora_Replace(s, f, Nothing)
End Function
Public Function Ora_Replace(ByVal s As Object, ByVal f As Object, ByVal r As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  If Ora_IsNull(f) Then Return s
  Return Ora_NullStr(Ora_Text(s).Replace(Ora_Text(f), Ora_Text(r)))
End Function"""

H["Ora_Translate"] = """
Public Function Ora_Translate(ByVal s As Object, ByVal f As Object, ByVal t As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(f) OrElse Ora_IsNull(t) Then Return Nothing
  Dim src As String = Ora_Text(s)
  Dim a As String = Ora_Text(f)
  Dim b As String = Ora_Text(t)
  Dim sb As New System.Text.StringBuilder(src.Length)
  For Each ch As Char In src
    Dim k As Integer = a.IndexOf(ch)
    If k < 0 Then
      sb.Append(ch)
    ElseIf k < b.Length Then
      sb.Append(b.Chars(k))
    End If
  Next
  Return Ora_NullStr(sb.ToString())
End Function"""

H["Ora_LPad"] = """
Public Function Ora_LPad(ByVal s As Object, ByVal n As Object) As Object
  Return Ora_LPad(s, n, " ")
End Function
Public Function Ora_LPad(ByVal s As Object, ByVal n As Object, ByVal pad As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(n) OrElse Ora_IsNull(pad) Then Return Nothing
  Dim t As String = Ora_Text(s)
  Dim w As Long = Ora_Int(n)
  If w < 1 Then Return Nothing
  If t.Length >= w Then Return t.Substring(0, CInt(w))
  Dim p As String = Ora_Text(pad)
  Dim sb As New System.Text.StringBuilder()
  While sb.Length < w - t.Length
    sb.Append(p)
  End While
  Return sb.ToString().Substring(0, CInt(w - t.Length)) & t
End Function"""

H["Ora_RPad"] = """
Public Function Ora_RPad(ByVal s As Object, ByVal n As Object) As Object
  Return Ora_RPad(s, n, " ")
End Function
Public Function Ora_RPad(ByVal s As Object, ByVal n As Object, ByVal pad As Object) As Object
  If Ora_IsNull(s) OrElse Ora_IsNull(n) OrElse Ora_IsNull(pad) Then Return Nothing
  Dim t As String = Ora_Text(s)
  Dim w As Long = Ora_Int(n)
  If w < 1 Then Return Nothing
  If t.Length >= w Then Return t.Substring(0, CInt(w))
  Dim p As String = Ora_Text(pad)
  Dim sb As New System.Text.StringBuilder(t)
  While sb.Length < w
    sb.Append(p)
  End While
  Return sb.ToString().Substring(0, CInt(w))
End Function"""

H["Ora_Chr"] = """
Public Function Ora_Chr(ByVal n As Object) As Object
  If Ora_IsNull(n) Then Return Nothing
  Return ChrW(CInt(Ora_Int(n))).ToString()
End Function"""

H["Ora_Ascii"] = """
Public Function Ora_Ascii(ByVal s As Object) As Object
  If Ora_IsNull(s) Then Return Nothing
  Return CDec(AscW(Ora_Text(s).Chars(0)))
End Function"""

# ---- conversion -------------------------------------------------------------
H["Ora_ToNumber"] = f"""
Public Function Ora_ToNumber(ByVal v As Object) As Object
  Return Ora_ToNumber(v, Nothing)
End Function
Public Function Ora_ToNumber(ByVal v As Object, ByVal fmt As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  If Not TypeOf v Is String Then Return Ora_Num(v)
  Dim s As String = CStr(v).Trim()
  Dim neg As Boolean = False
  If Not Ora_IsNull(fmt) Then
    Dim f As String = Ora_Text(fmt).ToUpperInvariant()
    s = s.Replace(",", "").Replace("$", "")
    If f.EndsWith("MI") AndAlso s.EndsWith("-") Then
      neg = True
      s = s.Substring(0, s.Length - 1)
    End If
    If f.EndsWith("PR") AndAlso s.StartsWith("<") AndAlso s.EndsWith(">") Then
      neg = True
      s = s.Substring(1, s.Length - 2)
    End If
    s = s.Trim()
  End If
  Dim d As Decimal
  If Not Decimal.TryParse(s, System.Globalization.NumberStyles.Float, {_IC}, d) Then
    Throw New FormatException("ORA-01722: invalid number")
  End If
  If neg Then d = -d
  Return d
End Function"""

H["Ora_ToChar"] = """
Public Function Ora_ToChar(ByVal v As Object) As Object
  Return Ora_ToChar(v, Nothing)
End Function
Public Function Ora_ToChar(ByVal v As Object, ByVal fmt As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  If TypeOf v Is Date Then
    If Ora_IsNull(fmt) Then Return Ora_FmtDate(CDate(v), "DD-MON-RR")
    Return Ora_NullStr(Ora_FmtDate(CDate(v), Ora_Text(fmt)))
  End If
  If TypeOf v Is String AndAlso Ora_IsNull(fmt) Then Return v
  Dim d As Decimal = CDec(Ora_Num(v))
  If Ora_IsNull(fmt) Then Return Ora_NumToStr(d)
  Return Ora_NullStr(Ora_FmtNum(d, Ora_Text(fmt)))
End Function"""

H["Ora_FmtNum"] = f"""
Public Function Ora_FmtNum(ByVal d As Decimal, ByVal mask As String) As String
  Dim f As String = mask.ToUpperInvariant()
  Dim fm As Boolean = False
  If f.StartsWith("FM") Then
    fm = True
    f = f.Substring(2)
  End If
  If f = "TM" OrElse f = "TM9" OrElse f = "TME" Then Return Ora_NumToStr(d)
  Dim signMode As String = ""
  If f.EndsWith("MI") Then
    signMode = "MI" : f = f.Substring(0, f.Length - 2)
  ElseIf f.EndsWith("PR") Then
    signMode = "PR" : f = f.Substring(0, f.Length - 2)
  ElseIf f.StartsWith("S") Then
    signMode = "SL" : f = f.Substring(1)
  ElseIf f.EndsWith("S") Then
    signMode = "ST" : f = f.Substring(0, f.Length - 1)
  End If
  Dim blankZero As Boolean = False
  If f.StartsWith("B") Then
    blankZero = True : f = f.Substring(1)
  End If
  Dim cur As String = ""
  If f.IndexOf("$"c) >= 0 Then
    cur = "$" : f = f.Replace("$", "")
  End If
  For Each ch As Char In f
    If "90,.GD".IndexOf(ch) < 0 Then Return d.ToString({_IC})
  Next
  Dim dp As Integer = f.IndexOfAny(New Char() {{"."c, "D"c}})
  Dim intMask As String = f
  Dim fracMask As String = ""
  If dp >= 0 Then
    intMask = f.Substring(0, dp)
    fracMask = f.Substring(dp + 1)
  End If
  Dim fracDigits As Integer = 0
  For Each ch As Char In fracMask
    If ch = "9"c OrElse ch = "0"c Then fracDigits += 1
  Next
  Dim intSlots As Integer = 0
  For Each ch As Char In intMask
    If ch = "9"c OrElse ch = "0"c Then intSlots += 1
  Next
  Dim neg As Boolean = d < 0
  Dim a As Decimal = Math.Round(Math.Abs(d), Math.Min(fracDigits, 28), MidpointRounding.AwayFromZero)
  If blankZero AndAlso a = 0 Then Return New String(" "c, mask.Length + 1)
  Dim scaled As String = Decimal.Truncate(a * CDec(Math.Pow(10, fracDigits))).ToString({_IC})
  While scaled.Length < fracDigits + 1
    scaled = "0" & scaled
  End While
  Dim intStr As String = scaled.Substring(0, scaled.Length - fracDigits).TrimStart("0"c)
  Dim fracStr As String = scaled.Substring(scaled.Length - fracDigits)
  If intStr.Length > intSlots Then Return New String("#"c, mask.Length + 1)
  Dim firstZero As Integer = intMask.IndexOf("0"c)
  Dim chars As New System.Text.StringBuilder()
  Dim di As Integer = intStr.Length - 1
  For i As Integer = intMask.Length - 1 To 0 Step -1
    Dim c As Char = intMask.Chars(i)
    If c = "9"c OrElse c = "0"c Then
      If di >= 0 Then
        chars.Insert(0, intStr.Chars(di))
        di -= 1
      ElseIf firstZero >= 0 AndAlso i >= firstZero Then
        chars.Insert(0, "0"c)
      Else
        chars.Insert(0, " "c)
      End If
    Else
      If di >= 0 OrElse (firstZero >= 0 AndAlso firstZero < i) Then
        chars.Insert(0, ","c)
      Else
        chars.Insert(0, " "c)
      End If
    End If
  Next
  Dim intPart As String = chars.ToString()
  If dp < 0 AndAlso intPart.Trim().Length = 0 AndAlso intPart.Length > 0 Then
    intPart = intPart.Substring(0, intPart.Length - 1) & "0"
  End If
  Dim fracPart As String = ""
  If dp >= 0 Then
    Dim fb As New System.Text.StringBuilder(".")
    Dim j As Integer = 0
    For Each ch As Char In fracMask
      If ch = "9"c OrElse ch = "0"c Then
        fb.Append(fracStr.Chars(j))
        j += 1
      End If
    Next
    fracPart = fb.ToString()
    If fm Then
      Dim k As Integer = fracMask.Length - 1
      While k >= 0 AndAlso fracMask.Chars(k) = "9"c AndAlso fracPart.EndsWith("0")
        fracPart = fracPart.Substring(0, fracPart.Length - 1)
        k -= 1
      End While
    End If
  End If
  Dim body As String = intPart & fracPart
  Dim trimmed As String = body.TrimStart(" "c)
  Dim lead As String = New String(" "c, body.Length - trimmed.Length)
  Dim res As String
  Select Case signMode
    Case "SL"
      res = lead & IIf(neg, "-", "+").ToString() & cur & trimmed
    Case "ST"
      res = lead & cur & trimmed & IIf(neg, "-", "+").ToString()
    Case "MI"
      res = lead & cur & trimmed & IIf(neg, "-", " ").ToString()
    Case "PR"
      If neg Then
        res = lead & "<" & cur & trimmed & ">"
      Else
        res = lead & " " & cur & trimmed & " "
      End If
    Case Else
      res = lead & IIf(neg, "-", " ").ToString() & cur & trimmed
  End Select
  If fm Then res = res.Trim(" "c)
  Return res
End Function"""

H["Ora_FmtDate"] = f"""
Public Function Ora_FmtDate(ByVal d As Date, ByVal mask As String) As String
  Dim inv As System.Globalization.DateTimeFormatInfo = {_IC}.DateTimeFormat
  Dim sb As New System.Text.StringBuilder()
  Dim fm As Boolean = False
  Dim i As Integer = 0
  Dim toks() As String = New String() {{"SYYYY", "YYYY", "RRRR", "IYYY", "YYY", "YY", "RR", "Y", _
    "MONTH", "MON", "MM", "RM", "DDD", "DAY", "DY", "DD", "D", "HH24", "HH12", "HH", "MI", _
    "SSSSS", "SS", "A.M.", "P.M.", "AM", "PM", "Q", "WW", "W", "FM", "FX", "FF"}}
  While i < mask.Length
    If mask.Chars(i) = ChrW(34) Then
      Dim j As Integer = mask.IndexOf(ChrW(34), i + 1)
      If j < 0 Then j = mask.Length
      sb.Append(mask.Substring(i + 1, Math.Max(0, j - i - 1)))
      i = j + 1
      Continue While
    End If
    Dim hit As String = Nothing
    For Each t As String In toks
      If i + t.Length <= mask.Length AndAlso String.Compare(mask.Substring(i, t.Length), t, True, {_IC}) = 0 Then
        hit = t
        Exit For
      End If
    Next
    If hit Is Nothing Then
      sb.Append(mask.Chars(i))
      i += 1
      Continue While
    End If
    Dim src As String = mask.Substring(i, hit.Length)
    i += hit.Length
    Dim txt As String = Nothing
    Dim num As String = Nothing
    Select Case hit
      Case "FM"
        fm = Not fm
      Case "FX"
      Case "SYYYY", "YYYY", "RRRR", "IYYY"
        num = d.Year.ToString("0000")
      Case "YYY"
        num = (d.Year Mod 1000).ToString("000")
      Case "YY", "RR"
        num = (d.Year Mod 100).ToString("00")
      Case "Y"
        num = (d.Year Mod 10).ToString()
      Case "MM"
        num = d.Month.ToString("00")
      Case "RM"
        Dim roman() As String = New String() {{"I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"}}
        txt = roman(d.Month - 1)
      Case "MONTH"
        txt = inv.GetMonthName(d.Month)
        If Not fm Then txt = txt.PadRight(9)
      Case "MON"
        txt = inv.GetAbbreviatedMonthName(d.Month)
      Case "DDD"
        num = d.DayOfYear.ToString("000")
      Case "DD"
        num = d.Day.ToString("00")
      Case "D"
        num = (CInt(d.DayOfWeek) + 1).ToString()
      Case "DAY"
        txt = inv.GetDayName(d.DayOfWeek)
        If Not fm Then txt = txt.PadRight(9)
      Case "DY"
        txt = inv.GetAbbreviatedDayName(d.DayOfWeek)
      Case "HH24"
        num = d.Hour.ToString("00")
      Case "HH", "HH12"
        Dim h As Integer = d.Hour Mod 12
        If h = 0 Then h = 12
        num = h.ToString("00")
      Case "MI"
        num = d.Minute.ToString("00")
      Case "SS"
        num = d.Second.ToString("00")
      Case "SSSSS"
        num = CInt(d.TimeOfDay.TotalSeconds).ToString("00000")
      Case "FF"
        num = d.Millisecond.ToString("000")
      Case "AM", "PM"
        txt = IIf(d.Hour < 12, "AM", "PM").ToString()
      Case "A.M.", "P.M."
        txt = IIf(d.Hour < 12, "A.M.", "P.M.").ToString()
      Case "Q"
        num = (((d.Month - 1) \\ 3) + 1).ToString()
      Case "WW"
        num = (((d.DayOfYear - 1) \\ 7) + 1).ToString("00")
      Case "W"
        num = (((d.Day - 1) \\ 7) + 1).ToString()
    End Select
    If num IsNot Nothing Then
      If fm Then num = num.TrimStart("0"c)
      If num.Length = 0 Then num = "0"
      sb.Append(num)
    ElseIf txt IsNot Nothing Then
      If src = src.ToUpperInvariant() Then
        txt = txt.ToUpperInvariant()
      ElseIf src.Substring(0, 1) = src.Substring(0, 1).ToUpperInvariant() Then
        txt = txt.Substring(0, 1).ToUpperInvariant() & txt.Substring(1).ToLowerInvariant()
      Else
        txt = txt.ToLowerInvariant()
      End If
      sb.Append(txt)
    End If
  End While
  Return sb.ToString()
End Function"""

H["Ora_ToDate"] = f"""
Public Function Ora_ToDate(ByVal v As Object) As Object
  Return Ora_ToDate(v, Nothing)
End Function
Public Function Ora_ToDate(ByVal v As Object, ByVal fmt As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  If TypeOf v Is Date Then Return v
  Dim s As String = Ora_Text(v).Trim()
  Dim fmts As New System.Collections.Generic.List(Of String)
  If Not Ora_IsNull(fmt) Then
    Dim f As String = Ora_Text(fmt).ToUpperInvariant().Replace("FM", "").Replace("FX", "")
    Dim pairs() As String = New String() {{"YYYY", "yyyy", "RRRR", "yyyy", "MONTH", "MMMM", _
      "MON", "MMM", "HH24", "HH", "HH12", "hh", "YY", "yy", "RR", "yy", "MM", "MM", _
      "DD", "dd", "DY", "ddd", "DAY", "dddd", "HH", "hh", "MI", "mm", "SS", "ss", _
      "AM", "tt", "PM", "tt"}}
    Dim sb As New System.Text.StringBuilder()
    Dim i As Integer = 0
    While i < f.Length
      Dim matched As Boolean = False
      For k As Integer = 0 To pairs.Length - 1 Step 2
        If i + pairs(k).Length <= f.Length AndAlso f.Substring(i, pairs(k).Length) = pairs(k) Then
          sb.Append(pairs(k + 1))
          i += pairs(k).Length
          matched = True
          Exit For
        End If
      Next
      If Not matched Then
        Dim ch As Char = f.Chars(i)
        If ch = ChrW(34) Then
          Dim j As Integer = f.IndexOf(ChrW(34), i + 1)
          If j < 0 Then j = f.Length
          sb.Append("'" & f.Substring(i + 1, Math.Max(0, j - i - 1)) & "'")
          i = j + 1
          Continue While
        End If
        If Char.IsLetter(ch) Then sb.Append("'" & ch & "'") Else sb.Append("\\" & ch)
        i += 1
      End If
    End While
    Dim n As String = sb.ToString()
    fmts.Add(n)
    fmts.Add(n.Replace("dd", "d").Replace("MM", "M").Replace("HH", "H").Replace("hh", "h"))
  Else
    fmts.AddRange(New String() {{"dd-MMM-yy", "d-MMM-yy", "dd-MMM-yyyy", "d-MMM-yyyy", _
      "yyyy-MM-dd", "yyyy-MM-dd HH:mm:ss", "dd/MM/yyyy", "dd-MM-yyyy", "yyyy/MM/dd"}})
  End If
  Dim r As Date
  If Date.TryParseExact(s, fmts.ToArray(), {_IC}, _
      System.Globalization.DateTimeStyles.AllowWhiteSpaces, r) Then Return r
  If Date.TryParse(s, {_IC}, System.Globalization.DateTimeStyles.AllowWhiteSpaces, r) Then Return r
  Throw New FormatException("ORA-01858: not a valid date: " & s)
End Function"""

H["Ora_AddMonths"] = """
Public Function Ora_AddMonths(ByVal v As Object, ByVal n As Object) As Object
  If Ora_IsNull(v) OrElse Ora_IsNull(n) Then Return Nothing
  Dim d As Date = CDate(Ora_Date(v))
  Dim r As Date = d.AddMonths(CInt(Ora_Int(n)))
  If d.Day = Date.DaysInMonth(d.Year, d.Month) Then
    r = New Date(r.Year, r.Month, Date.DaysInMonth(r.Year, r.Month)).Add(d.TimeOfDay)
  End If
  Return r
End Function"""

H["Ora_LastDay"] = """
Public Function Ora_LastDay(ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Dim d As Date = CDate(Ora_Date(v))
  Return New Date(d.Year, d.Month, Date.DaysInMonth(d.Year, d.Month)).Add(d.TimeOfDay)
End Function"""

H["Ora_MonthsBetween"] = """
Public Function Ora_MonthsBetween(ByVal a As Object, ByVal b As Object) As Object
  If Ora_IsNull(a) OrElse Ora_IsNull(b) Then Return Nothing
  Dim x As Date = CDate(Ora_Date(a))
  Dim y As Date = CDate(Ora_Date(b))
  Dim months As Decimal = CDec((x.Year - y.Year) * 12 + (x.Month - y.Month))
  Dim xLast As Boolean = x.Day = Date.DaysInMonth(x.Year, x.Month)
  Dim yLast As Boolean = y.Day = Date.DaysInMonth(y.Year, y.Month)
  If x.Day = y.Day OrElse (xLast AndAlso yLast) Then Return months
  Dim dx As Decimal = CDec(x.Day) + CDec(x.TimeOfDay.TotalDays)
  Dim dy As Decimal = CDec(y.Day) + CDec(y.TimeOfDay.TotalDays)
  Return months + (dx - dy) / 31D
End Function"""

H["Ora_Extract"] = """
Public Function Ora_Extract(ByVal part As String, ByVal v As Object) As Object
  If Ora_IsNull(v) Then Return Nothing
  Dim d As Date = CDate(Ora_Date(v))
  Select Case part
    Case "YEAR" : Return CDec(d.Year)
    Case "MONTH" : Return CDec(d.Month)
    Case "DAY" : Return CDec(d.Day)
    Case "HOUR" : Return CDec(d.Hour)
    Case "MINUTE" : Return CDec(d.Minute)
    Case "SECOND" : Return CDec(d.Second)
  End Select
  Throw New InvalidCastException("EXTRACT " & part)
End Function"""

_NAME_RE = re.compile(r"\bOra_[A-Za-z]+\b")


def _deps(name: str) -> Set[str]:
    return {m.group() for m in _NAME_RE.finditer(H[name])
            if m.group() != name and m.group() in H}


def runtime_for(code: str) -> str:
    """The helper functions ``code`` calls, with their own dependencies, in
    a stable order. Empty when ``code`` calls none."""
    need: Set[str] = set()
    stack = [m.group() for m in _NAME_RE.finditer(code) if m.group() in H]
    while stack:
        n = stack.pop()
        if n in need:
            continue
        need.add(n)
        stack.extend(_deps(n))
    if not need:
        return ""
    order = [n for n in H if n in need]
    return ("' ---- Oracle semantics runtime for translated PL/SQL ----\n"
            + "\n".join(H[n].strip("\n") for n in order))


def all_helpers() -> List[str]:
    return list(H)
