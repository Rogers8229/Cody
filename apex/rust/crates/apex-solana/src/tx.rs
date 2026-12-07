//! Transaction assembly.
//!
//! The system, compute-budget, ATA and token instructions are encoded by hand on
//! the transaction-6 type set; the official interface crates are on an older,
//! type-incompatible major. `tests` cross-check every encoding byte for byte against
//! those official crates.
//!
//! ## Idempotency on Solana
//!
//! Re-sending the *same* signed transaction is idempotent: it has one signature and
//! can land once. Re-*signing* (new blockhash or higher fee) creates a different
//! transaction that can land *in addition to* the first: a double buy. Two ways to
//! re-sign safely:
//!
//! * wait until the first transaction's blockhash has expired (block height above
//!   `last_valid_block_height`) and confirm it never landed, or
//! * build every version of the order on the same **durable nonce** ([`Recent::Nonce`]):
//!   the first to land advances the nonce and invalidates all the others, so fee
//!   escalation can never execute twice.

use crate::consts::{
    ATA_PROGRAM, COMPUTE_BUDGET_PROGRAM, MAX_TX_SIZE, SYSTEM_PROGRAM, SYSVAR_RECENT_BLOCKHASHES, SYSVAR_RENT,
};
use crate::pumpfun::ata;
use apex_core::order::Expiry;
use solana_address::Address as Pubkey;
use solana_hash::Hash;
use solana_instruction::{AccountMeta, Instruction};
use solana_keypair::Keypair;
use solana_message::{v0, AddressLookupTableAccount, VersionedMessage};
use solana_signature::Signature;
use solana_signer::Signer;
use solana_transaction::versioned::VersionedTransaction;

#[derive(Debug, thiserror::Error)]
pub enum TxError {
    #[error("compile: {0}")]
    Compile(String),
    #[error("sign: {0}")]
    Sign(String),
    #[error("serialize: {0}")]
    Serialize(String),
    #[error("transaction is {0} bytes; the limit is {MAX_TX_SIZE}")]
    TooLarge(usize),
}

pub fn set_compute_unit_limit(units: u32) -> Instruction {
    let mut data = vec![2u8];
    data.extend_from_slice(&units.to_le_bytes());
    Instruction { program_id: COMPUTE_BUDGET_PROGRAM, accounts: vec![], data }
}

/// Priority fee in micro-lamports per compute unit.
pub fn set_compute_unit_price(micro_lamports: u64) -> Instruction {
    let mut data = vec![3u8];
    data.extend_from_slice(&micro_lamports.to_le_bytes());
    Instruction { program_id: COMPUTE_BUDGET_PROGRAM, accounts: vec![], data }
}

pub fn transfer(from: &Pubkey, to: &Pubkey, lamports: u64) -> Instruction {
    let mut data = 2u32.to_le_bytes().to_vec();
    data.extend_from_slice(&lamports.to_le_bytes());
    Instruction {
        program_id: SYSTEM_PROGRAM,
        accounts: vec![AccountMeta::new(*from, true), AccountMeta::new(*to, false)],
        data,
    }
}

/// Must be the first instruction of a durable-nonce transaction.
pub fn advance_nonce(nonce: &Pubkey, authority: &Pubkey) -> Instruction {
    Instruction {
        program_id: SYSTEM_PROGRAM,
        accounts: vec![
            AccountMeta::new(*nonce, false),
            AccountMeta::new_readonly(SYSVAR_RECENT_BLOCKHASHES, false),
            AccountMeta::new_readonly(*authority, true),
        ],
        data: 4u32.to_le_bytes().to_vec(),
    }
}

/// System `CreateAccount` (used to set up nonce accounts).
pub fn create_account(from: &Pubkey, to: &Pubkey, lamports: u64, space: u64, owner: &Pubkey) -> Instruction {
    let mut data = 0u32.to_le_bytes().to_vec();
    data.extend_from_slice(&lamports.to_le_bytes());
    data.extend_from_slice(&space.to_le_bytes());
    data.extend_from_slice(owner.as_array());
    Instruction {
        program_id: SYSTEM_PROGRAM,
        accounts: vec![AccountMeta::new(*from, true), AccountMeta::new(*to, true)],
        data,
    }
}

