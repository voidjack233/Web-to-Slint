"""Pure-stdlib CSS Color Level 4 parser, gamut mapper, and color-mix() evaluator.

Converts modern CSS color syntax (oklch, oklab, color-mix, space-separated rgb/hsl,
#rgba/#rrggbbaa, named colors) into Slint-compatible #rrggbb / #rrggbbaa / transparent.
"""

from __future__ import annotations

import math
import re

RGBA = tuple[float, float, float, float]  # sRGB [0, 1], alpha [0, 1]

_NAMED_COLORS: dict[str, str] = {
    "transparent": "#00000000",
    "black": "#000000",
    "white": "#ffffff",
    "red": "#ff0000",
    "green": "#008000",
    "blue": "#0000ff",
    "yellow": "#ffff00",
    "cyan": "#00ffff",
    "aqua": "#00ffff",
    "magenta": "#ff00ff",
    "fuchsia": "#ff00ff",
    "gray": "#808080",
    "grey": "#808080",
    "silver": "#c0c0c0",
    "maroon": "#800000",
    "olive": "#808000",
    "lime": "#00ff00",
    "teal": "#008080",
    "navy": "#000080",
    "purple": "#800080",
    "orange": "#ffa500",
    "pink": "#ffc0cb",
    "indigo": "#4b0082",
    "violet": "#ee82ee",
    "slate": "#708090",
    "slategray": "#708090",
    "slategrey": "#708090",
    "darkgray": "#a9a9a9",
    "darkgrey": "#a9a9a9",
    "lightgray": "#d3d3d3",
    "lightgrey": "#d3d3d3",
    "gold": "#ffd700",
    "coral": "#ff7f50",
    "crimson": "#dc143c",
    "tomato": "#ff6347",
    "rebeccapurple": "#663399",
}

_COLOR_PROPERTIES: frozenset[str] = frozenset(
    {
        "color",
        "background",
        "background-color",
        "background-image",
        "border-color",
        "border-top-color",
        "border-right-color",
        "border-bottom-color",
        "border-left-color",
        "outline-color",
        "drop-shadow-color",
        "box-shadow",
        "filter",
        "scrollbar-color",
        "fill",
        "stroke",
        "caret-color",
        "text-decoration-color",
    }
)

_COLOR_FUNC_RE = re.compile(
    r"\b(oklch|oklab|color-mix|rgba?|hsla?)\(", flags=re.IGNORECASE
)
_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{3,8})$")


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _srgb_to_linear(c: float) -> float:
    c = _clamp01(c)
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def _linear_to_srgb(c: float) -> float:
    c = _clamp01(c)
    if c <= 0.0031308:
        return 12.92 * c
    return 1.055 * (c ** (1.0 / 2.4)) - 0.055


def _oklab_to_linear_srgb(L: float, a: float, b: float) -> tuple[float, float, float]:
    """Bjorn Ottosson OKLab -> linear sRGB (unclamped)."""
    l_ = L + 0.3963377774 * a + 0.2158037573 * b
    m_ = L - 0.1055613458 * a - 0.0638541728 * b
    s_ = L - 0.0894841775 * a - 1.2914855480 * b

    l = l_ * l_ * l_
    m = m_ * m_ * m_
    s = s_ * s_ * s_

    r = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s
    g = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s
    bl = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s
    return r, g, bl


def _linear_srgb_to_oklab(r: float, g: float, b: float) -> tuple[float, float, float]:
    """Linear sRGB -> OKLab."""
    l = 0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b
    m = 0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b
    s = 0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b

    l_ = math.copysign(abs(l) ** (1.0 / 3.0), l)
    m_ = math.copysign(abs(m) ** (1.0 / 3.0), m)
    s_ = math.copysign(abs(s) ** (1.0 / 3.0), s)

    L = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_ = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return L, a, b_


def _in_srgb_gamut(r: float, g: float, b: float, eps: float = 1e-4) -> bool:
    return (
        -eps <= r <= 1.0 + eps
        and -eps <= g <= 1.0 + eps
        and -eps <= b <= 1.0 + eps
    )


