use anchor_lang::prelude::*;
use anchor_lang::system_program;

declare_id!("14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH");

pub const DISPUTE_WINDOW_SECONDS: i64 = 172_800; // 48 hours
pub const MAX_BPS: u16 = 10_000;

#[program]
pub mod aegis_payroll {
    use super::*;

    /// Initializes a new PayrollStream PDA and funds the associated SOL vault PDA
    /// with `amount_lamports + bonus_lamports`.
    pub fn create_stream(
        ctx: Context<CreateStream>,
        stream_id: u64,
        amount_lamports: u64,
        bonus_lamports: u64,
        start_timestamp: i64,
        bonus_deadline: i64,
        unlock_timestamp: i64,
        crash_threshold_bps: u16,
        auto_hedge_usdc: bool,
        task_spec_hash: [u8; 32],
    ) -> Result<()> {
        require!(amount_lamports > 0, AegisError::InvalidAmount);
        require!(crash_threshold_bps > 0, AegisError::InvalidThreshold);
        require!(
            start_timestamp <= bonus_deadline
                && bonus_deadline <= unlock_timestamp
                && unlock_timestamp > start_timestamp,
            AegisError::InvalidTimeRange
        );

        let total_deposit = amount_lamports
            .checked_add(bonus_lamports)
            .ok_or(AegisError::MathOverflow)?;

        let stream = &mut ctx.accounts.stream;
        stream.employer = ctx.accounts.employer.key();
        stream.worker = ctx.accounts.worker.key();
        stream.agent_authority = ctx.accounts.agent_authority.key();
        stream.stream_id = stream_id;
        stream.amount_lamports = amount_lamports;
        stream.bonus_lamports = bonus_lamports;
        stream.released_lamports = 0;
        stream.start_timestamp = start_timestamp;
        stream.bonus_deadline = bonus_deadline;
        stream.unlock_timestamp = unlock_timestamp;
        stream.crash_threshold_bps = crash_threshold_bps;
        stream.verified_work_bps = 0;
        stream.pending_work_bps = 0;
        stream.work_submitted_at = 0;
        stream.dispute_window_ends_at = 0;
        stream.disputed = false;
        stream.auto_hedge_usdc = auto_hedge_usdc;
        stream.task_spec_hash = task_spec_hash;
        stream.work_proof_hash = [0u8; 32];
        stream.status = StreamStatus::Active;
        stream.bump = ctx.bumps.stream;
        stream.vault_bump = ctx.bumps.vault;

        let cpi_ctx = CpiContext::new(
            ctx.accounts.system_program.key(),
            system_program::Transfer {
                from: ctx.accounts.employer.to_account_info(),
                to: ctx.accounts.vault.to_account_info(),
            },
        );
        system_program::transfer(cpi_ctx, total_deposit)?;

        Ok(())
    }

    /// Worker submits a work proof hash and claimed completion bps, opening a 48h dispute window.
    pub fn submit_work_proof(
        ctx: Context<SubmitWorkProof>,
        proof_hash: [u8; 32],
        claimed_bps: u16,
    ) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(
            stream.status == StreamStatus::Active || stream.status == StreamStatus::EarlyReleased,
            AegisError::StreamNotActive
        );
        require!(
            claimed_bps > stream.verified_work_bps && claimed_bps <= MAX_BPS,
            AegisError::InvalidWorkBps
        );

        let now = Clock::get()?.unix_timestamp;
        require!(now >= stream.start_timestamp, AegisError::StreamNotStarted);

        let dispute_ends = now
            .checked_add(DISPUTE_WINDOW_SECONDS)
            .ok_or(AegisError::MathOverflow)?;

        stream.work_proof_hash = proof_hash;
        stream.pending_work_bps = claimed_bps;
        stream.work_submitted_at = now;
        stream.dispute_window_ends_at = dispute_ends;
        stream.disputed = false;

