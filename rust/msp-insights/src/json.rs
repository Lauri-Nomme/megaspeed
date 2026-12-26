//! JSON output through serde_json.
//!
//! The type is serde_json::Value: the semantic comparison cares about parsed
//! values, so key order is irrelevant and the ordered-pair object this module
//! used to implement is gone. The builders below are conveniences (`jstr`,
//! `jobject`), not an encoder: emission is serde_json's.
//!
//! `Out` is the streaming encoder the body assembly uses: it writes one value
//! at a time into a `Write`, so the response is never held as one tree. Scalars
//! are encoded by serde_json itself (escaping and float formatting are its
//! rules, not ours); a `Json` value is delegated whole.

use std::io::{self, Write};

use serde::Serialize;

pub use serde_json::Value as Json;

pub type JsonMap = serde_json::Map<String, Json>;

pub fn jobject() -> Json {
    Json::Object(JsonMap::new())
}

/// An object from ordered pairs (the row builders still collect pairs).
pub fn jobject_of(pairs: Vec<(String, Json)>) -> Json {
    Json::Object(pairs.into_iter().collect())
}

pub fn jstr(text: impl Into<String>) -> Json {
    Json::String(text.into())
}

pub fn jopt_str(text: Option<impl Into<String>>) -> Json {
    match text {
        Some(text) => Json::String(text.into()),
        None => Json::Null,
    }
}

pub fn jopt_int(value: Option<i64>) -> Json {
    match value {
        Some(value) => Json::from(value),
        None => Json::Null,
    }
}

pub fn jopt_float(value: Option<f64>) -> Json {
    match value {
        Some(value) => Json::from(value),
        None => Json::Null,
    }
}

/// Read one field of a block, or null (the Python's `m["x"]["y"]` raising is a
/// port bug, not an input state).
pub fn at<'a>(value: &'a Json, key: &str) -> &'a Json {
    value.get(key).unwrap_or(&Json::Null)
}

pub fn num(value: &Json) -> Option<f64> {
    value.as_f64()
}

pub fn int(value: &Json) -> Option<i64> {
    match value {
        Json::Number(number) => number.as_i64(),
        _ => None,
    }
}

pub fn text(value: &Json) -> Option<&str> {
    value.as_str()
}

pub fn flag(value: &Json) -> bool {
    value.as_bool().unwrap_or(false)
}

pub fn list(value: &Json) -> &[Json] {
    value.as_array().map(|items| items.as_slice()).unwrap_or(&[])
}

/// The Python's `x or default` for a numeric field.
pub fn num_or(value: &Json, default: f64) -> f64 {
    match num(value) {
        Some(value) if value != 0.0 => value,
        _ => default,
    }
}

/// Object-field helpers over an `Option<&Json>` (the shape `row.get(key)`
/// returns), so callers do not each re-derive the null-coalescing rules.
pub fn opt_num(value: Option<&Json>) -> Option<f64> {
    value.and_then(num)
}

pub fn opt_int(value: Option<&Json>) -> Option<i64> {
    value.and_then(int)
}

pub fn opt_text(value: Option<&Json>) -> Option<&str> {
    value.and_then(text)
}

pub fn opt_bool(value: Option<&Json>) -> bool {
    value.and_then(Json::as_bool).unwrap_or(false)
}

pub fn get_num(row: &Json, key: &str) -> Option<f64> {
    num(at(row, key))
}

pub fn get_int(row: &Json, key: &str) -> Option<i64> {
    int(at(row, key))
}

pub fn get_text<'a>(row: &'a Json, key: &str) -> Option<&'a str> {
    text(at(row, key))
}

/// `object.set(key, value)` on a Value object, in the shape the blocks use.
pub trait JsonSet {
    fn set(&mut self, key: &str, value: Json) -> &mut Self;
}

impl JsonSet for Json {
    fn set(&mut self, key: &str, value: Json) -> &mut Self {
        if let Json::Object(map) = self {
            map.insert(key.to_string(), value);
        }
        self
    }
}

/// The response body, serialized once by serde_json.
pub fn to_bytes(value: &Json) -> Vec<u8> {
    serde_json::to_vec(value).expect("a Value always serializes")
}

/// One container on the writer's stack: whether anything has been written in it
/// yet (the comma rule).
struct Frame {
    first: bool,
}

/// A JSON writer that emits as it goes.
///
/// The caller drives the framing (`begin_object`/`key`/`value`/`end_object`, or
/// the scalar methods); commas fall out of the stack and the pending-key state,
/// so the writer cannot produce `{"a":,"b":1}` from a correct call order.
pub struct Out<W: Write> {
    writer: W,
    stack: Vec<Frame>,
    key_pending: bool,
}

impl<W: Write> Out<W> {
    pub fn new(writer: W) -> Out<W> {
        Out {
            writer,
            stack: Vec::new(),
            key_pending: false,
        }
    }

    /// The comma/slot rule: a value starts a slot (comma between siblings),
    /// unless the slot was already opened by `key`.
    fn separator(&mut self) -> io::Result<()> {
        if self.key_pending {
            self.key_pending = false;
            return Ok(());
        }
        if let Some(frame) = self.stack.last_mut() {
            if !frame.first {
                self.writer.write_all(b",")?;
            }
            frame.first = false;
        }
        Ok(())
    }

    pub fn begin_object(&mut self) -> io::Result<&mut Self> {
        self.separator()?;
        self.writer.write_all(b"{")?;
        self.stack.push(Frame { first: true });
        Ok(self)
    }

