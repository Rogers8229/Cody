//! SPL Token / Token-2022 account parsing: mints (with the extensions that matter
//! for risk) and token accounts (for holdings reconciliation).
//!
//! These are *facts* for the Rug Oracle, not verdicts: a freeze authority, a transfer
//! hook or a permanent delegate change the risk score and size, never block a trade
//! by themselves (prime directive 2). Most new Pump.fun mints are Token-2022.

use crate::consts::TOKEN_2022_PROGRAM;
use solana_address::Address as Pubkey;

pub const MINT_LEN: usize = 82;
pub const TOKEN_ACCOUNT_LEN: usize = 165;
/// Token-2022: account-type byte position, then TLV extensions after it.
const ACCOUNT_TYPE_OFFSET: usize = 165;

/// Token-2022 extension type ids (spl-token-2022 `ExtensionType`).
pub mod ext {
    pub const TRANSFER_FEE_CONFIG: u16 = 1;
    pub const MINT_CLOSE_AUTHORITY: u16 = 3;
    pub const CONFIDENTIAL_TRANSFER_MINT: u16 = 4;
    pub const DEFAULT_ACCOUNT_STATE: u16 = 6;
    pub const NON_TRANSFERABLE: u16 = 9;
    pub const INTEREST_BEARING_CONFIG: u16 = 10;
    pub const PERMANENT_DELEGATE: u16 = 12;
    pub const TRANSFER_HOOK: u16 = 14;
    pub const METADATA_POINTER: u16 = 18;
    pub const TOKEN_METADATA: u16 = 19;
    pub const SCALED_UI_AMOUNT: u16 = 25;
    pub const PAUSABLE: u16 = 26;
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct MintExtensions {
    /// Current transfer fee (larger of the older/newer schedules), bps and cap.
    pub transfer_fee_bps: Option<u16>,
    pub transfer_fee_max: Option<u64>,
    pub transfer_hook_program: Option<Pubkey>,
    pub permanent_delegate: Option<Pubkey>,
    pub non_transferable: bool,
    /// New token accounts start frozen.
    pub default_frozen: bool,
    /// `Some(paused)` when the mint is pausable.
    pub pausable: Option<bool>,
    pub mint_close_authority: Option<Pubkey>,
    pub confidential_transfers: bool,
    pub interest_bearing: bool,
    pub scaled_ui_amount: bool,
    pub metadata_pointer: Option<Pubkey>,
    pub has_token_metadata: bool,
    /// Extension types this parser does not interpret.
    pub other: Vec<u16>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MintInfo {
    pub program: Pubkey,
    pub supply: u64,
    pub decimals: u8,
    pub mint_authority: Option<Pubkey>,
    pub freeze_authority: Option<Pubkey>,
    pub extensions: MintExtensions,
}

impl MintInfo {
    /// Facts that can stop a holder from selling, for the Rug Oracle.
    pub fn sell_risk_flags(&self) -> Vec<&'static str> {
        let e = &self.extensions;
        let mut f = Vec::new();
        if self.freeze_authority.is_some() {
            f.push("freeze_authority");
        }
        if self.mint_authority.is_some() {
            f.push("mint_authority");
        }
        if e.permanent_delegate.is_some() {
            f.push("permanent_delegate");
        }
        if e.transfer_hook_program.is_some() {
            f.push("transfer_hook");
        }
        if e.non_transferable {
            f.push("non_transferable");
        }
        if e.default_frozen {
            f.push("default_frozen");
        }
        if e.pausable.is_some() {
            f.push("pausable");
        }
        if e.transfer_fee_bps.is_some_and(|b| b > 0) {
            f.push("transfer_fee");
        }
        f
    }
}

#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum SplError {
    #[error("account too short ({0} bytes)")]
    Short(usize),
    #[error("not initialized")]
    Uninitialized,
    #[error("malformed extension data")]
    Extension,
}

fn coption_key(b: &[u8]) -> Option<Pubkey> {
    (b[0..4] == [1, 0, 0, 0]).then(|| Pubkey::new_from_array(b[4..36].try_into().expect("32")))
}

