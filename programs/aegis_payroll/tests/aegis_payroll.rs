use anchor_lang::prelude::{Clock, Pubkey};
use anchor_lang::{InstructionData, ToAccountMetas};
use litesvm::LiteSVM;
use solana_keypair::Keypair;
use solana_message::{Instruction, Message};
use solana_signer::Signer;
use solana_transaction::Transaction;

use aegis_payroll::{accounts, instruction, PayrollStream, StreamStatus};

const LAMPORTS_PER_SOL: u64 = 1_000_000_000;

fn program_id() -> Pubkey {
    Pubkey::new_from_array(aegis_payroll::ID.to_bytes())
}

fn to_svm_pubkey(pk: anchor_lang::prelude::Pubkey) -> Pubkey {
    Pubkey::new_from_array(pk.to_bytes())
}

fn to_anchor_pubkey(pk: Pubkey) -> anchor_lang::prelude::Pubkey {
    anchor_lang::prelude::Pubkey::new_from_array(pk.to_bytes())
}

fn setup_svm() -> LiteSVM {
    let mut svm = LiteSVM::new();
    let so_path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../target/deploy/aegis_payroll.so"
    );
    svm.add_program_from_file(program_id(), so_path)
        .expect("Failed to load aegis_payroll.so; run `anchor build` first");
    svm
}

fn derive_stream_pda(employer: &Pubkey, worker: &Pubkey, stream_id: u64) -> (Pubkey, u8) {
    Pubkey::find_program_address(
        &[
            b"stream",
            employer.as_ref(),
            worker.as_ref(),
            &stream_id.to_le_bytes(),
        ],
        &program_id(),
    )
}

fn derive_vault_pda(stream: &Pubkey) -> (Pubkey, u8) {
    Pubkey::find_program_address(&[b"vault", stream.as_ref()], &program_id())
}

fn build_ix(
    accounts: impl ToAccountMetas,
    data: impl InstructionData,
) -> Instruction {
    let metas = accounts
        .to_account_metas(None)
        .into_iter()
        .map(|m| solana_message::AccountMeta {
            pubkey: to_svm_pubkey(m.pubkey),
            is_signer: m.is_signer,
            is_writable: m.is_writable,
        })
        .collect();
    Instruction {
        program_id: program_id(),
        accounts: metas,
        data: data.data(),
    }
}

fn send_tx(
    svm: &mut LiteSVM,
    ix: Instruction,
    payer: &Keypair,
    signers: &[&Keypair],
) -> Result<(), litesvm::types::FailedTransactionMetadata> {
    let blockhash = svm.latest_blockhash();
    let msg = Message::new_with_blockhash(&[ix], Some(&payer.pubkey()), &blockhash);
    let tx = Transaction::new(signers, msg, blockhash);
    svm.send_transaction(tx).map(|_| ())
}

