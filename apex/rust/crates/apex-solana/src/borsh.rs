//! Minimal Borsh reader for Anchor accounts and events.
//!
//! Programs append fields to events and accounts without bumping anything (see
//! docs/findings), so decoders read the documented prefix and ignore the rest:
//! running out of bytes is an error, having bytes left over is not.

use solana_address::Address as Pubkey;

#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum BorshError {
    #[error("need {need} bytes at offset {at}, have {have}")]
    Eof { need: usize, at: usize, have: usize },
    #[error("invalid utf-8 string at offset {0}")]
    Utf8(usize),
    #[error("invalid bool {0} at offset {1}")]
    Bool(u8, usize),
    #[error("discriminator mismatch")]
    Discriminator,
    #[error("length {0} exceeds limit")]
    Length(usize),
}

pub struct Reader<'a> {
    buf: &'a [u8],
    pos: usize,
}

impl<'a> Reader<'a> {
    pub fn new(buf: &'a [u8]) -> Self {
        Self { buf, pos: 0 }
    }

    /// Check and skip an 8-byte Anchor discriminator.
    pub fn with_discriminator(buf: &'a [u8], disc: &[u8; 8]) -> Result<Self, BorshError> {
        if buf.len() < 8 || &buf[..8] != disc {
            return Err(BorshError::Discriminator);
        }
        Ok(Self { buf, pos: 8 })
    }

    pub fn take(&mut self, n: usize) -> Result<&'a [u8], BorshError> {
        if self.buf.len() - self.pos < n {
            return Err(BorshError::Eof { need: n, at: self.pos, have: self.buf.len() - self.pos });
        }
        let s = &self.buf[self.pos..self.pos + n];
        self.pos += n;
        Ok(s)
    }

    pub fn remaining(&self) -> usize {
        self.buf.len() - self.pos
    }

    pub fn position(&self) -> usize {
        self.pos
    }

    pub fn skip(&mut self, n: usize) -> Result<(), BorshError> {
        self.take(n).map(|_| ())
    }

    pub fn u8(&mut self) -> Result<u8, BorshError> {
        Ok(self.take(1)?[0])
    }

    pub fn bool(&mut self) -> Result<bool, BorshError> {
        let at = self.pos;
        match self.u8()? {
            0 => Ok(false),
            1 => Ok(true),
            b => Err(BorshError::Bool(b, at)),
        }
    }

    pub fn u16(&mut self) -> Result<u16, BorshError> {
        Ok(u16::from_le_bytes(self.take(2)?.try_into().expect("len 2")))
    }

    pub fn u32(&mut self) -> Result<u32, BorshError> {
        Ok(u32::from_le_bytes(self.take(4)?.try_into().expect("len 4")))
    }

    pub fn u64(&mut self) -> Result<u64, BorshError> {
        Ok(u64::from_le_bytes(self.take(8)?.try_into().expect("len 8")))
    }

    pub fn i64(&mut self) -> Result<i64, BorshError> {
        Ok(i64::from_le_bytes(self.take(8)?.try_into().expect("len 8")))
    }

    pub fn u128(&mut self) -> Result<u128, BorshError> {
        Ok(u128::from_le_bytes(self.take(16)?.try_into().expect("len 16")))
    }

    pub fn pubkey(&mut self) -> Result<Pubkey, BorshError> {
        let b: [u8; 32] = self.take(32)?.try_into().expect("len 32");
        Ok(Pubkey::new_from_array(b))
    }

    /// Length-prefixed UTF-8 string, at most `limit` bytes.
    pub fn string(&mut self, limit: usize) -> Result<String, BorshError> {
        let len = self.u32()? as usize;
        if len > limit {
            return Err(BorshError::Length(len));
        }
        let at = self.pos;
        let bytes = self.take(len)?;
        String::from_utf8(bytes.to_vec()).map_err(|_| BorshError::Utf8(at))
    }

    /// Length prefix of a `Vec<T>`, at most `limit` elements.
    pub fn vec_len(&mut self, limit: usize) -> Result<usize, BorshError> {
        let len = self.u32()? as usize;
        if len > limit {
            return Err(BorshError::Length(len));
        }
        Ok(len)
    }
}

/// `sha256("<namespace>:<name>")[..8]`, the Anchor discriminator.
pub fn anchor_discriminator(namespace: &str, name: &str) -> [u8; 8] {
    use sha2::{Digest, Sha256};
    let h = Sha256::digest(format!("{namespace}:{name}").as_bytes());
    h[..8].try_into().expect("8 bytes")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_and_bounds() {
        let mut data = vec![1u8, 2, 0];
        data.extend(7u64.to_le_bytes());
        data.extend(3u32.to_le_bytes());
        data.extend(b"abc");
        let mut r = Reader::new(&data);
        assert!(r.bool().unwrap());
        assert_eq!(r.u16().unwrap(), 2);
        assert_eq!(r.u64().unwrap(), 7);
        assert_eq!(r.string(10).unwrap(), "abc");
        assert_eq!(r.remaining(), 0);
        assert!(matches!(r.u8(), Err(BorshError::Eof { .. })));
        let mut bad = Reader::new(&[2]);
        assert!(matches!(bad.bool(), Err(BorshError::Bool(2, 0))));
        let mut long = Reader::new(&[255, 255, 255, 255]);
        assert!(matches!(long.string(64), Err(BorshError::Length(_))));
    }
}