/// Token-2022 `OptionalNonZeroPubkey`: all zeros means none.
fn nonzero_key(b: &[u8]) -> Option<Pubkey> {
    let k: [u8; 32] = b.get(..32)?.try_into().ok()?;
    (k != [0; 32]).then(|| Pubkey::new_from_array(k))
}

pub fn parse_mint(program: &Pubkey, data: &[u8]) -> Result<MintInfo, SplError> {
    if data.len() < MINT_LEN {
        return Err(SplError::Short(data.len()));
    }
    if data[45] != 1 {
        return Err(SplError::Uninitialized);
    }
    let mut info = MintInfo {
        program: *program,
        mint_authority: coption_key(&data[0..36]),
        supply: u64::from_le_bytes(data[36..44].try_into().expect("8")),
        decimals: data[44],
        freeze_authority: coption_key(&data[46..82]),
        extensions: MintExtensions::default(),
    };
    if *program == TOKEN_2022_PROGRAM && data.len() > ACCOUNT_TYPE_OFFSET + 1 {
        info.extensions = parse_extensions(&data[ACCOUNT_TYPE_OFFSET + 1..])?;
    }
    Ok(info)
}

fn parse_extensions(mut tlv: &[u8]) -> Result<MintExtensions, SplError> {
    let mut e = MintExtensions::default();
    while tlv.len() >= 4 {
        let ty = u16::from_le_bytes([tlv[0], tlv[1]]);
        let len = u16::from_le_bytes([tlv[2], tlv[3]]) as usize;
        if ty == 0 {
            break; // uninitialized padding
        }
        let v = tlv.get(4..4 + len).ok_or(SplError::Extension)?;
        match ty {
            ext::TRANSFER_FEE_CONFIG if len >= 108 => {
                // authorities (64) + withheld (8), then older {epoch, max, bps}, newer {epoch, max, bps}
                let older_max = u64::from_le_bytes(v[80..88].try_into().expect("8"));
                let older_bps = u16::from_le_bytes([v[88], v[89]]);
                let newer_max = u64::from_le_bytes(v[98..106].try_into().expect("8"));
                let newer_bps = u16::from_le_bytes([v[106], v[107]]);
                e.transfer_fee_bps = Some(older_bps.max(newer_bps));
                e.transfer_fee_max = Some(older_max.max(newer_max));
            }
            ext::MINT_CLOSE_AUTHORITY => e.mint_close_authority = nonzero_key(v),
            ext::CONFIDENTIAL_TRANSFER_MINT => e.confidential_transfers = true,
            ext::DEFAULT_ACCOUNT_STATE => e.default_frozen = v.first() == Some(&2),
            ext::NON_TRANSFERABLE => e.non_transferable = true,
            ext::INTEREST_BEARING_CONFIG => e.interest_bearing = true,
            ext::PERMANENT_DELEGATE => e.permanent_delegate = nonzero_key(v),
            ext::TRANSFER_HOOK if len >= 64 => e.transfer_hook_program = nonzero_key(&v[32..64]),
            ext::METADATA_POINTER if len >= 64 => e.metadata_pointer = nonzero_key(&v[32..64]),
            ext::TOKEN_METADATA => e.has_token_metadata = true,
            ext::SCALED_UI_AMOUNT => e.scaled_ui_amount = true,
            ext::PAUSABLE if len >= 33 => e.pausable = Some(v[32] == 1),
            other => e.other.push(other),
        }
        tlv = &tlv[4 + len..];
    }
    Ok(e)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TokenAccount {
    pub mint: Pubkey,
    pub owner: Pubkey,
    pub amount: u64,
    pub frozen: bool,
}

pub fn parse_token_account(data: &[u8]) -> Result<TokenAccount, SplError> {
    if data.len() < TOKEN_ACCOUNT_LEN {
        return Err(SplError::Short(data.len()));
    }
    let state = data[108];
    if state == 0 {
        return Err(SplError::Uninitialized);
    }
    Ok(TokenAccount {
        mint: Pubkey::new_from_array(data[0..32].try_into().expect("32")),
        owner: Pubkey::new_from_array(data[32..64].try_into().expect("32")),
        amount: u64::from_le_bytes(data[64..72].try_into().expect("8")),
        frozen: state == 2,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::consts::TOKEN_PROGRAM;

    fn mint_bytes(mint_auth: Option<[u8; 32]>, freeze: Option<[u8; 32]>) -> Vec<u8> {
        let mut d = Vec::new();
        match mint_auth {
            Some(k) => {
                d.extend([1, 0, 0, 0]);
                d.extend(k);
            }
            None => d.extend([0u8; 36]),
        }
        d.extend(1_000_000_000_000_000u64.to_le_bytes());
        d.push(6);
        d.push(1);
        match freeze {
            Some(k) => {
                d.extend([1, 0, 0, 0]);
                d.extend(k);
            }
            None => d.extend([0u8; 36]),
        }
        d
    }

    #[test]
    fn spl_mint() {
        let m = parse_mint(&TOKEN_PROGRAM, &mint_bytes(None, Some([5; 32]))).unwrap();
        assert_eq!((m.decimals, m.supply, m.mint_authority), (6, 1_000_000_000_000_000, None));
        assert_eq!(m.freeze_authority, Some(Pubkey::new_from_array([5; 32])));
        assert_eq!(m.sell_risk_flags(), vec!["freeze_authority"]);
    }

    #[test]
    fn token_2022_extensions() {
        let mut d = mint_bytes(None, None);
        d.resize(ACCOUNT_TYPE_OFFSET, 0);
        d.push(1); // AccountType::Mint
        let tlv = |d: &mut Vec<u8>, ty: u16, v: &[u8]| {
            d.extend(ty.to_le_bytes());
            d.extend((v.len() as u16).to_le_bytes());
            d.extend(v);
        };
        tlv(&mut d, ext::PERMANENT_DELEGATE, &[7; 32]);
        let mut hook = vec![0u8; 32];
        hook.extend([8u8; 32]);
        tlv(&mut d, ext::TRANSFER_HOOK, &hook);
        let mut fee = vec![0u8; 108];
        fee[106..108].copy_from_slice(&250u16.to_le_bytes());
        fee[98..106].copy_from_slice(&99u64.to_le_bytes());
        tlv(&mut d, ext::TRANSFER_FEE_CONFIG, &fee);
        tlv(&mut d, ext::NON_TRANSFERABLE, &[]);
        tlv(&mut d, ext::DEFAULT_ACCOUNT_STATE, &[2]);
        tlv(&mut d, 99, &[1, 2, 3]);
        let m = parse_mint(&TOKEN_2022_PROGRAM, &d).unwrap();
        let e = &m.extensions;
        assert_eq!(e.permanent_delegate, Some(Pubkey::new_from_array([7; 32])));
        assert_eq!(e.transfer_hook_program, Some(Pubkey::new_from_array([8; 32])));
        assert_eq!((e.transfer_fee_bps, e.transfer_fee_max), (Some(250), Some(99)));
        assert!(e.non_transferable && e.default_frozen);
        assert_eq!(e.other, vec![99]);
        assert_eq!(
            m.sell_risk_flags(),
            vec!["permanent_delegate", "transfer_hook", "non_transferable", "default_frozen", "transfer_fee"]
        );
    }

    #[test]
    fn token_accounts() {
        let mut d = vec![0u8; TOKEN_ACCOUNT_LEN];
        d[0..32].copy_from_slice(&[1; 32]);
        d[32..64].copy_from_slice(&[2; 32]);
        d[64..72].copy_from_slice(&123u64.to_le_bytes());
        d[108] = 2;
        let a = parse_token_account(&d).unwrap();
        assert_eq!((a.amount, a.frozen), (123, true));
        d[108] = 0;
        assert_eq!(parse_token_account(&d), Err(SplError::Uninitialized));
    }
}
