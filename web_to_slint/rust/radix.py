"""Rust runtime helpers for JS Number.prototype.toString(radix) and UTF-16 string ops."""

from __future__ import annotations


def emit_radix_helper() -> str:
    return """#[allow(dead_code)]
fn js_number_to_radix(value: f64, radix_f: f64) -> Result<String, &'static str> {
    if !radix_f.is_finite() {
        return Err("RangeError: toString() radix must be between 2 and 36");
    }
    let radix_i = radix_f.trunc() as i32;
    if !(2..=36).contains(&radix_i) {
        return Err("RangeError: toString() radix must be between 2 and 36");
    }
    if value.is_nan() {
        return Ok(String::from("NaN"));
    }
    if value == f64::INFINITY {
        return Ok(String::from("Infinity"));
    }
    if value == f64::NEG_INFINITY {
        return Ok(String::from("-Infinity"));
    }
    if value == 0.0 {
        return Ok(String::from("0"));
    }
    if radix_i == 10 {
        return Ok(js_float_to_string(value));
    }
    const DIGITS: &[u8; 36] = b"0123456789abcdefghijklmnopqrstuvwxyz";
    let radix = radix_i as u32;
    let radix_d = radix as f64;
    let negative = value < 0.0;
    let abs_val = value.abs();
    let mut integer = abs_val.floor();
    let mut fraction = abs_val - integer;
    let bits = abs_val.to_bits();
    let ulp = if bits == f64::MAX.to_bits() {
        abs_val - f64::from_bits(bits - 1)
    } else {
        f64::from_bits(bits + 1) - abs_val
    };
    let initial_delta = f64::from_bits(1).max(0.5 * ulp);
    let mut delta = initial_delta;

    let mut frac_digits: Vec<u8> = Vec::new();
    let mut carry = false;
    if fraction >= delta {
        loop {
            fraction *= radix_d;
            delta *= radix_d;
            let digit = fraction as u32;
            fraction -= digit as f64;
            if fraction > 0.5 || (fraction == 0.5 && (digit & 1) != 0) {
                if fraction + delta > 1.0 {
                    let d = digit + 1;
                    if d < radix {
                        frac_digits.push(DIGITS[d as usize]);
                    } else {
                        let mut c = true;
                        while let Some(prev) = frac_digits.pop() {
                            let pv = DIGITS.iter().position(|&b| b == prev).unwrap() as u32 + 1;
                            if pv < radix {
                                frac_digits.push(DIGITS[pv as usize]);
                                c = false;
                                break;
                            }
                        }
                        if c {
                            carry = true;
                        }
                    }
                    break;
                }
            }
            frac_digits.push(DIGITS[digit as usize]);
            if fraction < delta {
                break;
            }
        }
    }
    if carry {
        integer += 1.0;
    }

    let mut int_digits: Vec<u8> = Vec::new();
    if integer == 0.0 {
        int_digits.push(b'0');
    } else if integer <= 9_007_199_254_740_992.0 {
        let mut n = integer as u64;
        while n > 0 {
            int_digits.push(DIGITS[(n % (radix as u64)) as usize]);
            n /= radix as u64;
        }
    } else {
        // V8-style integer scaling loop for large floats (> 2^53), avoiding powi overflow up to f64::MAX.
        let mut v = integer;
        let mut d = initial_delta;
        let mut zeros: usize = 0;
        while d >= radix_d {
            v /= radix_d;
            d /= radix_d;
            zeros += 1;
        }
        v = v.floor();
        for _ in 0..zeros {
            int_digits.push(b'0');
        }
        while v >= 1.0 {
            let rem = (v % radix_d) as u32;
            int_digits.push(DIGITS[rem as usize]);
            v = (v - (rem as f64)) / radix_d;
        }
    }
    int_digits.reverse();

    let mut out = String::with_capacity(
        (if negative { 1 } else { 0 }) + int_digits.len() + if frac_digits.is_empty() { 0 } else { 1 + frac_digits.len() },
    );
    if negative {
        out.push('-');
    }
    for b in int_digits {
        out.push(b as char);
    }
    if !frac_digits.is_empty() {
        out.push('.');
        for b in frac_digits {
            out.push(b as char);
        }
    }
    Ok(out)
}"""


def emit_str_split_helper() -> str:
    return """fn js_str_split(value: &str, separator: &str) -> Result<Vec<String>, &'static str> {
    if !separator.is_empty() {
        return Ok(value.split(separator).map(String::from).collect());
    }
    if value.chars().any(|c| c.len_utf16() != 1) {
        return Err("empty separator would produce unrepresentable UTF-16 surrogates");
    }
    Ok(value.chars().map(|c| c.to_string()).collect())
}"""


def emit_str_slice_helper() -> str:
    return """#[allow(dead_code)]
fn js_str_slice(s: &str, start_f: f64, end_opt: Option<f64>) -> Result<String, &'static str> {
    let units: Vec<u16> = s.encode_utf16().collect();
    let len = units.len() as i64;
    let norm = |v: f64| -> usize {
        if v.is_nan() {
            0
        } else if v == f64::NEG_INFINITY {
            0
        } else if v == f64::INFINITY {
            len as usize
        } else {
            let i = v.trunc() as i64;
            if i < 0 {
                (len + i).max(0) as usize
            } else {
                i.min(len) as usize
            }
        }
    };
    let start = norm(start_f);
    let end = match end_opt {
        Some(e) => norm(e),
        None => units.len(),
    };
    if start >= end {
        return Ok(String::new());
    }
    String::from_utf16(&units[start..end])
        .map_err(|_| "String.slice() split a UTF-16 surrogate pair")
}"""


def emit_str_pad_helpers() -> str:
    return """#[allow(dead_code)]
fn js_str_pad(s: &str, target_len_f: f64, pad_str: &str, pad_start: bool) -> Result<String, &'static str> {
    let s_units = s.encode_utf16().count();
    let target_len = if !target_len_f.is_finite() {
        if target_len_f.is_sign_positive() && target_len_f.is_infinite() {
            return Err("RangeError: invalid string pad length");
        }
        0usize
    } else if target_len_f <= 0.0 {
        0usize
    } else if target_len_f > 1_048_576.0 {
        return Err("RangeError: string pad length exceeds supported limit");
    } else {
        target_len_f.trunc() as usize
    };
    if target_len <= s_units || pad_str.is_empty() {
        return Ok(s.to_string());
    }
    let fill_len = target_len - s_units;
    let pad_units: Vec<u16> = pad_str.encode_utf16().collect();
    let mut fill_units: Vec<u16> = Vec::with_capacity(fill_len);
    while fill_units.len() < fill_len {
        let rem = fill_len - fill_units.len();
        let take = rem.min(pad_units.len());
        fill_units.extend_from_slice(&pad_units[..take]);
    }
    let fill = String::from_utf16(&fill_units)
        .map_err(|_| "String pad split a UTF-16 surrogate pair")?;
    if pad_start {
        Ok(fill + s)
    } else {
        Ok(format!("{}{}", s, fill))
    }
}"""
