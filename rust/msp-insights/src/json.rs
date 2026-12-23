//! A JSON writer that reproduces CPython's json.dumps(ensure_ascii=False,
//! separators=(",", ":")) byte for byte.
//!
//! Two things a generic writer gets wrong here:
//!
//! * floats. FastAPI writes Python's repr: shortest round-trip digits, plain
//!   notation while the decimal exponent is in [-4, 16), scientific with a
//!   signed two-digit exponent outside it, and a trailing ".0" on integral
//!   values. serde_json writes "1e21" and "1e-7"; this does not.
//! * key order. Python dicts keep insertion order and so does the encoder, so
//!   the object type here is an ordered Vec, never a sorted map.

#[derive(Clone, Debug, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    Array(Vec<Json>),
    Object(Vec<(String, Json)>),
}

impl Json {
    pub fn object() -> Json {
        Json::Object(Vec::new())
    }

    /// Insert in construction order, replacing a same-named key in place (the
    /// dict semantics Python has: last assignment wins, first position stays).
    pub fn set(&mut self, key: &str, value: Json) -> &mut Self {
        if let Json::Object(pairs) = self {
            for pair in pairs.iter_mut() {
                if pair.0 == key {
                    pair.1 = value;
                    return self;
                }
            }
            pairs.push((key.to_string(), value));
        }
        self
    }

    pub fn get(&self, key: &str) -> Option<&Json> {
        if let Json::Object(pairs) = self {
            return pairs.iter().find(|pair| pair.0 == key).map(|pair| &pair.1);
        }
        None
    }

    pub fn str(text: impl Into<String>) -> Json {
        Json::Str(text.into())
    }

    pub fn opt_str(text: Option<impl Into<String>>) -> Json {
        match text {
            Some(text) => Json::Str(text.into()),
            None => Json::Null,
        }
    }

    pub fn opt_int(value: Option<i64>) -> Json {
        match value {
            Some(value) => Json::Int(value),
            None => Json::Null,
        }
    }

    pub fn opt_float(value: Option<f64>) -> Json {
        match value {
            Some(value) => Json::Float(value),
            None => Json::Null,
        }
    }

    pub fn text(&self) -> String {
        match self {
            Json::Str(s) => s.clone(),
            other => other.write(),
        }
    }

    pub fn write(&self) -> String {
        let mut out = String::with_capacity(64);
        self.encode(&mut out);
        out
    }

    fn encode(&self, out: &mut String) {
        match self {
            Json::Null => out.push_str("null"),
            Json::Bool(true) => out.push_str("true"),
            Json::Bool(false) => out.push_str("false"),
            Json::Int(value) => out.push_str(&value.to_string()),
            Json::Float(value) => out.push_str(&format_float(*value)),
            Json::Str(text) => encode_string(text, out),
            Json::Array(items) => {
                out.push('[');
                for (index, item) in items.iter().enumerate() {
                    if index > 0 {
                        out.push(',');
                    }
                    item.encode(out);
                }
                out.push(']');
            }
            Json::Object(pairs) => {
                out.push('{');
                for (index, (key, value)) in pairs.iter().enumerate() {
                    if index > 0 {
                        out.push(',');
                    }
                    encode_string(key, out);
                    out.push(':');
                    value.encode(out);
                }
                out.push('}');
            }
        }
    }
}

