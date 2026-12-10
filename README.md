# IgrisPay — Milestone-Verified Payroll & Crash-Protection Protocol

IgrisPay (`igris-pay`) was built from December 2026 onward for the **Long Tail: AI Agents with CoinGecko Data** hackathon.

It is a Solana Anchor smart contract, automated QA/risk agent suite, and Streamlit treasury console built for two-sided payroll protection:
- **Workers** receive milestone-verified pro-rata emergency releases during market crashes (`agent_emergency_release`), 48-hour optimistic auto-vesting, and early-completion bonuses.
- **Employers** are protected against idle workers (`NothingEarnedYet`), can freeze disputed submissions within 48 hours (`raise_dispute`), automatically reclaim unallocated bonuses, and can cancel streams to reclaim vault SOL and rent (`cancel_stream`).

## How CoinGecko API is Used

`agent/igris_sentinel.py` fetches live Solana market and on-chain DEX pool telemetry from the CoinGecko Pro API (`https://pro-api.coingecko.com/api/v3`):
- `GET /coins/solana`: retrieves `current_price.usd`, `price_change_percentage_24h`, and `total_volume.usd`.
- `GET /onchain/networks/solana/pools`: retrieves top Solana DEX pool `reserve_in_usd` and `price_change_percentage.h1` to compute the Liquidity Stress Score (`0`–`100`).

**API Key & Keyless Fallback**:
- When `COINGECKO_PRO_API_KEY` is set, requests authenticate via the `x-cg-pro-api-key` header.
- When `COINGECKO_PRO_API_KEY` is unset or unreachable, `dashboard/app.py` falls back to a safe `fallback` telemetry state (`0.0` price/drawdown) and `agent/igris_sentinel.py` supports `--simulate-crash-bps` for offline/keyless testing.

Data powered by CoinGecko API.

## How Solana is Used

- **Devnet Program ID**: `14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH`
- **PayrollStream PDA Mechanics**:
  - `PayrollStream` PDA is derived from seeds `[b"stream", employer_pubkey, stream_id.to_le_bytes()]` and stores stream terms, `task_spec_hash`, `approved_work_bps`, `released_lamports`, and dispute timestamps.
  - Vault PDA is derived from seeds `[b"vault", stream_pubkey]` and holds escrowed SOL until released via `agent_emergency_release`, `claim_remaining_or_final_payout`, or `cancel_stream`.
- **Devnet Verification**: All stream deployments, work-proof submissions, approvals, disputes, and emergency releases are signed and verifiable on Solana Devnet Explorer (`https://explorer.solana.com/address/14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH?cluster=devnet`).

## Architecture
- `programs/igris_payroll/src/lib.rs`: Anchor `1.2.2` smart contract with checked 128-bit/64-bit arithmetic and 7 instructions (`create_stream`, `submit_work_proof`, `approve_work_proof`, `raise_dispute`, `agent_emergency_release`, `claim_remaining_or_final_payout`, `cancel_stream`).
- `programs/igris_payroll/tests/igris_payroll.rs`: 8 LiteSVM security and edge-case tests.
- `agent/spec_agent.py`: Plain-English job spec decomposer (`10000` bps) with deterministic SHA-256 `task_spec_hash`.
- `agent/qa_sentinel.py`: Deliverable QA verifier with Authorship & Timestamp Gates, XML prompt-injection sandboxing, and exponential-backoff RPC retries.
- `agent/igris_sentinel.py`: CoinGecko telemetry + Stress Score engine with `--scan-all-active` multi-tenant batch scanning and `--simulate-crash-bps`.
- `agent/batch_payroll.py`: Bulk CSV/JSON payroll stream deployer.
- `dashboard/app.py`: Dark-slate Treasury Console with unified top navigation and `Employer`, `Worker`, and `Admin` role-based access controls.

## Scope & Safety Guarantees
- **Fail-Closed Signature & Threshold Checks**: `qa_sentinel.py` rejects pre-stream timestamps and invalid Ed25519 signatures; `agent_emergency_release` requires observed drawdown `>= crash_threshold_bps` and verified work `> 0`.
- **Checked Integer Math**: All on-chain payout and basis-point calculations use checked 128-bit/64-bit arithmetic (`checked_mul`, `checked_div`, `checked_sub`) with monotonic `released_lamports` accounting to prevent replay drains.
- **Devnet Deployment**: Configured and deployed strictly for Solana Devnet (`14USbwXUXPVBrmbUmXq1nmxJB1TW4VqeASdwromDuEZH`).

## Verification
```bash
anchor test
python -m py_compile agent/igris_sentinel.py agent/spec_agent.py agent/qa_sentinel.py agent/batch_payroll.py dashboard/app.py
```
