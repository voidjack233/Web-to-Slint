"""Pure-stdlib CSS math evaluator for calc(), min(), max(), and clamp().

Statically folds expressions whose operands resolve to px (or unitless numbers),
and emits valid Slint expressions (swapping CSS clamp(min, val, max) to Slint
clamp(val, min, max)) when dynamic viewport or parent-percentage units remain.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

_NUM_UNIT_RE = re.compile(
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(px|rem|em|pt|vw|vh|%|deg|rad|turn)?",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class _MathVal:
    """Intermediate value: either static numeric+unit or dynamic Slint expression."""

    num: float | None
    unit: str  # "", "px", or "dynamic"
    expr: str

    @property
    def is_static(self) -> bool:
        return self.num is not None and self.unit != "dynamic"


def _fmt_num(val: float) -> str:
    if not math.isfinite(val):
        return "9999" if val > 0 else "-9999"
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.4f}".rstrip("0").rstrip(".")


def _fmt_px(val: float) -> str:
    if not math.isfinite(val):
        return "9999px" if val > 0 else "-9999px"
    if abs(val - round(val)) < 1e-6:
        return f"{int(round(val))}px"
    return f"{val:.2f}".rstrip("0").rstrip(".") + "px"


def _make_static(num: float, unit: str) -> _MathVal:
    if unit == "px":
        return _MathVal(num, "px", _fmt_px(num))
    return _MathVal(num, "", _fmt_num(num))


class _CSSMathParser:
    def __init__(
        self,
        text: str,
        root_font_size: float,
        ref_font_size: float,
        percent_axis: str,
    ) -> None:
        self.text = text.strip()
        self.pos = 0
        self.n = len(self.text)
        self.root_fs = root_font_size
        self.ref_fs = ref_font_size
        self.percent_axis = percent_axis

    def _skip_ws(self) -> None:
        while self.pos < self.n and self.text[self.pos].isspace():
            self.pos += 1

    def _peek(self) -> str:
        self._skip_ws()
        return self.text[self.pos] if self.pos < self.n else ""

    def parse(self) -> _MathVal | None:
        self._skip_ws()
        val = self._parse_expr()
        self._skip_ws()
        if val is None or self.pos != self.n:
            return None
        return val

    def _parse_expr(self) -> _MathVal | None:
        lhs = self._parse_term()
        if lhs is None:
            return None
        while True:
            ch = self._peek()
            if ch in ("+", "-"):
                op = ch
                self.pos += 1
                rhs = self._parse_term()
                if rhs is None:
                    return None
                lhs = self._apply_binop(op, lhs, rhs)
                if lhs is None:
                    return None
            else:
                break
        return lhs

    def _parse_term(self) -> _MathVal | None:
        lhs = self._parse_factor()
        if lhs is None:
            return None
        while True:
            ch = self._peek()
            if ch in ("*", "/"):
                op = ch
                self.pos += 1
                rhs = self._parse_factor()
                if rhs is None:
                    return None
                lhs = self._apply_binop(op, lhs, rhs)
                if lhs is None:
                    return None
            else:
                break
        return lhs

    def _parse_factor(self) -> _MathVal | None:
        self._skip_ws()
        if self.pos >= self.n:
            return None
        ch = self.text[self.pos]
        if ch == "(":
            self.pos += 1
            val = self._parse_expr()
            if self._peek() != ")":
                return None
            self.pos += 1
            return val
        if ch == "+":
            self.pos += 1
            return self._parse_factor()
        if ch == "-":
            # Check whether this is a unary minus on a number or sub-expression.
            self.pos += 1
            val = self._parse_factor()
            if val is None:
                return None
            if val.is_static and val.num is not None:
                return _make_static(-val.num, val.unit)
            return _MathVal(None, "dynamic", f"-({val.expr})")

        # Identifier: function call or keyword (infinity, pi, e).
        if ch.isalpha():
            start = self.pos
            while self.pos < self.n and (self.text[self.pos].isalnum() or self.text[self.pos] in ("-", "_")):
                self.pos += 1
            ident = self.text[start : self.pos].lower()
            self._skip_ws()
            if self.pos < self.n and self.text[self.pos] == "(":
                self.pos += 1
                args: list[_MathVal] = []
                while True:
                    arg = self._parse_expr()
                    if arg is None:
                        return None
                    args.append(arg)
                    nxt = self._peek()
                    if nxt == ",":
                        self.pos += 1
                        continue
                    if nxt == ")":
                        self.pos += 1
                        break
                    return None
                return self._apply_func(ident, args)
            if ident == "infinity":
                return _make_static(float("inf"), "")
            if ident == "pi":
                return _make_static(math.pi, "")
            if ident == "e":
                return _make_static(math.e, "")
            return None

        # Numeric literal with optional unit.
        m = _NUM_UNIT_RE.match(self.text, self.pos)
        if not m:
            return None
        self.pos = m.end()
        num = float(m.group(1))
        unit = (m.group(2) or "").lower()
        if unit == "":
            return _make_static(num, "")
        if unit == "px":
            return _make_static(num, "px")
        if unit == "rem":
            return _make_static(num * self.root_fs, "px")
        if unit == "em":
            return _make_static(num * self.ref_fs, "px")
        if unit == "pt":
            return _make_static(num * (4.0 / 3.0), "px")
        if unit == "vw":
            factor = num / 100.0
            return _MathVal(None, "dynamic", f"root.width * {_fmt_num(factor)}")
        if unit == "vh":
            factor = num / 100.0
            return _MathVal(None, "dynamic", f"root.height * {_fmt_num(factor)}")
        if unit == "%":
            if num == 100.0:
                return _MathVal(None, "dynamic", self.percent_axis)
            factor = num / 100.0
            return _MathVal(None, "dynamic", f"{self.percent_axis} * {_fmt_num(factor)}")
        return None

    def _apply_binop(self, op: str, lhs: _MathVal, rhs: _MathVal) -> _MathVal | None:
        if lhs.is_static and rhs.is_static and lhs.num is not None and rhs.num is not None:
            a, b = lhs.num, rhs.num
            if op == "+":
                out_unit = "px" if ("px" in (lhs.unit, rhs.unit)) else ""
                return _make_static(a + b, out_unit)
            if op == "-":
                out_unit = "px" if ("px" in (lhs.unit, rhs.unit)) else ""
                return _make_static(a - b, out_unit)
            if op == "*":
                out_unit = "px" if ("px" in (lhs.unit, rhs.unit)) else ""
                return _make_static(a * b, out_unit)
            if op == "/":
                if abs(b) < 1e-12:
                    return None
                out_unit = lhs.unit if rhs.unit == "" else ""
                return _make_static(a / b, out_unit)
        # Dynamic Slint fallback.
        return _MathVal(None, "dynamic", f"{lhs.expr} {op} {rhs.expr}")

    def _apply_func(self, name: str, args: list[_MathVal]) -> _MathVal | None:
        if name == "calc":
            return args[0] if len(args) == 1 else None
        if name == "min":
            if not args:
                return None
            if all(a.is_static and a.num is not None for a in args):
                unit = "px" if any(a.unit == "px" for a in args) else ""
                return _make_static(min(a.num for a in args if a.num is not None), unit)
            if len(args) == 2:
                return _MathVal(None, "dynamic", f"min({args[0].expr}, {args[1].expr})")
            acc = args[0].expr
            for a in args[1:]:
                acc = f"min({acc}, {a.expr})"
            return _MathVal(None, "dynamic", acc)
        if name == "max":
            if not args:
                return None
            if all(a.is_static and a.num is not None for a in args):
                unit = "px" if any(a.unit == "px" for a in args) else ""
                return _make_static(max(a.num for a in args if a.num is not None), unit)
            if len(args) == 2:
                return _MathVal(None, "dynamic", f"max({args[0].expr}, {args[1].expr})")
            acc = args[0].expr
            for a in args[1:]:
                acc = f"max({acc}, {a.expr})"
            return _MathVal(None, "dynamic", acc)
        if name == "clamp":
            if len(args) != 3:
                return None
            lo, val, hi = args
            if all(a.is_static and a.num is not None for a in args):
                assert lo.num is not None and val.num is not None and hi.num is not None
                unit = "px" if any(a.unit == "px" for a in args) else ""
                return _make_static(max(lo.num, min(val.num, hi.num)), unit)
            # CSS clamp(min, val, max) -> Slint clamp(val, min, max)!
            return _MathVal(None, "dynamic", f"clamp({val.expr}, {lo.expr}, {hi.expr})")
        return None


_CSS_MATH_HEAD_RE = re.compile(r"^(calc|min|max|clamp)\(", flags=re.IGNORECASE)


def evaluate_css_math(
    value: str,
    *,
    root_font_size: float = 16.0,
    ref_font_size: float = 16.0,
    percent_axis: str = "parent.width",
) -> str | None:
    """Evaluate calc()/min()/max()/clamp() (or bare arithmetic) into px or Slint expression."""
    stripped = value.strip()
    if not stripped:
        return None
    is_func = bool(_CSS_MATH_HEAD_RE.match(stripped)) and stripped.endswith(")")
    # Also fold bare arithmetic left over from resolved var() expressions (e.g. '.25rem * 5').
    has_op = any(op in stripped for op in (" * ", " / ", " + ", " - "))
    if not is_func and not has_op:
        return None
    parser = _CSSMathParser(
        stripped,
        root_font_size=root_font_size,
        ref_font_size=ref_font_size,
        percent_axis=percent_axis,
    )
    res = parser.parse()
    if res is None:
        return None
    if res.is_static and res.num is not None:
        if not math.isfinite(res.num):
            return "9999px" if res.num > 0 else "-9999px"
        return _fmt_px(res.num) if res.unit == "px" else _fmt_num(res.num)
    return res.expr