        Ok(())
    }

    /// Employer or authorized QA agent approves work proof, promoting verified_work_bps.
    pub fn approve_work_proof(
        ctx: Context<ApproveWorkProof>,
        approved_bps: u16,
    ) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(
            stream.status == StreamStatus::Active || stream.status == StreamStatus::EarlyReleased,
            AegisError::StreamNotActive
        );

        let signer_key = ctx.accounts.approver.key();
        require!(
            signer_key == stream.employer || signer_key == stream.agent_authority,
            AegisError::UnauthorizedApprover
        );
        require!(
            approved_bps <= MAX_BPS && approved_bps >= stream.verified_work_bps,
            AegisError::InvalidWorkBps
        );

        stream.verified_work_bps = approved_bps;
        stream.pending_work_bps = 0;
        stream.dispute_window_ends_at = 0;
        stream.disputed = false;

        emit!(WorkVerified {
            stream: stream.key(),
            approver: signer_key,
            verified_work_bps: approved_bps,
            timestamp: Clock::get()?.unix_timestamp,
        });

        Ok(())
    }

    /// Employer raises a dispute within the 48h window to freeze optimistic auto-vesting.
    pub fn raise_dispute(ctx: Context<RaiseDispute>) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(
            stream.status == StreamStatus::Active || stream.status == StreamStatus::EarlyReleased,
            AegisError::StreamNotActive
        );
        require!(
            stream.pending_work_bps > stream.verified_work_bps,
            AegisError::NoPendingWorkToDispute
        );

        let now = Clock::get()?.unix_timestamp;
        require!(
            now <= stream.dispute_window_ends_at,
            AegisError::DisputeWindowExpired
        );

        stream.disputed = true;
        Ok(())
    }

    /// Autonomous agent emergency release when observed drawdown breaches crash_threshold_bps.
    /// Enforces monotonic payout accounting and promotes uncontested 48h pending work.
    pub fn agent_emergency_release(
        ctx: Context<AgentEmergencyRelease>,
        observed_drawdown_bps: u16,
        stress_score: u8,
    ) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(
            stream.status == StreamStatus::Active || stream.status == StreamStatus::EarlyReleased,
            AegisError::StreamNotActive
        );
        require!(
            observed_drawdown_bps >= stream.crash_threshold_bps,
            AegisError::DrawdownBelowThreshold
        );

        let now = Clock::get()?.unix_timestamp;
        let mut effective_bps = stream.verified_work_bps;
        if stream.pending_work_bps > effective_bps
            && !stream.disputed
            && stream.dispute_window_ends_at > 0
            && now >= stream.dispute_window_ends_at
        {
            effective_bps = stream.pending_work_bps;
            stream.verified_work_bps = effective_bps;
            stream.pending_work_bps = 0;
            stream.dispute_window_ends_at = 0;
        }

        require!(effective_bps > 0, AegisError::NothingEarnedYet);

        let total_earned_u128 = (stream.amount_lamports as u128)
            .checked_mul(effective_bps as u128)
            .ok_or(AegisError::MathOverflow)?
            .checked_div(MAX_BPS as u128)
            .ok_or(AegisError::MathOverflow)?;
        let total_earned = u64::try_from(total_earned_u128).map_err(|_| AegisError::MathOverflow)?;

        let delta = total_earned
            .checked_sub(stream.released_lamports)
            .ok_or(AegisError::MathOverflow)?;
        require!(delta > 0, AegisError::NothingNewToRelease);

        let stream_key = stream.key();
        let vault_seeds: &[&[u8]] = &[b"vault", stream_key.as_ref(), &[stream.vault_bump]];
        let signer_seeds: &[&[&[u8]]] = &[vault_seeds];

        let cpi_ctx = CpiContext::new_with_signer(
            ctx.accounts.system_program.key(),
            system_program::Transfer {
                from: ctx.accounts.vault.to_account_info(),
                to: ctx.accounts.worker.to_account_info(),
            },
            signer_seeds,
        );
        system_program::transfer(cpi_ctx, delta)?;

        stream.released_lamports = stream
            .released_lamports
            .checked_add(delta)
            .ok_or(AegisError::MathOverflow)?;
        stream.status = StreamStatus::EarlyReleased;

        let retained_lamports = stream
            .amount_lamports
            .checked_sub(stream.released_lamports)
            .ok_or(AegisError::MathOverflow)?;

        emit!(EmergencyPayoutExecuted {
            stream: stream_key,
            worker: stream.worker,
            agent_authority: stream.agent_authority,
            earned_lamports: delta,
            retained_lamports,
            observed_drawdown_bps,
            stress_score,
            auto_hedge_usdc: stream.auto_hedge_usdc,
            timestamp: now,
        });

        Ok(())
    }

    /// Permissionless settlement of remaining base pay + early-completion bonus (if eligible).
    /// Refunds any unallocated bonus back to the employer.
    pub fn claim_remaining_or_final_payout(
        ctx: Context<ClaimRemainingOrFinalPayout>,
    ) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(
            stream.status == StreamStatus::Active || stream.status == StreamStatus::EarlyReleased,
            AegisError::StreamNotActive
        );

        let now = Clock::get()?.unix_timestamp;
        require!(
            stream.verified_work_bps == MAX_BPS || (now >= stream.unlock_timestamp && !stream.disputed),
            AegisError::FinalPayoutNotReady
        );

        let unpaid_base = stream
            .amount_lamports
            .checked_sub(stream.released_lamports)
            .ok_or(AegisError::MathOverflow)?;

        let bonus_earned = if stream.bonus_lamports > 0
            && stream.verified_work_bps == MAX_BPS
            && stream.work_submitted_at > 0
            && stream.work_submitted_at <= stream.bonus_deadline
        {
            stream.bonus_lamports
        } else {
            0
        };

        let worker_payout = unpaid_base
            .checked_add(bonus_earned)
            .ok_or(AegisError::MathOverflow)?;
        let unallocated_bonus = stream
            .bonus_lamports
            .checked_sub(bonus_earned)
            .ok_or(AegisError::MathOverflow)?;

        let stream_key = stream.key();
        let vault_seeds: &[&[u8]] = &[b"vault", stream_key.as_ref(), &[stream.vault_bump]];
        let signer_seeds: &[&[&[u8]]] = &[vault_seeds];

        if worker_payout > 0 {
            let cpi_worker = CpiContext::new_with_signer(
                ctx.accounts.system_program.key(),
                system_program::Transfer {
                    from: ctx.accounts.vault.to_account_info(),
                    to: ctx.accounts.worker.to_account_info(),
                },
                signer_seeds,
            );
            system_program::transfer(cpi_worker, worker_payout)?;
        }

        if unallocated_bonus > 0 {
            let cpi_employer = CpiContext::new_with_signer(
                ctx.accounts.system_program.key(),
                system_program::Transfer {
                    from: ctx.accounts.vault.to_account_info(),
                    to: ctx.accounts.employer.to_account_info(),
                },
                signer_seeds,
            );
            system_program::transfer(cpi_employer, unallocated_bonus)?;
        }

        stream.released_lamports = stream.amount_lamports;
        stream.status = StreamStatus::Completed;

        emit!(FinalPayoutSettled {
            stream: stream_key,
            worker: stream.worker,
            unpaid_base_lamports: unpaid_base,
            bonus_lamports: bonus_earned,
            refunded_bonus_lamports: unallocated_bonus,
            timestamp: now,
        });

        Ok(())
    }

    /// Employer cancels an Active or EarlyReleased stream, reclaiming all remaining vault SOL
    /// and closing the PayrollStream account to reclaim rent-exempt SOL.
    pub fn cancel_stream(ctx: Context<CancelStream>) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(
            stream.status == StreamStatus::Active || stream.status == StreamStatus::EarlyReleased,
            AegisError::StreamNotCancellable
        );

        let vault_balance = ctx.accounts.vault.lamports();
        if vault_balance > 0 {
            let stream_key = stream.key();
            let vault_seeds: &[&[u8]] = &[b"vault", stream_key.as_ref(), &[stream.vault_bump]];
            let signer_seeds: &[&[&[u8]]] = &[vault_seeds];

            let cpi_ctx = CpiContext::new_with_signer(
                ctx.accounts.system_program.key(),
                system_program::Transfer {
                    from: ctx.accounts.vault.to_account_info(),
                    to: ctx.accounts.employer.to_account_info(),
                },
                signer_seeds,
            );
            system_program::transfer(cpi_ctx, vault_balance)?;
        }

        stream.status = StreamStatus::Cancelled;
        Ok(())
    }
}

