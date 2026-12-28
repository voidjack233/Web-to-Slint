"""Compile bounded ASCII regular-expression forms to native string operations."""

import re


def fixed_mask(pattern: str) -> str | None:
    """Recognize anchored literals and bounded repetitions of ASCII digit tests."""
    if not (pattern.startswith("^") and pattern.endswith("$")):
        return None
    remaining = pattern[1:-1]
    mask = []
    while remaining:
        match = re.match(r"(\\d|[A-Za-z0-9 _:,/-])(?:\{([1-9][0-9]?)\})?", remaining)
        if match is None:
            return None
        count = int(match[2] or "1")
        if len(mask) + count > 256:
            return None
        mask.extend(["\0" if match[1] == r"\d" else match[1]] * count)
        remaining = remaining[match.end():]
    return "".join(mask)


def ascii_run(pattern: str) -> tuple[str, bool] | None:
    match = re.fullmatch(r"\[(\^?)([A-Za-z0-9 _,-]+)\]\+", pattern)
    if match is None:
        return None
    negate, chars = match.groups()
    result = set()
    i = 0
    while i < len(chars):
        if i + 2 < len(chars) and chars[i + 1] == "-":
            low, high = ord(chars[i]), ord(chars[i + 2])
            if low > high:
                return None
            result.update(chr(c) for c in range(low, high + 1))
            i += 3
        elif chars[i] == "-" and i not in (0, len(chars) - 1):
            return None
        else:
            result.add(chars[i])
            i += 1
    return "".join(sorted(result)), bool(negate)


def edge_pair(pattern: str) -> str | None:
    match = re.fullmatch(r"\^([A-Za-z0-9 _,-])\|\1\$", pattern)
    return match[1] if match else None
