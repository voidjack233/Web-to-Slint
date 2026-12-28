"""Native helpers for string-keyed JavaScript records."""

RECORD_HELPERS = """
fn js_record_inherited_key(key: &str) -> bool {
    matches!(key, "constructor" | "__proto__" | "__defineGetter__" | "__defineSetter__"
        | "__lookupGetter__" | "__lookupSetter__" | "hasOwnProperty" | "isPrototypeOf"
        | "propertyIsEnumerable" | "toLocaleString" | "toString" | "valueOf")
}

fn js_record_key(key: &str) -> Result<(), &'static str> {
    if js_record_inherited_key(key) {
        return Err("dynamic Record key collides with an unsupported Object prototype member");
    }
    Ok(())
}
"""
