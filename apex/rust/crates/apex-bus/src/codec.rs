//! Body encoding. MessagePack with named fields is the default: compact, fast, and
//! decodable by the Python warm path as plain dicts. JSON exists for debugging.

use crate::error::{BusError, Result};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

/// JetStream's deduplication header; Redis and memory backends honour it too.
pub const HDR_MSG_ID: &str = "Nats-Msg-Id";
pub const HDR_CONTENT_TYPE: &str = "content-type";
pub const HDR_TRACEPARENT: &str = "traceparent";
pub const HDR_KIND: &str = "apex-kind";
pub const HDR_PRODUCED_NS: &str = "apex-produced-ns";
/// Set on dead letters: why the message was dead-lettered.
pub const HDR_DLQ_REASON: &str = "apex-dlq-reason";
/// Set on dead letters: the subject the message was originally published to.
pub const HDR_DLQ_SUBJECT: &str = "apex-dlq-subject";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Codec {
    #[default]
    Msgpack,
    Json,
}

impl Codec {
    pub const fn content_type(self) -> &'static str {
        match self {
            Codec::Msgpack => "application/msgpack",
            Codec::Json => "application/json",
        }
    }

    pub fn from_content_type(ct: &str) -> Option<Self> {
        match ct.trim() {
            "application/msgpack" | "application/x-msgpack" => Some(Codec::Msgpack),
            "application/json" => Some(Codec::Json),
            _ => None,
        }
    }

    /// Guess the codec of a body with no content-type header. An envelope is always
    /// a map: JSON starts with `{`, MessagePack with a fixmap/map16/map32 marker.
    pub fn sniff(body: &[u8]) -> Option<Self> {
        match body.first()? {
            b'{' => Some(Codec::Json),
            0x80..=0x8f | 0xde | 0xdf => Some(Codec::Msgpack),
            b if b.is_ascii_whitespace() => Some(Codec::Json),
            _ => None,
        }
    }

    pub fn encode<T: Serialize + ?Sized>(self, value: &T) -> Result<Vec<u8>> {
        match self {
            Codec::Msgpack => rmp_serde::to_vec_named(value).map_err(|e| BusError::Encode(e.to_string())),
            Codec::Json => serde_json::to_vec(value).map_err(|e| BusError::Encode(e.to_string())),
        }
    }

    pub fn decode<T: DeserializeOwned>(self, body: &[u8]) -> Result<T> {
        match self {
            Codec::Msgpack => rmp_serde::from_slice(body).map_err(|e| BusError::Decode(e.to_string())),
            Codec::Json => serde_json::from_slice(body).map_err(|e| BusError::Decode(e.to_string())),
        }
    }
}

/// Look a header up case-insensitively.
pub fn header<'a>(headers: &'a [(String, String)], name: &str) -> Option<&'a str> {
    headers.iter().find(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| v.as_str())
}

/// Decode a body using its content-type header, falling back to sniffing.
pub fn decode_body<T: DeserializeOwned>(headers: &[(String, String)], body: &[u8]) -> Result<T> {
    let codec = header(headers, HDR_CONTENT_TYPE)
        .and_then(Codec::from_content_type)
        .or_else(|| Codec::sniff(body))
        .ok_or_else(|| BusError::Decode("unknown content type".into()))?;
    codec.decode(body)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sniffing() {
        assert_eq!(Codec::sniff(b"{\"a\":1}"), Some(Codec::Json));
        assert_eq!(Codec::sniff(&rmp_serde::to_vec_named(&serde_json::json!({"a": 1})).unwrap()), Some(Codec::Msgpack));
        assert_eq!(Codec::sniff(b""), None);
        assert_eq!(Codec::sniff(&[0x01]), None);
    }

    #[test]
    fn headers_are_case_insensitive() {
        let h = vec![("Content-Type".to_string(), "application/json".to_string())];
        assert_eq!(header(&h, HDR_CONTENT_TYPE), Some("application/json"));
        let v: serde_json::Value = decode_body(&h, b"{\"x\":2}").unwrap();
        assert_eq!(v["x"], 2);
    }
}
