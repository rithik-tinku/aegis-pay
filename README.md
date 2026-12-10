# AegisPay v3 — Autonomous Milestone-Verified Payroll & Crash-Protection Protocol

AegisPay v3 is a Solana Anchor smart contract, autonomous AI/QA agent suite, and institutional Streamlit treasury console designed for two-sided payroll protection:
- **Workers** receive milestone-verified pro-rata emergency releases during market crashes (`agent_emergency_release`), 48-hour optimistic auto-vesting, and early-completion bonuses.
- **Employers** are protected against idle workers (`NothingEarnedYet`), can freeze disputed submissions within 48 hours (`raise_dispute`), automatically reclaim unallocated bonuses, and can cancel streams to reclaim vault SOL and rent (`cancel_stream`).

## Architecture
- `programs/aegis_payroll/src/lib.rs`: Anchor `1.2.2` smart contract with checked 128-bit/64-bit arithmetic and 7 instructions (`create_stream`, `submit_work_proof`, `approve_work_proof`, `raise_dispute`, `agent_emergency_release`, `claim_remaining_or_final_payout`, `cancel_stream`).
- `programs/aegis_payroll/tests/aegis_payroll.rs`: 8 LiteSVM security and edge-case tests.
- `agent/spec_agent.py`: Plain-English job spec decomposer (`10000` bps) with deterministic SHA-256 `task_spec_hash`.
- `agent/qa_sentinel.py`: Deliverable QA verifier with Authorship & Timestamp Gates, XML prompt-injection sandboxing, and exponential-backoff RPC retries.
- `agent/aegis_sentinel.py`: CoinGecko Pro telemetry + Stress Score engine with `--scan-all-active` multi-tenant batch scanning and `--simulate-crash-bps`.
- `agent/batch_payroll.py`: Bulk CSV/JSON payroll stream deployer.
- `dashboard/app.py`: Zero-emoji, dark-slate Institutional Treasury Console with self-serve Employer, Worker, and Sentinel tabs.

## Verification
```bash
anchor test
python -m py_compile agent/aegis_sentinel.py agent/spec_agent.py agent/qa_sentinel.py agent/batch_payroll.py dashboard/app.py
```
