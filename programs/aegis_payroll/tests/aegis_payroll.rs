use anchor_lang::prelude::{AccountDeserialize, Clock, Pubkey};
use anchor_lang::{InstructionData, ToAccountMetas};
use litesvm::LiteSVM;
use solana_keypair::Keypair;
use solana_message::{Instruction, Message};
use solana_signer::Signer;
use solana_transaction::Transaction;

use aegis_payroll::{accounts, instruction, PayrollStream, StreamStatus};

const LAMPORTS_PER_SOL: u64 = 1_000_000_000;
const SYSTEM_PROGRAM_ID: Pubkey = Pubkey::new_from_array([0u8; 32]);

fn program_id() -> Pubkey {
    Pubkey::new_from_array(aegis_payroll::ID.to_bytes())
}

fn to_svm_pubkey(pk: anchor_lang::prelude::Pubkey) -> Pubkey {
    Pubkey::new_from_array(pk.to_bytes())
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

fn derive_stream_pda(employer: &Pubkey, stream_id: u64) -> (Pubkey, u8) {
    Pubkey::find_program_address(
        &[b"stream", employer.as_ref(), &stream_id.to_le_bytes()],
        &program_id(),
    )
}

fn derive_vault_pda(stream: &Pubkey) -> (Pubkey, u8) {
    Pubkey::find_program_address(&[b"vault", stream.as_ref()], &program_id())
}

fn build_ix(accounts: impl ToAccountMetas, data: impl InstructionData) -> Instruction {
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

fn send_ix(
    svm: &mut LiteSVM,
    ix: Instruction,
    payer: &Keypair,
    signers: &[&Keypair],
) -> Result<(), String> {
    let blockhash = svm.latest_blockhash();
    let msg = Message::new(&[ix], Some(&payer.pubkey()));
    let tx = Transaction::new(signers, msg, blockhash);
    svm.send_transaction(tx)
        .map(|_| ())
        .map_err(|e| format!("{:?}", e))
}

fn set_clock(svm: &mut LiteSVM, unix_timestamp: i64) {
    let mut clock: Clock = svm.get_sysvar();
    clock.unix_timestamp = unix_timestamp;
    svm.set_sysvar(&clock);
}

fn fetch_stream(svm: &LiteSVM, stream_pda: &Pubkey) -> PayrollStream {
    let acc = svm
        .get_account(stream_pda)
        .expect("Stream account not found");
    let mut data: &[u8] = &acc.data;
    PayrollStream::try_deserialize(&mut data).expect("Failed to deserialize PayrollStream")
}

fn create_default_stream(
    svm: &mut LiteSVM,
    employer: &Keypair,
    worker: &Keypair,
    agent: &Keypair,
    stream_id: u64,
    amount_lamports: u64,
    bonus_lamports: u64,
    start_ts: i64,
    bonus_deadline: i64,
    unlock_ts: i64,
) -> (Pubkey, Pubkey) {
    let (stream_pda, _) = derive_stream_pda(&employer.pubkey(), stream_id);
    let (vault_pda, _) = derive_vault_pda(&stream_pda);

    let ix = build_ix(
        accounts::CreateStream {
            employer: employer.pubkey(),
            worker: worker.pubkey(),
            agent_authority: agent.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::CreateStream {
            stream_id,
            amount_lamports,
            bonus_lamports,
            start_timestamp: start_ts,
            bonus_deadline,
            unlock_timestamp: unlock_ts,
            crash_threshold_bps: 1_500,
            auto_hedge_usdc: true,
            task_spec_hash: [0xAB; 32],
        },
    );
    send_ix(svm, ix, employer, &[employer]).expect("create_stream failed");
    (stream_pda, vault_pda)
}

#[test]
fn test_idle_worker_blocked_during_crash() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 20 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 2 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    let (stream_pda, vault_pda) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        1,
        10 * LAMPORTS_PER_SOL,
        0,
        1_000_000,
        2_000_000,
        3_000_000,
    );

    // Crash hits mid-month, worker has 0% verified work
    set_clock(&mut svm, 1_500_000);
    let ix_release = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: agent.pubkey(),
            worker: worker.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 2_000,
            stress_score: 85,
        },
    );
    let res = send_ix(&mut svm, ix_release, &agent, &[&agent]);
    assert!(res.is_err(), "Idle worker with 0% work must be blocked");

    // Employer reclaims 100% via cancel_stream
    let employer_before = svm.get_balance(&employer.pubkey()).unwrap();
    let ix_cancel = build_ix(
        accounts::CancelStream {
            employer: employer.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::CancelStream {},
    );
    send_ix(&mut svm, ix_cancel, &employer, &[&employer]).unwrap();
    let employer_after = svm.get_balance(&employer.pubkey()).unwrap();
    assert!(employer_after > employer_before + 9 * LAMPORTS_PER_SOL);
    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), 0);
}