def _oklch_to_srgb(L: float, C: float, H_deg: float) -> tuple[float, float, float]:
    """OKLCh -> sRGB using CSS Color Level 4 Section 13.2 gamut mapping (JND = 0.02)."""
    if L >= 1.0:
        return 1.0, 1.0, 1.0
    if L <= 0.0:
        return 0.0, 0.0, 0.0
    rad = math.radians(H_deg)
    cos_h = math.cos(rad)
    sin_h = math.sin(rad)
    r, g, b = _oklab_to_linear_srgb(L, C * cos_h, C * sin_h)
    if _in_srgb_gamut(r, g, b, eps=0.0):
        return _linear_to_srgb(r), _linear_to_srgb(g), _linear_to_srgb(b)

    jnd = 0.02
    eps = 0.0001
    lo = 0.0
    hi = max(0.0, C)
    clipped = (_clamp01(r), _clamp01(g), _clamp01(b))
    while hi - lo > eps:
        mid = (lo + hi) * 0.5
        a_m = mid * cos_h
        b_m = mid * sin_h
        tr, tg, tb = _oklab_to_linear_srgb(L, a_m, b_m)
        if _in_srgb_gamut(tr, tg, tb, eps=0.0):
            lo = mid
            clipped = (tr, tg, tb)
            continue
        cr, cg, cb = _clamp01(tr), _clamp01(tg), _clamp01(tb)
        cL, cA, cB = _linear_srgb_to_oklab(cr, cg, cb)
        delta_e = math.sqrt((cL - L) ** 2 + (cA - a_m) ** 2 + (cB - b_m) ** 2)
        clipped = (cr, cg, cb)
        if delta_e < jnd:
            break
        hi = mid
    return (
        _linear_to_srgb(clipped[0]),
        _linear_to_srgb(clipped[1]),
        _linear_to_srgb(clipped[2]),
    )


def _oklab_to_srgb(L: float, a: float, b: float) -> tuple[float, float, float]:
    C = math.hypot(a, b)
    H = math.degrees(math.atan2(b, a)) % 360.0
    return _oklch_to_srgb(L, C, H)


def _parse_hue(raw: str) -> float | None:
    s = raw.strip().lower()
    if s == "none":
        return 0.0
    m = re.match(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))(deg|rad|grad|turn)?$", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2) or "deg"
    if unit == "deg":
        return val % 360.0
    if unit == "rad":
        return math.degrees(val) % 360.0
    if unit == "grad":
        return (val * 0.9) % 360.0
    if unit == "turn":
        return (val * 360.0) % 360.0
    return None


def _parse_num_or_pct(raw: str, pct_scale: float = 1.0) -> float | None:
    s = raw.strip().lower()
    if s == "none":
        return 0.0
    if s.endswith("%"):
        try:
            return float(s[:-1]) / 100.0 * pct_scale
        except ValueError:
            return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_alpha(raw: str) -> float | None:
    v = _parse_num_or_pct(raw, pct_scale=1.0)
    if v is None:
        return None
    return _clamp01(v)


def _hsl_to_srgb(h_deg: float, s: float, l: float) -> tuple[float, float, float]:
    h = (h_deg % 360.0) / 360.0
    s = _clamp01(s)
    l = _clamp01(l)
    if s == 0.0:
        return l, l, l

    def _hue(p: float, q: float, t: float) -> float:
        if t < 0.0:
            t += 1.0
        if t > 1.0:
            t -= 1.0
        if t < 1.0 / 6.0:
            return p + (q - p) * 6.0 * t
        if t < 1.0 / 2.0:
            return q
        if t < 2.0 / 3.0:
            return p + (q - p) * (2.0 / 3.0 - t) * 6.0
        return p

    q = l * (1.0 + s) if l < 0.5 else l + s - l * s
    p = 2.0 * l - q
    return _hue(p, q, h + 1.0 / 3.0), _hue(p, q, h), _hue(p, q, h - 1.0 / 3.0)


def _srgb_to_hsl(r: float, g: float, b: float) -> tuple[float, float, float]:
    mx = max(r, g, b)
    mn = min(r, g, b)
    l = (mx + mn) * 0.5
    if mx == mn:
        return 0.0, 0.0, l
    d = mx - mn
    s = d / (2.0 - mx - mn) if l > 0.5 else d / (mx + mn)
    if mx == r:
        h = (g - b) / d + (6.0 if g < b else 0.0)
    elif mx == g:
        h = (b - r) / d + 2.0
    else:
        h = (r - g) / d + 4.0
    return (h * 60.0) % 360.0, s, l


