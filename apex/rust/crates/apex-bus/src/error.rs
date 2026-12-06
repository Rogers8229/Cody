#[derive(Debug, thiserror::Error)]
pub enum BusError {
    #[error("invalid subject {0:?}: {1}")]
    InvalidSubject(String, &'static str),
    #[error("no stream in the topology captures subject {0:?}")]
    NoStream(String),
    #[error("encode: {0}")]
    Encode(String),
    #[error("decode: {0}")]
    Decode(String),
    #[error("transport: {0}")]
    Transport(String),
    #[error("timed out: {0}")]
    Timeout(String),
    #[error("configuration: {0}")]
    Config(String),
    #[error("subscription closed")]
    Closed,
}

impl BusError {
    /// Worth retrying with the same idempotency key (the broker dedups the repeat).
    pub fn is_transient(&self) -> bool {
        matches!(self, BusError::Transport(_) | BusError::Timeout(_))
    }
}

pub type Result<T> = std::result::Result<T, BusError>;
