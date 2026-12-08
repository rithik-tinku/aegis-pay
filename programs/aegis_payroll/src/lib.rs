use anchor_lang::prelude::*;
use anchor_lang::system_program;

declare_id!("14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH");

#[program]
pub mod aegis_payroll {
    use super::*;

    /// Initializes a new PayrollStream PDA and funds the associated SOL vault PDA.
    pub fn create_stream(
        ctx: Context<CreateStream>,
        stream_id: u64,
        amount_lamports: u64,
        start_timestamp: i64,
        unlock_timestamp: i64,
        crash_threshold_bps: u16,
    ) -> Result<()> {
        require!(amount_lamports > 0, AegisError::InvalidAmount);
        require!(unlock_timestamp > start_timestamp, AegisError::InvalidTimeRange);
        require!(crash_threshold_bps > 0, AegisError::InvalidThreshold);

        let stream = &mut ctx.accounts.stream;
        stream.employer = ctx.accounts.employer.key();
        stream.worker = ctx.accounts.worker.key();
        stream.agent_authority = ctx.accounts.agent_authority.key();
        stream.stream_id = stream_id;
        stream.amount_lamports = amount_lamports;
        stream.start_timestamp = start_timestamp;
        stream.unlock_timestamp = unlock_timestamp;
        stream.released_lamports = 0;
        stream.crash_threshold_bps = crash_threshold_bps;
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
        system_program::transfer(cpi_ctx, amount_lamports)?;

        Ok(())
    }

    /// Autonomous agent emergency release when observed drawdown breaches crash_threshold_bps.
    /// Transfers only pro-rata earned lamports to worker, leaving unearned SOL locked for employer.
    pub fn agent_emergency_release(
        ctx: Context<AgentEmergencyRelease>,
        observed_drawdown_bps: u16,
        stress_score: u8,
    ) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(stream.status == StreamStatus::Active, AegisError::StreamNotActive);
        require!(
            observed_drawdown_bps >= stream.crash_threshold_bps,
            AegisError::DrawdownBelowThreshold
        );

        let clock = Clock::get()?;
        let now = clock.unix_timestamp;
        require!(now > stream.start_timestamp, AegisError::NothingEarnedYet);

        let earned: u64 = if now >= stream.unlock_timestamp {
            stream.amount_lamports
        } else {
            let elapsed = (now - stream.start_timestamp) as u128;
            let duration = (stream.unlock_timestamp - stream.start_timestamp) as u128;
            (stream.amount_lamports as u128)
                .checked_mul(elapsed)
                .unwrap()
                .checked_div(duration)
                .unwrap() as u64
        };
        require!(earned > 0, AegisError::NothingEarnedYet);

        let retained = stream.amount_lamports.saturating_sub(earned);
        let stream_key = stream.key();
        let vault_seeds: &[&[u8]] = &[b"vault", stream_key.as_ref(), &[stream.vault_bump]];
        let signer_seeds = &[vault_seeds];

        let cpi_ctx = CpiContext::new_with_signer(
            ctx.accounts.system_program.key(),
            system_program::Transfer {
                from: ctx.accounts.vault.to_account_info(),
                to: ctx.accounts.worker.to_account_info(),
            },
            signer_seeds,
        );
        system_program::transfer(cpi_ctx, earned)?;

        stream.released_lamports = earned;
        stream.status = StreamStatus::EarlyReleased;

        emit!(EmergencyPayoutExecuted {
            stream: stream_key,
            worker: ctx.accounts.worker.key(),
            agent_authority: ctx.accounts.agent_authority.key(),
            earned_lamports: earned,
            retained_lamports: retained,
            observed_drawdown_bps,
            stress_score,
            timestamp: now,
        });

        Ok(())
    }

    /// Permissionless scheduled payout once Clock::unix_timestamp >= unlock_timestamp.
    pub fn claim_scheduled_payout(ctx: Context<ClaimScheduledPayout>) -> Result<()> {
        let stream = &mut ctx.accounts.stream;
        require!(stream.status == StreamStatus::Active, AegisError::StreamNotActive);

        let clock = Clock::get()?;
        require!(
            clock.unix_timestamp >= stream.unlock_timestamp,
            AegisError::UnlockTimestampNotReached
        );

        let vault_balance = ctx.accounts.vault.lamports();
        let stream_key = stream.key();
        let vault_seeds: &[&[u8]] = &[b"vault", stream_key.as_ref(), &[stream.vault_bump]];
        let signer_seeds = &[vault_seeds];

        let cpi_ctx = CpiContext::new_with_signer(
            ctx.accounts.system_program.key(),
            system_program::Transfer {
                from: ctx.accounts.vault.to_account_info(),
                to: ctx.accounts.worker.to_account_info(),
            },
            signer_seeds,
        );
        system_program::transfer(cpi_ctx, vault_balance)?;

        stream.status = StreamStatus::ScheduledReleased;

        emit!(ScheduledPayoutExecuted {
            stream: stream_key,
            worker: ctx.accounts.worker.key(),
            amount_lamports: vault_balance,
            timestamp: clock.unix_timestamp,
        });

        Ok(())
    }

    /// Employer-only cancellation while Active or EarlyReleased; refunds remaining vault SOL and closes stream.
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
            let signer_seeds = &[vault_seeds];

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

    /// CHECK: Worker receiving the payroll stream.
    pub worker: UncheckedAccount<'info>,

    /// CHECK: Autonomous agent authority allowed to trigger emergency release.
    pub agent_authority: UncheckedAccount<'info>,

    #[account(
        init,
        payer = employer,
        space = 8 + PayrollStream::INIT_SPACE,
        seeds = [b"stream", employer.key().as_ref(), worker.key().as_ref(), &stream_id.to_le_bytes()],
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
pub struct ClaimScheduledPayout<'info> {
    /// CHECK: Worker receiving the escrowed SOL.
    #[account(mut)]
    pub worker: UncheckedAccount<'info>,

    #[account(
        mut,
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
    pub start_timestamp: i64,
    pub unlock_timestamp: i64,
    pub released_lamports: u64,
    pub crash_threshold_bps: u16,
    pub status: StreamStatus,
    pub bump: u8,
    pub vault_bump: u8,
}

#[derive(AnchorSerialize, AnchorDeserialize, Clone, Copy, PartialEq, Eq, InitSpace)]
pub enum StreamStatus {
    Active,
    EarlyReleased,
    ScheduledReleased,
    Cancelled,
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
    pub timestamp: i64,
}

#[event]
pub struct ScheduledPayoutExecuted {
    pub stream: Pubkey,
    pub worker: Pubkey,
    pub amount_lamports: u64,
    pub timestamp: i64,
}

#[error_code]
pub enum AegisError {
    #[msg("Amount must be greater than zero")]
    InvalidAmount,
    #[msg("Unlock timestamp must be greater than start timestamp")]
    InvalidTimeRange,
    #[msg("Crash threshold bps must be greater than zero")]
    InvalidThreshold,
    #[msg("Payroll stream is not active")]
    StreamNotActive,
    #[msg("Payroll stream cannot be cancelled in its current status")]
    StreamNotCancellable,
    #[msg("Nothing earned yet before start timestamp")]
    NothingEarnedYet,
    #[msg("Observed drawdown is below crash threshold")]
    DrawdownBelowThreshold,
    #[msg("Unlock timestamp has not been reached")]
    UnlockTimestampNotReached,
}