#[test]
fn test_fast_worker_early_completion_bonus() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 20 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&worker.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    let base = 10 * LAMPORTS_PER_SOL;
    let bonus = 2 * LAMPORTS_PER_SOL;
    let bonus_deadline = 2_000_000;
    let (stream_pda, vault_pda) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        2,
        base,
        bonus,
        1_000_000,
        bonus_deadline,
        3_000_000,
    );

    // Worker submits 100% 10 days before bonus_deadline
    set_clock(&mut svm, bonus_deadline - 864_000);
    let ix_submit = build_ix(
        accounts::SubmitWorkProof {
            worker: worker.pubkey(),
            stream: stream_pda,
        },
        instruction::SubmitWorkProof {
            proof_hash: [0x11; 32],
            claimed_bps: 10_000,
        },
    );
    send_ix(&mut svm, ix_submit, &worker, &[&worker]).unwrap();

    // Agent approves 10000 bps
    let ix_approve = build_ix(
        accounts::ApproveWorkProof {
            approver: agent.pubkey(),
            stream: stream_pda,
        },
        instruction::ApproveWorkProof {
            approved_bps: 10_000,
        },
    );
    send_ix(&mut svm, ix_approve, &agent, &[&agent]).unwrap();

    // Claim final payout
    let worker_before = svm.get_balance(&worker.pubkey()).unwrap();
    let ix_claim = build_ix(
        accounts::ClaimRemainingOrFinalPayout {
            worker: worker.pubkey(),
            employer: employer.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::ClaimRemainingOrFinalPayout {},
    );
    send_ix(&mut svm, ix_claim, &worker, &[&worker]).unwrap();

    let worker_after = svm.get_balance(&worker.pubkey()).unwrap();
    assert!(
        worker_after >= worker_before + base + bonus - 10_000,
        "Worker should receive 100% base + bonus_lamports"
    );
    let stream = fetch_stream(&svm, &stream_pda);
    assert_eq!(stream.status, StreamStatus::Completed);
}

#[test]
fn test_late_completion_refunds_bonus_to_employer() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 20 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&worker.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    let base = 10 * LAMPORTS_PER_SOL;
    let bonus = 2 * LAMPORTS_PER_SOL;
    let bonus_deadline = 2_000_000;
    let (stream_pda, vault_pda) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        3,
        base,
        bonus,
        1_000_000,
        bonus_deadline,
        3_000_000,
    );

    // Worker submits AFTER bonus_deadline
    set_clock(&mut svm, bonus_deadline + 100);
    let ix_submit = build_ix(
        accounts::SubmitWorkProof {
            worker: worker.pubkey(),
            stream: stream_pda,
        },
        instruction::SubmitWorkProof {
            proof_hash: [0x22; 32],
            claimed_bps: 10_000,
        },
    );
    send_ix(&mut svm, ix_submit, &worker, &[&worker]).unwrap();

    let ix_approve = build_ix(
        accounts::ApproveWorkProof {
            approver: employer.pubkey(),
            stream: stream_pda,
        },
        instruction::ApproveWorkProof {
            approved_bps: 10_000,
        },
    );
    send_ix(&mut svm, ix_approve, &employer, &[&employer]).unwrap();

    let worker_before = svm.get_balance(&worker.pubkey()).unwrap();
    let employer_before = svm.get_balance(&employer.pubkey()).unwrap();

    let ix_claim = build_ix(
        accounts::ClaimRemainingOrFinalPayout {
            worker: worker.pubkey(),
            employer: employer.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::ClaimRemainingOrFinalPayout {},
    );
    send_ix(&mut svm, ix_claim, &worker, &[&worker]).unwrap();

    let worker_after = svm.get_balance(&worker.pubkey()).unwrap();
    let employer_after = svm.get_balance(&employer.pubkey()).unwrap();

    assert!(worker_after >= worker_before + base - 10_000);
    assert!(worker_after < worker_before + base + bonus);
    assert_eq!(employer_after, employer_before + bonus);
}