    pub fn end_object(&mut self) -> io::Result<&mut Self> {
        self.stack.pop();
        self.writer.write_all(b"}")?;
        Ok(self)
    }

    pub fn begin_array(&mut self) -> io::Result<&mut Self> {
        self.separator()?;
        self.writer.write_all(b"[")?;
        self.stack.push(Frame { first: true });
        Ok(self)
    }

    pub fn end_array(&mut self) -> io::Result<&mut Self> {
        self.stack.pop();
        self.writer.write_all(b"]")?;
        Ok(self)
    }

    /// An object key, encoded (and quoted) by serde_json.
    pub fn key(&mut self, key: &str) -> io::Result<&mut Self> {
        self.separator()?;
        serde_json::to_writer(&mut self.writer, key).map_err(io::Error::other)?;
        self.writer.write_all(b":")?;
        self.key_pending = true;
        Ok(self)
    }

    /// A string, escaped exactly as serde_json escapes one.
    pub fn string(&mut self, text: &str) -> io::Result<&mut Self> {
        self.separator()?;
        serde_json::to_writer(&mut self.writer, text).map_err(io::Error::other)?;
        Ok(self)
    }

    /// An integer. Part of the writer's surface; the body's integers all reach
    /// it inside `value`, but a block writer uses it directly.
    #[allow(dead_code)]
    pub fn int(&mut self, value: i64) -> io::Result<&mut Self> {
        self.separator()?;
        serde_json::to_writer(&mut self.writer, &value).map_err(io::Error::other)?;
        Ok(self)
    }

    /// A float, formatted by serde_json (its shortest round-trip form).
    pub fn number(&mut self, value: f64) -> io::Result<&mut Self> {
        self.separator()?;
        serde_json::to_writer(&mut self.writer, &value).map_err(io::Error::other)?;
        Ok(self)
    }

    pub fn bool(&mut self, value: bool) -> io::Result<&mut Self> {
        self.separator()?;
        self.writer.write_all(if value { b"true" } else { b"false" })?;
        Ok(self)
    }

    pub fn null(&mut self) -> io::Result<&mut Self> {
        self.separator()?;
        self.writer.write_all(b"null")?;
        Ok(self)
    }

    /// A serde value, written directly by serde_json into the stream.
    pub fn serialize<T: Serialize + ?Sized>(&mut self, value: &T) -> io::Result<&mut Self> {
        self.separator()?;
        serde_json::to_writer(&mut self.writer, value).map_err(io::Error::other)?;
        Ok(self)
    }

    /// A whole `Json` value, written by serde_json and left to the caller's
    /// scope (so it can be dropped as soon as the call returns).
    pub fn value(&mut self, value: &Json) -> io::Result<&mut Self> {
        self.serialize(value)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn floats_round_trip_through_serde() {
        // No byte contract any more: the value must survive parse, and an
        // integral float must stay a float (the diff compares int vs float).
        let cases: &[f64] = &[
            0.1 + 0.2,
            1e21,
            1e-7,
            -0.0,
            9007199254740992.0,
            1.0 / 3.0,
            2.0,
            240.0,
        ];
        for value in cases {
            let bytes = to_bytes(&Json::from(*value));
            let parsed: Json = serde_json::from_slice(&bytes).unwrap();
            assert_eq!(parsed.as_f64(), Some(*value), "round trip {value:e}");
            assert!(parsed.is_f64(), "an integral float must stay a float: {value}");
        }
    }

    #[test]
    fn strings_stay_utf8_and_objects_build() {
        let mut object = jobject();
        object.set("b", jstr("x–y")).set("a", Json::from(1));
        let text = String::from_utf8(to_bytes(&object)).unwrap();
        assert!(text.contains("x–y"), "{text}");
        assert_eq!(object.get("a").and_then(|value| value.as_i64()), Some(1));
    }

    #[test]
    fn out_frames_nested_values_and_escapes() {
        let mut buf: Vec<u8> = Vec::new();
        {
            let mut out = Out::new(&mut buf);
            out.begin_object().unwrap();
            out.key("a").unwrap().int(1).unwrap();
            out.key("b")
                .unwrap()
                .begin_array()
                .unwrap()
                .bool(true)
                .unwrap()
                .null()
                .unwrap()
                .end_array()
                .unwrap();
            out.key("c").unwrap().string("x\"y\n\u{1}").unwrap();
            out.key("d").unwrap().number(2.0).unwrap();
            out.key("e")
                .unwrap()
                .begin_object()
                .unwrap()
                .key("f")
                .unwrap()
                .string("g")
                .unwrap()
                .end_object()
                .unwrap();
            out.end_object().unwrap();
        }
        assert_eq!(
            String::from_utf8(buf.clone()).unwrap(),
            r#"{"a":1,"b":[true,null],"c":"x\"y\n\u0001","d":2.0,"e":{"f":"g"}}"#
        );
        let parsed: Json = serde_json::from_slice(&buf).unwrap();
        assert_eq!(parsed.get("c").and_then(|value| value.as_str()), Some("x\"y\n\u{1}"));
    }

    #[test]
    fn out_floats_match_serde_json() {
        for value in [
            0.1 + 0.2,
            1e21,
            1e-7,
            -0.0,
            1.0 / 3.0,
            240.0,
            f64::MIN_POSITIVE,
            1882.0,
        ] {
            let mut buf: Vec<u8> = Vec::new();
            {
                let mut out = Out::new(&mut buf);
                out.number(value).unwrap();
            }
            assert_eq!(
                buf,
                serde_json::to_vec(&Json::from(value)).unwrap(),
                "float formatting for {value:e}"
            );
        }
    }
}