fn encode_string(text: &str, out: &mut String) {
    out.push('"');
    for character in text.chars() {
        match character {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// CPython's repr(float), i.e. what json.dumps writes for a float.
///
/// The digits are the shortest round-trip ones (ryu's, which are the same
/// digits CPython's dtoa produces); only the presentation rule differs from
/// ryu's default, so the number is split into digits and a decimal-point
/// position and re-rendered the way CPython does.
pub fn format_float(value: f64) -> String {
    if value.is_nan() {
        return String::from("NaN");
    }
    if value.is_infinite() {
        return String::from(if value > 0.0 { "Infinity" } else { "-Infinity" });
    }
    let mut buffer = ryu::Buffer::new();
    let shortest = buffer.format_finite(value);
    let (digits, decpt, negative) = split_digits(shortest, value.is_sign_negative());
    let mut out = String::with_capacity(24);
    if negative {
        out.push('-');
    }
    if value == 0.0 {
        out.push_str("0.0");
        return out;
    }
    if decpt <= -4 || decpt > 16 {
        // 1.234e+21 / 1e-07: one digit, then the rest, then a signed exponent
        // of at least two digits.
        out.push_str(&digits[0..1]);
        if digits.len() > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        let exponent = decpt - 1;
        out.push('e');
        out.push(if exponent < 0 { '-' } else { '+' });
        let exponent = exponent.abs();
        if exponent < 10 {
            out.push('0');
        }
        out.push_str(&exponent.to_string());
        return out;
    }
    if decpt <= 0 {
        out.push_str("0.");
        for _ in 0..(-decpt) {
            out.push('0');
        }
        out.push_str(&digits);
    } else if decpt as usize >= digits.len() {
        out.push_str(&digits);
        for _ in 0..(decpt as usize - digits.len()) {
            out.push('0');
        }
        out.push_str(".0");
    } else {
        out.push_str(&digits[..decpt as usize]);
        out.push('.');
        out.push_str(&digits[decpt as usize..]);
    }
    out
}

/// Split a shortest round-trip rendering ("123.45", "1e16", "1.2345e-7") into
/// significant digits and the position of the decimal point relative to the
/// first digit (decpt = 0 means the value is 0.xxx with the first digit just
/// after the point).
fn split_digits(text: &str, negative: bool) -> (String, i32, bool) {
    let mut text = text;
    if let Some(rest) = text.strip_prefix('-') {
        text = rest;
    }
    let (mantissa, exponent) = match text.split_once(['e', 'E']) {
        Some((mantissa, exponent)) => (mantissa, exponent.parse::<i32>().unwrap_or(0)),
        None => (text, 0),
    };
    let (whole, fraction) = match mantissa.split_once('.') {
        Some((whole, fraction)) => (whole, fraction),
        None => (mantissa, ""),
    };
    let mut digits = String::with_capacity(whole.len() + fraction.len());
    digits.push_str(whole);
    digits.push_str(fraction);
    let mut decpt = whole.len() as i32;
    // Strip leading zeros (0.00123 -> "123", decpt -2).
    let leading = digits.chars().take_while(|c| *c == '0').count();
    if leading == digits.len() {
        return (String::from("0"), 0, negative);
    }
    digits.drain(..leading);
    decpt -= leading as i32;
    // Strip trailing zeros ("1200" -> "12" with decpt 4).
    let trailing = digits.chars().rev().take_while(|c| *c == '0').count();
    if trailing > 0 {
        digits.truncate(digits.len() - trailing);
    }
    (digits, decpt + exponent, negative)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Values whose repr exercises every branch of CPython's float formatting.
    #[test]
    fn floats_match_python_repr() {
        let cases: &[(f64, &str)] = &[
            (0.0, "0.0"),
            (-0.0, "-0.0"),
            (1.0, "1.0"),
            (-1.5, "-1.5"),
            (0.1 + 0.2, "0.30000000000000004"),
            (1e21, "1e+21"),
            (1e-7, "1e-07"),
            (1e16, "1e+16"),
            (1e15, "1000000000000000.0"),
            (1e-4, "0.0001"),
            (1e-5, "1e-05"),
            (9007199254740992.0, "9007199254740992.0"),
            (1.0 / 3.0, "0.3333333333333333"),
            (2.5, "2.5"),
            (5.44, "5.44"),
            (1882.0, "1882.0"),
            (1896.2, "1896.2"),
            (12345.6789012345, "12345.6789012345"),
            (1.23e17, "1.23e+17"),
            (0.000123, "0.000123"),
            (3.0e-9, "3e-09"),
            (7.0e-10, "7e-10"),
            (1.7976931348623157e308, "1.7976931348623157e+308"),
            (5e-324, "5e-324"),
        ];
        for (value, expected) in cases {
            assert_eq!(&format_float(*value), expected, "formatting {value:e}");
        }
    }

    #[test]
    fn strings_and_separators_match_python() {
        let mut object = Json::object();
        object.set("a", Json::Int(1)).set("b", Json::str("x–y")).set(
            "c",
            Json::Array(vec![Json::Bool(true), Json::Null]),
        );
        assert_eq!(object.write(), "{\"a\":1,\"b\":\"x–y\",\"c\":[true,null]}");
        assert_eq!(Json::str("q\"\\\n\t\u{1}").write(), "\"q\\\"\\\\\\n\\t\\u0001\"");
    }
}