#[test]
fn test_post_crash_continuation_to_100_percent() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 20 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&worker.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 1 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    let base = 10 * LAMPORTS_PER_SOL;
    let (stream_pda, vault_pda) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        4,
        base,
        0,
        1_000_000,
        2_000_000,
        3_000_000,
    );

    // Approve 20% (2000 bps)
    let ix_approve_20 = build_ix(
        accounts::ApproveWorkProof {
            approver: agent.pubkey(),
            stream: stream_pda,
        },
        instruction::ApproveWorkProof { approved_bps: 2_000 },
    );
    send_ix(&mut svm, ix_approve_20, &agent, &[&agent]).unwrap();

    // Crash releases 20% (2 SOL)
    let worker_before = svm.get_balance(&worker.pubkey()).unwrap();
    let ix_release = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: agent.pubkey(),
            worker: worker.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 1_800,
            stress_score: 75,
        },
    );
    send_ix(&mut svm, ix_release, &agent, &[&agent]).unwrap();
    let worker_mid = svm.get_balance(&worker.pubkey()).unwrap();
    assert_eq!(worker_mid, worker_before + 2 * LAMPORTS_PER_SOL);

    let stream = fetch_stream(&svm, &stream_pda);
    assert_eq!(stream.status, StreamStatus::EarlyReleased);
    assert_eq!(stream.released_lamports, 2 * LAMPORTS_PER_SOL);

    // Worker finishes remaining 80%
    let ix_approve_100 = build_ix(
        accounts::ApproveWorkProof {
            approver: employer.pubkey(),
            stream: stream_pda,
        },
        instruction::ApproveWorkProof {
            approved_bps: 10_000,
        },
    );
    send_ix(&mut svm, ix_approve_100, &employer, &[&employer]).unwrap();

    let ix_claim = build_ix(
        accounts::ClaimRemainingOrFinalPayout {
            worker: worker.pubkey(),
            employer: employer.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::ClaimRemainingOrFinalPayout {},
    );
    send_ix(&mut svm, ix_claim, &worker, &[&worker]).unwrap();

    let worker_final = svm.get_balance(&worker.pubkey()).unwrap();
    assert!(worker_final >= worker_before + base - 10_000);
    assert_eq!(fetch_stream(&svm, &stream_pda).status, StreamStatus::Completed);
}

#[test]
fn test_monotonic_replay_protection() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 20 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 2 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    let (stream_pda, vault_pda) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        5,
        10 * LAMPORTS_PER_SOL,
        0,
        1_000_000,
        2_000_000,
        3_000_000,
    );

    let ix_approve = build_ix(
        accounts::ApproveWorkProof {
            approver: agent.pubkey(),
            stream: stream_pda,
        },
        instruction::ApproveWorkProof { approved_bps: 5_000 },
    );
    send_ix(&mut svm, ix_approve, &agent, &[&agent]).unwrap();

    let ix_release_1 = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: agent.pubkey(),
            worker: worker.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 2_000,
            stress_score: 90,
        },
    );
    send_ix(&mut svm, ix_release_1, &agent, &[&agent]).unwrap();

    // Second call with same verified_work_bps must fail with NothingNewToRelease
    let ix_release_2 = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: agent.pubkey(),
            worker: worker.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 2_000,
            stress_score: 90,
        },
    );
    let res = send_ix(&mut svm, ix_release_2, &agent, &[&agent]);
    assert!(res.is_err(), "Replay emergency release must fail");
}