/// System `InitializeNonceAccount`.
pub fn initialize_nonce(nonce: &Pubkey, authority: &Pubkey) -> Instruction {
    let mut data = 6u32.to_le_bytes().to_vec();
    data.extend_from_slice(authority.as_array());
    Instruction {
        program_id: SYSTEM_PROGRAM,
        accounts: vec![
            AccountMeta::new(*nonce, false),
            AccountMeta::new_readonly(SYSVAR_RECENT_BLOCKHASHES, false),
            AccountMeta::new_readonly(SYSVAR_RENT, false),
        ],
        data,
    }
}

/// Space and system owner of a nonce account.
pub const NONCE_ACCOUNT_SIZE: u64 = 80;

pub fn create_ata_idempotent(payer: &Pubkey, owner: &Pubkey, mint: &Pubkey, token_program: &Pubkey) -> Instruction {
    Instruction {
        program_id: ATA_PROGRAM,
        accounts: vec![
            AccountMeta::new(*payer, true),
            AccountMeta::new(ata(owner, mint, token_program), false),
            AccountMeta::new_readonly(*owner, false),
            AccountMeta::new_readonly(*mint, false),
            AccountMeta::new_readonly(SYSTEM_PROGRAM, false),
            AccountMeta::new_readonly(*token_program, false),
        ],
        data: vec![1],
    }
}

/// SPL Token / Token-2022 `CloseAccount` (balance must be zero).
pub fn close_account(account: &Pubkey, destination: &Pubkey, owner: &Pubkey, token_program: &Pubkey) -> Instruction {
    Instruction {
        program_id: *token_program,
        accounts: vec![AccountMeta::new(*account, false), AccountMeta::new(*destination, false), AccountMeta::new_readonly(*owner, true)],
        data: vec![9],
    }
}

/// What makes a transaction valid for a while.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Recent {
    Blockhash { hash: Hash, last_valid_block_height: u64 },
    /// Durable nonce: `value` is the nonce currently stored in `account`.
    Nonce { account: Pubkey, authority: Pubkey, value: Hash },
}

impl Recent {
    pub fn expiry(&self) -> Expiry {
        match self {
            Recent::Blockhash { last_valid_block_height, .. } => Expiry::BlockHeight { last_valid: *last_valid_block_height },
            Recent::Nonce { account, value, .. } => Expiry::DurableNonce { account: account.to_string(), nonce: value.to_string() },
        }
    }
}

#[derive(Debug, Clone)]
pub struct BuiltTx {
    pub tx: VersionedTransaction,
    pub bytes: Vec<u8>,
    pub signature: Signature,
    pub expiry: Expiry,
}

/// Compile a v0 message, sign it, serialize it, and check the size limit.
pub fn build_and_sign(
    payer: &Keypair,
    mut ixs: Vec<Instruction>,
    alts: &[AddressLookupTableAccount],
    recent: &Recent,
    extra_signers: &[&Keypair],
) -> Result<BuiltTx, TxError> {
    let blockhash = match recent {
        Recent::Blockhash { hash, .. } => *hash,
        Recent::Nonce { account, authority, value } => {
            ixs.insert(0, advance_nonce(account, authority));
            *value
        }
    };
    let msg = v0::Message::try_compile(&payer.pubkey(), &ixs, alts, blockhash).map_err(|e| TxError::Compile(e.to_string()))?;
    let mut signers: Vec<&dyn Signer> = vec![payer];
    signers.extend(extra_signers.iter().map(|k| *k as &dyn Signer));
    let tx = VersionedTransaction::try_new(VersionedMessage::V0(msg), signers.as_slice()).map_err(|e| TxError::Sign(e.to_string()))?;
    let bytes = wincode::serialize(&tx).map_err(|e| TxError::Serialize(e.to_string()))?;
    if bytes.len() > MAX_TX_SIZE {
        return Err(TxError::TooLarge(bytes.len()));
    }
    let signature = tx.signatures[0];
    Ok(BuiltTx { tx, bytes, signature, expiry: recent.expiry() })
}

