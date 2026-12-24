import re
from pathlib import Path
from bs4 import BeautifulSoup, Tag


def parse_declarations(block: str) -> dict[str, str]:
    styles = {}
    for item in block.split(";"):
        if ":" in item:
            prop, val = item.split(":", 1)
            styles[prop.strip().lower()] = val.strip()
    return styles


def parse_css(css_text: str) -> list[tuple[str, dict[str, str]]]:
    css_text = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    rules = []
    for match in re.finditer(r"([^{]+)\{([^}]*)\}", css_text):
        selectors = [s.strip() for s in match.group(1).split(",")]
        declarations = parse_declarations(match.group(2))
        for sel in selectors:
            if sel and not sel.startswith("@"):
                rules.append((sel, declarations))
    return rules


def load_all_styles(
    soup: BeautifulSoup,
    base_dir: Path | None,
    warnings: list[str] | None = None,
) -> list[tuple[str, dict[str, str]]]:
    rules = []
    for tag in soup.find_all(["link", "style"]):
        if tag.name == "link" and "stylesheet" in (tag.get("rel") or []):
            href = tag.get("href")
            if base_dir is not None and href and not href.startswith(("http://", "https://")):
                css_path = (base_dir / href).resolve()
                if css_path.exists():
                    rules.extend(parse_css(css_path.read_text(encoding="utf-8")))
                else:
                    msg = f"CSS file not found: {css_path}"
                    if warnings is not None:
                        warnings.append(msg)
                    else:
                        print(f"Warning: {msg}")
        elif tag.name == "style" and tag.string:
            rules.extend(parse_css(tag.string))
    return rules


def expand_shorthands(styles: dict[str, str]) -> dict[str, str]:
    """Expand CSS shorthands that don't map 1-to-1 to Slint properties."""
    expanded = dict(styles)

    if "background-color" in expanded:
        expanded.setdefault("background", expanded.pop("background-color"))

    if "border" in expanded:
        val = expanded.pop("border")
        if val == "none":
            expanded["border-width"] = "0px"
        else:
            parts = val.split()
            if len(parts) >= 3:
                expanded.setdefault("border-width", parts[0])
                expanded.setdefault("border-color", parts[2])

    if "padding" in expanded:
        parts = expanded["padding"].split()
        if len(parts) == 2:
            expanded.pop("padding")
            expanded.setdefault("padding-top", parts[0])
            expanded.setdefault("padding-bottom", parts[0])
            expanded.setdefault("padding-left", parts[1])
            expanded.setdefault("padding-right", parts[1])
        elif len(parts) == 4:
            expanded.pop("padding")
            expanded.setdefault("padding-top", parts[0])
            expanded.setdefault("padding-right", parts[1])
            expanded.setdefault("padding-bottom", parts[2])
            expanded.setdefault("padding-left", parts[3])

    if expanded.get("font-weight") == "bold":
        expanded["font-weight"] = "700"
    elif expanded.get("font-weight") == "normal":
        expanded["font-weight"] = "400"

    return expanded


def _match_compound(tag: Tag, part: str) -> int:
    """Match a single compound selector like 'div.card#main' and return specificity."""
    if not isinstance(tag, Tag) or not tag.name:
        return 0

    tokens = re.findall(r"([#.]?[a-zA-Z0-9_-]+|\*)", part)
    if not tokens:
        return 0

    score = 0
    for tok in tokens:
        if tok == "*":
            continue
        elif tok.startswith("#"):
            if tag.get("id") != tok[1:]:
                return 0
            score += 100
        elif tok.startswith("."):
            if tok[1:] not in (tag.get("class") or []):
                return 0
            score += 10
        else:
            if tag.name != tok:
                return 0
            score += 1
    return score


def _specificity(tag: Tag, selector: str) -> int:
    """Support simple, compound ('div.card'), and descendant ('.card h2') selectors."""
    # Ignore pseudo-classes/elements for MVP
    if ":" in selector:
        return 0

    parts = selector.replace(">", " ").split()
    if not parts:
        return 0

    total = _match_compound(tag, parts[-1])
    if total == 0:
        return 0

    current = tag.parent
    for part in reversed(parts[:-1]):
        matched_score = 0
        while isinstance(current, Tag):
            s = _match_compound(current, part)
            if s > 0:
                matched_score = s
                current = current.parent
                break
            current = current.parent
        if matched_score == 0:
            return 0
        total += matched_score

    return total


def compute_styles(tag: Tag, rules: list[tuple[str, dict[str, str]]]) -> dict[str, str]:
    matched = []
    for index, (selector, decls) in enumerate(rules):
        spec = _specificity(tag, selector)
        if spec > 0:
            matched.append((spec, index, decls))

    matched.sort(key=lambda x: (x[0], x[1]))

    final_styles = {}
    for _, _, decls in matched:
        final_styles.update(decls)

    if tag.get("style"):
        final_styles.update(parse_declarations(tag["style"]))

    return expand_shorthands(final_styles)
