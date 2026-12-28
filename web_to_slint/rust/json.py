"""Rust JSON.stringify / JSON.parse helper emission preserving JS undefined/null/omitted semantics."""

from __future__ import annotations

from ..ir import IRType


def _escape_rust_str(s: str) -> str:
    escapes = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\0": "\\0"}
    return '"' + "".join(
        escapes.get(ch, f"\\u{{{ord(ch):x}}}" if ord(ch) < 32 or ch in "\x7f\x85\u2028\u2029" else ch)
        for ch in s
    ) + '"'


def _json_decode_expr(
    t: IRType,
    val_expr: str,
    domain: dict[str, str],
) -> str:
    """Return a Rust expression decoding `&serde_json::Value` to `Result<RustType, &'static str>`."""
    match t.kind:
        case "bool":
            return f"js_json_decode_bool({val_expr})"
        case "int":
            return f"js_json_decode_i32({val_expr})"
        case "float":
            return f"js_json_decode_f64({val_expr})"
        case "string":
            return f"js_json_decode_string({val_expr})"
        case "list" if t.element_type is not None:
            elem = _json_decode_expr(t.element_type, "_el", domain)
            return f"js_json_decode_vec({val_expr}, |_el| {elem})"
        case "nullable" if t.element_type is not None:
            inner = _json_decode_expr(t.element_type, "_v", domain)
            if t.absence == {"null", "undefined"}:
                return (
                    f"(if ({val_expr}).is_null() {{ Ok(Nullable::Null) }} "
                    f"else {{ let _v = {val_expr}; ({inner}).map(Nullable::Value) }})"
                )
            if t.absence == {"null"}:
                return (
                    f"(if ({val_expr}).is_null() {{ Ok(None) }} "
                    f"else {{ let _v = {val_expr}; ({inner}).map(Some) }})"
                )
            return (
                f"(if ({val_expr}).is_null() {{ Err(\"JSON null is not assignable to undefined-only type\") }} "
                f"else {{ let _v = {val_expr}; ({inner}).map(Some) }})"
            )
        case "struct" if t.struct_name in domain:
            return f"js_json_decode_{domain[t.struct_name].lower()}({val_expr})"
    raise ValueError(f"unsupported JSON.parse type '{t}'")