#[derive(Accounts)]
#[instruction(stream_id: u64)]
pub struct CreateStream<'info> {
    #[account(mut)]
    pub employer: Signer<'info>,

    /// CHECK: Worker pubkey recorded on the stream.
    pub worker: UncheckedAccount<'info>,

    /// CHECK: Autonomous agent authority pubkey recorded on the stream.
    pub agent_authority: UncheckedAccount<'info>,

    #[account(
        init,
        payer = employer,
        space = 8 + PayrollStream::INIT_SPACE,
        seeds = [b"stream", employer.key().as_ref(), &stream_id.to_le_bytes()],
        bump
    )]
    pub stream: Account<'info, PayrollStream>,

    /// CHECK: System-owned PDA vault holding escrowed SOL.
    #[account(
        mut,
        seeds = [b"vault", stream.key().as_ref()],
        bump
    )]
    pub vault: UncheckedAccount<'info>,

    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct SubmitWorkProof<'info> {
    pub worker: Signer<'info>,

    #[account(
        mut,
        has_one = worker,
    )]
    pub stream: Account<'info, PayrollStream>,
}

#[derive(Accounts)]
pub struct ApproveWorkProof<'info> {
    pub approver: Signer<'info>,

    #[account(mut)]
    pub stream: Account<'info, PayrollStream>,
}

#[derive(Accounts)]
pub struct RaiseDispute<'info> {
    pub employer: Signer<'info>,

    #[account(
        mut,
        has_one = employer,
    )]
    pub stream: Account<'info, PayrollStream>,
}

