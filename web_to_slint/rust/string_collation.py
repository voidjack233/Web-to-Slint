"""Emit the supported en-US collation for strings of ASCII digits."""

DECIMAL_COLLATION_HELPERS = """
fn is_decimal_collation_key(value: &str) -> bool {
    value.len() <= 128 && value.bytes().all(|digit| digit.is_ascii_digit())
}

fn decimal_collation(left: &str, right: &str, numeric: bool) -> std::cmp::Ordering {
    if !numeric || left.is_empty() || right.is_empty() {
        return left.cmp(right);
    }
    let left = left.trim_start_matches('0');
    let right = right.trim_start_matches('0');
    left.len().cmp(&right.len()).then_with(|| left.cmp(right))
}

fn js_decimal_locale_compare(
    left: &str, right: &str, numeric: bool,
) -> Result<std::cmp::Ordering, &'static str> {
    if !is_decimal_collation_key(left) || !is_decimal_collation_key(right) {
        return Err("localeCompare() supports ASCII decimal strings up to 128 digits");
    }
    Ok(decimal_collation(left, right, numeric))
}
"""