def emit_json_helpers(
    stringify_structs: list[str],
    parse_structs: list[str],
    domain: dict[str, str],
    fields: dict[str, dict[str, tuple[str, IRType]]],
    *,
    uses_nullable_enum: bool = False,
    uses_date: bool = False,
) -> str:
    """Emit capability-gated serde / serde_json serializers and strict typed decoders."""
    parts: list[str] = ["""trait JsJsonSerialize {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error>;
}

struct JsJsonWrap<'a, T: JsJsonSerialize + ?Sized>(&'a T);

impl<T: JsJsonSerialize + ?Sized> serde::Serialize for JsJsonWrap<'_, T> {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        self.0.js_serialize(serializer)
    }
}

impl JsJsonSerialize for bool {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_bool(*self)
    }
}

impl JsJsonSerialize for i32 {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_i32(*self)
    }
}

impl JsJsonSerialize for f64 {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        if !self.is_finite() {
            serializer.serialize_none()
        } else if *self == 0.0 {
            serializer.serialize_i64(0)
        } else if self.fract() == 0.0 && self.abs() <= 9_007_199_254_740_991.0 {
            serializer.serialize_i64(*self as i64)
        } else {
            serializer.serialize_f64(*self)
        }
    }
}

impl JsJsonSerialize for String {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

impl<T: JsJsonSerialize> JsJsonSerialize for Vec<T> {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        use serde::ser::SerializeSeq;
        let mut seq = serializer.serialize_seq(Some(self.len()))?;
        for item in self {
            seq.serialize_element(&JsJsonWrap(item))?;
        }
        seq.end()
    }
}

impl<T: JsJsonSerialize> JsJsonSerialize for Option<T> {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Some(v) => v.js_serialize(serializer),
            None => serializer.serialize_none(),
        }
    }
}"""]

    if uses_nullable_enum:
        parts.append("""impl<T: JsJsonSerialize> JsJsonSerialize for Nullable<T> {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Nullable::Value(v) => v.js_serialize(serializer),
            Nullable::Null | Nullable::Undefined => serializer.serialize_none(),
        }
    }
}""")

    if uses_date:
        parts.append("""impl JsJsonSerialize for JsDate {
    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match js_date_to_iso_string(*self) {
            Ok(iso) => serializer.serialize_str(&iso),
            Err(_) => serializer.serialize_none(),
        }
    }
}""")

    parts.append("""#[allow(dead_code)]
fn js_json_stringify<T: JsJsonSerialize>(value: &T) -> Result<String, &'static str> {
    serde_json::to_string(&JsJsonWrap(value)).map_err(|_| "JSON.stringify failed")
}

#[allow(dead_code)]
fn js_json_parse_value(raw: &str) -> Result<serde_json::Value, &'static str> {
    serde_json::from_str::<serde_json::Value>(raw).map_err(|_| "SyntaxError: invalid JSON")
}

#[allow(dead_code)]
fn js_json_decode_bool(val: &serde_json::Value) -> Result<bool, &'static str> {
    val.as_bool().ok_or("JSON type mismatch: expected boolean")
}

#[allow(dead_code)]
fn js_json_decode_i32(val: &serde_json::Value) -> Result<i32, &'static str> {
    if let Some(i) = val.as_i64() {
        return i32::try_from(i).map_err(|_| "JSON integer out of i32 range");
    }
    if let Some(u) = val.as_u64() {
        return i32::try_from(u).map_err(|_| "JSON integer out of i32 range");
    }
    if let Some(f) = val.as_f64() {
        if f.is_finite() && f.fract() == 0.0 && f >= (i32::MIN as f64) && f <= (i32::MAX as f64) {
            return Ok(f as i32);
        }
    }
    Err("JSON type mismatch: expected integer")
}

#[allow(dead_code)]
fn js_json_decode_f64(val: &serde_json::Value) -> Result<f64, &'static str> {
    let f = val.as_f64().ok_or("JSON type mismatch: expected number")?;
    if !f.is_finite() {
        return Err("JSON number is not finite");
    }
    Ok(f)
}

#[allow(dead_code)]
fn js_json_decode_string(val: &serde_json::Value) -> Result<String, &'static str> {
    val.as_str()
        .map(String::from)
        .ok_or("JSON type mismatch: expected string")
}

#[allow(dead_code)]
fn js_json_decode_vec<T, F>(val: &serde_json::Value, mut f: F) -> Result<Vec<T>, &'static str>
where
    F: FnMut(&serde_json::Value) -> Result<T, &'static str>,
{
    let arr = val.as_array().ok_or("JSON type mismatch: expected array")?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        out.push(f(item)?);
    }
    Ok(out)
}""")

    for sname in stringify_structs:
        rname = domain[sname]
        lines = [
            f"impl JsJsonSerialize for {rname} {{",
            "    fn js_serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {",
            "        use serde::ser::SerializeMap;",
            "        let mut map = serializer.serialize_map(None)?;",
        ]
        for raw_key, (rust_field, ft) in fields[sname].items():
            key_lit = _escape_rust_str(raw_key)
            val_ref = f"self.{rust_field}"
            if ft.kind == "undefined":
                continue
            if ft.kind == "null":
                lines.append(f"        map.serialize_entry({key_lit}, &Option::<()>::None)?;")
                continue
            if ft.kind == "nullable" and ft.element_type is not None:
                if ft.absence == {"null", "undefined"}:
                    lines.append(f"        match &{val_ref} {{")
                    lines.append("            Nullable::Undefined => {}")
                    lines.append(f"            Nullable::Null => map.serialize_entry({key_lit}, &Option::<()>::None)?,")
                    lines.append(f"            Nullable::Value(_v) => map.serialize_entry({key_lit}, &JsJsonWrap(_v))?,")
                    lines.append("        }")
                elif ft.absence == {"undefined"}:
                    lines.append(f"        if let Some(_v) = &{val_ref} {{")
                    lines.append(f"            map.serialize_entry({key_lit}, &JsJsonWrap(_v))?;")
                    lines.append("        }")
                else:
                    lines.append(f"        match &{val_ref} {{")
                    lines.append(f"            None => map.serialize_entry({key_lit}, &Option::<()>::None)?,")
                    lines.append(f"            Some(_v) => map.serialize_entry({key_lit}, &JsJsonWrap(_v))?,")
                    lines.append("        }")
            else:
                lines.append(f"        map.serialize_entry({key_lit}, &JsJsonWrap(&{val_ref}))?;")
        lines.extend([
            "        map.end()",
            "    }",
            "}",
        ])
        parts.append("\n".join(lines))

    for sname in parse_structs:
        rname = domain[sname]
        lines = [
            f"fn js_json_decode_{rname.lower()}(val: &serde_json::Value) -> Result<{rname}, &'static str> {{",
            "    let obj = val.as_object().ok_or(\"JSON type mismatch: expected object\")?;",
        ]
        struct_inits = []
        for raw_key, (rust_field, ft) in fields[sname].items():
            key_lit = _escape_rust_str(raw_key)
            if ft.kind == "nullable" and ft.element_type is not None:
                inner_dec = _json_decode_expr(ft.element_type, "_fv", domain)
                if ft.absence == {"null", "undefined"}:
                    lines.append(f"    let {rust_field} = match obj.get({key_lit}) {{")
                    lines.append("        None => Nullable::Undefined,")
                    lines.append("        Some(_fv) if _fv.is_null() => Nullable::Null,")
                    lines.append(f"        Some(_fv) => Nullable::Value({inner_dec}?),")
                    lines.append("    };")
                elif ft.absence == {"undefined"}:
                    lines.append(f"    let {rust_field} = match obj.get({key_lit}) {{")
                    lines.append("        None => None,")
                    lines.append("        Some(_fv) if _fv.is_null() => return Err(\"JSON null is not assignable to optional undefined-only field\"),")
                    lines.append(f"        Some(_fv) => Some({inner_dec}?),")
                    lines.append("    };")
                else:
                    lines.append(f"    let {rust_field} = match obj.get({key_lit}) {{")
                    lines.append("        None => return Err(\"JSON missing required nullable field\"),")
                    lines.append("        Some(_fv) if _fv.is_null() => None,")
                    lines.append(f"        Some(_fv) => Some({inner_dec}?),")
                    lines.append("    };")
            else:
                dec = _json_decode_expr(ft, "_fv", domain)
                lines.append(f"    let _fv = obj.get({key_lit}).ok_or(\"JSON missing required field\")?;")
                lines.append(f"    let {rust_field} = {dec}?;")
            struct_inits.append(f"        {rust_field},")
            if ft.optional_property:
                struct_inits.append(f"        own_{rust_field}: obj.contains_key({key_lit}),")
        lines.append(f"    Ok({rname} {{")
        lines.extend(struct_inits)
        lines.append("    })")
        lines.append("}")
        parts.append("\n".join(lines))

    return "\n\n".join(parts)