def _split_top_level(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts


def _split_space_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in text.strip():
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch.isspace() and depth == 0:
            if cur:
                tokens.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        tokens.append("".join(cur))
    return tokens


def _split_slash_alpha(inner: str) -> tuple[str, str | None]:
    depth = 0
    for idx, ch in enumerate(inner):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "/" and depth == 0:
            return inner[:idx].strip(), inner[idx + 1 :].strip()
    return inner.strip(), None


def parse_css_color(value: str, *, current_color: str | None = None) -> RGBA | None:
    """Parse a CSS color string into normalized (r, g, b, a) in [0, 1]."""
    s = value.strip()
    if not s:
        return None
    low = s.lower()

    if low == "currentcolor":
        if current_color and current_color.strip().lower() != "currentcolor":
            return parse_css_color(current_color)
        return None

    if low in _NAMED_COLORS:
        return parse_css_color(_NAMED_COLORS[low])

    m_hex = _HEX_COLOR_RE.match(s)
    if m_hex:
        h = m_hex.group(1)
        if len(h) == 3:
            r, g, b = (int(c * 2, 16) / 255.0 for c in h)
            return r, g, b, 1.0
        if len(h) == 4:
            r, g, b, a = (int(c * 2, 16) / 255.0 for c in h)
            return r, g, b, a
        if len(h) == 6:
            return int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0, 1.0
        if len(h) == 8:
            return (
                int(h[0:2], 16) / 255.0,
                int(h[2:4], 16) / 255.0,
                int(h[4:6], 16) / 255.0,
                int(h[6:8], 16) / 255.0,
            )
        return None

    if not s.endswith(")") or "(" not in s:
        return None
    paren = s.index("(")
    fn = s[:paren].strip().lower()
    inner = s[paren + 1 : -1].strip()

    if fn == "oklch":
        body, alpha_raw = _split_slash_alpha(inner)
        toks = _split_space_tokens(body)
        if len(toks) != 3:
            return None
        L = _parse_num_or_pct(toks[0], pct_scale=1.0)
        C = _parse_num_or_pct(toks[1], pct_scale=0.4)
        H = _parse_hue(toks[2])
        a = _parse_alpha(alpha_raw) if alpha_raw is not None else 1.0
        if L is None or C is None or H is None or a is None:
            return None
        r, g, b = _oklch_to_srgb(L, C, H)
        return r, g, b, a

    if fn == "oklab":
        body, alpha_raw = _split_slash_alpha(inner)
        toks = _split_space_tokens(body)
        if len(toks) != 3:
            return None
        L = _parse_num_or_pct(toks[0], pct_scale=1.0)
        aa = _parse_num_or_pct(toks[1], pct_scale=0.4)
        bb = _parse_num_or_pct(toks[2], pct_scale=0.4)
        a = _parse_alpha(alpha_raw) if alpha_raw is not None else 1.0
        if L is None or aa is None or bb is None or a is None:
            return None
        r, g, b = _oklab_to_srgb(L, aa, bb)
        return r, g, b, a

    if fn in ("rgb", "rgba"):
        if "," in inner:
            parts = [p.strip() for p in _split_top_level(inner, ",")]
            if len(parts) not in (3, 4):
                return None
            r = _parse_num_or_pct(parts[0], pct_scale=255.0)
            g = _parse_num_or_pct(parts[1], pct_scale=255.0)
            b = _parse_num_or_pct(parts[2], pct_scale=255.0)
            a = _parse_alpha(parts[3]) if len(parts) == 4 else 1.0
        else:
            body, alpha_raw = _split_slash_alpha(inner)
            toks = _split_space_tokens(body)
            if len(toks) != 3:
                return None
            r = _parse_num_or_pct(toks[0], pct_scale=255.0)
            g = _parse_num_or_pct(toks[1], pct_scale=255.0)
            b = _parse_num_or_pct(toks[2], pct_scale=255.0)
            a = _parse_alpha(alpha_raw) if alpha_raw is not None else 1.0
        if r is None or g is None or b is None or a is None:
            return None
        return _clamp01(r / 255.0), _clamp01(g / 255.0), _clamp01(b / 255.0), a

    if fn in ("hsl", "hsla"):
        if "," in inner:
            parts = [p.strip() for p in _split_top_level(inner, ",")]
            if len(parts) not in (3, 4):
                return None
            H = _parse_hue(parts[0])
            S = _parse_num_or_pct(parts[1], pct_scale=1.0)
            L = _parse_num_or_pct(parts[2], pct_scale=1.0)
            a = _parse_alpha(parts[3]) if len(parts) == 4 else 1.0
        else:
            body, alpha_raw = _split_slash_alpha(inner)
            toks = _split_space_tokens(body)
            if len(toks) != 3:
                return None
            H = _parse_hue(toks[0])
            S = _parse_num_or_pct(toks[1], pct_scale=1.0)
            L = _parse_num_or_pct(toks[2], pct_scale=1.0)
            a = _parse_alpha(alpha_raw) if alpha_raw is not None else 1.0
        if H is None or S is None or L is None or a is None:
            return None
        r, g, b = _hsl_to_srgb(H, S, L)
        return r, g, b, a

    if fn == "color-mix":
        return _eval_color_mix(inner, current_color=current_color)

    return None


def _parse_mix_arg(raw: str, current_color: str | None) -> tuple[RGBA | None, float | None]:
    toks = _split_space_tokens(raw.strip())
    if not toks:
        return None, None
    pct: float | None = None
    color_toks: list[str] = []
    for tok in toks:
        if pct is None and tok.endswith("%"):
            try:
                pct = float(tok[:-1]) / 100.0
                continue
            except ValueError:
                pass
        color_toks.append(tok)
    if not color_toks:
        return None, None
    return parse_css_color(" ".join(color_toks), current_color=current_color), pct


def _mix_hue_shorter(h1: float, h2: float, t: float) -> float:
    diff = ((h2 - h1 + 540.0) % 360.0) - 180.0
    return (h1 + diff * t) % 360.0


def _eval_color_mix(inner: str, *, current_color: str | None = None) -> RGBA | None:
    parts = [p.strip() for p in _split_top_level(inner, ",") if p.strip()]
    if len(parts) != 3:
        return None
    space_part = parts[0].lower()
    if not space_part.startswith("in "):
        return None
    space = space_part[3:].split()[0]

    c1, p1 = _parse_mix_arg(parts[1], current_color)
    c2, p2 = _parse_mix_arg(parts[2], current_color)
    if c1 is None or c2 is None:
        return None

    # CSS Color 5 percentage normalization.
    if p1 is None and p2 is None:
        p1, p2 = 0.5, 0.5
    elif p1 is None and p2 is not None:
        p1 = max(0.0, 1.0 - p2)
    elif p2 is None and p1 is not None:
        p2 = max(0.0, 1.0 - p1)
    assert p1 is not None and p2 is not None
    total = p1 + p2
    if total <= 0.0:
        return None
    alpha_mult = total if total < 1.0 else 1.0
    w1 = p1 / total
    w2 = p2 / total

    a1, a2 = c1[3], c2[3]
    a_interp = w1 * a1 + w2 * a2
    out_a = _clamp01(a_interp * alpha_mult)
    if a_interp <= 1e-9:
        return 0.0, 0.0, 0.0, 0.0

    # Premultiplied interpolation per CSS Color Level 4.
    if space in ("oklab", "lab"):
        L1, A1, B1 = _linear_srgb_to_oklab(_srgb_to_linear(c1[0]), _srgb_to_linear(c1[1]), _srgb_to_linear(c1[2]))
        L2, A2, B2 = _linear_srgb_to_oklab(_srgb_to_linear(c2[0]), _srgb_to_linear(c2[1]), _srgb_to_linear(c2[2]))
        L = (w1 * L1 * a1 + w2 * L2 * a2) / a_interp
        A = (w1 * A1 * a1 + w2 * A2 * a2) / a_interp
        B = (w1 * B1 * a1 + w2 * B2 * a2) / a_interp
        r, g, b = _oklab_to_srgb(L, A, B)
        return r, g, b, out_a

    if space in ("oklch", "lch"):
        L1, A1, B1 = _linear_srgb_to_oklab(_srgb_to_linear(c1[0]), _srgb_to_linear(c1[1]), _srgb_to_linear(c1[2]))
        L2, A2, B2 = _linear_srgb_to_oklab(_srgb_to_linear(c2[0]), _srgb_to_linear(c2[1]), _srgb_to_linear(c2[2]))
        C1, H1 = math.hypot(A1, B1), math.degrees(math.atan2(B1, A1)) % 360.0
        C2, H2 = math.hypot(A2, B2), math.degrees(math.atan2(B2, A2)) % 360.0
        L = (w1 * L1 * a1 + w2 * L2 * a2) / a_interp
        C = (w1 * C1 * a1 + w2 * C2 * a2) / a_interp
        if C1 < 1e-5:
            H = H2
        elif C2 < 1e-5:
            H = H1
        else:
            H = _mix_hue_shorter(H1, H2, w2)
        r, g, b = _oklch_to_srgb(L, C, H)
        return r, g, b, out_a

    if space == "hsl":
        h1, s1, l1 = _srgb_to_hsl(c1[0], c1[1], c1[2])
        h2, s2, l2 = _srgb_to_hsl(c2[0], c2[1], c2[2])
        h = _mix_hue_shorter(h1, h2, w2) if (s1 > 1e-5 and s2 > 1e-5) else (h2 if s1 <= 1e-5 else h1)
        s = (w1 * s1 * a1 + w2 * s2 * a2) / a_interp
        l = (w1 * l1 * a1 + w2 * l2 * a2) / a_interp
        r, g, b = _hsl_to_srgb(h, s, l)
        return r, g, b, out_a

    if space in ("srgb", "srgb-linear"):
        if space == "srgb-linear":
            r = (w1 * _srgb_to_linear(c1[0]) * a1 + w2 * _srgb_to_linear(c2[0]) * a2) / a_interp
            g = (w1 * _srgb_to_linear(c1[1]) * a1 + w2 * _srgb_to_linear(c2[1]) * a2) / a_interp
            b = (w1 * _srgb_to_linear(c1[2]) * a1 + w2 * _srgb_to_linear(c2[2]) * a2) / a_interp
            return _linear_to_srgb(r), _linear_to_srgb(g), _linear_to_srgb(b), out_a
        r = (w1 * c1[0] * a1 + w2 * c2[0] * a2) / a_interp
        g = (w1 * c1[1] * a1 + w2 * c2[1] * a2) / a_interp
        b = (w1 * c1[2] * a1 + w2 * c2[2] * a2) / a_interp
        return _clamp01(r), _clamp01(g), _clamp01(b), out_a

    return None


def rgba_to_hex(rgba: RGBA) -> str:
    r = int(round(_clamp01(rgba[0]) * 255.0))
    g = int(round(_clamp01(rgba[1]) * 255.0))
    b = int(round(_clamp01(rgba[2]) * 255.0))
    a = int(round(_clamp01(rgba[3]) * 255.0))
    if a == 255:
        return f"#{r:02x}{g:02x}{b:02x}"
    return f"#{r:02x}{g:02x}{b:02x}{a:02x}"


def is_transparent_color(value: str) -> bool:
    rgba = parse_css_color(value)
    return rgba is not None and rgba[3] <= 1e-4


def replace_color_functions(value: str, *, current_color: str | None = None) -> str:
    """Replace oklch(), oklab(), color-mix(), modern rgb()/hsl() inside a CSS value string."""
    if "(" not in value:
        if value.strip().lower() == "currentcolor" and current_color:
            return current_color
        return value

    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        m = _COLOR_FUNC_RE.search(value, i)
        if not m:
            out.append(value[i:])
            break
        start = m.start()
        out.append(value[i:start])
        depth = 1
        j = m.end()
        while j < n and depth > 0:
            if value[j] == "(":
                depth += 1
            elif value[j] == ")":
                depth -= 1
            j += 1
        if depth != 0:
            out.append(value[start:])
            break
        call_text = value[start:j]
        rgba = parse_css_color(call_text, current_color=current_color)
        if rgba is not None:
            out.append(rgba_to_hex(rgba))
        else:
            out.append(call_text)
        i = j
    return "".join(out)


def normalize_css_colors(
    styles: dict[str, str],
    *,
    current_color: str | None = None,
) -> dict[str, str]:
    """Normalize modern CSS color syntax in color-bearing properties to Slint hex."""
    resolved_current = current_color
    if "color" in styles:
        raw_c = styles["color"]
        if "(" in raw_c:
            c_norm = replace_color_functions(raw_c, current_color=current_color)
        else:
            c_norm = raw_c
        if c_norm.strip().lower() != "currentcolor":
            resolved_current = c_norm

    out: dict[str, str] = {}
    for prop, val in styles.items():
        if prop in _COLOR_PROPERTIES:
            replaced = replace_color_functions(val, current_color=resolved_current)
            if replaced.strip().lower() == "currentcolor" and resolved_current:
                replaced = resolved_current
            out[prop] = replaced
        else:
            out[prop] = val
    return out