fn create_test_stream(
    svm: &mut LiteSVM,
    employer: &Keypair,
    worker: &Keypair,
    agent: &Keypair,
    stream_id: u64,
    amount_lamports: u64,
    start_timestamp: i64,
    unlock_timestamp: i64,
    crash_threshold_bps: u16,
) -> (Pubkey, Pubkey) {
    let (stream_pda, _) = derive_stream_pda(&employer.pubkey(), &worker.pubkey(), stream_id);
    let (vault_pda, _) = derive_vault_pda(&stream_pda);

    let ix = build_ix(
        accounts::CreateStream {
            employer: to_anchor_pubkey(employer.pubkey()),
            worker: to_anchor_pubkey(worker.pubkey()),
            agent_authority: to_anchor_pubkey(agent.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::CreateStream {
            stream_id,
            amount_lamports,
            start_timestamp,
            unlock_timestamp,
            crash_threshold_bps,
        },
    );

    send_tx(svm, ix, employer, &[employer]).expect("create_stream should succeed");
    (stream_pda, vault_pda)
}

#[test]
fn test_scheduled_payout_after_timestamp_advance() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();
    let caller = Keypair::new();

    svm.airdrop(&employer.pubkey(), 10 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&caller.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();

    let amount = 2 * LAMPORTS_PER_SOL;
    let start_ts: i64 = 1_747_408_000;
    let unlock_ts: i64 = 1_750_000_000;
    let (stream_pda, vault_pda) =
        create_test_stream(&mut svm, &employer, &worker, &agent, 1, amount, start_ts, unlock_ts, 800);

    // Before unlock_timestamp: should fail
    let claim_ix_early = build_ix(
        accounts::ClaimScheduledPayout {
            worker: to_anchor_pubkey(worker.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::ClaimScheduledPayout {},
    );
    assert!(
        send_tx(&mut svm, claim_ix_early, &caller, &[&caller]).is_err(),
        "claim_scheduled_payout should fail before unlock_timestamp"
    );

    // Advance Clock sysvar past unlock_timestamp
    let mut clock = svm.get_sysvar::<Clock>();
    clock.unix_timestamp = unlock_ts + 10;
    svm.set_sysvar(&clock);
    svm.expire_blockhash();

    // Permissionless claim by `caller`
    let claim_ix = build_ix(
        accounts::ClaimScheduledPayout {
            worker: to_anchor_pubkey(worker.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::ClaimScheduledPayout {},
    );
    send_tx(&mut svm, claim_ix, &caller, &[&caller])
        .expect("claim_scheduled_payout should succeed after unlock_timestamp");

    assert_eq!(svm.get_balance(&worker.pubkey()).unwrap_or(0), amount);
    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), 0);

    let stream_acc = svm.get_account(&stream_pda).unwrap();
    let stream_data: PayrollStream =
        anchor_lang::AccountDeserialize::try_deserialize(&mut stream_acc.data.as_slice()).unwrap();
    assert!(stream_data.status == StreamStatus::ScheduledReleased);
}

#[test]
fn test_agent_emergency_release_on_crash() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 10 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();

    let amount = 3 * LAMPORTS_PER_SOL;
    let start_ts: i64 = 1_000_000;
    let unlock_ts: i64 = 2_000_000;
    // Advance clock past unlock_ts so 100% is earned
    let mut clock = svm.get_sysvar::<Clock>();
    clock.unix_timestamp = unlock_ts;
    svm.set_sysvar(&clock);

    let (stream_pda, vault_pda) = create_test_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        2,
        amount,
        start_ts,
        unlock_ts,
        750, // 7.5% crash threshold
    );

    let ix = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: to_anchor_pubkey(agent.pubkey()),
            worker: to_anchor_pubkey(worker.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 920,
            stress_score: 88,
        },
    );

    send_tx(&mut svm, ix, &agent, &[&agent])
        .expect("agent_emergency_release should succeed when drawdown >= threshold");

    assert_eq!(svm.get_balance(&worker.pubkey()).unwrap_or(0), amount);
    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), 0);

    let stream_acc = svm.get_account(&stream_pda).unwrap();
    let stream_data: PayrollStream =
        anchor_lang::AccountDeserialize::try_deserialize(&mut stream_acc.data.as_slice()).unwrap();
    assert!(stream_data.status == StreamStatus::EarlyReleased);
}

#[test]
fn test_agent_emergency_release_rejections() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();
    let impostor = Keypair::new();

    svm.airdrop(&employer.pubkey(), 10 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&impostor.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();

    let amount = 1 * LAMPORTS_PER_SOL;
    let (stream_pda, vault_pda) = create_test_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        3,
        amount,
        1_000_000,
        2_000_000_000,
        1000, // 10% threshold
    );

    // 1. Rejection when observed_drawdown_bps < crash_threshold_bps
    let low_drawdown_ix = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: to_anchor_pubkey(agent.pubkey()),
            worker: to_anchor_pubkey(worker.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 500,
            stress_score: 40,
        },
    );
    assert!(
        send_tx(&mut svm, low_drawdown_ix, &agent, &[&agent]).is_err(),
        "Should reject when observed_drawdown_bps < crash_threshold_bps"
    );

    // 2. Rejection when unauthorized signer calls agent_emergency_release
    let unauthorized_ix = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: to_anchor_pubkey(impostor.pubkey()),
            worker: to_anchor_pubkey(worker.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 1500,
            stress_score: 95,
        },
    );
    assert!(
        send_tx(&mut svm, unauthorized_ix, &impostor, &[&impostor]).is_err(),
        "Should reject unauthorized agent_authority"
    );

    // Vault should still hold the full amount
    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), amount);
}