def json_parse_call(t: IRType, raw_expr: str, domain: dict[str, str]) -> str:
    dec = _json_decode_expr(t, "&_val", domain)
    return f"js_json_parse_value({raw_expr}).and_then(|_val| {dec})"


JSON_INSPECTION_HELPERS = """
type JsonValue = Option<serde_json::Value>;

fn js_json_property(value: JsonValue, key: String, maybe_inherited: bool) -> Result<JsonValue, &'static str> {
    use serde_json::Value;
    match value {
        Some(Value::Object(mut object)) => Ok(object.remove(&key)),
        Some(Value::Array(array)) if key == "length" => Ok(Some(Value::from(array.len() as u64))),
        Some(Value::Array(_) | Value::String(_) | Value::Number(_)) if maybe_inherited =>
            Err("unsupported access to a potentially inherited JavaScript built-in"),
        Some(Value::Array(array)) => Ok(js_json_array_index(&key).and_then(|i| array.into_iter().nth(i))),
        Some(Value::String(text)) if key == "length" => Ok(Some(Value::from(text.encode_utf16().count() as u64))),
        Some(Value::String(_)) if js_json_array_index(&key).is_some() =>
            Err("JSON string index may require a UTF-16 surrogate"),
        Some(Value::Null) | None => Err("JSON cannot read a property of null or undefined"),
        _ => Ok(None),
    }
}

fn js_json_array_index(key: &str) -> Option<usize> {
    let index = key.parse::<usize>().ok()?;
    (index.to_string() == key).then_some(index)
}

fn js_json_has_property(key: String, value: JsonValue) -> Result<bool, &'static str> {
    use serde_json::Value;
    match value {
        Some(Value::Object(object)) => Ok(object.contains_key(&key)),
        Some(Value::Array(array)) => Ok(key == "length" || js_json_array_index(&key).is_some_and(|i| i < array.len())),
        _ => Err("JSON property check requires an object"),
    }
}

fn js_json_has_own(value: JsonValue, key: String) -> Result<bool, &'static str> {
    use serde_json::Value;
    match value {
        Some(Value::String(text)) => Ok(key == "length"
            || js_json_array_index(&key).is_some_and(|i| i < text.encode_utf16().count())),
        Some(Value::Number(_) | Value::Bool(_)) => Ok(false),
        _ => js_json_has_property(key, value),
    }
}

fn js_json_is_array(value: JsonValue) -> bool {
    matches!(value, Some(serde_json::Value::Array(_)))
}

fn js_json_is_absent(value: JsonValue, null: bool, strict: bool) -> bool {
    match value {
        None => !strict || !null,
        Some(serde_json::Value::Null) => !strict || null,
        _ => false,
    }
}

fn js_json_typeof(value: JsonValue) -> String {
    use serde_json::Value;
    String::from(match value {
        None => "undefined",
        Some(Value::Bool(_)) => "boolean",
        Some(Value::Number(_)) => "number",
        Some(Value::String(_)) => "string",
        _ => "object",
    })
}

fn js_json_truthy(value: JsonValue) -> bool {
    use serde_json::Value;
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(value)) => value,
        Some(Value::Number(value)) => value.as_f64().is_some_and(|n| n != 0.0),
        Some(Value::String(value)) => !value.is_empty(),
        _ => true,
    }
}

fn js_json_as_array(value: JsonValue) -> Result<Vec<JsonValue>, &'static str> {
    match value {
        Some(serde_json::Value::Array(values)) => Ok(values.into_iter().map(Some).collect()),
        _ => Err("JSON type mismatch: expected array"),
    }
}

fn js_json_as_string(value: JsonValue) -> Result<String, &'static str> {
    match value {
        Some(serde_json::Value::String(text)) => Ok(text),
        _ => Err("JSON type mismatch: expected string"),
    }
}

fn js_json_as_number(value: JsonValue) -> Result<f64, &'static str> {
    value.as_ref().and_then(serde_json::Value::as_f64).ok_or("JSON type mismatch: expected number")
}

fn js_json_as_boolean(value: JsonValue) -> Result<bool, &'static str> {
    value.as_ref().and_then(serde_json::Value::as_bool).ok_or("JSON type mismatch: expected boolean")
}
"""