/// Compile without signing (all-zero signatures), for simulation with signature
/// verification off: paper trading as a funded identity whose key we do not hold.
pub fn build_unsigned(payer: &Pubkey, ixs: Vec<Instruction>, alts: &[AddressLookupTableAccount], recent: &Recent) -> Result<BuiltTx, TxError> {
    let blockhash = match recent {
        Recent::Blockhash { hash, .. } => *hash,
        Recent::Nonce { .. } => return Err(TxError::Compile("durable nonces need a signer".into())),
    };
    let msg = v0::Message::try_compile(payer, &ixs, alts, blockhash).map_err(|e| TxError::Compile(e.to_string()))?;
    let tx = VersionedTransaction { signatures: vec![Signature::default(); msg.header.num_required_signatures as usize], message: VersionedMessage::V0(msg) };
    let bytes = wincode::serialize(&tx).map_err(|e| TxError::Serialize(e.to_string()))?;
    if bytes.len() > MAX_TX_SIZE {
        return Err(TxError::TooLarge(bytes.len()));
    }
    Ok(BuiltTx { signature: Signature::default(), tx, bytes, expiry: recent.expiry() })
}

/// A durable nonce account (80 bytes: version, state, authority, nonce, fee calculator).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NonceAccount {
    pub authority: Pubkey,
    pub nonce: Hash,
    pub lamports_per_signature: u64,
}

pub fn parse_nonce(data: &[u8]) -> Option<NonceAccount> {
    if data.len() < 80 {
        return None;
    }
    let state = u32::from_le_bytes(data[4..8].try_into().ok()?);
    if state != 1 {
        return None; // uninitialized
    }
    Some(NonceAccount {
        authority: Pubkey::new_from_array(data[8..40].try_into().ok()?),
        nonce: Hash::new_from_array(data[40..72].try_into().ok()?),
        lamports_per_signature: u64::from_le_bytes(data[72..80].try_into().ok()?),
    })
}

/// An address lookup table: 56-byte header, then 32-byte addresses.
pub fn parse_lookup_table(key: Pubkey, data: &[u8]) -> Option<AddressLookupTableAccount> {
    const META: usize = 56;
    if data.len() < META || u32::from_le_bytes(data[0..4].try_into().ok()?) != 1 {
        return None;
    }
    let addresses = data[META..].chunks_exact(32).map(|c| Pubkey::new_from_array(c.try_into().expect("32"))).collect();
    Some(AddressLookupTableAccount { key, addresses })
}

#[cfg(test)]
mod tests {
    use super::*;
    use solana_pubkey_v3::Pubkey as P3;

    fn p3(k: &Pubkey) -> P3 {
        P3::new_from_array(k.to_bytes())
    }

    fn same(ours: &Instruction, theirs: &solana_instruction_v3_shim::Ix) {
        assert_eq!(ours.program_id.to_bytes(), theirs.program_id, "program");
        assert_eq!(ours.data, theirs.data, "data");
        let a: Vec<_> = ours.accounts.iter().map(|m| (m.pubkey.to_bytes(), m.is_signer, m.is_writable)).collect();
        assert_eq!(a, theirs.accounts, "accounts");
    }

    /// Flattens a v3 instruction so tests need not name the v3 instruction crate.
    mod solana_instruction_v3_shim {
        pub struct Ix {
            pub program_id: [u8; 32],
            pub data: Vec<u8>,
            pub accounts: Vec<([u8; 32], bool, bool)>,
        }
        macro_rules! from_v3 {
            ($ix:expr) => {{
                let ix = $ix;
                crate::tx::tests::solana_instruction_v3_shim::Ix {
                    program_id: ix.program_id.to_bytes(),
                    data: ix.data.clone(),
                    accounts: ix.accounts.iter().map(|m| (m.pubkey.to_bytes(), m.is_signer, m.is_writable)).collect(),
                }
            }};
        }
        pub(crate) use from_v3;
    }
    use solana_instruction_v3_shim::from_v3;