#[test]
fn test_optimistic_48h_auto_vesting_and_dispute_freeze() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 30 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&worker.pubkey(), 2 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 2 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    // Stream A: Uncontested work proof auto-vests after 48h (172_800s)
    let (stream_a, vault_a) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        6,
        10 * LAMPORTS_PER_SOL,
        0,
        1_000_000,
        2_000_000,
        3_000_000,
    );

    let ix_submit_a = build_ix(
        accounts::SubmitWorkProof {
            worker: worker.pubkey(),
            stream: stream_a,
        },
        instruction::SubmitWorkProof {
            proof_hash: [0x33; 32],
            claimed_bps: 4_000,
        },
    );
    send_ix(&mut svm, ix_submit_a, &worker, &[&worker]).unwrap();

    // Advance 48h + 1s
    set_clock(&mut svm, 1_000_000 + 172_801);
    let worker_before = svm.get_balance(&worker.pubkey()).unwrap();
    let ix_release_a = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: agent.pubkey(),
            worker: worker.pubkey(),
            stream: stream_a,
            vault: vault_a,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 2_000,
            stress_score: 80,
        },
    );
    send_ix(&mut svm, ix_release_a, &agent, &[&agent]).unwrap();
    assert_eq!(
        svm.get_balance(&worker.pubkey()).unwrap(),
        worker_before + 4 * LAMPORTS_PER_SOL
    );

    // Stream B: Employer raises dispute within 48h -> freezes pending work
    let (stream_b, vault_b) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        7,
        10 * LAMPORTS_PER_SOL,
        0,
        1_000_000,
        2_000_000,
        3_000_000,
    );
    let ix_submit_b = build_ix(
        accounts::SubmitWorkProof {
            worker: worker.pubkey(),
            stream: stream_b,
        },
        instruction::SubmitWorkProof {
            proof_hash: [0x44; 32],
            claimed_bps: 4_000,
        },
    );
    send_ix(&mut svm, ix_submit_b, &worker, &[&worker]).unwrap();

    let ix_dispute = build_ix(
        accounts::RaiseDispute {
            employer: employer.pubkey(),
            stream: stream_b,
        },
        instruction::RaiseDispute {},
    );
    send_ix(&mut svm, ix_dispute, &employer, &[&employer]).unwrap();

    set_clock(&mut svm, 1_000_000 + 172_801 + 200_000);
    let ix_release_b = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: agent.pubkey(),
            worker: worker.pubkey(),
            stream: stream_b,
            vault: vault_b,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 2_000,
            stress_score: 80,
        },
    );
    let res_b = send_ix(&mut svm, ix_release_b, &agent, &[&agent]);
    assert!(res_b.is_err(), "Disputed pending work must remain frozen");
}

#[test]
fn test_unauthorized_and_sub_threshold_rejections() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();
    let attacker = Keypair::new();

    svm.airdrop(&employer.pubkey(), 20 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&agent.pubkey(), 2 * LAMPORTS_PER_SOL).unwrap();
    svm.airdrop(&attacker.pubkey(), 2 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    let (stream_pda, vault_pda) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        8,
        10 * LAMPORTS_PER_SOL,
        0,
        1_000_000,
        2_000_000,
        3_000_000,
    );

    // Wrong signer for approve_work_proof
    let ix_bad_approve = build_ix(
        accounts::ApproveWorkProof {
            approver: attacker.pubkey(),
            stream: stream_pda,
        },
        instruction::ApproveWorkProof { approved_bps: 5_000 },
    );
    assert!(send_ix(&mut svm, ix_bad_approve, &attacker, &[&attacker]).is_err());

    // Approve legitimately, then test sub-threshold drawdown
    let ix_approve = build_ix(
        accounts::ApproveWorkProof {
            approver: agent.pubkey(),
            stream: stream_pda,
        },
        instruction::ApproveWorkProof { approved_bps: 5_000 },
    );
    send_ix(&mut svm, ix_approve, &agent, &[&agent]).unwrap();

    let ix_sub_threshold = build_ix(
        accounts::AgentEmergencyRelease {
            agent_authority: agent.pubkey(),
            worker: worker.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::AgentEmergencyRelease {
            observed_drawdown_bps: 1_000, // < 1500
            stress_score: 50,
        },
    );
    assert!(send_ix(&mut svm, ix_sub_threshold, &agent, &[&agent]).is_err());
}

#[test]
fn test_cancel_stream_rent_and_vault_reclaim() {
    let mut svm = setup_svm();
    let employer = Keypair::new();
    let worker = Keypair::new();
    let agent = Keypair::new();

    svm.airdrop(&employer.pubkey(), 20 * LAMPORTS_PER_SOL).unwrap();
    set_clock(&mut svm, 1_000_000);

    let (stream_pda, vault_pda) = create_default_stream(
        &mut svm,
        &employer,
        &worker,
        &agent,
        9,
        10 * LAMPORTS_PER_SOL,
        2 * LAMPORTS_PER_SOL,
        1_000_000,
        2_000_000,
        3_000_000,
    );

    let employer_before = svm.get_balance(&employer.pubkey()).unwrap();
    let ix_cancel = build_ix(
        accounts::CancelStream {
            employer: employer.pubkey(),
            stream: stream_pda,
            vault: vault_pda,
            system_program: SYSTEM_PROGRAM_ID,
        },
        instruction::CancelStream {},
    );
    send_ix(&mut svm, ix_cancel, &employer, &[&employer]).unwrap();

    let employer_after = svm.get_balance(&employer.pubkey()).unwrap();
    assert!(employer_after > employer_before + 12 * LAMPORTS_PER_SOL);
    assert_eq!(svm.get_balance(&vault_pda).unwrap_or(0), 0);
    assert!(svm.get_account(&stream_pda).is_none());
}
