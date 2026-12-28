"""Rust Date runtime helpers implementing ES262 UTC TimeClip and optional jiff local timezones."""

from __future__ import annotations


def emit_date_helpers(*, uses_jiff: bool, uses_cache_eq: bool) -> str:
    cache_eq_impl = (
        """
impl W2sCacheEq for JsDate {
    fn w2s_cache_eq(&self, other: &Self) -> bool {
        self.0 == other.0
    }
}
"""
        if uses_cache_eq
        else ""
    )

    jiff_helpers = (
        """
const JIFF_MIN_YEAR: i64 = -9999;
const JIFF_MAX_YEAR: i64 = 9999;

fn js_utc_ms_to_local(
    ms: i64,
    tz: &jiff::tz::TimeZone,
) -> Result<(jiff::civil::DateTime, jiff::tz::Offset), &'static str> {
    let ts = jiff::Timestamp::from_millisecond(ms)
        .map_err(|_| "local timezone operation outside jiff supported calendar range (-9999..=9999)")?;
    let offset = tz.to_offset(ts);
    let local_ms = ms.saturating_add((offset.seconds() as i64) * 1000);
    let (ly, _, _) = es_ymd_from_day(local_ms.div_euclid(ES262_MS_PER_DAY));
    if !(JIFF_MIN_YEAR..=JIFF_MAX_YEAR).contains(&ly) {
        return Err("local timezone operation outside jiff supported calendar range (-9999..=9999)");
    }
    let dt = tz.to_datetime(ts);
    Ok((dt, offset))
}

fn js_local_civil_to_utc_ms(
    y: f64,
    m: f64,
    dt: f64,
    h: f64,
    min: f64,
    s: f64,
    ms: f64,
    tz: &jiff::tz::TimeZone,
) -> Result<JsDate, &'static str> {
    let Some(day) = es_make_day(y, m, dt) else {
        return Ok(JsDate(None));
    };
    let Some(time) = es_make_time(h, min, s, ms) else {
        return Ok(JsDate(None));
    };
    let total_f = day * (ES262_MS_PER_DAY as f64) + time;
    if !total_f.is_finite() || total_f.abs() > ES262_MAX_TIME_MS + (ES262_MS_PER_DAY as f64) * 2.0 {
        return Ok(JsDate(None));
    }
    let total_i = total_f.trunc() as i64;
    let norm_day = total_i.div_euclid(ES262_MS_PER_DAY);
    let tod = total_i.rem_euclid(ES262_MS_PER_DAY);
    let (ny, nm, nd) = es_ymd_from_day(norm_day);
    if !(JIFF_MIN_YEAR..=JIFF_MAX_YEAR).contains(&ny) {
        return Err("local timezone operation outside jiff supported calendar range (-9999..=9999)");
    }
    let nh = (tod / 3_600_000) as i8;
    let nmin = ((tod / 60_000) % 60) as i8;
    let ns = ((tod / 1_000) % 60) as i8;
    let nms = (tod % 1_000) as i32;
    let civil = jiff::civil::DateTime::new(
        ny as i16,
        (nm + 1) as i8,
        nd as i8,
        nh,
        nmin,
        ns,
        nms * 1_000_000,
    )
    .map_err(|_| "local timezone operation outside jiff supported calendar range (-9999..=9999)")?;
    let ts = tz
        .to_ambiguous_timestamp(civil)
        .compatible()
        .map_err(|_| "local timezone operation outside jiff supported calendar range (-9999..=9999)")?;
    Ok(JsDate(js_time_clip(ts.as_millisecond() as f64)))
}

#[allow(dead_code)]
fn js_date_from_local_parts<E: super::env::Environment>(
    env: &E,
    y: f64,
    m: f64,
    dt: f64,
    h: f64,
    min: f64,
    s: f64,
    ms: f64,
) -> Result<JsDate, &'static str> {
    let tz = env.time_zone();
    js_local_civil_to_utc_ms(es_year_for_ctor(y), m, dt, h, min, s, ms, &tz)
}

#[allow(dead_code)]
fn js_date_parse_local<E: super::env::Environment>(env: &E, raw: &str) -> Result<JsDate, &'static str> {
    match es_parse_iso_parts(raw) {
        None => Ok(JsDate(None)),
        Some(IsoParsed::Utc(ms)) => Ok(JsDate(js_time_clip(ms as f64))),
        Some(IsoParsed::Local(y, m, d, h, min, s, ms)) => {
            let tz = env.time_zone();
            js_local_civil_to_utc_ms(
                y as f64,
                (m - 1) as f64,
                d as f64,
                h as f64,
                min as f64,
                s as f64,
                ms as f64,
                &tz,
            )
        }
    }
}

#[allow(dead_code)]
fn js_date_get_local_field<E: super::env::Environment>(
    env: &E,
    d: JsDate,
    field: u8,
) -> Result<f64, &'static str> {
    let Some(ms) = d.0 else {
        return Ok(f64::NAN);
    };
    let tz = env.time_zone();
    let (dt, offset) = js_utc_ms_to_local(ms, &tz)?;
    Ok(match field {
        0 => dt.year() as f64,
        1 => (dt.month() - 1) as f64,
        2 => dt.day() as f64,
        3 => dt.weekday().to_sunday_zero_offset() as f64,
        4 => dt.hour() as f64,
        5 => dt.minute() as f64,
        6 => dt.second() as f64,
        7 => dt.millisecond() as f64,
        8 => -(offset.seconds() as f64) / 60.0,
        _ => f64::NAN,
    })
}

#[allow(dead_code)]
fn js_date_to_date_string<E: super::env::Environment>(
    env: &E,
    d: JsDate,
) -> Result<String, &'static str> {
    let Some(ms) = d.0 else {
        return Ok(String::from("Invalid Date"));
    };
    let tz = env.time_zone();
    let (dt, _) = js_utc_ms_to_local(ms, &tz)?;
    let wday = ES_WEEKDAYS[dt.weekday().to_sunday_zero_offset() as usize];
    let mon = ES_MONTHS[(dt.month() - 1) as usize];
    let year = dt.year() as i64;
    let year_str = es_format_human_year(year);
    Ok(format!("{} {} {:02} {}", wday, mon, dt.day(), year_str))
}

#[allow(dead_code)]
fn js_date_set_local<E: super::env::Environment>(
    env: &E,
    d: JsDate,
    kind: u8,
    a0: f64,
    a1: Option<f64>,
    a2: Option<f64>,
    a3: Option<f64>,
) -> Result<JsDate, &'static str> {
    let tz = env.time_zone();
    let (mut y, mut m, mut dt, mut h, mut min, mut s, mut ms) = match d.0 {
        Some(ts_ms) => {
            let (local, _) = js_utc_ms_to_local(ts_ms, &tz)?;
            (
                local.year() as f64,
                (local.month() - 1) as f64,
                local.day() as f64,
                local.hour() as f64,
                local.minute() as f64,
                local.second() as f64,
                local.millisecond() as f64,
            )
        }
        None => {
            if kind == 0 {
                // ES262 setFullYear on Invalid Date starts from +0 (1970-01-01 00:00:00.000 local).
                (1970.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0)
            } else {
                return Ok(JsDate(None));
            }
        }
    };
    match kind {
        0 => {
            y = a0;
            if let Some(v) = a1 { m = v; }
            if let Some(v) = a2 { dt = v; }
        }
        1 => {
            m = a0;
            if let Some(v) = a1 { dt = v; }
        }
        2 => {
            dt = a0;
        }
        3 => {
            h = a0;
            if let Some(v) = a1 { min = v; }
            if let Some(v) = a2 { s = v; }
            if let Some(v) = a3 { ms = v; }
        }
        4 => {
            min = a0;
            if let Some(v) = a1 { s = v; }
            if let Some(v) = a2 { ms = v; }
        }
        5 => {
            s = a0;
            if let Some(v) = a1 { ms = v; }
        }
        6 => {
            ms = a0;
        }
        _ => return Ok(JsDate(None)),
    }
    js_local_civil_to_utc_ms(y, m, dt, h, min, s, ms, &tz)
}
"""
        if uses_jiff
        else ""
    )

    return f"""/// ECMAScript Date value stored as a TimeClip-validated UTC millisecond timestamp.
/// `None` represents Invalid Date (`NaN`).
#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) struct JsDate(pub(super) Option<i64>);
{cache_eq_impl}
const ES262_MAX_TIME_MS: f64 = 8_640_000_000_000_000.0;
const ES262_MS_PER_DAY: i64 = 86_400_000;
const ES_WEEKDAYS: [&str; 7] = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const ES_MONTHS: [&str; 12] = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
];

fn js_time_clip(ms: f64) -> Option<i64> {{
    if !ms.is_finite() || ms.abs() > ES262_MAX_TIME_MS {{
        return None;
    }}
    let t = ms.trunc();
    Some(if t == 0.0 {{ 0 }} else {{ t as i64 }})
}}

fn es_is_leap_year(y: i64) -> bool {{
    y.rem_euclid(4) == 0 && (y.rem_euclid(100) != 0 || y.rem_euclid(400) == 0)
}}

fn es_days_in_month(y: i64, m0: i32) -> i32 {{
    match m0 {{
        0 | 2 | 4 | 6 | 7 | 9 | 11 => 31,
        3 | 5 | 8 | 10 => 30,
        1 => if es_is_leap_year(y) {{ 29 }} else {{ 28 }},
        _ => 0,
    }}
}}

fn es_day_from_year(y: i64) -> i64 {{
    365 * (y - 1970)
        + (y - 1969).div_euclid(4)
        - (y - 1901).div_euclid(100)
        + (y - 1601).div_euclid(400)
}}

fn es_month_start_day(y: i64, m0: usize) -> i64 {{
    const NON_LEAP: [i64; 12] = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];
    const LEAP: [i64; 12] = [0, 31, 60, 91, 121, 152, 182, 213, 244, 274, 305, 335];
    if es_is_leap_year(y) {{ LEAP[m0] }} else {{ NON_LEAP[m0] }}
}}

fn es_ymd_from_day(day: i64) -> (i64, i32, i32) {{
    let mut y = 1970 + ((day as i128) * 400 / 146_097) as i64;
    while es_day_from_year(y) > day {{
        y -= 1;
    }}
    while es_day_from_year(y + 1) <= day {{
        y += 1;
    }}
    let mut doy = (day - es_day_from_year(y)) as i32;
    let mut m = 0_i32;
    while m < 12 {{
        let dim = es_days_in_month(y, m);
        if doy < dim {{
            return (y, m, doy + 1);
        }}
        doy -= dim;
        m += 1;
    }}
    (y, 11, 31)
}}

fn es_year_for_ctor(y: f64) -> f64 {{
    if !y.is_finite() {{
        return f64::NAN;
    }}
    let yi = y.trunc();
    if (0.0..=99.0).contains(&yi) {{
        1900.0 + yi
    }} else {{
        yi
    }}
}}

fn es_make_day(year: f64, month: f64, date: f64) -> Option<f64> {{
    if !year.is_finite() || !month.is_finite() || !date.is_finite() {{
        return None;
    }}
    let y = year.trunc();
    let m = month.trunc();
    let dt = date.trunc();
    let ym = y + (m / 12.0).floor();
    if !ym.is_finite() || ym.abs() > 1_000_000_000.0 {{
        return None;
    }}
    let mn = m.rem_euclid(12.0) as usize;
    let ym_i = ym as i64;
    let day = es_day_from_year(ym_i) + es_month_start_day(ym_i, mn);
    Some((day as f64) + dt - 1.0)
}}

fn es_make_time(h: f64, min: f64, s: f64, ms: f64) -> Option<f64> {{
    if !h.is_finite() || !min.is_finite() || !s.is_finite() || !ms.is_finite() {{
        return None;
    }}
    Some(h.trunc() * 3_600_000.0 + min.trunc() * 60_000.0 + s.trunc() * 1_000.0 + ms.trunc())
}}

fn es_make_utc_ms(y: f64, m: f64, dt: f64, h: f64, min: f64, s: f64, ms: f64) -> Option<i64> {{
    let day = es_make_day(y, m, dt)?;
    let time = es_make_time(h, min, s, ms)?;
    js_time_clip(day * (ES262_MS_PER_DAY as f64) + time)
}}

#[allow(dead_code)]
fn js_date_utc(y: f64, m: f64, dt: f64, h: f64, min: f64, s: f64, ms: f64) -> f64 {{
    match es_make_utc_ms(es_year_for_ctor(y), m, dt, h, min, s, ms) {{
        Some(v) => v as f64,
        None => f64::NAN,
    }}
}}

#[allow(dead_code)]
fn js_date_from_ms(ms: f64) -> JsDate {{
    JsDate(js_time_clip(ms))
}}

#[allow(dead_code)]
fn js_date_get_time(d: JsDate) -> f64 {{
    match d.0 {{
        Some(ms) => ms as f64,
        None => f64::NAN,
    }}
}}

#[allow(dead_code)]
fn js_date_get_utc_field(d: JsDate, field: u8) -> f64 {{
    let Some(ms) = d.0 else {{
        return f64::NAN;
    }};
    let day = ms.div_euclid(ES262_MS_PER_DAY);
    let tod = ms.rem_euclid(ES262_MS_PER_DAY);
    let (y, m, dt) = es_ymd_from_day(day);
    match field {{
        0 => y as f64,
        1 => m as f64,
        2 => dt as f64,
        3 => (day + 4).rem_euclid(7) as f64,
        4 => (tod / 3_600_000) as f64,
        5 => ((tod / 60_000) % 60) as f64,
        6 => ((tod / 1_000) % 60) as f64,
        7 => (tod % 1_000) as f64,
        _ => f64::NAN,
    }}
}}

#[allow(dead_code)]
fn js_date_set_utc(
    d: JsDate,
    kind: u8,
    a0: f64,
    a1: Option<f64>,
    a2: Option<f64>,
    a3: Option<f64>,
) -> JsDate {{
    let (mut y, mut m, mut dt, mut h, mut min, mut s, mut ms) = match d.0 {{
        Some(ts_ms) => {{
            let day = ts_ms.div_euclid(ES262_MS_PER_DAY);
            let tod = ts_ms.rem_euclid(ES262_MS_PER_DAY);
            let (yy, mm, dd) = es_ymd_from_day(day);
            (
                yy as f64,
                mm as f64,
                dd as f64,
                (tod / 3_600_000) as f64,
                ((tod / 60_000) % 60) as f64,
                ((tod / 1_000) % 60) as f64,
                (tod % 1_000) as f64,
            )
        }}
        None => {{
            if kind == 0 {{
                (1970.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0)
            }} else {{
                return JsDate(None);
            }}
        }}
    }};
    match kind {{
        0 => {{
            y = a0;
            if let Some(v) = a1 {{ m = v; }}
            if let Some(v) = a2 {{ dt = v; }}
        }}
        1 => {{
            m = a0;
            if let Some(v) = a1 {{ dt = v; }}
        }}
        2 => {{
            dt = a0;
        }}
        3 => {{
            h = a0;
            if let Some(v) = a1 {{ min = v; }}
            if let Some(v) = a2 {{ s = v; }}
            if let Some(v) = a3 {{ ms = v; }}
        }}
        4 => {{
            min = a0;
            if let Some(v) = a1 {{ s = v; }}
            if let Some(v) = a2 {{ ms = v; }}
        }}
        5 => {{
            s = a0;
            if let Some(v) = a1 {{ ms = v; }}
        }}
        6 => {{
            ms = a0;
        }}
        _ => return JsDate(None),
    }}
    JsDate(es_make_utc_ms(y, m, dt, h, min, s, ms))
}}

#[allow(dead_code)]
fn es_format_human_year(y: i64) -> String {{
    if y < 0 {{
        format!("-{{:04}}", -y)
    }} else {{
        format!("{{:04}}", y)
    }}
}}

#[allow(dead_code)]
fn js_date_to_iso_string(d: JsDate) -> Result<String, &'static str> {{
    let Some(ms) = d.0 else {{
        return Err("RangeError: Invalid time value");
    }};
    let day = ms.div_euclid(ES262_MS_PER_DAY);
    let tod = ms.rem_euclid(ES262_MS_PER_DAY);
    let (y, m, dt) = es_ymd_from_day(day);
    let h = tod / 3_600_000;
    let min = (tod / 60_000) % 60;
    let sec = (tod / 1_000) % 60;
    let msec = tod % 1_000;
    let year_str = if (0..=9999).contains(&y) {{
        format!("{{:04}}", y)
    }} else if y < 0 {{
        format!("-{{:06}}", -y)
    }} else {{
        format!("+{{:06}}", y)
    }};
    Ok(format!(
        "{{}}-{{:02}}-{{:02}}T{{:02}}:{{:02}}:{{:02}}.{{:03}}Z",
        year_str,
        m + 1,
        dt,
        h,
        min,
        sec,
        msec
    ))
}}

#[allow(dead_code)]
fn js_date_to_utc_string(d: JsDate) -> String {{
    let Some(ms) = d.0 else {{
        return String::from("Invalid Date");
    }};
    let day = ms.div_euclid(ES262_MS_PER_DAY);
    let tod = ms.rem_euclid(ES262_MS_PER_DAY);
    let (y, m, dt) = es_ymd_from_day(day);
    let wday = ES_WEEKDAYS[(day + 4).rem_euclid(7) as usize];
    let mon = ES_MONTHS[m as usize];
    let h = tod / 3_600_000;
    let min = (tod / 60_000) % 60;
    let sec = (tod / 1_000) % 60;
    format!(
        "{{}}, {{:02}} {{}} {{}} {{:02}}:{{:02}}:{{:02}} GMT",
        wday,
        dt,
        mon,
        es_format_human_year(y),
        h,
        min,
        sec
    )
}}

#[allow(dead_code)]
enum IsoParsed {{
    Utc(i64),
    Local(i64, i32, i32, i32, i32, i32, i32),
}}

fn es_parse_digits(bytes: &[u8]) -> Option<i64> {{
    if bytes.is_empty() {{
        return None;
    }}
    let mut acc: i64 = 0;
    for &b in bytes {{
        if !b.is_ascii_digit() {{
            return None;
        }}
        acc = acc.checked_mul(10)?.checked_add((b - b'0') as i64)?;
    }}
    Some(acc)
}}

fn es_parse_iso_parts(raw: &str) -> Option<IsoParsed> {{
    let b = raw.as_bytes();
    if b.len() < 4 {{
        return None;
    }}
    let (year, mut i) = if b[0] == b'+' || b[0] == b'-' {{
        if b.len() < 7 {{
            return None;
        }}
        let mag = es_parse_digits(&b[1..7])?;
        if b[0] == b'-' && mag == 0 {{
            // ES262 rejects -000000 as an ISO expanded year.
            return None;
        }}
        (if b[0] == b'-' {{ -mag }} else {{ mag }}, 7)
    }} else {{
        (es_parse_digits(&b[0..4])?, 4)
    }};
    let mut month: i32 = 1;
    let mut day: i32 = 1;
    if i < b.len() && b[i] == b'-' {{
        if i + 3 > b.len() {{
            return None;
        }}
        month = es_parse_digits(&b[i + 1..i + 3])? as i32;
        if !(1..=12).contains(&month) {{
            return None;
        }}
        i += 3;
        if i < b.len() && b[i] == b'-' {{
            if i + 3 > b.len() {{
                return None;
            }}
            day = es_parse_digits(&b[i + 1..i + 3])? as i32;
            if !(1..=es_days_in_month(year, month - 1)).contains(&day) {{
                return None;
            }}
            i += 3;
        }}
    }}
    if i == b.len() {{
        // ES262: date-only ISO forms are always UTC.
        let ms = es_make_utc_ms(year as f64, (month - 1) as f64, day as f64, 0.0, 0.0, 0.0, 0.0)?;
        return Some(IsoParsed::Utc(ms));
    }}
    if b[i] != b'T' {{
        return None;
    }}
    i += 1;
    if i + 5 > b.len() || b[i + 2] != b':' {{
        return None;
    }}
    let hour = es_parse_digits(&b[i..i + 2])? as i32;
    let minute = es_parse_digits(&b[i + 3..i + 5])? as i32;
    i += 5;
    let mut second: i32 = 0;
    let mut millis: i32 = 0;
    if i < b.len() && b[i] == b':' {{
        if i + 3 > b.len() {{
            return None;
        }}
        second = es_parse_digits(&b[i + 1..i + 3])? as i32;
        i += 3;
        if i < b.len() && b[i] == b'.' {{
            i += 1;
            let start = i;
            while i < b.len() && b[i].is_ascii_digit() {{
                i += 1;
            }}
            if i == start {{
                return None;
            }}
            let frac = &b[start..i];
            let d0 = (frac[0] - b'0') as i32;
            let d1 = if frac.len() > 1 {{ (frac[1] - b'0') as i32 }} else {{ 0 }};
            let d2 = if frac.len() > 2 {{ (frac[2] - b'0') as i32 }} else {{ 0 }};
            millis = d0 * 100 + d1 * 10 + d2;
        }}
    }}
    if hour == 24 {{
        if minute != 0 || second != 0 || millis != 0 {{
            return None;
        }}
    }} else if !(0..=23).contains(&hour) || !(0..=59).contains(&minute) || !(0..=59).contains(&second) {{
        return None;
    }}
    if i == b.len() {{
        return Some(IsoParsed::Local(year, month, day, hour, minute, second, millis));
    }}
    let offset_ms: i64 = if (b[i] == b'Z' || b[i] == b'z') && i + 1 == b.len() {{
        0
    }} else if (b[i] == b'+' || b[i] == b'-') && i + 6 == b.len() && b[i + 3] == b':' {{
        let sign: i64 = if b[i] == b'+' {{ 1 }} else {{ -1 }};
        let oh = es_parse_digits(&b[i + 1..i + 3])?;
        let om = es_parse_digits(&b[i + 4..i + 6])?;
        if oh > 23 || om > 59 {{
            return None;
        }}
        sign * (oh * 3_600_000 + om * 60_000)
    }} else {{
        return None;
    }};
    let day_f = es_make_day(year as f64, (month - 1) as f64, day as f64)?;
    let time_f = es_make_time(hour as f64, minute as f64, second as f64, millis as f64)?;
    let adjusted = day_f * (ES262_MS_PER_DAY as f64) + time_f - (offset_ms as f64);
    Some(IsoParsed::Utc(js_time_clip(adjusted)?))
}}

#[allow(dead_code)]
fn js_date_parse_utc(raw: &str) -> JsDate {{
    match es_parse_iso_parts(raw) {{
        Some(IsoParsed::Utc(ms)) => JsDate(js_time_clip(ms as f64)),
        _ => JsDate(None),
    }}
}}
{jiff_helpers}"""


DATE_LOCALE_MONTH_DAY_HELPER = """
fn js_date_month_day_en_us(date: JsDate, long_month: bool) -> String {
    let Some(ms) = date.0 else { return String::from("Invalid Date"); };
    let (_, month, day) = es_ymd_from_day(ms.div_euclid(ES262_MS_PER_DAY));
    const LONG_MONTHS: [&str; 12] = [
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ];
    let name = if long_month { LONG_MONTHS[month as usize] } else { ES_MONTHS[month as usize] };
    format!("{} {}", name, day)
}
"""