#[test]
fn test_cancel_stream_refund_and_close() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 10 * LAMPORTS_PER_SOL).unwrap();
    let initial_balance = svm.get_balance(&employer.pubkey()).unwrap();

    let amount = 4 * LAMPORTS_PER_SOL;
    let (stream_pda, vault_pda) = create_test_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        4,
        amount,
        1_000_000,
        2_000_000_000,
        800,
    );

    let cancel_ix = build_ix(
        accounts::CancelStream {
            employer: to_anchor_pubkey(employer.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::CancelStream {},
    );

    send_tx(&mut svm, cancel_ix, &employer, &[&employer])
        .expect("cancel_stream should succeed for employer");

    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), 0);
    assert!(
        svm.get_account(&stream_pda).is_none()
            || svm.get_account(&stream_pda).unwrap().lamports == 0,
        "stream account should be closed"
    );

    // Employer should have received back the escrowed SOL + rent (minus tx fees)
    let final_balance = svm.get_balance(&employer.pubkey()).unwrap();
    assert!(
        final_balance > initial_balance - 1_000_000,
        "Employer should be refunded escrowed SOL and rent"
    );
}

#[test]
fn test_pro_rata_emergency_release_and_employer_reclaim() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 10 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    let employer_initial = svm.get_balance(&employer.pubkey()).unwrap();

    let amount = 1 * LAMPORTS_PER_SOL;
    let start_ts: i64 = 1_700_000_000;
    let thirty_days: i64 = 30 * 86_400;
    let unlock_ts: i64 = start_ts + thirty_days;

    let (stream_pda, vault_pda) = create_test_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        5,
        amount,
        start_ts,
        unlock_ts,
        800,
    );

    // Advance Clock to Day 15 (50% elapsed)
    let mut clock = svm.get_sysvar::<Clock>();
    clock.unix_timestamp = start_ts + (15 * 86_400);
    svm.set_sysvar(&clock);

    let emergency_ix = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: to_anchor_pubkey(agent.pubkey()),
            worker: to_anchor_pubkey(worker.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 1250,
            stress_score: 92,
        },
    );

    send_tx(&mut svm, emergency_ix, &agent, &[&agent])
        .expect("pro-rata agent_emergency_release should succeed");

    // Worker receives 50% (0.5 SOL), 0.5 SOL remains locked in vault
    let expected_half = LAMPORTS_PER_SOL / 2;
    assert_eq!(svm.get_balance(&worker.pubkey()).unwrap_or(0), expected_half);
    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), expected_half);

    let stream_acc = svm.get_account(&stream_pda).unwrap();
    let stream_data: PayrollStream =
        anchor_lang::AccountDeserialize::try_deserialize(&mut stream_acc.data.as_slice()).unwrap();
    assert!(stream_data.status == StreamStatus::EarlyReleased);
    assert_eq!(stream_data.released_lamports, expected_half);

    // Employer can cancel_stream after EarlyReleased to reclaim remaining 0.5 SOL unearned balance
    let cancel_ix = build_ix(
        accounts::CancelStream {
            employer: to_anchor_pubkey(employer.pubkey()),
            stream: to_anchor_pubkey(stream_pda),
            vault: to_anchor_pubkey(vault_pda),
            system_program: anchor_lang::system_program::ID,
        },
        instruction::CancelStream {},
    );

    send_tx(&mut svm, cancel_ix, &employer, &[&employer])
        .expect("employer should be able to reclaim unearned SOL after EarlyReleased");

    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), 0);
    let employer_final = svm.get_balance(&employer.pubkey()).unwrap();
    assert!(
        employer_final > employer_initial - expected_half - 1_000_000,
        "Employer should have reclaimed the 0.5 SOL unearned balance + rent"
    );
}
