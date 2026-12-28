"""Native implementations of the bounded regex forms selected by the frontend."""

REGEX_HELPERS = """
fn regex_fixed_test(text: &str, mask: &str) -> bool {
    let text = text.as_bytes();
    let mask = mask.as_bytes();
    text.len() == mask.len() && text.iter().zip(mask).all(|(&value, &atom)| {
        if atom == 0 { value.is_ascii_digit() } else { value == atom }
    })
}

fn regex_replace_run(text: &str, replacement: &str, class: &str, negate: bool) -> String {
    let mut result = String::new();
    let mut inside = false;
    for c in text.chars() {
        let matched = class.contains(c) != negate;
        if matched {
            if !inside { result.push_str(replacement); }
        } else {
            result.push(c);
        }
        inside = matched;
    }
    result
}

fn regex_replace_edges(text: &str, replacement: &str, edge: &str) -> String {
    if text == edge { return replacement.to_owned(); }
    let has_start = text.starts_with(edge);
    let has_end = text.ends_with(edge);
    let start = if has_start { edge.len() } else { 0 };
    let end = if has_end { text.len() - edge.len() } else { text.len() };
    let mut result = String::new();
    if has_start { result.push_str(replacement); }
    result.push_str(&text[start..end]);
    if has_end { result.push_str(replacement); }
    result
}
"""