    #[test]
    fn encodings_match_the_official_crates() {
        let a = Keypair::new().pubkey();
        let b = Keypair::new().pubkey();
        let mint = Keypair::new().pubkey();
        use solana_compute_budget_interface::ComputeBudgetInstruction as Cb;
        same(&set_compute_unit_limit(200_000), &from_v3!(Cb::set_compute_unit_limit(200_000)));
        same(&set_compute_unit_price(12_345), &from_v3!(Cb::set_compute_unit_price(12_345)));
        use solana_system_interface::instruction as sys;
        same(&transfer(&a, &b, 42), &from_v3!(sys::transfer(&p3(&a), &p3(&b), 42)));
        same(&advance_nonce(&a, &b), &from_v3!(sys::advance_nonce_account(&p3(&a), &p3(&b))));
        same(&create_account(&a, &b, 1_500_000, 80, &SYSTEM_PROGRAM), &from_v3!(sys::create_account(&p3(&a), &p3(&b), 1_500_000, 80, &p3(&SYSTEM_PROGRAM))));
        let init = sys::create_nonce_account(&p3(&a), &p3(&b), &p3(&mint), 1_500_000);
        same(&initialize_nonce(&b, &mint), &from_v3!(&init[1]));
        use spl_associated_token_account_interface::instruction as ata_ix;
        for program in [crate::consts::TOKEN_PROGRAM, crate::consts::TOKEN_2022_PROGRAM] {
            same(
                &create_ata_idempotent(&a, &b, &mint, &program),
                &from_v3!(ata_ix::create_associated_token_account_idempotent(&p3(&a), &p3(&b), &p3(&mint), &p3(&program))),
            );
        }
    }

    #[test]
    fn builds_signs_and_nonce_comes_first() {
        let payer = Keypair::new();
        let to = Keypair::new().pubkey();
        let nonce_acc = Keypair::new().pubkey();
        let value = Hash::new_from_array([7; 32]);
        let recent = Recent::Nonce { account: nonce_acc, authority: payer.pubkey(), value };
        let built = build_and_sign(&payer, vec![set_compute_unit_limit(50_000), transfer(&payer.pubkey(), &to, 1)], &[], &recent, &[]).unwrap();
        let VersionedMessage::V0(msg) = &built.tx.message else { panic!("v0") };
        assert_eq!(msg.recent_blockhash, value, "nonce value is the recent blockhash");
        let first = &msg.instructions[0];
        assert_eq!(msg.account_keys[first.program_id_index as usize], SYSTEM_PROGRAM);
        assert_eq!(first.data, 4u32.to_le_bytes(), "advance_nonce is instruction 0");
        assert!(built.signature.verify(payer.pubkey().as_array(), &built.tx.message.serialize()), "signature verifies");
        assert_eq!(built.expiry, Expiry::DurableNonce { account: nonce_acc.to_string(), nonce: value.to_string() });
        let back: VersionedTransaction = wincode::deserialize(&built.bytes).unwrap();
        assert_eq!(back, built.tx);
    }

    #[test]
    fn rejects_oversized_transactions() {
        let payer = Keypair::new();
        let ixs: Vec<_> = (0..40).map(|_| transfer(&payer.pubkey(), &Keypair::new().pubkey(), 1)).collect();
        let recent = Recent::Blockhash { hash: Hash::new_from_array([1; 32]), last_valid_block_height: 10 };
        assert!(matches!(build_and_sign(&payer, ixs, &[], &recent, &[]), Err(TxError::TooLarge(_))));
    }

    #[test]
    fn parses_nonce_and_lookup_tables() {
        let auth = Keypair::new().pubkey();
        let mut data = vec![1, 0, 0, 0, 1, 0, 0, 0];
        data.extend(auth.to_bytes());
        data.extend([9u8; 32]);
        data.extend(5000u64.to_le_bytes());
        let n = parse_nonce(&data).unwrap();
        assert_eq!((n.authority, n.nonce, n.lamports_per_signature), (auth, Hash::new_from_array([9; 32]), 5000));
        data[4] = 0;
        assert!(parse_nonce(&data).is_none(), "uninitialized");
        let mut alt = vec![0u8; 56];
        alt[0] = 1;
        alt.extend([3u8; 32]);
        alt.extend([4u8; 32]);
        let t = parse_lookup_table(auth, &alt).unwrap();
        assert_eq!(t.addresses, vec![Pubkey::new_from_array([3; 32]), Pubkey::new_from_array([4; 32])]);
    }
}
