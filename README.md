# AegisPay v2 — Autonomous Inflation- & Crash-Shielded Payroll Agent

AegisPay is an autonomous payroll escrow protocol on **Solana** (`anchor-lang 1.2.2`) paired with an off-chain **CoinGecko Analyst Agent** and **Streamlit War Room Dashboard**.

### v2 Two-Sided Protection (Pro-Rata Crash Vesting + Unearned Employer Refund)
- **Worker Protection (Pro-Rata Crash Vesting):** If SOL experiences a flash crash before unlock, `agent_emergency_release` computes pro-rata earned lamports (`amount_lamports * (now - start_timestamp) / (unlock_timestamp - start_timestamp)`) and immediately releases **only** the earned portion to the worker.
- **Employer Protection (Unearned Refund):** The unearned remainder stays safely locked in the `vault` PDA. If the worker resigns or the stream is terminated after an `EarlyReleased` event, `cancel_stream` allows the employer to reclaim the remaining unearned SOL and close the stream account.

## Architecture

1. **Anchor Smart Contract (`programs/aegis_payroll/src/lib.rs`)**:
   - `create_stream(stream_id, amount_lamports, unlock_timestamp, crash_threshold_bps)`: Initializes a `PayrollStream` PDA and transfers `amount_lamports` into a dedicated `vault` PDA.
   - `agent_emergency_release(observed_drawdown_bps, stress_score)`: Restricted to `has_one = agent_authority` while `status == Active` and `observed_drawdown_bps >= crash_threshold_bps`. Transfers all escrowed SOL from `vault` to `worker`, marks `EarlyReleased`, and emits `EmergencyPayoutExecuted`.
   - `claim_scheduled_payout()`: Permissionless once `Clock::get()?.unix_timestamp >= unlock_timestamp` and `status == Active`. Transfers escrowed SOL to `worker` and emits `ScheduledPayoutExecuted`.
   - `cancel_stream()`: Restricted to `employer` while `status == Active`. Refunds escrowed SOL to `employer` and closes the `PayrollStream` account.

2. **LiteSVM Integration Tests (`programs/aegis_payroll/tests/aegis_payroll.rs`)**:
   - Covers scheduled payout after `Clock` sysvar advance, autonomous emergency release on crash, rejection on sub-threshold drawdown or unauthorized signer, and `cancel_stream` refund + account closure.

3. **Python CoinGecko Analyst Agent (`agent/aegis_sentinel.py`)**:
   - Queries CoinGecko Pro/Analyst API (`x-cg-pro-api-key`) for Solana market and DEX pool telemetry.
   - Computes a `0–100` Downside Volatility & Liquidity Stress Score.
   - Logs structured JSON reasoning and signs/sends `agent_emergency_release` on Solana Devnet when triggered (supports `--simulate-crash-bps` for deterministic testing).

4. **Streamlit War Room Dashboard (`dashboard/app.py`)**:
   - Displays live CoinGecko metrics, active Devnet escrow streams, an **Inject Flash-Crash Shock** demo button, Solana Explorer Devnet links, and *"Data powered by CoinGecko API"* attribution.

## PDA Seeds

- **PayrollStream PDA**: `[b"stream", employer.key().as_ref(), worker.key().as_ref(), &stream_id.to_le_bytes()]`
- **Vault PDA**: `[b"vault", stream.key().as_ref()]`

## How CoinGecko API is Used

The Python sentinel (`agent/aegis_sentinel.py`) authenticates with `x-cg-pro-api-key` against `https://pro-api.coingecko.com/api/v3`:
- `/coins/solana` for spot USD price, 24h percentage change, and 24h trading volume.
- `/onchain/networks/solana/pools` for Solana DEX pool reserve liquidity (USD) and 1h price change.
These inputs feed `compute_stress_score()`, producing a 0–100 stress score and `observed_drawdown_bps` that determine whether `agent_emergency_release` is triggered.

## How Solana is Used

- **Anchor (`1.2.2`)** enforces deterministic PDA escrow custody, `agent_authority` signature checks, and `Clock` sysvar unlock timestamps on-chain.
- **LiteSVM (`0.15.0`)** runs fast, in-process Rust integration tests against the compiled SBF program (`target/deploy/aegis_payroll.so`).
- **Solana Devnet** hosts the live `aegis_payroll` program (`Feo5UVvnjzD3a71AgmZFChJTGjNmBxi24L81nz3G2gdy`), queried by the Streamlit dashboard and executed by `solana` / `solders` in the Python agent.

## Verified Solana Devnet Deployment & Transactions

- **Program ID:** [`14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH`](https://explorer.solana.com/address/14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH?cluster=devnet)
- **Stream Creation Tx:** [`9CQW5QxNStP28DdERvh3CEs3uiL4zUrnbBJqPaiacNh9H8miZFCRiieuoQkUMNXdPQxpLQ7afp6VMnASGa3vpAM`](https://explorer.solana.com/tx/9CQW5QxNStP28DdERvh3CEs3uiL4zUrnbBJqPaiacNh9H8miZFCRiieuoQkUMNXdPQxpLQ7afp6VMnASGa3vpAM?cluster=devnet)
- **Autonomous Emergency Release Tx:** [`5qtZsTr9TZpQv1WrTtErUFZBJWptsxT5P8yp1tyrcgbGj3vpeSE3pGcezP8TaWxCDakCSfdPRzLT6YCbcaXHACon`](https://explorer.solana.com/tx/5qtZsTr9TZpQv1WrTtErUFZBJWptsxT5P8yp1tyrcgbGj3vpeSE3pGcezP8TaWxCDakCSfdPRzLT6YCbcaXHACon?cluster=devnet)

## Quickstart

```bash
# 1. Build & run LiteSVM tests
anchor test

# 2. Configure environment
cp .env.example .env

# 3. Install Python dependencies
pip install -r agent/requirements.txt

# 4. Run Sentinel Agent (dry-run with simulated 12.5% crash)
python agent/aegis_sentinel.py --simulate-crash-bps 1250 --dry-run

# 5. Launch Streamlit War Room
streamlit run dashboard/app.py
```
