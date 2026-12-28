"""The supported ECMAScript StringNumericLiteral conversion."""

NUMBER_PARSE_HELPER = r"""
fn js_number_from_string(input: &str) -> f64 {
    let trimmed = js_trim(input);
    let s = trimmed.as_str();
    match s {
        "" => return 0.0,
        "Infinity" | "+Infinity" => return f64::INFINITY,
        "-Infinity" => return f64::NEG_INFINITY,
        _ => {}
    }

    let prefix = s.as_bytes().get(..2);
    let radix_bits = match prefix {
        Some(b"0x" | b"0X") => 4,
        Some(b"0o" | b"0O") => 3,
        Some(b"0b" | b"0B") => 1,
        _ => 0,
    };
    if radix_bits != 0 {
        if s.len() == 2 { return f64::NAN; }
        // Accumulate the top 54 bits and a sticky bit for ties-to-even.
        // Continue validating the entire input even past f64's exponent range.
        let (mut top, mut bits, mut sticky) = (0_u64, 0_u32, false);
        for c in s[2..].chars() {
            let Some(digit) = c.to_digit(1 << radix_bits) else { return f64::NAN; };
            for shift in (0..radix_bits).rev() {
                let bit = (digit >> shift) & 1;
                if bits == 0 && bit == 0 { continue; }
                bits = (bits + 1).min(1025);
                if bits <= 54 {
                    top = (top << 1) | u64::from(bit);
                } else {
                    sticky |= bit != 0;
                }
            }
        }
        if bits <= 53 { return top as f64; }
        if bits > 1024 { return f64::INFINITY; }
        let mut exact = top >> 1;
        if top & 1 != 0 && (sticky || exact & 1 != 0) { exact += 1; }
        return (exact as f64) * 2_f64.powi(bits as i32 - 53);
    }

    // Rust parses decimal numbers correctly but also recognizes non-JS spellings.
    // The alphabet check removes the latter and leaves grammar checks to parse().
    if s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'+' | b'-' | b'.' | b'e' | b'E')) {
        s.parse::<f64>().unwrap_or(f64::NAN)
    } else {
        f64::NAN
    }
}
"""