#[derive(Accounts)]
pub struct AgentEmergencyRelease<'info> {
    pub agent_authority: Signer<'info>,

    /// CHECK: Worker receiving the escrowed SOL.
    #[account(mut)]
    pub worker: UncheckedAccount<'info>,

    #[account(
        mut,
        has_one = agent_authority,
        has_one = worker,
    )]
    pub stream: Account<'info, PayrollStream>,

    /// CHECK: System-owned PDA vault holding escrowed SOL.
    #[account(
        mut,
        seeds = [b"vault", stream.key().as_ref()],
        bump = stream.vault_bump
    )]
    pub vault: UncheckedAccount<'info>,

    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct ClaimRemainingOrFinalPayout<'info> {
    /// CHECK: Worker receiving the escrowed SOL.
    #[account(mut)]
    pub worker: UncheckedAccount<'info>,

    /// CHECK: Employer receiving any unallocated bonus refund.
    #[account(mut)]
    pub employer: UncheckedAccount<'info>,

    #[account(
        mut,
        has_one = worker,
        has_one = employer,
    )]
    pub stream: Account<'info, PayrollStream>,

    /// CHECK: System-owned PDA vault holding escrowed SOL.
    #[account(
        mut,
        seeds = [b"vault", stream.key().as_ref()],
        bump = stream.vault_bump
    )]
    pub vault: UncheckedAccount<'info>,

    pub system_program: Program<'info, System>,
}

#[derive(Accounts)]
pub struct CancelStream<'info> {
    #[account(mut)]
    pub employer: Signer<'info>,

    #[account(
        mut,
        has_one = employer,
        close = employer
    )]
    pub stream: Account<'info, PayrollStream>,

    /// CHECK: System-owned PDA vault holding escrowed SOL.
    #[account(
        mut,
        seeds = [b"vault", stream.key().as_ref()],
        bump = stream.vault_bump
    )]
    pub vault: UncheckedAccount<'info>,

    pub system_program: Program<'info, System>,
}

#[account]
#[derive(InitSpace)]
pub struct PayrollStream {
    pub employer: Pubkey,
    pub worker: Pubkey,
    pub agent_authority: Pubkey,
    pub stream_id: u64,
    pub amount_lamports: u64,
    pub bonus_lamports: u64,
    pub released_lamports: u64,
    pub start_timestamp: i64,
    pub bonus_deadline: i64,
    pub unlock_timestamp: i64,
    pub crash_threshold_bps: u16,
    pub verified_work_bps: u16,
    pub pending_work_bps: u16,
    pub work_submitted_at: i64,
    pub dispute_window_ends_at: i64,
    pub disputed: bool,
    pub auto_hedge_usdc: bool,
    pub task_spec_hash: [u8; 32],
    pub work_proof_hash: [u8; 32],
    pub status: StreamStatus,
    pub bump: u8,
    pub vault_bump: u8,
}

#[derive(AnchorSerialize, AnchorDeserialize, Clone, Copy, PartialEq, Eq, InitSpace, Debug)]
pub enum StreamStatus {
    Active,
    EarlyReleased,
    Completed,
    Cancelled,
}

#[event]
pub struct WorkVerified {
    pub stream: Pubkey,
    pub approver: Pubkey,
    pub verified_work_bps: u16,
    pub timestamp: i64,
}

#[event]
pub struct EmergencyPayoutExecuted {
    pub stream: Pubkey,
    pub worker: Pubkey,
    pub agent_authority: Pubkey,
    pub earned_lamports: u64,
    pub retained_lamports: u64,
    pub observed_drawdown_bps: u16,
    pub stress_score: u8,
    pub auto_hedge_usdc: bool,
    pub timestamp: i64,
}

#[event]
pub struct FinalPayoutSettled {
    pub stream: Pubkey,
    pub worker: Pubkey,
    pub unpaid_base_lamports: u64,
    pub bonus_lamports: u64,
    pub refunded_bonus_lamports: u64,
    pub timestamp: i64,
}

#[error_code]
pub enum AegisError {
    #[msg("Amount must be greater than zero")]
    InvalidAmount,
    #[msg("Invalid timestamp range")]
    InvalidTimeRange,
    #[msg("Crash threshold bps must be greater than zero")]
    InvalidThreshold,
    #[msg("Payroll stream is not active")]
    StreamNotActive,
    #[msg("Payroll stream cannot be cancelled in its current status")]
    StreamNotCancellable,
    #[msg("Nothing earned yet")]
    NothingEarnedYet,
    #[msg("Nothing new to release")]
    NothingNewToRelease,
    #[msg("Observed drawdown is below crash threshold")]
    DrawdownBelowThreshold,
    #[msg("Invalid work basis points")]
    InvalidWorkBps,
    #[msg("Stream has not started yet")]
    StreamNotStarted,
    #[msg("Unauthorized work approver")]
    UnauthorizedApprover,
    #[msg("No pending work proof to dispute")]
    NoPendingWorkToDispute,
    #[msg("Dispute window has expired")]
    DisputeWindowExpired,
    #[msg("Final payout conditions not met")]
    FinalPayoutNotReady,
    #[msg("Arithmetic overflow or underflow")]
    MathOverflow,
}
