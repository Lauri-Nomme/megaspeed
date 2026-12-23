//! JSON output through serde_json.
//!
//! The type is serde_json::Value: the semantic comparison cares about parsed
//! values, so key order is irrelevant and the ordered-pair object this module
//! used to implement is gone. The builders below are conveniences (`jstr`,
//! `jobject`), not an encoder: emission is serde_json's.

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
}
